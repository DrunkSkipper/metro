"""The sandbox for `Bash`: one throwaway container a call, the model's commands inside it — as the user,
the repository mounted at its own path, the network off, the root filesystem read-only.

Why a container and not a rule (`permissions.py` decides *whether* a command runs; this decides *where*):
a command that was allowed still ran on the host as the user, with the home directory, the SSH agent and
every credential in reach. Here it gets the repo and `/tmp` to write and `~/.metro` to read (its settings
hold the hooks: a command inside could otherwise rewrite them); a write anywhere else is
`Read-only file system` (proven, `notes/scratch/sandbox_proof.py`, 2026-12-09).

What the proof taught, and the rules it left (measured, each one):
- **the project's own venv is never exposed** — it binds the host's interpreter (a macOS one here), which
  the container cannot see, and `uv` inside *deleted it* and made its own. A Linux venv of the sandbox's
  is mounted over `.venv`'s path, read-only: `uv` inside sees a valid venv and has nothing to reorganise.
  The cost is honest: `uv sync` (a new dependency) is a host operation, `metro sandbox warm` the way to
  bring the sandbox's venv up to date.
- **a Linux uv cache of its own**: the host's holds macOS wheels.
- **`UV_OFFLINE=1`**: a `uv` that reaches for the network in here costs 25 s before it fails.
- **`UV_NO_SYNC=1`, `PYTHONPATH=<repo>/src`**: the venv over `.venv` is read-only, so a sync can only
  fail — `make check` inside died at `uv run` on 2026-12-10 — and the project is not installed in the
  sandbox venv, so its sources are the path's.
- **the venv's scripts name where it is mounted, not where it was built**: uv writes each script's shebang as
  the interpreter's path in the warm container (`/out`), which is nowhere at run time. After the sync `rehome`
  points them at `<repo>/.venv`, and `entry_points` writes the project's own console scripts (the project is
  not installed). Until 2026-12-12 every Python script in it — `pytest`, `mcp` — was "No such file or
  directory" inside the sandbox, and the native `ruff` alone ran.
- **`docker` is in the container, read-only, behind a gate** (`relay.py`, 2026-12-10): with the daemon's
  socket mounted as it is, a command could run a container of its own with the home directory in it — the
  sandbox undone. So a call starts as root for one act: the gate makes the socket's directory its own alone,
  opens a proxy that passes `GET` on the read-only paths and drops to the user's uid for the command.
  `ps`, `logs`, `inspect`, `images` work; `run`, `exec`, `build`, `compose up` are the host's (`!host docker
  …`). Costs 5 ms a call; `[sandbox] docker = "off"` leaves the socket out altogether.
- a call costs 0.15 to 0.5 s off the local image (`--rm`, nothing kept).

Settings (`[sandbox]` in `~/.metro/config.toml`, a project's `.metro/settings.json` may override): `image`,
`network` (false), `extra_volumes` (`host:container[:ro]`), `packages` (apt, for `metro sandbox build`).
`enabled = false` is the way out for a project; `!host command` and `Bash(host=True)` for one command.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_IMAGE = "metro-sandbox:latest"
DOCKERFILE = (
    Path(__file__).resolve().parents[2] / "docker" / "sandbox" / "Dockerfile"
)  # the checkout's; `parents[3]` until 2026-12-10 looked one too high, and the build raised
HOME_CACHE = Path.home() / ".cache" / "metro-sandbox"
SANDBOX_HOME = Path("/home/metro")  # HOME inside the container: never the user's path — `~/.ssh` and the rest are not so much as named
# what of metro's home a command inside may read, each its own mount (`plan`): the sessions, the config, the
# skills — never the credentials. `settings.json` holds the provider key in its `env` (and the hooks — the
# reason the whole home was mounted read-only until 2026-12-10, when a `cat` of it was a static allow inside),
# `mcp.json` the servers' tokens in its headers, `mcp/` the Telegram daemon's
HOME_MOUNTS = (
    "config.toml",
    "METRO.md",
    "METRO.brief.md",  # a distillate beside the global file: mounted as its reference is
    "skills",
    "plugins",
    "projects",
    "themes",
    "sessions",
    "hooks",
    "memory",
)
BUILD_TIMEOUT = 900.0
WARM_TIMEOUT = 900.0
GATE_DIR = "/run/gate"  # the daemon's socket is mounted here; the gate makes the directory root's alone
PROXY_SOCK = "/run/metro-docker/proxy.sock"  # what the command's `DOCKER_HOST` names
RELAY = "/opt/metro-sandbox/relay.py"  # in the image, beside the docker CLI
WRAP_CAPS = (
    "--cap-drop",
    "ALL",
    "--cap-add",
    "SETUID",
    "--cap-add",
    "SETGID",
    "--cap-add",
    "KILL",
    "--security-opt",
    "no-new-privileges",
)  # all the gate's root needs: to drop, and to stop the command (measured, the probe of 2026-12-10)


def slug(path: Path) -> str:
    """A repo path as one directory name (`/a/b` → `-a-b`): the per-project venv's name."""
    return re.sub(r"[^A-Za-z0-9._-]", "-", str(path))[:120]


