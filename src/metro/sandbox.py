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
- **`docker` is not in the container**: with the socket mounted a command could run a container of its
  own with the home directory in it — the sandbox undone. Daemon commands are the host's.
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_IMAGE = "metro-sandbox:latest"
DOCKERFILE = Path(__file__).resolve().parents[3] / "docker" / "sandbox" / "Dockerfile"
HOME_CACHE = Path.home() / ".cache" / "metro-sandbox"
SANDBOX_HOME = Path("/home/metro")  # HOME inside the container: never the user's path — `~/.ssh` and the rest are not so much as named
BUILD_TIMEOUT = 900.0
WARM_TIMEOUT = 900.0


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
    )


def settings_of(user: dict | None, project: dict | None) -> SandboxSettings:
    """The project's table over the user's, key by key (a list replaces, never appends)."""
    base = _from_mapping(user)
    over = _from_mapping(project)
    for name in ("image", "enabled", "network", "extra_volumes", "packages", "shell"):
        src = project or {}
        if name in src:
            setattr(base, name, getattr(over, name))
    return base


def venv_dir(root: Path) -> Path:
    return HOME_CACHE / "venvs" / slug(root)


def cache_dir() -> Path:
    return HOME_CACHE / "uv-cache"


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
    `.venv` is read-only: the rule that keeps the host's venv whole)."""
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
    log(f"warmed: {venv} ({_size(venv)}) · cache {_size(cache)}")
    return 0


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


def plan(command: str, root: Path, settings: SandboxSettings, *, image_ready: bool | None = None) -> Plan:
    """The `docker run …` argv for a command, or a fallback to the host with the reason. A missing image
    is not an error to the model (it cannot build it): the call says so, once, and runs on the host as
    before — the note is the user's to act on."""
    if not settings.enabled:
        return Plan(why="the sandbox is off for this project")
    if not (image_ready if image_ready is not None else image_exists(settings.image)):
        return Plan(why=f"the sandbox image {settings.image} is not built — `metro sandbox build`")
    uid, gid = os.getuid(), os.getgid()
    venv, cache = venv_dir(root), cache_dir()
    if not (venv / "pyvenv.cfg").is_file():
        return Plan(why="the sandbox venv is not warmed — `metro sandbox warm`")
    mounts = [
        f"{root}:{root}",  # the repository, at its own path: paths in output are the host's
        f"{venv}:{root / '.venv'}:ro",  # the rule: the project's venv is never exposed to the container
        f"{cache}:/uv-cache",
        f"{Path.home() / '.metro'}:{SANDBOX_HOME / '.metro'}:ro",  # sessions, config, to read: its settings hold the hooks
    ]
    mounts += settings.extra_volumes
    argv = [
        "docker",
        "run",
        "--rm",
        "--network",
        "default" if settings.network else "none",
        "--user",
        f"{uid}:{gid}",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=1g,mode=1777",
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
    argv += ["--entrypoint", settings.shell, settings.image, "-c", command]
    return Plan(argv=argv)


def status(settings: SandboxSettings, root: Path) -> list[tuple[str, str, str]]:
    """`metro sandbox status`: the rows — the daemon, the image, this project's venv, the settings in force."""
    rows: list[tuple[str, str, str]] = []
    why = docker_available()
    rows.append(("docker", "fail" if why else "ok", why or "the daemon answers"))
    ready = image_exists(settings.image)
    rows.append(("image", "ok" if ready else "fail", settings.image + ("" if ready else " — `metro sandbox build`")))
    venv = venv_dir(root)
    warmed = (venv / "pyvenv.cfg").is_file()
    rows.append(("venv", "ok" if warmed else "fail", f"{venv}" + (f" ({_size(venv)})" if warmed else " — `metro sandbox warm`")))
    rows.append(
        ("settings", "info", f"enabled={settings.enabled} · network={settings.network} · extra volumes {len(settings.extra_volumes)}")
    )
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
    return f"Bash runs in the sandbox ({settings.image}{', network on' if settings.network else ', network off'})"


__all__ = [
    "DEFAULT_IMAGE",
    "Plan",
    "SandboxSettings",
    "build",
    "cache_dir",
    "docker_available",
    "image_exists",
    "plan",
    "settings_of",
    "slug",
    "startup_note",
    "status",
    "venv_dir",
    "warm",
]
