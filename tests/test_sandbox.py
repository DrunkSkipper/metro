"""The Bash sandbox against the real Docker daemon: what a container can and cannot reach.

Skipped without a daemon or the image (`metro sandbox build`), as the pty suite is without a terminal: the
rest of the suite never needs Docker. The plan's argv is run as `Bash.run` runs it — the tool itself, over
a tmp repo — and every claim here was a finding first (`notes/scratch/sandbox_proof.py`,
`sandbox_warm.py`, 2026-12-09): the venv the container deleted, the HOME that was the user's path.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from metro.config import Config, ConfigError, apply_toml
from metro.sandbox import (
    DEFAULT_IMAGE,
    SandboxSettings,
    image_exists,
    plan,
    settings_of,
    slug,
    status,
    venv_dir,
)
from metro.tools import ToolContext
from metro.tools.bash import Bash

pytestmark = pytest.mark.slow


def _docker() -> bool:
    """A daemon that starts containers. Not the one behind the sandbox's own gate: its reads pass, `run` is
    refused — and since 2026-12-10, when `image inspect` began to pass, this said yes inside the sandbox."""
    if os.environ.get("METRO_SANDBOX"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(
        not (_docker() and image_exists(DEFAULT_IMAGE)), reason="needs the docker daemon and metro-sandbox:latest (`metro sandbox build`)"
    ),
]


def _warmed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A warmed sandbox venv for this tmp repo: the real `warm` step (the network on — it is the one test
    that needs it), under the cache dir of a tmp home. The suite's `METRO_NO_SANDBOX` is lifted here: these
    are the tests that start containers."""
    from metro import sandbox as mod

    monkeypatch.delenv("METRO_NO_SANDBOX", raising=False)

    home = tmp_path / "home"
    (home / ".cache").mkdir(parents=True)
    monkeypatch.setattr(mod, "HOME_CACHE", home / ".cache" / "metro-sandbox")
    monkeypatch.setattr(mod, "cache_dir", lambda: home / ".cache" / "metro-sandbox" / "uv-cache")
    monkeypatch.setattr(mod, "venv_dir", lambda root: home / ".cache" / "metro-sandbox" / "venvs" / slug(root))
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        (repo / name).write_bytes((Path(__file__).parents[1] / name).read_bytes())
    assert mod.warm(SandboxSettings(), repo, log=lambda _: None) == 0
    return repo


