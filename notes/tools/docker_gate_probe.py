"""The sandbox's docker gate against the real daemon — the recipe behind the numbers in `docker/sandbox/relay.py`
and `metro.sandbox` (first run 2026-12-10, as two probes under notes/scratch/).

    !host uv run python notes/tools/docker_gate_probe.py        (it starts containers; all are metro-probe-*)

What it measures, each on the real argv `sandbox.plan` builds: what the read-only commands send (their
request lines, for an allowlist rebuilt when the CLI changes), that every change is refused at its first
request, that the user's uid cannot reach the raw socket behind the gate, which capabilities the root
wrapper needs, that a streamed log ends, and what the wrapper costs a call.

A strategy for how a request meets the daemon is not tried here any more: the three were (the head and a
half-close → 500 from Docker Desktop's socket proxy; the head as it came → the daemon never closes;
`Connection: close` → everything passes), and `relay.py` carries the third.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RELAY = REPO / "docker" / "sandbox" / "relay.py"
SANDBOX = "metro-sandbox:latest"
SOCKET = str(Path.home() / ".docker/run/docker.sock")
UID, GID = os.getuid(), os.getgid()
record = "--record" in sys.argv


def sh(cmd: list[str], timeout: float = 120) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "TIMEOUT"
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def section(title: str) -> None:
    print(f"\n=== {title}", flush=True)


def through(command: str, caps: list[str] | None = None, mode: str = "filter") -> tuple[int, str]:
    """`command` as `Bash` runs it: the image's own gate, the mounted socket, the drop to the user."""
    argv = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--user",
        "0:0",
        "--tmpfs",
        "/run:rw,size=16m,mode=755",
        "--tmpfs",
        "/tmp:rw,size=64m,mode=1777",
        "--tmpfs",
        f"/home/metro:rw,size=64m,uid={UID},gid={GID}",
        *(caps or []),
        "-v",
        f"{SOCKET}:/run/gate/docker.sock",
        "-v",
        f"{REPO}:{REPO}:ro",
        "-v",
        f"{Path.home() / '.metro'}:/home/metro/.metro:ro",
        "-v",
        f"{RELAY}:/opt/metro-sandbox/relay.py:ro",
        "-e",
        "HOME=/home/metro",
        "-e",
        "DOCKER_CONFIG=/tmp/dc",
        "-w",
        str(REPO),
        SANDBOX,
        "--entrypoint",
        "python3",
        "/opt/metro-sandbox/relay.py",
        mode,
        "/run/gate/docker.sock",
        "/run/gate",
        "/run/metro-docker/proxy.sock",
        str(UID),
        str(GID),
        "--",
        "bash",
        "-c",
        command,
    ]
    t0 = time.monotonic()
    code, out, err = sh(argv)
    lines = [ln.removeprefix("RELAY ") for ln in err.splitlines() if ln.startswith("RELAY ")]
    text = " ".join(ln for ln in (out + "\n" + err).splitlines() if not ln.startswith("RELAY ") and ln.strip())
    print(f"  exit {code} · {1000 * (time.monotonic() - t0):.0f} ms · {' | '.join(lines[:9])}", flush=True)
    if text:
        print("     " + text[:500].replace("\n", " ⏎ "), flush=True)
    return code, text


minimal = [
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
]
READS = [
    "docker version --format 'api={{.Server.APIVersion}} {{.Server.Version}}'",
    "docker ps --format '{{.Names}}' | head -3",
    "docker images --format '{{.Repository}}:{{.Tag}}' | head -2",
    "docker inspect --format '{{.Config.Image}} {{.State.Status}}' metro-telegram",
    "docker logs --tail 2 metro-telegram 2>&1 | cut -c1-90",
    "docker info --format 'containers={{.Containers}}'",
    "docker system df --format '{{.Type}}={{.TotalCount}}'",
    "docker network ls --format '{{.Name}}' | head -2",
    "docker volume ls --format '{{.Name}}' | head -2",
    "cd docker/telegram && docker compose ps --format '{{.Name}} {{.State}}'",
    "cd docker/telegram && docker compose logs --tail 1 2>&1 | cut -c1-80",
]
WRITES = [  # harmless if one ever leaked through: the point is that none does
    "docker run --rm alpine true",
    "docker exec metro-telegram true",
    "docker rm -f metro-probe-no-such-container",
    "docker image pull alpine",
    "docker tag metro-sandbox:latest metro-probe-tag",
    "printf 'services:\\n  x:\\n    image: alpine\\n    command: [\"true\"]\\n' > /tmp/c.yaml && docker compose -p metroprobe -f /tmp/c.yaml up -d",
]

section("A. what the read-only commands send (--record logs each request line)")
codes = []
for command in READS:
    codes.append(through(command, minimal, "record" if record else "filter")[0])
print(f"reads: exit codes {codes}")

section("B. every change is refused at its first request")
for command in WRITES:
    through(command, minimal)
for leftover in ("metroprobe-x-1",):
    sh(["docker", "rm", "-f", leftover])
sh(["docker", "rmi", "metro-probe-tag"])

section("C. as the user, beside the gate")
through(
    "echo \"uid=$(id -u) groups=[$(id -G)]\"; ls -ld /run/gate; curl -s --max-time 3 --unix-socket /run/gate/docker.sock http://d/_ping; "
    "echo \"raw socket, curl exit=$?\"; echo \"DOCKER_HOST=$DOCKER_HOST\"",
    minimal,
)

section("D. capabilities the root wrapper needs")
for caps in ([], ["--security-opt", "no-new-privileges"], minimal):
    through("docker ps --format '{{.Names}}' | head -1", caps)
    print("     caps:", " ".join(caps) or "docker's default")

section("E. a follow is cut by the client; a missing name is the daemon's own answer")
through("timeout 5 docker logs -f --tail 1 metro-telegram 2>&1 | head -c 120; echo; echo \"follow exit=${PIPESTATUS[0]}\"", minimal)
through("docker inspect nosuchcontainerzzz 2>&1 | head -1", minimal)

section("F. cost a call (3 runs each, ms)")
for title, extra, entry in (
    ("plain", ["--user", f"{UID}:{GID}"], ["bash", "-c", "true"]),
    ("through the gate", ["--user", "0:0", "--tmpfs", "/run:rw,size=16m,mode=755"], ["python3", "-c", "pass"]),
):
    times = []
    for _ in range(3):
        t0 = time.monotonic()
        sh(["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,size=64m", *extra, SANDBOX, *entry])
        times.append(1000 * (time.monotonic() - t0))
    print(f"  {title}: " + " ".join(f"{t:.0f}" for t in times))

print("\ndone")