@dataclass
class SandboxSettings:
    image: str = DEFAULT_IMAGE
    enabled: bool = True
    network: bool = False  # `network = true` in the settings: a project whose checks fetch
    extra_volumes: list[str] = field(default_factory=list)  # `host:container[:ro]`
    packages: list[str] = field(default_factory=list)  # apt packages for `metro sandbox build`
    shell: str = "/bin/bash"  # the image's; the host's zsh is not in it
    docker: str = "read"  # `read`: the daemon behind the gate; `off`: no socket in the container at all


def _from_mapping(data: dict | None) -> SandboxSettings:
    data = data or {}
    vols = data.get("extra_volumes") or []
    return SandboxSettings(
        image=str(data.get("image") or DEFAULT_IMAGE),
        enabled=bool(data.get("enabled", True)),
        network=bool(data.get("network", False)),
        extra_volumes=[str(v) for v in vols],
        packages=[str(p) for p in (data.get("packages") or [])],
        shell=str(data.get("shell") or "/bin/bash"),
        docker="read" if data.get("docker", "read") == "read" else "off",  # a project's typo fails closed
    )


def settings_of(user: dict | None, project: dict | None) -> SandboxSettings:
    """The project's table over the user's, key by key (a list replaces, never appends)."""
    base = _from_mapping(user)
    over = _from_mapping(project)
    for name in ("image", "enabled", "network", "extra_volumes", "packages", "shell", "docker"):
        src = project or {}
        if name in src:
            setattr(base, name, getattr(over, name))
    return base


def venv_dir(root: Path) -> Path:
    return HOME_CACHE / "venvs" / slug(root)


def cache_dir() -> Path:
    return HOME_CACHE / "uv-cache"


def docker_socket() -> str | None:
    """The daemon's socket the gate is mounted from: `DOCKER_HOST` when it names a unix socket, else Docker
    Desktop's (`~/.docker/run/docker.sock`), else the system's. None when there is none to mount — no daemon
    here, or a tcp/ssh endpoint (`DOCKER_HOST=tcp://…`, a non-default `docker context`): then the sandbox's
    `docker` has nothing to ask, and `metro sandbox status` says so."""
    explicit = os.environ.get("DOCKER_HOST", "")
    if explicit:
        return explicit[len("unix://") :] if explicit.startswith("unix://") else None
    for path in (Path.home() / ".docker" / "run" / "docker.sock", Path("/var/run/docker.sock")):
        if path.exists():
            return str(path)
    return None


def docker_available() -> str | None:
    """None when the daemon answers; else why it does not — said in the tool's answer, once."""
    try:
        p = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return "docker is not installed"
    except subprocess.TimeoutExpired:
        return "docker did not answer in 10s"
    if p.returncode != 0:
        return "the docker daemon is not running"
    return None


