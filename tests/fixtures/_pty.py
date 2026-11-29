"""Run the REPL in a pseudo-terminal against a scripted provider and dump the emulated screen.

    uv run python tests/fixtures/_pty.py [WIDTH HEIGHT]        # 80x10 by default
    uv run python tests/fixtures/_pty.py --slider [WIDTH HEIGHT]  # the Ctrl-T effort popup (80x14)

`tests/test_pty.py` imports `run_repl`. The child (`--child`) builds a real `Repl` around
conftest's FakeProvider (yolo, no MCP, isolated METRO_DIR) so the prompt_toolkit + `patch_stdout`
path runs — `ScriptedRepl` writes to StringIO and overrides `_prompt`, so it never exercises it.
The parent answers prompt_toolkit's cursor-position queries from the emulated screen, so the
bottom-pinned layout appears at once instead of after the CPR timeout.

    === startup (cursor y=8 x=2) ===
      1 |metro 0.1.0 · glm-5.4 via zai · /tmp/metro-pty-…/work · /help
"""

from __future__ import annotations

import codecs
import copy
import fcntl
import importlib.util
import os
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path
from typing import Any

import pyte

ROOT = Path(__file__).resolve().parents[2]
DSR = "\x1b[6n"  # cursor position report: prompt_toolkit asks after every write
PROMPT = "run the two commands"


def _conftest() -> Any:
    spec = importlib.util.spec_from_file_location("metro_conftest", ROOT / "tests" / "conftest.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def child(cwd: str, metro_dir: str, config_dir: str) -> int:
    """The REPL process: one turn of two bash calls (ok, error) and a final message, then /exit."""
    os.environ.update(METRO_DIR=metro_dir, CLAUDE_CONFIG_DIR=config_dir)
    for key in ("ZAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        os.environ.pop(key, None)
    sys.path.insert(0, str(ROOT))
    import asyncio

    from metro.app import build_runtime
    from metro.config import Config
    from metro.repl import Repl

    c = _conftest()
    script = [
        c.Calls(("bash", {"command": "echo ok"}), ("bash", {"command": "false"})),
        c.Say("done"),
    ]
    cfg = Config(permission_mode="yolo", no_mcp=True)
    work = Path(cwd)
    rt = build_runtime(cfg, work, provider=c.FakeProvider(script))
    return asyncio.run(Repl(cfg, work, runtime=rt).run())


def dump(screen: pyte.Screen, label: str) -> str:
    y, x = screen.cursor.y, screen.cursor.x
    rows = [f"{i:3d} |{line.rstrip()}" for i, line in enumerate(screen.display, 1)]
    return f"=== {label} (cursor y={y} x={x}) ===\n" + "\n".join(rows)


class _Pty:
    def __init__(self, width: int, height: int) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="metro-pty-"))
        (self.tmp / "work").mkdir()
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
        self.proc = subprocess.Popen(  # a session of its own: no controlling tty needed
            [sys.executable, "-u", str(Path(__file__).resolve()), "--child", *map(str, self.args)],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            cwd=str(ROOT),
            env={**os.environ, "TERM": "xterm-256color"},
        )
        os.close(slave)
        self.screen = pyte.Screen(width, height)
        self.stream = pyte.Stream(self.screen)
        self._decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self.shots: dict[str, pyte.Screen] = {}

    @property
    def args(self) -> tuple[Path, Path, Path]:
        return self.tmp / "work", self.tmp / "metro", self.tmp / "claude"

    def _pump(self) -> bool | None:
        """Feed the child's output to the screen, answering cursor queries on the way.
        None = the child closed the terminal."""
        ready, _, _ = select.select([self.master], [], [], 0.05)
        if not ready:
            return False
        data = os.read(self.master, 65536)
        if not data:
            return None
        text = self._decode(data)
        while DSR in text:  # answer with the position the cursor had when the query was written
            head, _, text = text.partition(DSR)
            self.stream.feed(head)
            c = self.screen.cursor
            os.write(self.master, f"\x1b[{c.y + 1};{c.x + 1}R".encode())
        self.stream.feed(text)
        return True

    def wait(self, label: str, shown: str, *, timeout: float, settle: float = 0.4) -> None:
        """Until every row of the screen together contain `shown` and output has settled."""
        deadline = time.monotonic() + timeout
        last = time.monotonic()
        while True:
            got = self._pump()
            if got is None:
                raise RuntimeError(f"the REPL exited before {label}:\n{dump(self.screen, label)}")
            if got:
                last = time.monotonic()
            if shown in "\n".join(self.screen.display) and time.monotonic() - last > settle:
                self.shots[label] = copy.deepcopy(self.screen)
                return
            if time.monotonic() > deadline:
                raise TimeoutError(f"{label}: never showed {shown!r}:\n{dump(self.screen, label)}")

    def type(self, text: str) -> None:
        os.write(self.master, text.encode() + b"\r")

    def key(self, raw: bytes) -> None:
        """A control key or sequence, verbatim: b"\\x14" is Ctrl-T, b"\\x1b[C" the right arrow."""
        os.write(self.master, raw)

    def gone(self, label: str, shown: str, *, timeout: float, settle: float = 0.4) -> None:
        """Like `wait`, but for `shown` disappearing from every row (a popup closing)."""
        deadline = time.monotonic() + timeout
        last = time.monotonic()
        while True:
            got = self._pump()
            if got is None:
                raise RuntimeError(f"the REPL exited before {label}:\n{dump(self.screen, label)}")
            if got:
                last = time.monotonic()
            if shown not in "\n".join(self.screen.display) and time.monotonic() - last > settle:
                self.shots[label] = copy.deepcopy(self.screen)
                return
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"{label}: {shown!r} never went away:\n{dump(self.screen, label)}"
                )

    def close(self) -> int:
        try:
            return self.proc.wait(timeout=10)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
            if self.master >= 0:
                os.close(self.master)
                self.master = -1
            shutil.rmtree(self.tmp, ignore_errors=True)


