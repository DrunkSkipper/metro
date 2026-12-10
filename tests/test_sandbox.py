"""The Bash sandbox against the real Docker daemon: what a container can and cannot reach.

Skipped without a daemon or the image (`metro sandbox build`), as the pty suite is without a terminal: the
rest of the suite never needs Docker. The plan's argv is run as `Bash.run` runs it — the tool itself, over
a tmp repo — and every claim here was a finding first (`notes/scratch/sandbox_proof.py`,
`sandbox_warm.py`, 2026-12-09): the venv the container deleted, the HOME that was the user's path.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from metro.sandbox import DEFAULT_IMAGE, SandboxSettings, image_exists, plan, slug, venv_dir
from metro.tools import ToolContext
from metro.tools.bash import Bash

pytestmark = pytest.mark.slow


def _docker() -> bool:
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
    assert "Read-only file system" in out.content and "metro-home: readable" in out.content  # `~/.metro`: read, never write
    assert not (Path.home() / ".metro" / "probe").exists()
    assert hashlib.sha256((repo / ".venv" / "pyvenv.cfg").read_bytes()).hexdigest() == before  # the venv rule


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
    is not installed in the sandbox venv). `~/.metro` is mounted read-only: its settings hold the hooks."""
    from metro import sandbox as mod

    monkeypatch.setattr(mod, "venv_dir", lambda root: tmp_path / "venv")
    (tmp_path / "venv").mkdir()
    (tmp_path / "venv" / "pyvenv.cfg").write_text("home = /the/sandbox/python\n")
    (tmp_path / "src").mkdir()
    argv = plan("uv run pytest", tmp_path, SandboxSettings(), image_ready=True).argv
    assert "UV_NO_SYNC=1" in argv and f"PYTHONPATH={tmp_path / 'src'}" in argv
    assert f"{Path.home() / '.metro'}:{mod.SANDBOX_HOME / '.metro'}:ro" in argv
    (tmp_path / "src").rmdir()
    argv = plan("ls", tmp_path, SandboxSettings(), image_ready=True).argv
    assert not any(a.startswith("PYTHONPATH=") for a in argv)  # no `src/`: nothing is put on the path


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
        lambda command, root, settings, image_ready=None: bash_mod.sandbox_mod.Plan(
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

    monkeypatch.setattr(mod, "docker_available", lambda: "the docker daemon is not running")
    assert mod.startup_note(SandboxSettings()) == "Bash runs on the host: the docker daemon is not running"
    monkeypatch.setattr(mod, "docker_available", lambda: None)
    monkeypatch.setattr(mod, "image_exists", lambda image: False)
    assert mod.startup_note(SandboxSettings()) == "Bash runs on the host until `metro sandbox build` (metro-sandbox:latest)"
    monkeypatch.setattr(mod, "image_exists", lambda image: True)
    assert mod.startup_note(SandboxSettings()) == "Bash runs in the sandbox (metro-sandbox:latest, network off)"
    assert mod.startup_note(SandboxSettings(network=True)).endswith("network on)")
    assert mod.startup_note(None) is None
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