def image_exists(image: str) -> bool:
    try:
        p = subprocess.run(["docker", "image", "inspect", image], capture_output=True, text=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0


def image_has_gate(image: str) -> bool:
    """Does the image carry the docker gate (`relay.py`, the CLI)? An image built before 2026-12-10 does
    not: the plan then leaves the daemon out rather than start a wrapper that is not there, and the session's
    first line and `metro sandbox status` say to build again."""
    try:
        p = subprocess.run(
            [
                "docker",
                "image",
                "inspect",
                "--format",
                '{{index .Config.Labels "metro.sandbox.gate"}}',
                image,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and p.stdout.strip() == "1"


def build(settings: SandboxSettings, *, log: Any = print) -> int:
    """`metro sandbox build`: the image from `docker/sandbox/Dockerfile` — the user's `[sandbox].packages`
    layered on (a `-f -` Dockerfile that extends the base one), so a project's tools are one setting away."""
    dockerfile = DOCKERFILE.read_text()
    if settings.packages:
        deps = " ".join(shlex.quote(p) for p in settings.packages)
        dockerfile = dockerfile.replace(
            "&& rm -rf /var/lib/apt/lists/*",
            f"&& apt-get install -y --no-install-recommends {deps} && rm -rf /var/lib/apt/lists/*",
        )
    cmd = ["docker", "build", "-t", settings.image, "-f", "-", str(DOCKERFILE.parent)]
    log(f"building {settings.image} …")
    try:
        p = subprocess.run(cmd, input=dockerfile, text=True, capture_output=True, timeout=BUILD_TIMEOUT)
    except FileNotFoundError:
        log("docker is not installed")
        return 1
    except subprocess.TimeoutExpired:
        log(f"the build did not finish in {BUILD_TIMEOUT:.0f}s")
        return 1
    if p.returncode != 0:
        tail = "\n".join((p.stderr or p.stdout).strip().splitlines()[-12:])
        log(f"the build failed:\n{tail}")
        return 1
    log(f"built {settings.image}")
    return 0


def warm(settings: SandboxSettings, root: Path, *, log: Any = print) -> int:
    """`metro sandbox warm`: the project's lock into the sandbox's venv and Linux cache — the network on,
    nothing of the repo mounted but the two lock files, the project itself not installed (it is mounted at
    run time). Run it after `uv.lock` changes; `uv sync` cannot run inside the sandbox (the venv over
    `.venv` is read-only: the rule that keeps the host's venv whole). Then, on the host, the venv's scripts
    are pointed at where it is mounted (`rehome`) and the project's console scripts written (`entry_points`)."""
    venv, cache = venv_dir(root), cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    uid, gid = os.getuid(), os.getgid()
    mounts = [f"{root / 'pyproject.toml'}:/lock/pyproject.toml:ro"]
    if (root / "uv.lock").is_file():
        mounts.append(f"{root / 'uv.lock'}:/lock/uv.lock:ro")
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        "default",
        "--user",
        f"{uid}:{gid}",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=1g,mode=1777",
        "--tmpfs",
        f"/work:rw,size=64m,uid={uid},gid={gid}",
        "-e",
        "HOME=/tmp/home",
        "-e",
        "UV_PROJECT_ENVIRONMENT=/out",
        "-e",
        "UV_CACHE_DIR=/uv-cache",  # the container-side path: the host's is mounted there
        "-e",
        "UV_LINK_MODE=copy",
        "-w",
        "/work",
    ]
    for m in mounts:
        cmd += ["-v", m]
    cmd += [
        "-v",
        f"{cache}:/uv-cache",
        "-v",
        f"{venv}:/out",
        "--entrypoint",
        "bash",
        settings.image,
        "-c",
        "cp /lock/* /work/ && uv sync --frozen --no-install-project 2>&1 | tail -3",
    ]
    log(f"warming the sandbox venv for {root.name} ({venv.name}) …")
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=WARM_TIMEOUT)
    except FileNotFoundError:
        log("docker is not installed")
        return 1
    except subprocess.TimeoutExpired:
        log(f"the warm step did not finish in {WARM_TIMEOUT:.0f}s")
        return 1
    if p.returncode != 0 or "No solution" in (p.stdout + p.stderr) or "error:" in (p.stdout + p.stderr).lower():
        log("the warm step failed:\n" + "\n".join((p.stdout + p.stderr).strip().splitlines()[-8:]))
        return 1
    try:
        rehomed, made = rehome(venv, root), entry_points(venv, root)
    except OSError as e:
        log(f"warmed: {venv} ({_size(venv)}) — but its scripts could not be pointed at it: {e}")
        return 1
    log(f"warmed: {venv} ({_size(venv)}) · cache {_size(cache)}")
    if rehomed:
        log(f"  {rehomed} script(s) pointed at {root / '.venv'}")
    if made:
        log("  console scripts: " + ", ".join(made))
    return 0


WARM_PREFIX = "/out"  # the venv's path inside the warm container (`UV_PROJECT_ENVIRONMENT`): what uv writes into a shebang
SHEBANG_MAX = 127  # a shebang line's: past it the kernel reads a shorter path, and the script dies with "not found"


def interpreter(root: Path) -> str:
    """The shebang a script of this project's sandbox venv needs: the interpreter as the venv is mounted at run
    time (`<root>/.venv`, `plan`) — or, where that path outgrows a shebang, the `sh` trampoline (line two is an
    `exec` to the shell and a string to Python)."""
    python = str(root / ".venv" / "bin" / "python")
    if len(python) < SHEBANG_MAX - 2:
        return f"#!{python}\n"
    return f"#!/bin/sh\n'''exec' \"{python}\" \"$0\" \"$@\"\n' '''\n"


def _built_elsewhere(venv: Path):
    """The venv's scripts whose shebang still names the warm container."""
    old = f"#!{WARM_PREFIX}/bin/python".encode()
    for path in sorted((venv / "bin").glob("*")):
        if path.is_symlink() or not path.is_file():
            continue  # `python` and its names are links to the image's interpreter
        with path.open("rb") as f:
            if f.readline().startswith(old):
                yield path, f


def rehome(venv: Path, root: Path) -> int:
    """Point the venv's scripts at where the venv is mounted at run time. `uv sync` writes each script's shebang
    as the interpreter's path where the venv was built — `{WARM_PREFIX}/bin/python`, which exists in the warm
    container alone — so inside the sandbox every Python script died with "No such file or directory" (`pytest`,
    `mcp`; the native `ruff` ran: 2026-12-12, three failed calls in one session). A step of `warm`, idempotent;
    returns how many scripts were rewritten."""
    shebang = interpreter(root).encode()
    count = 0
    for path, f in _built_elsewhere(venv):
        with f:
            rest = f.read()
        path.write_bytes(shebang + rest)
        count += 1
    return count


ENTRY_POINT = """\
{shebang}import importlib
import sys

sys.path.insert(0, {source!r})  # the project is not installed in the sandbox venv: its sources are the path's
sys.argv[0] = {name!r}
module, _, attribute = {target!r}.partition(":")
obj = importlib.import_module(module)
for part in filter(None, attribute.split(".")):
    obj = getattr(obj, part)
sys.exit(obj())
"""


def entry_points(venv: Path, root: Path) -> list[str]:
    """The project's console scripts (`[project.scripts]` in its `pyproject.toml`), written by hand: the warm
    installs the dependencies alone, so the project's own command was "Failed to spawn" in the sandbox. Each
    imports through the project's sources, as `PYTHONPATH` does for `python -m`. A file that will not parse, or
    names no scripts, writes nothing. Returns their names."""
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text())
    except (OSError, ValueError):
        return []
    project = data.get("project")
    scripts = project.get("scripts") if isinstance(project, dict) else None
    if not isinstance(scripts, dict):
        return []
    source = root / "src" if (root / "src").is_dir() else root
    bin_dir = venv / "bin"
    made: list[str] = []
    for name, target in scripts.items():
        if not isinstance(name, str) or not isinstance(target, str) or "/" in name or ":" not in target:
            continue
        path = bin_dir / name
        path.write_text(ENTRY_POINT.format(shebang=interpreter(root), source=str(source), name=name, target=target))
        path.chmod(0o755)
        made.append(name)
    return made