def run_repl(
    width: int = 80, height: int = 10, *, timeout: float = 60.0
) -> tuple[pyte.Screen, dict[str, pyte.Screen]]:
    """The final screen and a snapshot per phase: `startup` (banner + prompt) and `turn` (after
    the scripted turn: two bash calls, a final message, the turn summary, the prompt back)."""
    t = _Pty(width, height)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("turn", "api turn", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.screen, t.shots


def run_slider(
    width: int = 80, height: int = 14, *, timeout: float = 60.0
) -> dict[str, pyte.Screen]:
    """Ctrl-T's effort popup, end to end: opened at `high`, one → moves the knob, Esc closes it
    (the toolbar is still at high), Ctrl-T + ← + Enter sets `medium`, then /exit.
    The popup covers the toolbar, so the waits follow the knob's cell (stop 27 is xhigh, 9 is
    medium on the 37-cell track). Snapshots: `open`, `moved`, `reverted`, `picked`, `kept`."""
    t = _Pty(width, height)
    hint = "esc cancel"
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.key(b"\x14")  # Ctrl-T
        t.wait("open", hint, timeout=timeout)
        t.key(b"\x1b[C")  # →
        t.wait("moved", "━" * 27 + "●", timeout=timeout)
        t.key(b"\x1b")  # Esc: a lone escape is flushed by prompt_toolkit after a short delay
        t.gone("reverted", hint, timeout=timeout)
        t.key(b"\x14")
        t.wait("picked-open", hint, timeout=timeout)
        t.key(b"\x1b[D")  # ←
        t.wait("picked", "━" * 9 + "●", timeout=timeout)
        t.key(b"\r")  # Enter: keep
        t.gone("kept", hint, timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def main(argv: list[str]) -> int:
    if argv[:1] == ["--child"]:
        return child(*argv[1:4])
    if argv[:1] == ["--slider"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 14
        for label, screen in run_slider(width, height).items():
            print(dump(screen, label))
        return 0
    width = int(argv[0]) if len(argv) > 0 else 80
    height = int(argv[1]) if len(argv) > 1 else 10
    _, shots = run_repl(width, height)
    for label, screen in shots.items():
        print(dump(screen, label))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