def _bash(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Bash:
    from metro import sandbox as mod

    monkeypatch.setattr(mod, "venv_dir", lambda root: Path(os.environ["METRO_TEST_VENV"]) / slug(root))
    monkeypatch.setattr(mod, "cache_dir", lambda: Path(os.environ["METRO_TEST_CACHE"]))
    return Bash(sandbox=SandboxSettings())


async def test_a_command_in_the_sandbox_reaches_the_repo_and_nothing_else(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The repo is mounted at its own path and writable, as the user; a write anywhere else on the host's
    tree is `Read-only file system`; the network is off; the user's HOME is not so much as named in the
    container — `~/.ssh`, `~/.aws`, the key file are absent, and `~/.metro` is there to read (sessions,
    config) and not to write: its settings hold the hooks, and a command inside could rewrite them."""
    repo = _warmed(tmp_path, monkeypatch)
    os.environ["METRO_TEST_VENV"] = str(tmp_path / "home" / ".cache" / "metro-sandbox" / "venvs")
    os.environ["METRO_TEST_CACHE"] = str(tmp_path / "home" / ".cache" / "metro-sandbox" / "uv-cache")
    bash = _bash(repo, monkeypatch)
    (repo / ".venv").mkdir()
    (repo / ".venv" / "pyvenv.cfg").write_text("home = /the/host/python\n")  # a host venv: must survive
    before = hashlib.sha256((repo / ".venv" / "pyvenv.cfg").read_bytes()).hexdigest()
    ctx = ToolContext(root=repo)
    out = await bash.run(
        {
            "command": "; ".join(
                [
                    'echo "user=$(id -un) cwd=$PWD"',
                    'touch probe && echo "repo: writable" && rm probe',
                    'echo "net: $(getent hosts example.com >/dev/null 2>&1 && echo ON || echo off)"',
                ]
            )
        },
        ctx,
    )
    assert not out.is_error and "repo: writable" in out.content and "net: off" in out.content and "cwd=" + str(repo) in out.content
    assert out.summary.startswith("sandbox · ")
    out = await bash.run({"command": f"touch {tmp_path / 'repo' / '..' / 'outside-the-repo'} 2>&1; echo exit=$?"}, ctx)
    assert "Read-only file system" in out.content and not (tmp_path / "outside-the-repo").exists()
    out = await bash.run(
        {
            "command": "; ".join(
                [
                    'echo "HOME=$HOME"',
                    "touch ~/.metro/probe 2>&1",
                    "ls ~/.metro >/dev/null 2>&1 && echo 'metro-home: readable'",
                    'for p in ~/.ssh ~/.aws ~/.zai_key ~/.zsh_history /Users; do test -e "$p" && echo "FOUND $p" || echo "absent $p"; done',
                    "for p in ~/.metro/settings.json ~/.metro/mcp.json ~/.metro/mcp ~/.metro/history; "
                    'do test -e "$p" && echo "FOUND $p" || echo "absent $p"; done',
                    "ls -d ~/.metro 2>&1",
                ]
            )
        },
        ctx,
    )
    assert (
        "HOME=/home/metro" in out.content
        and "REACHABLE" not in out.content
        and "/Users" in [ln.split()[-1] for ln in out.content.splitlines() if ln.startswith("absent")]
    )
    # `~/.metro`: read, never write — a bind mount says `Read-only file system`, the tmpfs's own directory `Permission denied`
    assert ("Read-only file system" in out.content or "Permission denied" in out.content) and "metro-home: readable" in out.content
    assert "FOUND ~/.metro" not in out.content  # …its safe parts alone (`HOME_MOUNTS`): the credentials stay on the host
    assert not (Path.home() / ".metro" / "probe").exists()
    assert hashlib.sha256((repo / ".venv" / "pyvenv.cfg").read_bytes()).hexdigest() == before  # the venv rule


async def test_docker_inside_is_read_only_through_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The docker CLI is in the image, behind the gate (`docker/sandbox/relay.py`): `ps` answers from inside,
    `run` and `compose up` are refused at their first request with the way out named, and nothing is created
    on the host. The command runs as the user — its one group the primary one, `DOCKER_HOST` on the gate —
    and the daemon's own socket is behind a directory root alone can enter (measured first by the probe of
    2026-12-10)."""
    repo = _warmed(tmp_path, monkeypatch)
    os.environ["METRO_TEST_VENV"] = str(tmp_path / "home" / ".cache" / "metro-sandbox" / "venvs")
    os.environ["METRO_TEST_CACHE"] = str(tmp_path / "home" / ".cache" / "metro-sandbox" / "uv-cache")
    bash = _bash(repo, monkeypatch)
    ctx = ToolContext(root=repo)
    # one stable name: a whole list changes while the container that lists is itself on it
    listing = "docker ps --filter name=metro-telegram --format '{{.Names}}' | head -1"
    out = await bash.run(
        {"command": "; ".join(['echo "uid=$(id -u) groups=$(id -G | wc -w)"', 'echo "host=$DOCKER_HOST"', listing])},
        ctx,
    )
    host = (
        await asyncio.to_thread(
            subprocess.run,
            ["docker", "ps", "--filter", "name=metro-telegram", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=True,
        )
    ).stdout.split()
    assert not out.is_error, out.content
    assert f"uid={os.getuid()} groups=1" in out.content  # dropped: no group but the primary one
    assert "host=unix:///run/metro-docker/proxy.sock" in out.content
    if host:  # the daemon's container, where there is one: seen from inside as from the host
        assert host[0] in out.content
    for command in (
        "docker run --rm alpine true",
        "docker exec $(docker ps -q | head -1) true",  # some running container: the exec is stopped before it exists
        "printf 'services:\\n  x:\\n    image: alpine\\n    command: [\"true\"]\\n' > /tmp/c.yaml"
        " && docker compose -p metroprobe -f /tmp/c.yaml up -d",
    ):
        out = await bash.run({"command": command, "timeout": 60}, ctx)
        assert out.is_error and "metro's docker proxy passes read-only queries" in out.content and "!host docker" in out.content, (
            command,
            out.content,
        )
    left = (
        await asyncio.to_thread(
            subprocess.run, ["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=True
        )
    ).stdout
    assert "metroprobe" not in left  # `compose up` was stopped before anything ran
    out = await bash.run(
        {
            "command": "ls -ld /run/gate; python3 -c 'import socket; "
            'socket.socket(socket.AF_UNIX).connect("/run/gate/docker.sock")\' 2>&1 | tail -1'
        },
        ctx,
    )
    assert "drwx------" in out.content and " root root " in out.content and "Permission denied" in out.content, out.content


async def test_uv_in_the_sandbox_sees_a_valid_venv_and_cannot_touch_the_host_s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The finding of the first proof: a plain `uv run` in the container deleted the repo's `.venv` (it
    binds a macOS interpreter the container cannot see). With the sandbox's venv mounted over it,
    read-only, `uv` has nothing to reorganise: the host's file is byte-identical after, and a project
    that is not installed in the sandbox venv imports through PYTHONPATH, as `make check` runs it."""
    repo = _warmed(tmp_path, monkeypatch)
    os.environ["METRO_TEST_VENV"] = str(tmp_path / "home" / ".cache" / "metro-sandbox" / "venvs")
    os.environ["METRO_TEST_CACHE"] = str(tmp_path / "home" / ".cache" / "metro-sandbox" / "uv-cache")
    bash = _bash(repo, monkeypatch)
    (repo / ".venv").mkdir()
    cfg = repo / ".venv" / "pyvenv.cfg"
    cfg.write_text("home = /the/host/python\n")
    before = cfg.read_bytes()
    ctx = ToolContext(root=repo)
    out = await bash.run({"command": "uv run --no-sync python -c 'import sys; print(sys.prefix)' 2>&1 | tail -1"}, ctx)
    assert not out.is_error and out.content.strip().splitlines()[1] == str(repo / ".venv"), out.content
    out = await bash.run({"command": "uv pip install --dry-run nothing 2>&1 | tail -1; echo rc=$?"}, ctx)
    assert cfg.read_bytes() == before  # whatever uv did, the host's venv is whole


def test_the_plan_falls_back_to_the_host_with_its_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No image, no warmed venv, the sandbox off: the plan says why and `Bash` runs on the host — the
    reason said once a session, never the model's to act on."""
    from metro import sandbox as mod

    monkeypatch.setattr(mod, "image_exists", lambda image: False)
    why = plan("ls", tmp_path, SandboxSettings(), image_ready=None).why
    assert why is not None and "not built" in why
    monkeypatch.setattr(mod, "image_exists", lambda image: True)
    monkeypatch.setattr(mod, "venv_dir", lambda root: tmp_path / "nowhere")
    why = plan("ls", tmp_path, SandboxSettings(), image_ready=None).why
    assert why is not None and "not warmed" in why
    assert plan("ls", tmp_path, SandboxSettings(enabled=False), image_ready=True).why == "the sandbox is off for this project"
    assert venv_dir(tmp_path).name == slug(tmp_path)


def test_the_plan_tells_uv_not_to_sync_and_mounts_metro_s_home_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The env a project's check needs inside: `UV_NO_SYNC=1` (the venv over `.venv` is read-only — `make
    check` died at `uv run` there, 2026-12-10) and `PYTHONPATH=<repo>/src` where there is one (the project
    is not installed in the sandbox venv). Of `~/.metro` only its safe parts are mounted (`HOME_MOUNTS`): the
    sessions, the config, the skills — never `settings.json`, `mcp.json` or `mcp/`, the credentials (a `cat` of
    settings.json was a static allow inside, 2026-12-10)."""
    from metro import sandbox as mod

    monkeypatch.setattr(mod, "venv_dir", lambda root: tmp_path / "venv")
    (tmp_path / "venv").mkdir()
    (tmp_path / "venv" / "pyvenv.cfg").write_text("home = /the/sandbox/python\n")
    (tmp_path / "src").mkdir()
    argv = plan("uv run pytest", tmp_path, SandboxSettings(), image_ready=True).argv
    assert "UV_NO_SYNC=1" in argv and f"PYTHONPATH={tmp_path / 'src'}" in argv
    metro_mounts = [a for a in argv if f":{mod.SANDBOX_HOME / '.metro'}" in a]
    assert metro_mounts
    assert all(a.removeprefix(f"{Path.home() / '.metro'}/").split(":")[0] in mod.HOME_MOUNTS for a in metro_mounts)
    assert not any("settings.json" in a or "mcp.json" in a or "/mcp:" in a for a in metro_mounts)
    (tmp_path / "src").rmdir()
    argv = plan("ls", tmp_path, SandboxSettings(), image_ready=True).argv
    assert not any(a.startswith("PYTHONPATH=") for a in argv)  # no `src/`: nothing is put on the path


def _ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An image that exists and a warmed venv: `plan` gets as far as its argv."""
    from metro import sandbox as mod

    monkeypatch.setattr(mod, "image_exists", lambda image: True)
    monkeypatch.setattr(mod, "image_has_gate", lambda image: True)
    monkeypatch.setattr(mod, "venv_dir", lambda root: tmp_path / "venv")
    (tmp_path / "venv").mkdir(exist_ok=True)
    (tmp_path / "venv" / "pyvenv.cfg").write_text("home = /the/sandbox/python\n")


def test_with_a_daemon_s_socket_the_container_starts_as_the_gate_s_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`[sandbox] docker = "read"` (the default) and a socket to mount: the container is root's for one act.
    The gate (`relay.py`) is PID 1 with three capabilities and `no-new-privileges`, the daemon's socket sits
    behind `/run/gate`, and the command is the gate's child at the user's uid. `off`, or no daemon here: the
    plan as before, and nothing of the daemon in the container."""
    from metro import sandbox as mod

    _ready(tmp_path, monkeypatch)
    uid, gid = os.getuid(), os.getgid()
    monkeypatch.setattr(mod, "docker_socket", lambda: "/Users/x/.docker/run/docker.sock")
    gated = plan("docker ps", tmp_path, SandboxSettings(), image_ready=True)
    argv = gated.argv
    assert gated.docker and gated.why is None
    assert argv[argv.index("--user") + 1] == "0:0"  # the gate's root: it drops before the command runs
    assert "/Users/x/.docker/run/docker.sock:/run/gate/docker.sock" in argv  # behind a directory root alone can enter
    caps = [argv[i + 1] for i, a in enumerate(argv) if a == "--cap-add"]
    assert "--cap-drop" in argv and argv[argv.index("--cap-drop") + 1] == "ALL" and caps == ["SETUID", "SETGID", "KILL"]
    assert argv[argv.index("--security-opt") + 1] == "no-new-privileges" and "/run:rw,size=16m,mode=755" in argv
    assert argv[argv.index("--entrypoint") :] == [
        "--entrypoint",
        "python3",
        DEFAULT_IMAGE,
        mod.RELAY,
        "filter",
        "/run/gate/docker.sock",
        mod.GATE_DIR,
        mod.PROXY_SOCK,
        str(uid),
        str(gid),
        "--",
        "/bin/bash",
        "-c",
        "docker ps",
    ]
    monkeypatch.setattr(mod, "image_has_gate", lambda image: False)  # an image built before the gate: no wrapper to start
    old = plan("docker ps", tmp_path, SandboxSettings(), image_ready=True)
    assert not old.docker and not any("/run/gate" in a for a in old.argv)
    assert plan("docker ps", tmp_path, SandboxSettings(), image_ready=True, image_gate=True).docker  # the caller's answer wins
    monkeypatch.setattr(mod, "image_has_gate", lambda image: True)
    assert not plan("docker ps", tmp_path, SandboxSettings(), image_ready=True, image_gate=False).docker
    for settings, socket in ((SandboxSettings(docker="off"), "/sock"), (SandboxSettings(), None)):
        monkeypatch.setattr(mod, "docker_socket", lambda socket=socket: socket)
        plain = plan("docker ps", tmp_path, settings, image_ready=True)
        assert not plain.docker and plain.argv[plain.argv.index("--user") + 1] == f"{uid}:{gid}"
        assert "--cap-drop" not in plain.argv and not any("/run/gate" in a or "/run:rw" in a for a in plain.argv)
        assert plain.argv[-5:] == ["--entrypoint", "/bin/bash", DEFAULT_IMAGE, "-c", "docker ps"]


def test_the_daemon_s_socket_is_found_or_there_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`DOCKER_HOST` naming a unix socket is it; a tcp/ssh endpoint is not a file the gate can mount; else
    Docker Desktop's, else the system's, else nothing — and the sandbox's `docker` has nothing to ask."""
    from metro import sandbox as mod

    monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/ctx/docker.sock")
    assert mod.docker_socket() == "/tmp/ctx/docker.sock"
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2375")
    assert mod.docker_socket() is None
    monkeypatch.delenv("DOCKER_HOST")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert mod.docker_socket() in ("/var/run/docker.sock", None)  # the system's where there is one, else nothing
    (tmp_path / ".docker" / "run").mkdir(parents=True)
    (tmp_path / ".docker" / "run" / "docker.sock").touch()
    assert mod.docker_socket() == str(tmp_path / ".docker" / "run" / "docker.sock")


def test_docker_is_read_by_default_and_a_typo_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user's own table is checked at load; a project's typo (`readonly`) is off — the safe side — and
    `metro sandbox status` shows the setting either way."""
    from metro import sandbox as mod

    assert SandboxSettings().docker == "read" and settings_of({"docker": "off"}, None).docker == "off"
    assert settings_of({}, {"docker": "readonly"}).docker == "off"
    with pytest.raises(ConfigError, match=r"\[sandbox\] docker must"):
        apply_toml(Config(), {"sandbox": {"docker": "readonly"}})
    assert apply_toml(Config(), {"sandbox": {"docker": "off"}}).sandbox == {"docker": "off"}
    monkeypatch.setattr(mod, "docker_socket", lambda: "/sock")
    monkeypatch.setattr(mod, "image_has_gate", lambda image: True)
    rows = {name: (state, detail) for name, state, detail in status(SandboxSettings(), tmp_path)}
    assert rows["docker"] == ("read", "read-only through the gate (ps, logs, inspect, images); `run` and the rest are the host's")
    monkeypatch.setattr(mod, "image_has_gate", lambda image: False)
    rows = {name: (state, detail) for name, state, detail in status(SandboxSettings(), tmp_path)}
    assert rows["docker"] == ("off", "the image predates the docker gate — `metro sandbox build`")
    monkeypatch.setattr(mod, "docker_socket", lambda: None)
    rows = {name: (state, detail) for name, state, detail in status(SandboxSettings(), tmp_path)}
    assert rows["docker"][0] == "off" and "no daemon socket to mount" in rows["docker"][1]
    rows = {name: state for name, state, _ in status(SandboxSettings(docker="off"), tmp_path)}
    assert rows["docker"] == "off"


def test_the_build_finds_its_dockerfile_with_the_relay_beside_it() -> None:
    """`metro sandbox build` reads the Dockerfile from the checkout's `docker/sandbox/`, and COPYs the relay
    from there. Until 2026-12-10 the path was one directory too high and the verb raised — found when the
    gate's image was first built through it."""
    from metro import sandbox as mod

    assert mod.DOCKERFILE.is_file() and (mod.DOCKERFILE.parent / "relay.py").is_file()
    dockerfile = mod.DOCKERFILE.read_text()
    assert "COPY relay.py" in dockerfile and 'LABEL metro.sandbox.gate="1"' in dockerfile


async def test_the_fallback_is_said_once_and_the_host_prefix_runs_on_the_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`!host command` and `host: true` run on the host whatever the sandbox says; a plan with no argv
    falls back and says why once a session."""
    from metro.tools import bash as bash_mod

    monkeypatch.setattr(bash_mod, "_said", set())
    bash = Bash(sandbox=SandboxSettings(enabled=False))  # off: every call is the host's
    ctx = ToolContext(root=tmp_path)
    out = await bash.run({"command": "!host uname -s"}, ctx)
    assert not out.is_error and not out.summary.startswith("sandbox") and out.content.strip().splitlines()[0]
    monkeypatch.setattr(
        bash_mod.sandbox_mod,
        "plan",
        lambda command, root, settings, **kw: bash_mod.sandbox_mod.Plan(  # **kw: the tool grew `image_gate=`
            why="the sandbox image is not built — `metro sandbox build`"
        ),
    )
    bash = Bash(sandbox=SandboxSettings())
    out = await bash.run({"command": "echo one"}, ctx)
    assert "[metro: the sandbox image is not built — `metro sandbox build`; this command ran on the host]" in out.content
    out = await bash.run({"command": "echo two"}, ctx)
    assert "ran on the host" not in out.content and "two" in out.content
    assert bash_mod.host_command("  !host  echo x ") == ("echo x ", True)  # the command as typed after the prefix
    assert bash_mod.host_command("echo !host x") == ("echo !host x", False)  # the prefix leads a line, it is not a word in one


def test_the_startup_note_says_where_bash_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One line at a session's start: the sandbox and its network, or why Bash is on the host — the daemon
    down, the image to build; nothing at all when the sandbox is off by choice."""
    from metro import sandbox as mod

    monkeypatch.setattr(mod, "docker_socket", lambda: None)  # no daemon here: the lines below are the same on every machine
    monkeypatch.setattr(mod, "docker_available", lambda: "the docker daemon is not running")
    assert mod.startup_note(SandboxSettings()) == "Bash runs on the host: the docker daemon is not running"
    monkeypatch.setattr(mod, "docker_available", lambda: None)
    monkeypatch.setattr(mod, "image_exists", lambda image: False)
    assert mod.startup_note(SandboxSettings()) == "Bash runs on the host until `metro sandbox build` (metro-sandbox:latest)"
    monkeypatch.setattr(mod, "image_exists", lambda image: True)
    assert mod.startup_note(SandboxSettings()) == "Bash runs in the sandbox (metro-sandbox:latest, network off)"
    assert mod.startup_note(SandboxSettings(network=True)).endswith("network on)")
    assert mod.startup_note(None) is None
    monkeypatch.setattr(mod, "docker_socket", lambda: "/sock")  # a daemon here
    monkeypatch.setattr(mod, "image_has_gate", lambda image: False)
    assert mod.startup_note(SandboxSettings()).endswith(" — its image predates the docker gate: `metro sandbox build`")
    monkeypatch.setattr(mod, "image_has_gate", lambda image: True)
    assert mod.startup_note(SandboxSettings()) == "Bash runs in the sandbox (metro-sandbox:latest, network off)"
    (tmp_path / ".metro").mkdir()
    (tmp_path / ".metro" / "settings.json").write_text('{"sandbox": {"network": true, "extra_volumes": ["/a:/b:ro"]}}')
    from metro.config import Config, project_sandbox
    from metro.sandbox import settings_of

    table = project_sandbox(Config(), tmp_path, trusted=True)
    assert settings_of({"image": "user/image", "enabled": False}, table) == SandboxSettings(
        image="user/image", enabled=False, network=True, extra_volumes=["/a:/b:ro"]
    )
    assert settings_of({"image": "user/image"}, project_sandbox(Config(), tmp_path, trusted=False)) == SandboxSettings(
        image="user/image"
    )  # untrusted: the project's table is not read