def _size(path: Path) -> str:
    try:
        out = subprocess.run(["du", "-sh", str(path)], capture_output=True, text=True, timeout=20).stdout.split()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return "?"
    return out


@dataclass
class Plan:
    """What one call will run: the argv, or why it falls back to the host (`why` set)."""

    argv: list[str] = field(default_factory=list)
    why: str | None = None
    docker: bool = False  # the daemon is mounted behind the gate: the container starts as root and drops
    image_gate: bool | None = None  # what was asked of the daemon about the image's gate, when it was asked (a cache for the caller)


def plan(
    command: str,
    root: Path,
    settings: SandboxSettings,
    *,
    image_ready: bool | None = None,
    image_gate: bool | None = None,
    name: str | None = None,
    detach: bool = False,
) -> Plan:
    """The `docker run …` argv for a command, or a fallback to the host with the reason. A missing image
    is not an error to the model (it cannot build it): the call says so, once, and runs on the host as
    before — the note is the user's to act on. With the daemon's socket and `[sandbox] docker = "read"`,
    the container starts as the gate's root (`relay.py` is PID 1) and the command is its child.
    `name` with `detach` is a background task (`Bash(background: true)`, `tools.tasks`): `-d` for an
    answer at once, `--name` for `--rm` — the container is the registry's to read (`logs`, `wait`) and
    remove (`rm -f`), metro's own calls; probed on the real daemon with the gate's wrapper as PID 1
    (2026-12-11: detached, ended by itself, its exit 7 read back)."""
    if not settings.enabled:
        return Plan(why="the sandbox is off for this project")
    if not (image_ready if image_ready is not None else image_exists(settings.image)):
        return Plan(why=f"the sandbox image {settings.image} is not built — `metro sandbox build`")
    uid, gid = os.getuid(), os.getgid()
    venv, cache = venv_dir(root), cache_dir()
    if not (venv / "pyvenv.cfg").is_file():
        return Plan(why="the sandbox venv is not warmed — `metro sandbox warm`")
    socket = docker_socket() if settings.docker == "read" else None
    asked: bool | None = None  # `image_gate` given: not asked; else asked once here and handed back for the caller's cache
    if socket and not (image_gate if image_gate is not None else (asked := image_has_gate(settings.image))):
        socket = None  # an image built before the gate has no wrapper to start: the daemon is left out
    mounts = [
        f"{root}:{root}",  # the repository, at its own path: paths in output are the host's
        f"{venv}:{root / '.venv'}:ro",  # the rule: the project's venv is never exposed to the container
        f"{cache}:/uv-cache",
        # metro's home by its safe parts (`HOME_MOUNTS`), read-only: the credentials stay on the host
        *(
            f"{Path.home() / '.metro' / name}:{SANDBOX_HOME / '.metro' / name}:ro"
            for name in HOME_MOUNTS
            if (Path.home() / ".metro" / name).exists()
        ),
    ]
    if socket:
        mounts.append(f"{socket}:{GATE_DIR}/docker.sock")  # behind the gate: root alone can enter its directory
    mounts += settings.extra_volumes
    argv = [
        "docker",
        "run",
        *(["-d"] if detach else []),
        *([f"--name={name}"] if name else ["--rm"]),  # a background task's container is named and stays until the registry removes it
        "--network",
        "default" if settings.network else "none",
        "--user",
        "0:0" if socket else f"{uid}:{gid}",  # the gate's root: it drops to the user before the command runs
        *(WRAP_CAPS if socket else []),
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=1g,mode=1777",
        *(["--tmpfs", "/run:rw,size=16m,mode=755"] if socket else []),  # the gate's own directories
        "--tmpfs",
        f"{SANDBOX_HOME}:rw,size=64m,uid={uid},gid={gid}",  # HOME of its own: the user's path is never named in here
        "-w",
        str(root),
        "-e",
        "HOME=" + str(SANDBOX_HOME),
        "-e",
        "UV_OFFLINE=" + ("0" if settings.network else "1"),
        "-e",
        "UV_PROJECT_ENVIRONMENT=" + str(root / ".venv"),
        "-e",
        "UV_LINK_MODE=copy",
        "-e",
        "UV_CACHE_DIR=/uv-cache",
        "-e",
        "UV_NO_SYNC=1",  # the venv over `.venv` is read-only: a sync can only fail (`metro sandbox warm` brings it up to date)
        *(["-e", f"PYTHONPATH={root / 'src'}"] if (root / "src").is_dir() else []),  # the project is not installed in the sandbox venv
        "-e",
        "METRO_SANDBOX=1",
        "-e",
        "PATH=/usr/local/bin:/usr/bin:/bin:" + str(root / ".venv" / "bin"),
    ]
    for m in mounts:
        argv += ["-v", m]
    if socket:
        # the gate is PID 1 (`relay.py`): root, it serves the proxy and waits; the command is its child, the
        # user's own uid with `DOCKER_HOST` on the proxy
        return Plan(
            [
                *argv,
                "--entrypoint",
                "python3",
                settings.image,
                RELAY,
                "filter",
                f"{GATE_DIR}/docker.sock",
                GATE_DIR,
                PROXY_SOCK,
                str(uid),
                str(gid),
                "--",
                settings.shell,
                "-c",
                command,
            ],
            docker=True,
            image_gate=asked,
        )
    argv += ["--entrypoint", settings.shell, settings.image, "-c", command]
    return Plan(argv=argv, image_gate=asked)


def status(settings: SandboxSettings, root: Path) -> list[tuple[str, str, str]]:
    """`metro sandbox status`: the rows — the daemon, the image, this project's venv, the settings in force."""
    rows: list[tuple[str, str, str]] = []
    why = docker_available()
    rows.append(("docker", "fail" if why else "ok", why or "the daemon answers"))
    ready = image_exists(settings.image)
    rows.append(("image", "ok" if ready else "fail", settings.image + ("" if ready else " — `metro sandbox build`")))
    venv = venv_dir(root)
    warmed = (venv / "pyvenv.cfg").is_file()
    stale = warmed and next(_built_elsewhere(venv), None) is not None  # warmed before 2026-12-12: its scripts name the warm container
    rows.append(
        (
            "venv",
            "warn" if stale else "ok" if warmed else "fail",
            f"{venv}"
            + (f" ({_size(venv)})" if warmed else " — `metro sandbox warm`")
            + (" — its scripts name the warm container: `metro sandbox warm`" if stale else ""),
        )
    )
    rows.append(
        ("settings", "info", f"enabled={settings.enabled} · network={settings.network} · extra volumes {len(settings.extra_volumes)}")
    )
    if settings.docker != "read":
        row = ("docker", "off", "[sandbox] docker is off")
    elif not docker_socket():
        row = ("docker", "off", "no daemon socket to mount (DOCKER_HOST, ~/.docker/run/docker.sock, /var/run/docker.sock)")
    elif not image_has_gate(settings.image):
        row = ("docker", "off", "the image predates the docker gate — `metro sandbox build`")
    else:
        row = ("docker", "read", "read-only through the gate (ps, logs, inspect, images); `run` and the rest are the host's")
    rows.append(row)
    return rows


def startup_note(settings: SandboxSettings | None) -> str | None:
    """One line at a session's start: where `Bash` runs — in the sandbox, or why not (the image to build,
    the venv to warm, the daemon to start). None when the sandbox is off by choice (`--no-sandbox`,
    `[sandbox] enabled = false`): then there is nothing to say."""
    if settings is None:
        return None
    why = docker_available()
    if why:
        return f"Bash runs on the host: {why}"
    if not image_exists(settings.image):
        return f"Bash runs on the host until `metro sandbox build` ({settings.image})"
    where = f"Bash runs in the sandbox ({settings.image}{', network on' if settings.network else ', network off'})"
    if settings.docker == "read" and docker_socket() and not image_has_gate(settings.image):
        return f"{where} — its image predates the docker gate: `metro sandbox build`"
    return where


__all__ = [
    "DEFAULT_IMAGE",
    "Plan",
    "SandboxSettings",
    "build",
    "cache_dir",
    "docker_available",
    "docker_socket",
    "entry_points",
    "image_exists",
    "image_has_gate",
    "interpreter",
    "plan",
    "rehome",
    "settings_of",
    "slug",
    "startup_note",
    "status",
    "venv_dir",
    "warm",
]
