"""Run the REPL in a pseudo-terminal against a scripted provider and dump the emulated screen.

    uv run python tests/pty_harness.py [WIDTH HEIGHT]        # 80x10 by default
    uv run python tests/pty_harness.py --slider [WIDTH HEIGHT]  # the Ctrl-T effort popup (80x14)
    uv run python tests/pty_harness.py --completion [WIDTH HEIGHT]  # the /command popup (80x10)
    uv run python tests/pty_harness.py --transcript [WIDTH HEIGHT]  # Ctrl-O viewer (80x18)
    uv run python tests/pty_harness.py --transcript-keys [WIDTH HEIGHT]  # its vim keys (80x12)
    uv run python tests/pty_harness.py --transcript-search [WIDTH HEIGHT]  # `/` search in the viewer (80x12)
    uv run python tests/pty_harness.py --wheel [WIDTH HEIGHT]  # the mouse wheel: opens, scrolls, closes (80x12)
    uv run python tests/pty_harness.py --resume [WIDTH HEIGHT]  # `--resume` draws the transcript into the scrollback (80x24)
    uv run python tests/pty_harness.py --restart [WIDTH HEIGHT]  # a turn changes "the sources": the REPL restarts itself (80x24)
    uv run python tests/pty_harness.py --inject [WIDTH HEIGHT]  # a prompt during a turn (80x14)
    uv run python tests/pty_harness.py --btw [WIDTH HEIGHT]  # /btw beside a turn (80x26)
    uv run python tests/pty_harness.py --btw-ask [WIDTH HEIGHT]  # an ask under the /btw box closes it (80x18)
    uv run python tests/pty_harness.py --ctrl-d [WIDTH HEIGHT]  # Ctrl-D warns, then quits (80x10)
    uv run python tests/pty_harness.py --trust [WIDTH HEIGHT]  # `/trust` keeps the transcript on screen (80x18)
    uv run python tests/pty_harness.py --tg [WIDTH HEIGHT]  # Ctrl-G, `/tg` with no daemon to mirror into (80x10)

`tests/test_pty.py` imports the `run_*` functions (as any module: it lived under `fixtures/`, loaded by path, until
2026-12-11). The child (`--child`) builds a real `Repl` around
conftest's FakeProvider (yolo, no MCP, isolated METRO_DIR) so the prompt_toolkit + `patch_stdout`
path runs — `ScriptedRepl` writes to StringIO and overrides `_prompt`, so it never exercises it.
The parent answers prompt_toolkit's cursor-position queries from the emulated screen, so the
bottom-pinned layout appears at once instead of after the CPR timeout.

    === startup (cursor y=8 x=2) ===
      1 |metro <version> · glm-5.4 via zai · /tmp/metro-pty-…/work · /help
"""

from __future__ import annotations

import codecs
import copy
import errno
import fcntl
import importlib.util
import json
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

from metro import __version__

ROOT = Path(__file__).resolve().parents[1]  # the repository: the tests' directory is this file's own
DSR = "\x1b[6n"  # cursor position report: prompt_toolkit asks after every write
PROMPT = "run the two commands"
WIDE_ANSWER = (
    "- **`src/metro/status.py`** — `step_started` / `step_usage` / `step_counts` / `end_turn`: finished steps "
    "exact; the streaming step's output estimated from its chars, with chars-per-token re-measured on each "
    "finished step (live `↑ 768` vs the final 820 in the real run).\n- a short bullet after it.\n\n"
    "A closing paragraph that is also long enough to wrap past the right edge of a narrow terminal, so the "
    "row after it can be checked too: the usage line."
)


def _conftest() -> Any:
    spec = importlib.util.spec_from_file_location("metro_conftest", ROOT / "tests" / "conftest.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


QUESTION = {
    "question": "Which design?",
    "options": [
        {"label": "Unbounded", "description": "waits for the user"},
        {"label": "Bounded", "description": "300 s, then the default"},
    ],
    "default": "Unbounded",
}


def child(cwd: str, metro_dir: str, xdg_dir: str, mode: str = "", scroll: str = "metro") -> int:
    """The REPL process: one turn of two bash calls (ok, error) and a final message, then /exit —
    or, with `mode=transcript`, a turn whose thinking and answer are markdown, for Ctrl-O; with
    `mode=inject`, a `sleep 4` call first, so a second prompt can join the turn. `scroll` is the
    child's `[repl] scroll`: `metro` (the default a user gets) unless the scenario is about the
    terminal's own scrollback (`terminal`)."""
    os.environ.update(
        METRO_DIR=metro_dir, XDG_CONFIG_HOME=xdg_dir + "-xdg"
    )  # metro's own dirs only: no other tool's config is read or isolated
    for key in ("ZAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "TELEGRAM_MCP_URL"):
        os.environ.pop(key, None)  # the daemon's URL too: the world conftest builds for an in-process test, for a child run by hand
    sys.path.insert(0, str(ROOT))
    import asyncio

    from metro import sound as snd
    from metro.app import build_runtime, resume_runtime
    from metro.config import Config
    from metro.repl import Repl
    from metro.session import find_session

    async def silent(*args: object, **kw: object) -> None:
        return None  # the suite is silent (conftest's `silent_cues`): a scenario's turn end never reaches a speaker

    snd._play = silent

    c = _conftest()
    script = [
        c.Calls(("Bash", {"command": "echo ok"}), ("Bash", {"command": "false"})),
        c.Say("done"),
    ]
    if mode == "transcript":
        script = [
            c.Call(
                "Bash",
                {"command": "echo ok"},
                think="Plan first.\n\n- check `pytest`\n- **then** run",
            ),
            c.Say("All **good**.\n\n```python\nx = 1\n```"),
        ]
    if mode == "metro":  # the same turn under `scroll = metro`: the conversation window renders it
        # the call's 1.5 s is the window the scenario types a prompt into (at 0.5 s; 3 s until 2026-12-07 —
        # this is the longest scenario, and so `make check`'s floor)
        script = [
            c.Call("Bash", {"command": "echo ok && sleep 1.5"}, think="Plan first."),
            c.Say("All **good**.\n\n```python\nx = 1\n```"),
            c.Say("second answer"),
        ]
    if mode == "inject":
        script = [c.Call("Bash", {"command": "sleep 4"}), c.Say("first with the addition")]
    if mode == "queue-tg":  # the `inject` turn, longer, and a chat command arriving under it (N10): `/queue` lists it third
        script = [c.Call("Bash", {"command": "sleep 8"}), c.Say("first with the addition")]
    if mode == "inject-tg":  # the same turn, and a *plain* chat message arriving under it: it joins the turn, as a typed one does
        script = [c.Call("Bash", {"command": "sleep 8"}), c.Say("first with the addition")]
    if mode == "rewind":  # a turn that edits two files of a git tree: `/rewind` opens the picker over them
        script = [
            c.Call("Bash", {"command": "printf 'the turn\\n' > a.txt && printf 'the turn too\\n' > b.txt"}),
            c.Say("edited both"),
        ]
    if mode == "wide":
        # an answer with a bullet longer than the terminal is wide: the terminal wraps it, and
        # every row of it must keep the ground and the rows under it must start where they should
        script = [c.Say(WIDE_ANSWER)]
    if mode == "live":
        # Ctrl-O while the call runs: the viewer must show the answer as it lands, and the rows
        # the REPL writes meanwhile must wait for it
        script = [c.Call("Bash", {"command": "sleep 4"}), c.Say("the **late** answer")]
    if mode == "live-tall":
        # Ctrl-O while the call runs, on a transcript already taller than the viewer: the viewer must
        # follow the answer as it lands. Until 2026-12-07 it did so only while the whole transcript
        # fitted the screen — its refresh read "at the end" off the Window's offset, which prompt_toolkit
        # sets past zero once it does not fit
        script = [c.Call("Bash", {"command": "sleep 4"}, text=WIDE_ANSWER + "\n\n" + WIDE_ANSWER), c.Say("the **late** answer")]
    if mode == "btw":
        # requests in order: the turn's first call (slow), the side question sent beside it, the
        # turn's second call, the turn's answer
        script = [
            c.Call("Bash", {"command": "sleep 2"}),
            c.Say("side answer"),
            c.Call("Bash", {"command": "echo second"}),
            c.Say("turn done"),
        ]
    if mode == "status":
        # as `btw`, the side question being /status — the session itself its context (the fake answers by order)
        script = [
            c.Call("Bash", {"command": "sleep 2"}),
            c.Say("a Bash call is open"),
            c.Call("Bash", {"command": "echo second"}),
            c.Say("turn done"),
        ]
    if mode == "collapse":
        # a slow call first, so the window is caught with the rows live; the answer then folds them
        script = [
            c.Call("Bash", {"command": "sleep 0.6"}),
            c.Call("Read", {"path": "README.md"}),
            c.Say("All **done** here."),
        ]
    if mode == "task":
        # the turn starts a background task, follows it with the Task tool, and ends; the task ends after
        # the turn, so its notice is a row between prompts (never a turn of its own)
        script = [
            c.Call("Bash", {"command": "sleep 2; echo built", "background": True}),
            c.Call("Task", {"action": "list"}),
            c.Say("The build runs in the background."),
        ]
    if mode == "task-under-turn":
        # three turns: the first starts a short task and ends; the second runs on a slow tool while that task
        # ends (its notice lands under the turn: it rode the tool results); the third starts another task that
        # ends at the idle prompt — the row that needs the notice watcher alive (`run_task_under_turn`)
        script = [
            c.Call("Bash", {"command": "sleep 1; echo one", "background": True}),
            c.Say("First task started."),
            c.Call("Slow", {"text": "hold"}),
            c.Say("The slow call is over."),
            c.Call("Bash", {"command": "sleep 1; echo two", "background": True}),
            c.Say("Second task started."),
        ]
    if mode in ("init", "offer"):
        # the reader's turn: one read (its row on screen), then the draft the confirm menu takes
        script = [c.Call("Read", {"path": "README.md"}), c.Say(INIT_DRAFT)]
    if mode == "agents":
        # the turn starts a sub-agent that is held before its first step (its registry gate, shut
        # by the wrapped `add` below), so it stays in flight while the keys are tried; x in the
        # menu cancels it and the turn's answer follows the cancelled call
        script = [c.Call("Agent", {"description": "hold the line", "prompt": "anything at all"}), c.Say("turn done")]
    if mode == "thinking":
        # a thinking block streamed over real seconds (the provider below sleeps between deltas), so
        # the screen can be caught mid-thought: the block shows completed text only (2026-12-03)
        script = [c.Say("All **good**.", think="First piece of a thought. Second piece. Third piece. Fourth.")]
    if mode == "question":
        # five turns, a question each: the keys try a digit, the typed line, Esc, `Type something`,
        # and a `/command` on the line (a /btw beside the question, whose answer is the next script step)
        ask = c.Call("Question", QUESTION)
        script = [
            ask,
            c.Say("answer 1"),
            ask,
            c.Say("answer 2"),
            ask,
            c.Say("answer 3"),
            ask,
            c.Say("answer 4"),
            ask,
            c.Say("side answer"),
            c.Say("answer 5"),
        ]
    if mode == "question-behind-viewer":
        # Ctrl-O while the turn runs, then the Question tool asks: the viewer must close and the prompt
        # block draw the question. Until 2026-12-07 it stayed open on the transcript and the turn waited
        # unseen (the viewer's sweep, A3)
        script = [c.Call("Bash", {"command": "sleep 4"}), c.Call("Question", QUESTION), c.Say("the **late** answer")]
    if mode == "trust":
        # `/trust` after a turn: the work dir's own `.metro/settings.json` (the parent's: a Stop hook and a
        # `check`) loads into the running session, and the turn before stays in the window
        script = [c.Say("kept **on screen**")]
    if mode == "btw-ask":
        # `/btw` beside a turn whose next call asks (ask mode): the answer's box is open when the ask
        # arrives and must close for it — its swallow-all ate the y/n/a (the /btw sweep, A1)
        script = [c.Call("Slow", {"text": "wait"}), c.Say("side answer"), c.Call("Noisy", {"text": "bang"}), c.Say("turn done")]
    if mode == "deny-why":  # one call that asks: `n`, the reason, Enter (N9) — one only, so the turn ends on the no
        script = [c.Call("Noisy", {"text": "bang"}), c.Say("turn done")]
    sources = Path(cwd).parent / "src"  # `restart`: a stand-in for metro's package, so the real tree is never touched
    if mode in ("restart", "restart-typed"):
        # the turn edits "metro's sources" → at its end the REPL restarts itself (`auto_restart`), the
        # exec'd command being this fixture's `resume` child over the same session, at the same scroll
        script = [c.Call("Bash", {"command": f"mkdir -p {sources} && touch {sources}/new.py"}), c.Say("done")]
    # the startup offer (`_offer_startup`) is on for its own scenario alone: every other one starts in a
    # fresh folder, where the menu would sit on the first prompt
    cfg = Config(
        permission_mode="ask" if mode in ("btw-ask", "deny-why") else "yolo",
        no_mcp=True,
        no_sandbox=True,
        scroll=scroll,
        startup_offer=mode == "offer",
        collapse_tools=mode == "collapse",  # the fold of a finished turn's rows: its own scenario alone
    )
    work = Path(cwd)
    if mode == "resume-pick":  # two other sessions of this directory under the child's METRO_DIR: the picker's rows (H12)
        import metro.app as app_mod
        from metro.session import SessionStore
        from metro.types import Message, Role, TextBlock

        # the picked session is resumed through `app.resume_runtime`, which builds a provider and wants a key
        # the test world has not: the name it resolves is `app`'s own
        _real_build = app_mod.build_runtime

        def _fake_build(cfg, cwd, on_activity=None, **kw):
            if kw.get("provider") is None:  # `resume_runtime` passes None explicitly: a key is wanted then
                kw["provider"] = c.FakeProvider([c.Say("after the resume")])
            return _real_build(cfg, cwd, on_activity=on_activity, **kw)

        app_mod.build_runtime = _fake_build

        for prompt in ("the older session's prompt", "the newer session's prompt"):  # oldest first: the next sleeps a second for its id
            store = SessionStore.create(cwd=work, model="fake", provider="fake", system_prompt="", metro_root=Path(metro_dir))
            store.append("turn_start", turn=1)
            # as the loop appends one: the message's own float `ts` (`to_dict`), not the record's ISO stamp alone
            store.append("message", **Message(role=Role.USER, content=[TextBlock(text=prompt)]).to_dict())
            store.append("turn_end", turn=1)
            store.close()
            time.sleep(1.1)  # the ids carry the second: two of one second would order by their random half
    if mode == "rewind":  # a git tree with two tracked files: the pair is taken, `/rewind` has what to put back
        subprocess.run(["git", "init", "-q"], cwd=work, check=True)
        for name in ("a.txt", "b.txt"):
            (work / name).write_text("before\n")
        subprocess.run(["git", "add", "."], cwd=work, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=work, check=True)
    if mode in ("resume", "resume-answers"):
        # `metro --resume`'s path: the transcript-mode run's session (the same METRO_DIR), loaded into
        # a fresh screen; the model is never asked — the script says so (`resume-answers`: the successor
        # of `restart-typed`, asked for the prompts typed while it started)
        meta = find_session("latest", cwd=work)
        answers = ["first after the restart", "second after the restart"] if mode == "resume-answers" else ["never asked"]
        rt = resume_runtime(cfg, meta, cwd=work, provider=c.FakeProvider([c.Say(a) for a in answers]))

        async def resumed() -> int:  # built inside the loop, as `cli._run` builds it: a carried draft is seeded at once
            return await Repl(cfg, work, runtime=rt).run()

        return asyncio.run(resumed())
    rt = build_runtime(cfg, work, provider=c.FakeProvider(script))
    if mode == "btw-ask":
        rt.loop.tools.add(c.FakeTool("Slow", is_read_only=True, delay=2.0))  # the window the scenario types /btw into
        rt.loop.tools.add(c.FakeTool("Noisy"))  # asks in ask mode
    if mode == "deny-why":
        rt.loop.tools.add(c.FakeTool("Noisy"))  # asks in ask mode
    if mode == "task-under-turn":
        rt.loop.tools.add(
            c.FakeTool("Slow", is_read_only=True, delay=3.0)
        )  # the second turn runs three seconds: the first task ends under it
    if mode == "thinking":  # the deltas 80 ms apart: a thought that streams for a couple of seconds

        class Slow(c.FakeProvider):
            async def stream(self, **kw):
                async for ev in super().stream(**kw):
                    if type(ev).__name__ in ("ThinkingDelta", "TextDelta"):
                        await asyncio.sleep(0.08)
                    yield ev

        slow = Slow(script, chunk=4)
        rt.loop.provider = slow
        rt.provider = slow
    if mode == "agents":
        add = rt.agents.add

        def held_add(description: str, prompt: str) -> Any:
            rec = add(description, prompt)
            rec.gate.clear()  # awaited before each step: the sub-agent waits here, in flight
            return rec

        rt.agents.add = held_add  # type: ignore[method-assign]
    restart = (
        dict(
            sources_dir=sources,
            restart_command=[
                sys.executable,
                "-u",
                str(Path(__file__).resolve()),
                "--child",
                cwd,
                metro_dir,
                xdg_dir,
                "resume-answers" if mode == "restart-typed" else "resume",
                "--scroll",
                scroll,
            ],
        )
        if mode in ("restart", "restart-typed")
        else {}
    )

    class Held(Repl):
        """`restart-typed`: the restart's exit, after the prompt returned and the terminal was held, waits
        a second on its recap drain and says so — the window with no prompt up, for the scenario to type
        into (a screen cue alone cannot tell it from a frame drawn in pieces)."""

        async def _drain_recap(self) -> None:
            if not getattr(self, "_held", False):
                self._held = True
                self._say_now("⟳ the restart is under way, no prompt up — a second")
                await asyncio.sleep(1.0)
            return await super()._drain_recap()

    async def run() -> int:  # built inside the loop, as `cli._run` builds it (a draft is seeded at construction)
        cls = Held if mode == "restart-typed" else Repl
        if mode == "inject-tg":
            # the daemon's busy heartbeat now hands a plain message over (2026-12-19): the inbox's record fed under
            # the turn, once, a second in — and the REPL injects it, as it does a typed prompt
            class FedPlain(Repl):
                async def _turn(self, text: str, *a: Any, **kw: Any) -> None:
                    loop = asyncio.get_running_loop()
                    loop.call_later(
                        1.0,
                        lambda: self._telegram_record(
                            {"kind": "message", "text": "and from the phone too", "chat_id": "1", "message_id": 7, "from": "1"}
                        ),
                    )
                    return await super()._turn(text, *a, **kw)

            cls = FedPlain
        if mode == "queue-tg":
            # the inbox's record fed under the turn, as the daemon's heartbeat would hand it: once, a second in
            class Fed(Repl):
                async def _turn(self, text: str, *a: Any, **kw: Any) -> None:
                    loop = asyncio.get_running_loop()
                    loop.call_later(
                        1.0,
                        lambda: self._telegram_record(
                            {"kind": "message", "text": "/effort low", "chat_id": "1", "message_id": 7, "from": "1"}
                        ),
                    )
                    return await super()._turn(text, *a, **kw)

            cls = Fed
        return await cls(cfg, work, runtime=rt, **restart).run()

    return asyncio.run(run())


def dump(screen: pyte.Screen, label: str) -> str:
    y, x = screen.cursor.y, screen.cursor.x
    rows = [f"{i:3d} |{line.rstrip()}" for i, line in enumerate(screen.display, 1)]
    return f"=== {label} (cursor y={y} x={x}) ===\n" + "\n".join(rows)


class _Pty:
    def __init__(
        self,
        width: int,
        height: int,
        *,
        mode: str = "",
        history: int = 0,
        tmp: Path | None = None,
        keep: bool = False,
        scroll: str = "metro",
        stop_hook: str | None = None,
        project_settings: str | None = None,
    ) -> None:
        self.mode = mode
        self.scroll = scroll  # `metro`, the default a user gets; `terminal` for the scenarios about the scrollback
        self.tmp = tmp or Path(tempfile.mkdtemp(prefix="metro-pty-"))  # a given one: `--resume` reads the first run's session
        self.keep = keep  # `close` leaves the dirs: the session file for the run that resumes it
        (self.tmp / "work").mkdir(exist_ok=True)
        if stop_hook:
            # the child's METRO_DIR, seeded with a Stop hook: the machine's world, where a hook outruns the
            # 0.25 s ticker (this one's takes 0.28 s) and a frame is drawn while the turn still runs —
            # until 2026-12-07 the suite's child ran no hook at all, and a memo key that missed the
            # turn's closing usage line passed here and failed on the machine
            metro_home = self.tmp / "metro"
            metro_home.mkdir(exist_ok=True)
            (metro_home / "settings.json").write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": stop_hook}]}]}})
            )
        if project_settings:
            # the work dir's own `.metro/settings.json`: a project's executable config, held back until `/trust`
            (self.tmp / "work" / ".metro").mkdir(exist_ok=True)
            (self.tmp / "work" / ".metro" / "settings.json").write_text(project_settings)
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
        self.proc = subprocess.Popen(  # a session of its own: no controlling tty needed
            [
                sys.executable,
                "-u",
                str(Path(__file__).resolve()),
                "--child",
                *map(str, self.args),
                *([self.mode] if self.mode else []),
                "--scroll",
                self.scroll,
            ],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            cwd=str(ROOT),
            env={**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"},  # the theme's hex comes out whole
        )
        os.close(slave)
        # `history`: a HistoryScreen keeps the rows that scroll off the top, as a terminal's scrollback does
        self.screen = pyte.HistoryScreen(width, height, history=history) if history else pyte.Screen(width, height)
        self.stream = pyte.Stream(self.screen)
        self._decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self.shots: dict[str, pyte.Screen] = {}
        self.record = False  # keep every frame (`frames`): for a scenario that must never show an intermediate state
        self.frames: list[list[str]] = []
        self.mouse_asked = False  # the child wrote the mouse-reporting escape: the wheel is its now
        # the silence a wait needs; a scenario that waits under a turn sets 0.1 (the block redraws every 0.25 s).
        # 0.2, not 0.4 as until 2026-12-07: measured over the suite's 147 waits (a probe plugin that watched each
        # wait 0.7 s longer), the screen's last change came within 38 ms of the waited-for text — 5x margin,
        # and ~30 s less waiting a run (147 x 0.2 s), a quarter of the slow suite's time
        self.settle = 0.2
        self._tail = ""  # the last bytes decoded: an escape may arrive split across two reads

    @property
    def args(self) -> tuple[Path, Path, Path]:
        return self.tmp / "work", self.tmp / "metro", self.tmp / "config"  # the third: the child's XDG isolation dir

    def _pump(self) -> bool | None:
        """Feed the child's output to the screen, answering cursor queries on the way.
        None = the child closed the terminal."""
        ready, _, _ = select.select([self.master], [], [], 0.05)
        if not ready:
            return False
        try:
            data = os.read(self.master, 65536)
        except OSError as e:
            if e.errno != errno.EIO:
                raise
            return None  # Linux's word for EOF once the child and its slave end are gone; a Mac answers b""
        if not data:
            return None
        text = self._decode(data)
        self._tail = (self._tail + text)[-64:]  # the three enable sequences come in one write (24 chars)
        self.mouse_asked |= "\x1b[?1000h" in text or "\x1b[?1000h" in self._tail  # pyte ignores the private modes; we only note the ask
        while DSR in text:  # answer with the position the cursor had when the query was written
            head, _, text = text.partition(DSR)
            self.stream.feed(head)
            c = self.screen.cursor
            os.write(self.master, f"\x1b[{c.y + 1};{c.x + 1}R".encode())
        self.stream.feed(text)
        return True

    def wait(self, label: str, shown: str, *, timeout: float, settle: float | None = None) -> None:
        """Until every row of the screen together contain `shown` and output has settled."""
        settle = self.settle if settle is None else settle
        deadline = time.monotonic() + timeout
        last = time.monotonic()
        while True:
            got = self._pump()
            if got is None:
                raise RuntimeError(f"the REPL exited before {label}:\n{dump(self.screen, label)}")
            if got:
                last = time.monotonic()
            elif self.record and time.monotonic() - last > 0.03:
                # a frame boundary: the renderer wrote, then fell silent for 30 ms — the screen is a
                # whole frame (a snapshot per read showed one frame in four pieces, 2026-12-03)
                frame = [row.rstrip() for row in self.screen.display]
                if not self.frames or self.frames[-1] != frame:
                    self.frames.append(frame)
            if shown in "\n".join(self.screen.display) and time.monotonic() - last > settle:
                self.shots[label] = copy.deepcopy(self.screen)
                return
            if time.monotonic() > deadline:
                raise TimeoutError(f"{label}: never showed {shown!r}:\n{dump(self.screen, label)}")

    def type(self, text: str) -> None:
        os.write(self.master, text.encode() + b"\r")

    def raw(self, text: str) -> None:
        """Type without Enter, as the terminal would send it."""
        os.write(self.master, text.encode())

    def key(self, raw: bytes) -> None:
        """A control key or sequence, verbatim: b"\\x14" is Ctrl-T, b"\\x1b[C" the right arrow."""
        os.write(self.master, raw)

    def gone(self, label: str, shown: str, *, timeout: float, settle: float | None = None) -> None:
        """Like `wait`, but for `shown` disappearing from every row (a popup closing)."""
        settle = self.settle if settle is None else settle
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
                raise TimeoutError(f"{label}: {shown!r} never went away:\n{dump(self.screen, label)}")

    def close(self) -> int:
        try:
            deadline = time.monotonic() + 10
            while self.proc.poll() is None and time.monotonic() < deadline:
                # keep reading — a final frame larger than the pty's buffer blocks the child's exit —
                # but drain it, not feed it: the exit frames are not the scenario's (its last screen is
                # the one before /exit)
                ready, _, _ = select.select([self.master], [], [], 0.05)
                if ready:
                    try:
                        os.read(self.master, 65536)
                    except OSError:
                        break
                time.sleep(0.02)
            if self.proc.poll() is None:  # a scenario that failed before its /exit: the child goes
                self.proc.kill()
            return self.proc.wait(timeout=1)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
            if self.master >= 0:
                os.close(self.master)
                self.master = -1
            if not self.keep:
                shutil.rmtree(self.tmp, ignore_errors=True)


def run_repl(width: int = 80, height: int = 10, *, timeout: float = 60.0) -> tuple[pyte.Screen, dict[str, pyte.Screen]]:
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


def run_wide(width: int = 60, height: int = 14, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """An answer with a bullet and a paragraph longer than the terminal is wide (`WIDE_ANSWER`):
    the terminal wraps them; the screen after the turn shows every word, the rows under the long
    ones start where they should, and the usage line closes the turn."""
    t = _Pty(width, height, mode="wide")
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
    return t.shots


def run_fresh_page(width: int = 80, height: int = 10, *, timeout: float = 60.0) -> dict[str, Any]:
    """The page as the shell left it — a prompt row shown on the screen before metro writes a byte
    — must be in the scrollback after the start, not erased: the rows that scrolled off the top
    (`scrolled`), read off a HistoryScreen. A hard `\x1b[2J` would leave it empty."""
    t = _Pty(width, height, history=100, scroll="terminal")  # about the terminal's scrollback
    try:
        t.stream.feed("$ ls\r\n")  # what the terminal showed before metro; never the child's stdin
        t.wait("startup", "/help", timeout=timeout)
        scrolled = ["".join(c.data for _, c in sorted(row.items())) for row in t.screen.history.top]
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
        return {"scrolled": scrolled, "code": code, "shots": t.shots}
    except BaseException:
        t.close()
        raise


def run_slider(width: int = 80, height: int = 14, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """Ctrl-T's effort popup, end to end: opened at `medium` (the default), one → moves the knob, Esc
    closes it (the toolbar is still at medium), Ctrl-T + ← + Enter sets `low`, then /exit.
    The popup covers the toolbar, so the waits follow the knob's cell (stop 18 is high, 0 is low on
    the 37-cell track). Snapshots: `open`, `moved`, `reverted`, `picked`, `kept`."""
    t = _Pty(width, height)
    hint = "esc cancel"
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.key(b"\x14")  # Ctrl-T
        t.wait("open", hint, timeout=timeout)
        t.key(b"\x1b[C")  # →
        t.wait("moved", "━" * 18 + "●", timeout=timeout)
        t.key(b"\x1b")  # Esc: a lone escape is flushed by prompt_toolkit after a short delay
        t.gone("reverted", hint, timeout=timeout)
        t.key(b"\x14")
        t.wait("picked-open", hint, timeout=timeout)
        t.key(b"\x1b[D")  # ←
        t.wait("picked", "●" + "─" * 36, timeout=timeout)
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


def run_question(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, Any]:
    """The Question tool's menu over the real prompt (`child(mode="question")`: five turns, a question
    each). The box is rows of the block above the input; a digit picks and Enter takes the option, text
    typed on the line and Enter is the answer, Esc skips, `0` + Enter takes `Type something` and a digit
    goes to the line, a `/btw` on the line runs as a command beside the question — and its answer's box
    waits for the question to be answered (`side` says so, `shown` is the box). Snapshots: `asked`,
    `picked`, `typed`, `line`, `side`, `shown`, `done` (the last answer and every result row)."""
    t = _Pty(width, height, mode="question")
    t.settle = 0.1  # every wait here is under a turn: the block redraws every 0.25 s, so no 0.4 s of silence ever comes
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("go")
        t.wait("asked", "Which design?", timeout=timeout)
        t.key(b"2")
        t.wait("picked", "esc skip", timeout=timeout)
        t.key(b"\r")  # Enter: option 2
        t.gone("answered", "esc skip", timeout=timeout)
        t.wait("first", "answer 1", timeout=timeout, settle=0.4)  # the turn over: the next prompt is typed at an idle prompt
        t.type("again")
        t.wait("asked again", "Which design?", timeout=timeout)
        t.raw("my own words")  # letters go to the line, not the menu
        t.wait("typed", "my own words", timeout=timeout)
        t.key(b"\r")
        t.gone("sent", "enter send", timeout=timeout)
        t.wait("second", "answer 2", timeout=timeout, settle=0.4)
        t.type("third")
        t.wait("asked third", "Which design?", timeout=timeout)
        t.key(b"\x1b")  # Esc with nothing typed: skipped
        t.gone("skipped", "esc skip", timeout=timeout)
        t.wait("third", "answer 3", timeout=timeout, settle=0.4)
        t.type("go")
        t.wait("asked fourth", "Which design?", timeout=timeout)
        t.key(b"0")  # `Type something`
        t.key(b"\r")
        t.wait("line", "enter send", timeout=timeout)
        t.raw("42")
        t.wait("typed digit", "42", timeout=timeout)
        t.key(b"\r")
        t.gone("sent digit", "enter send", timeout=timeout)
        t.wait("fourth", "answer 4", timeout=timeout, settle=0.4)
        t.type("go")
        t.wait("asked fifth", "esc skip", timeout=timeout)
        t.type("/btw side")  # a command on the line is not the answer: the side question runs beside the turn
        # its answer is held while the question waits — the box would swallow the keys that answer it
        t.wait("side", "shown when the waiting ask is answered", timeout=timeout)
        assert not any("╭─ btw" in str(row) for row in t.screen.display), "the /btw box is open over the waiting question"
        t.wait("question again", "esc skip", timeout=timeout)
        t.raw("after the side question")
        t.key(b"\r")
        t.gone("fifth sent", "enter send", timeout=timeout)
        t.wait("shown", "╭─ btw", timeout=timeout)  # answered: the held answer's box
        t.key(b"\x1b")  # Esc closes it
        t.gone("closed", "╭─ btw", timeout=timeout)
        t.wait("done", "answer 5", timeout=timeout, settle=0.4)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_completion(width: int = 80, height: int = 10, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The slash-command popup over the real prompt, on a screen the scripted turn has filled:
    `/` opens the list above the input's upper rule (six rows — alphabetical, btw, clear, compact
    are the first — pushing the output above up, the block stays), `e` narrows it to two rows
    right above the rule, Tab inserts the pick, ↑ goes back to the typed word, Backspace widens
    the list, a word that completes to itself closes it, `/effort ` lists the five levels, Tab
    picks one and Enter runs it. Snapshots: turn, open, narrowed, picked, restored, widened,
    closed, values, value-picked, run."""
    t = _Pty(width, height)
    full_list = "summarise the transcript"  # /compact, third row of the whole list
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("turn", "api turn", timeout=timeout)
        t.raw("/")
        t.wait("open", full_list, timeout=timeout)
        t.raw("e")
        t.gone("narrowed", "start a new session", timeout=timeout)  # /clear is no longer listed
        t.key(b"\t")  # Tab: the first match replaces the word in the buffer
        t.wait("picked", "▸", timeout=timeout)
        t.key(b"\x1b[A")  # ↑: back past the first item restores `/e`
        t.gone("restored", "▸", timeout=timeout)
        t.key(b"\x7f")  # Backspace: `/` again, the whole list
        t.wait("widened", full_list, timeout=timeout)
        t.raw("effort")  # the only match adds nothing: the popup closes by itself
        t.gone("closed", "set the effort level", timeout=timeout)
        t.raw(" ")  # second word: the levels
        t.wait("values", "medium", timeout=timeout)
        t.key(b"\t")
        t.wait("value-picked", "▸", timeout=timeout)
        t.key(b"\r")
        t.wait("run", "effort: low", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_shell_pink(width: int = 60, height: int = 10, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The input line while it is a `!` shell command wears the theme's `shell` colour, and only
    then: `echo hi` typed is the theme's text colour (snapshot `plain`), the line emptied, `!echo
    hi` pink from the glyph to the last char (`shell`), the ground unchanged throughout. Nothing
    is run: Ctrl-C clears the line, `/exit` leaves."""
    t = _Pty(width, height)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.raw("echo hi")
        t.wait("plain", "› echo hi", timeout=timeout)  # noqa: RUF001 — the prompt glyph
        t.key(b"\x03")  # Ctrl-C: clears a non-empty buffer, no quit guard armed
        t.gone("empty", "echo hi", timeout=timeout)
        t.raw("!echo hi")
        t.wait("shell", "› !echo hi", timeout=timeout)  # noqa: RUF001 — the prompt glyph
        t.key(b"\x03")
        t.gone("cleared", "!echo hi", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_agents_keys(width: int = 80, height: int = 12, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The sub-agent menu over the real prompt while a sub-agent is in flight (held before its
    first step by the child, see `child(mode="agents")`): ↓ on the empty prompt opens it — one row
    per sub-agent in a box as wide as the terminal, the picked row in reverse video — ↑ on that
    top row closes it and the prompt is back; ↓ again and x cancels the sub-agent, the bar goes
    with it and the turn ends. Snapshots: flight, open, closed, reopened, done."""
    t = _Pty(width, height, mode="agents")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("flight", "↓ or Ctrl-A manage", timeout=timeout, settle=0.1)
        t.key(b"\x1b[B")  # ↓ on the empty prompt: the menu, the pick on the first row
        t.wait("open", "sub-agents · 1 in flight", timeout=timeout, settle=0.1)
        t.key(b"\x1b[A")  # ↑ on the top row: closed, the cursor back in the prompt
        t.gone("closed", "sub-agents ·", timeout=timeout, settle=0.1)
        t.key(b"\x1b[B")
        t.wait("reopened", "sub-agents · 1 in flight", timeout=timeout, settle=0.1)
        t.raw("x")  # cancel it: the call answers with the cancelled result, the bar goes, the turn ends
        t.wait("done", "turn done", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def _open_viewer(t: _Pty, timeout: float) -> None:
    """The scripted markdown turn, then Ctrl-O: the viewer opens at the end (snapshot `open`)."""
    t.wait("startup", "/help", timeout=timeout)
    t.type("run the command")
    t.wait("turn", "api turn", timeout=timeout)
    t.key(b"\x0f")  # Ctrl-O
    t.wait("open", "closes", timeout=timeout)  # the viewer's footer


def _leave_viewer(t: _Pty, timeout: float) -> dict[str, pyte.Screen]:
    """q, then /exit; the prompt's hint row is back (`closed`)."""
    t.key(b"q")
    t.wait("closed", "Shift+Tab", timeout=timeout)
    t.type("/exit")
    code = t.close()
    if code != 0:
        raise RuntimeError(f"the REPL exited with {code}")
    return t.shots


def run_transcript(width: int = 80, height: int = 18, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """Ctrl-O over the real prompt, on a turn whose thinking and answer are markdown: the viewer
    opens at the end (snapshot `open`), `gg` shows the top (`top`: the prompt, the `✻ ` thinking
    block, the call, the answer), q returns to the prompt (`closed`). Eighteen rows fit the whole
    transcript, so nothing scrolls here — `run_vim_keys` has the scrolling."""
    t = _Pty(width, height, mode="transcript")
    try:
        _open_viewer(t, timeout)
        t.raw("gg")
        t.wait("top", "> run the command", timeout=timeout)
        return _leave_viewer(t, timeout)
    except BaseException:
        t.close()
        raise


def run_live_transcript(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """Ctrl-O while a turn runs: the viewer opens on the call in flight (`open`), the answer appears
    in it as the turn ends (`live`), and the rows the REPL wrote meanwhile reach the screen only
    after q (`closed`)."""
    t = _Pty(width, height, mode="live")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run the command")
        t.wait("call", "sleep 4", timeout=timeout, settle=0.05)  # the ● line; the toolbar keeps ticking
        t.key(b"\x0f")  # Ctrl-O
        t.wait("open", "closes", timeout=timeout)
        t.wait("live", "late", timeout=timeout)
        assert "closes" in "\n".join(t.screen.display)  # still the viewer, refreshed
        return _leave_viewer(t, timeout)
    except BaseException:
        t.close()
        raise


def run_live_transcript_tall(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """Ctrl-O while a turn runs, on a transcript already taller than the viewer (`live-tall`): the viewer
    opens on the call in flight with the prompt scrolled off (`open`) and follows the answer as it lands
    (`live`: the result, the answer, the last rows). Until 2026-12-07 the refresh decided it was not at
    the end — from the Window's offset, past zero once the transcript does not fit — and the answer
    stayed below the view until `G`; the suite's `live` scenario passed because its transcript fits."""
    t = _Pty(width, height, mode="live-tall")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run the command")
        t.wait("call", "sleep 4", timeout=timeout, settle=0.05)  # the ● line at the end of a long transcript
        t.key(b"\x0f")  # Ctrl-O
        t.wait("open", "closes", timeout=timeout)
        assert not any(row.startswith("> run the command") for row in t.screen.display), (
            "the transcript was meant to be taller than the viewer"
        )
        t.wait("live", "the late answer", timeout=timeout, settle=0.5)
        assert "closes" in "\n".join(t.screen.display)  # still the viewer, refreshed: it followed
        return _leave_viewer(t, timeout)
    except BaseException:
        t.close()
        raise


def run_question_behind_viewer(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """Ctrl-O while a turn runs, and the turn asks a `Question`: the viewer closes on its own (`open`:
    the call in flight; then the question's menu in the prompt block, the viewer's footer gone), the answer
    goes on, and the turn's answer follows (`done`). Until 2026-12-07 the viewer stayed open and the
    turn waited on a question nobody could see (the viewer's sweep, A3; the user's choice: leave the
    viewer)."""
    t = _Pty(width, height, mode="question-behind-viewer")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run the command")
        t.wait("call", "sleep 4", timeout=timeout, settle=0.05)  # the ● line; the toolbar keeps ticking
        t.key(b"\x0f")  # Ctrl-O
        t.wait("open", "closes", timeout=timeout)
        t.wait("asked", "Which design?", timeout=timeout, settle=0.1)  # under the waiting turn: the block ticks every 0.25 s
        assert "closes" not in "\n".join(str(row) for row in t.screen.display), "the viewer is still up over the question"
        assert any("yolo mode" in str(row) for row in t.screen.display)  # the prompt block is back, the menu in it
        t.key(b"\r")  # Enter on the default: Unbounded
        t.wait("done", "the late answer", timeout=timeout, settle=0.1)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_wide_scroll(width: int = 80, height: int = 14, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The conversation window's wheel over rows that wrap (`wide`: an answer past the terminal's width,
    so its lines cost two and three rows): six notches up bring the banner back (`scrolled`), notches
    down follow again (`followed`: the hint gone, the usage line back) — `Scroll.scroll_by` and `at_end`
    over the last render's row heights, on the real rule (until 2026-12-07 both counted lines)."""
    t = _Pty(width, height, mode="wide", history=100)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run the command")
        t.wait("turn", "api turn", timeout=timeout, settle=0.3)
        up, down = b"\x1b[<64;10;5M", b"\x1b[<65;10;5M"
        t.key(up * 6)
        t.wait("scrolled", "scrolled · q to follow", timeout=timeout)
        assert any(row.startswith(f"metro {__version__}") for row in t.screen.display), "six notches up did not reach the banner"
        t.key(down * 10)
        t.gone("followed", "scrolled · q to follow", timeout=timeout)
        assert any(str(row).startswith("in ") for row in t.screen.display)  # the end again: the usage line
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_vim_keys(width: int = 80, height: int = 12, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The viewer's vim keys over the real prompt_toolkit path, sixteen lines in a ten-row window:
    `gg` the top (`top`), Ctrl-D half a page with the cursor on the new top line (`half`), `2j`
    two lines down (`count`), `zz` centring its line (`center`), `{` back to the blank line above
    (`paragraph`), `G` the end (`end`), `10G` line ten by count (`goto`), q back to the prompt
    (`closed`)."""
    t = _Pty(width, height, mode="transcript")
    try:
        _open_viewer(t, timeout)
        t.raw("gg")
        t.wait("top", "> run the command", timeout=timeout)
        t.key(b"\x04")  # Ctrl-D
        t.gone("half", "> run the command", timeout=timeout)
        t.raw("2j")
        t.wait("count", "check pytest", timeout=timeout)  # only the cursor moves
        t.raw("zz")
        t.wait("center", "Plan first.", timeout=timeout)
        t.key(b"{")
        t.wait("paragraph", "Plan first.", timeout=timeout)  # the cursor again
        t.key(b"G")
        t.wait("end", "x = 1", timeout=timeout)
        t.raw("10G")
        t.wait("goto", "x = 1", timeout=timeout)  # the cursor again
        return _leave_viewer(t, timeout)
    except BaseException:
        t.close()
        raise


def run_search(width: int = 80, height: int = 12, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """`/` in the viewer, as in vim: it opens at the end (`open`); `/Plan` previews the match as the
    pattern is typed — the view jumps to the thinking row, the pattern in a row of its own above the
    footer (`search`); Enter keeps it and paints the match (`accepted`); `/query` types a `q` without
    leaving, and a pattern nothing matches moves nothing (`miss`); Esc leaves the search, the cursor
    where `/` was typed (`aborted`); `j` the cursor off the match (`below`); `G` the end (`end`), `n`
    wraps back to the match (`next`)."""
    t = _Pty(width, height, mode="transcript")
    try:
        _open_viewer(t, timeout)
        t.raw("/Plan")
        t.wait("search", "/Plan", timeout=timeout)
        t.key(b"\r")
        t.gone("accepted", "/Plan", timeout=timeout)
        t.raw("/query")
        t.wait("miss", "/query", timeout=timeout)
        assert "closes" in "\n".join(t.screen.display), "the `q` of the pattern closed the viewer"
        t.key(b"\x1b")
        t.gone("aborted", "/query", timeout=timeout)
        assert "closes" in "\n".join(t.screen.display), "Esc left the viewer, not the search"
        t.key(b"j")  # the cursor off the match: the paint stays, the cursor's own colour goes
        t.wait("below", "Plan first.", timeout=timeout)
        t.key(b"G")
        t.wait("end", "x = 1", timeout=timeout)
        t.key(b"n")
        t.wait("next", "Plan first.", timeout=timeout)
        return _leave_viewer(t, timeout)
    except BaseException:
        t.close()
        raise


def run_wheel(width: int = 80, height: int = 12, *, timeout: float = 60.0) -> dict[str, Any]:
    """The wheel is the terminal's while the prompt runs: the first frame does not ask for mouse
    reporting (`mouse_asked` stays false — a notch scrolls the terminal's own scrollback, nothing
    here takes it). Ctrl-O opens the viewer, which asks (SGR packets, as a multiplexer forwards
    them: a notch at row 5 column 10) and scrolls on them: a notch up moves the window three rows
    (`scrolled`: the answer's last line gone, the viewer still up), down brings the end back
    (`back`) and one more, already at the end, closes it (`closed`: the prompt's hint row is back)."""
    t = _Pty(width, height, mode="transcript", scroll="terminal")  # the contrast: the prompt never asks, the viewer does
    up, down = b"\x1b[<64;10;5M", b"\x1b[<65;10;5M"
    try:
        t.wait("startup", "/help", timeout=timeout)
        assert not t.mouse_asked, "the prompt asked the terminal for mouse reporting"
        t.type("run the command")
        t.wait("turn", "api turn", timeout=timeout)
        assert not t.mouse_asked, "the prompt asked the terminal for mouse reporting"
        t.key(b"\x0f")  # Ctrl-O opens the viewer at the end
        t.wait("open", "closes", timeout=timeout)
        assert t.mouse_asked, "the viewer never asked the terminal for mouse reporting"
        assert "x = 1" in "\n".join(t.screen.display)  # opens at the end
        # one notch at a time, a settle between: two packets in one write scroll as one
        t.key(up)
        t.wait("one notch", "then run", timeout=timeout, settle=0.1)  # three rows: the recap's now under the answer's last line
        t.key(up)
        t.wait("scrolled", "Plan first.", timeout=timeout, settle=0.1)  # a second notch: the answer's code is off the screen
        assert "x = 1" not in "\n".join(str(row) for row in t.screen.display)
        assert "closes" in "\n".join(t.screen.display)  # scrolled, not closed
        t.key(down)
        t.wait("back", "x = 1", timeout=timeout, settle=0.1)
        t.key(down)
        t.wait("end again", "↳ All **good**.", timeout=timeout, settle=0.1)  # the end: the recap's last row
        t.key(down)
        t.wait("closed", "Shift+Tab", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "mouse_asked": t.mouse_asked}


def run_metro(width: int = 80, height: int = 12, *, timeout: float = 60.0) -> dict[str, Any]:
    """`scroll = metro` over the real path: the prompt asks the terminal for mouse reporting, and the
    turn is the conversation window's — `> run the command`, `● Bash (echo ok)`, `⎿ ok`, the answer,
    the usage line — with nothing written to the terminal's scrollback. Three notches up bring the
    banner back and the footer says `scrolled` (`scrolled`); one notch down moves three lines down,
    still scrolled (`down`: the banner gone, the hint kept); notches down past the end follow again
    (`followed`: the end, the hint gone). Ctrl-O still has the thinking. Snapshots: turn, scrolled,
    down, followed; `scrolled_rows` is what the page left in the scrollback — nothing of the turn."""
    t = _Pty(width, height, mode="metro", history=100)  # `metro` is the default scroll; the mode is the script
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run the command")
        time.sleep(0.5)  # the call is under way (it sleeps three seconds)
        t.type("during the turn")  # joins the running turn: echoed at once as a pending row
        t.wait("joined", "joins the running turn", timeout=timeout, settle=-1)  # mid-turn the block ticks: never quiet for the settle
        t.wait("turn", "2 api turns", timeout=timeout)
        assert t.mouse_asked, (
            "the prompt never asked the terminal for mouse reporting"
        )  # checked once the prompt app runs: the banner precedes its first frame
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())) for row in t.screen.history.top]
        assert not any(row.strip() for row in scrolled), "the conversation went into the terminal's scrollback"
        rows = [row.rstrip() for row in t.screen.display]
        assert " x = 1" in rows and "in 300" in "\n".join(rows) and "⎿ ok" not in rows  # the end, following
        assert "joins the running turn" not in "\n".join(rows)  # the injected prompt is a message now
        up, down = b"\x1b[<64;10;5M", b"\x1b[<65;10;5M"
        t.key(up * 6)
        t.wait("scrolled", "scrolled · q to follow", timeout=timeout)
        assert any(row.startswith(f"metro {__version__}") for row in t.screen.display)  # the banner is back
        assert "> run the command" in "\n".join(t.screen.display)
        t.key(down)  # one notch down: three lines, still scrolled — the window moves both ways
        t.gone("down", f"metro {__version__}", timeout=timeout)
        assert "> run the command" in "\n".join(t.screen.display) and "scrolled · q to follow" in "\n".join(t.screen.display)
        t.key(down * 10)
        t.wait("followed", "2 api turns", timeout=timeout)
        t.gone("followed", "scrolled · q to follow", timeout=timeout)
        t.key(b"\x0f")  # Ctrl-O: the viewer still has the thinking — it opens at the end, `gg` brings it
        t.wait("viewer", "q / Ctrl-O closes", timeout=timeout)
        t.raw("gg")  # to the top: closing rows and the injected prompt stand under the answer now (2026-12-07) — no notch count
        t.wait("thinking", "Plan first.", timeout=timeout, settle=0.1)
        t.key(b"q")
        t.wait("closed", "Shift+Tab", timeout=timeout)
        t.type("second one")  # a second prompt: nothing scrolls into the terminal's scrollback on Enter
        t.wait("second", "second answer", timeout=timeout)
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())) for row in t.screen.history.top]
        assert not any(row.strip() for row in scrolled), "Enter scrolled the page into the terminal's scrollback"
        rows = [row.rstrip() for row in t.screen.display]
        assert not any(row.startswith(f"metro {__version__}") for row in rows)  # the startup notes are head notes: gone with the scroll
        assert "> second one" in rows and "second answer" in rows
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "mouse_asked": t.mouse_asked, "scrolled_rows": scrolled}


def run_metro_resume(width: int = 80, height: int = 17, *, timeout: float = 60.0) -> dict[str, Any]:
    """`metro --resume` under `scroll = metro`: the transcript-mode run's session, loaded by a fresh
    process — the conversation window simply shows it (the `> ` prompt, `⎿ ok`, the answer, the usage
    line) with nothing replayed into the terminal's scrollback, and the model never asked."""
    first = _Pty(width, height, mode="transcript", keep=True)
    t: _Pty | None = None
    try:
        first.wait("startup", "/help", timeout=timeout)
        first.type("run the command")
        first.wait("turn", "api turn", timeout=timeout)
        first.type("/exit")
        code = first.close()
        if code != 0:
            raise RuntimeError(f"the first REPL exited with {code}")
        t = _Pty(width, height, mode="resume", tmp=first.tmp, history=100)
        t.record = True  # every frame until the end is shown: none may show the transcript's top without its end
        t.wait("resumed", "resumed session", timeout=timeout)  # the line after the transcript: the true end of what was loaded
        t.record = False
        # the window opens at the bottom: the preset offset lands on the end in one frame — never a
        # frame with the head of the transcript and no end (the user: "slowly scrolls there by
        # itself", 2026-12-03; before the preset, the wrapping rule under-counted the wrapped rows
        # on the first frames and crawled a screen at a time)
        halfway = [f for f in t.frames if "> run the command" in f and not any(r.startswith("resumed session") for r in f)]
        assert not halfway, f"{len(halfway)} frame(s) showed the transcript's top without its end:\n{halfway[0] if halfway else ''}"
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())) for row in t.screen.history.top]
        assert not any(row.strip() for row in scrolled), "the transcript was replayed into the scrollback"
        rows = [row.rstrip() for row in t.screen.display]
        assert "> run the command" in rows and "⎿ ok" in rows and " x = 1" in rows
        assert "Plan first." not in "\n".join(rows) and "never asked" not in "\n".join(rows)
        # the resumed line is after the transcript — its usage line and the turn's recap rows (the
        # count, the answer's opening) under it — the last row before the block (the user, 2026-12-03)
        at = next(i for i, row in enumerate(rows) if row.startswith("resumed session"))
        assert (
            rows[at - 4].startswith("in ")  # the usage line, the turn's three recap rows under it
            and "2 api turns" in rows[at - 4]
            and rows[at - 3 : at] == ["  ↳ asked: run the command", "  ↳ 1 tool call", "  ↳ All **good**."]
            and rows[at + 1].startswith("─")
        )
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the resumed REPL exited with {code}")
    finally:
        first.close()
        if t is not None:
            t.close()
        shutil.rmtree(first.tmp, ignore_errors=True)
    assert t is not None
    return {"shots": t.shots}


def run_metro_restart(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, Any]:
    """A restart under `scroll = metro` (the default): the turn that changed "metro's sources" ends on
    `restarting metro …`, the process execs itself away, and the successor — a fresh screen, like a
    fresh start — shows the transcript in its conversation window with `restarted metro <version> · session …`
    under it (a tail note, where the eye is), nothing in the terminal's scrollback. Snapshots: restarted."""
    t = _Pty(width, height, mode="restart", history=100)  # the default scroll: the successor's window has the transcript
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("edit the sources")
        t.wait("restarted", f"restarted metro {__version__} · session", timeout=timeout)
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())) for row in t.screen.history.top]
        assert not any(row.strip() for row in scrolled), "the conversation went into the terminal's scrollback"
        rows = [row.rstrip() for row in t.screen.display]
        assert "> edit the sources" in rows and "● Bash (mkdir" in "\n".join(rows) and f"restarted metro {__version__}" in "\n".join(rows)
        assert any("the sources changed" in row for row in rows) is False  # the predecessor's note went with its process
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the restarted REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "scrolled_rows": scrolled}


def run_restart_typed(width: int = 80, height: int = 40, *, timeout: float = 60.0) -> dict[str, Any]:
    """Prompts typed while a restart is under way, when no prompt is up — they wait
    in the terminal's own buffer: the successor's first prompt reads them, and each runs as a turn of its
    own (`first after the restart`, `second after the restart`). Nothing waits for a keystroke (the item
    said it did, 2026-12-05; measured 2026-12-07 in a pty). Snapshots: carried."""
    t = _Pty(width, height, mode="restart-typed", history=100)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("edit the sources")
        t.wait(
            "held", "the restart is under way", timeout=timeout, settle=-1
        )  # its exit, after the prompt returned: no prompt is up for a second
        t.type("first after")
        t.type("second after")
        t.wait("carried", "second after the restart", timeout=timeout)
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())) for row in t.screen.history.top]
        assert not any(row.strip() for row in scrolled), "the typed prompts went into the terminal's scrollback"
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the restarted REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "scrolled_rows": scrolled}


def run_resume(width: int = 80, height: int = 24, *, timeout: float = 60.0) -> dict[str, Any]:
    """`metro --resume` over the real path: the transcript-mode run (a call, a markdown answer) is
    made to record its session first; the next process resumes it into a fresh screen (`replayed`):
    the banner says which session, then the turn is in the scrollback as the live REPL drew it — the
    `> ` prompt, the `●` green at once, `⎿ ok` with its duration row, the answer with its code block,
    the usage line — and not the thinking (Ctrl-O has it: `viewer`). Snapshots: replayed, viewer."""
    first = _Pty(width, height, mode="transcript", keep=True, scroll="terminal")  # the scrollback pair: both halves at `terminal`
    t: _Pty | None = None
    try:
        first.wait("startup", "/help", timeout=timeout)
        first.type("run the command")
        first.wait("turn", "api turn", timeout=timeout)
        first.type("/exit")
        code = first.close()
        if code != 0:
            raise RuntimeError(f"the first REPL exited with {code}")
        t = _Pty(width, height, mode="resume", tmp=first.tmp, scroll="terminal")
        t.wait("replayed", "api turns", timeout=timeout)
        t.key(b"\x0f")  # Ctrl-O: the viewer still has the thinking
        t.wait("viewer", "Plan first.", timeout=timeout)
        t.key(b"q")
        t.wait("closed", "Shift+Tab", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the resumed REPL exited with {code}")
    finally:
        first.close()
        if t is not None:
            t.close()
        shutil.rmtree(first.tmp, ignore_errors=True)
    assert t is not None
    return {"shots": t.shots}


def run_restart(width: int = 80, height: int = 24, *, timeout: float = 60.0) -> dict[str, Any]:
    """A turn that changed "metro's sources" (the fixture's stand-in dir, `child(mode="restart")`):
    at the turn's end the REPL says it restarts and `os.execve`s itself away — the successor (the
    fixture's `resume` child) keeps the screen as the predecessor left it and says `restarted metro <version> ·
    session …` under the note: nothing cleared, no banner, the transcript not drawn again (`restarted`).
    Snapshots: turn (the answer, the note), restarted; `scrolled` is what the page left in the
    scrollback — nothing of the turn: the page stayed on screen, so the prompt is counted once in all."""
    t = _Pty(width, height, mode="restart", history=200, scroll="terminal")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("edit the sources")
        t.wait("restarted", f"restarted metro {__version__} · session", timeout=timeout)
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())) for row in t.screen.history.top]
        every = "\n".join([*scrolled, *t.screen.display])
        assert "restarting metro (the sources changed) · session" in every
        assert every.count("> edit the sources") == 1  # the successor did not draw the transcript again
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the restarted REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "scrolled": scrolled}


def run_thinking(width: int = 80, height: int = 12, *, timeout: float = 60.0) -> dict[str, Any]:
    """A thinking block streaming under `scroll = metro`: the screen while the thought is in flight
    (`mid`) must show the block's activity row and no thought — neither in the block (no tail
    since 2026-12-03) nor in the conversation window (`✻` rows there was the user's report); the
    thought is the viewer's. Snapshots: `mid` (a piece streamed, the answer not yet), `done`."""
    t = _Pty(width, height, mode="thinking")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        # the thought itself never reaches the screen (that is the point): the block's activity row is
        # what shows it is streaming — caught there, a second before the answer
        t.wait("mid", "thinking", timeout=timeout, settle=0.05)
        t.wait("done", "good", timeout=timeout)
        t.type("/exit")
        code = t.close()
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "code": code}


def run_metro_stop_hook(width: int = 80, height: int = 14, *, timeout: float = 60.0) -> dict[str, Any]:
    """The `run_metro` turn under a Stop hook slower than the ticker (`sleep 0.4`): the window is redrawn
    while the hook runs and the turn is still open — its closing usage line withheld from that frame —
    and the line still reaches the window when the turn ends. Until 2026-12-07 it never did (the viewer's
    sweep, A1): the memo key did not say `running`. The suite's child ran no hook, so nothing showed it."""
    t = _Pty(width, height, history=100, stop_hook="sleep 0.4")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run the command")
        t.wait("turn", "2 api turns", timeout=timeout)
        t.wait("settled", "⏵ yolo mode", timeout=timeout, settle=0.8)  # the hook has run, the prompt is back
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())) for row in t.screen.history.top]
        assert not any(row.strip() for row in scrolled), "the conversation went into the terminal's scrollback"
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "scrolled_rows": scrolled}


def run_metro_trust(width: int = 80, height: int = 18, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """`/trust` over the real path (`child(mode="trust")`; the work dir's `.metro/settings.json`, the
    parent's, carries a Stop hook and a `check`): the turn before is still in the window after it — under
    `scroll = metro` a swap showed the new session's empty transcript — with the rows that say what was
    loaded under the turn; a second `/trust` says `already trusted`. Snapshots: startup, turn, trusted, again.
    The wait is the report's last row (`check: true`): its first carries the work dir's path, and where a
    row wraps is the path's length — the sandbox's `/tmp` is 43 chars shorter than a Mac's tmp and split
    `session` as `sess|ion` (2026-12-10)."""
    settings = {"check": "true", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}}
    t = _Pty(width, height, mode="trust", project_settings=json.dumps(settings))
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("turn", "api turn", timeout=timeout)
        t.type("/trust")
        t.wait("trusted", "check: true", timeout=timeout)
        t.type("/trust")
        t.wait("again", "already trusted", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


INIT_DRAFT = (  # longer than half a screen: the draft's box is cut at its cap, and `run_init` measures it
    "# work\n\nA project with one command and a test.\n\n## Commands\n\n- `make test` — the tests\n\n## Layout\n\n"
    + "".join(f"- `src/part{i:02}/` the part {i:02} side of it, read in `src/part{i:02}`\n" for i in range(1, 21))
)


def run_task(width: int = 80, height: int = 24, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A background task from the prompt (`child(mode="task")`): the call answers at once (`started task 1`),
    the turn's answer lands while the task still runs, and its end is a kept row (`⏹ background ✓ task 1 ·
    exit 0`) between prompts — never a turn of its own. Snapshots: `started`, `row`."""
    t = _Pty(width, height, mode="task")
    t.settle = 0.1  # every wait here is under the turn task: the block redraws every 0.25 s
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("start the build")
        t.wait("started", "started task 1 · sleep 2; echo built", timeout=timeout)  # the call's result: at once
        t.wait("answer", "runs in the background", timeout=timeout)
        t.wait("row", "task 1 · exit 0", timeout=timeout)  # the task ended after the turn: a row
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_task_under_turn(width: int = 80, height: int = 24, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A background task that ends *under* a later turn (`child(mode="task-under-turn")`). Until 2026-12-12
    the notice watcher — which ends an idle prompt with `_NOTICES` so a task's end is a row at once — died
    on such a notice (`self._idle`, never defined), and every later end waited for the next typed prompt.
    Here the first task ends under the slow second turn (its notice rides the tool results); the third turn
    starts a task that ends at the idle prompt, and its row must arrive on its own. Snapshots: `first`,
    `under`, `second`, `row`."""
    t = _Pty(width, height, mode="task-under-turn")
    t.settle = 0.1  # under the turn task the block redraws every 0.25 s
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("start one")
        t.wait("first", "First task started.", timeout=timeout)
        t.type("hold the line")
        t.wait("under", "● Slow", timeout=timeout)  # the second turn is under way: the first task ends under it
        t.wait("second", "The slow call is over.", timeout=timeout)
        t.wait("idle", "nothing asks", timeout=timeout, settle=0.5)  # the prompt is back: the first task's end was carried by the turn
        t.type("start two")
        t.wait("row", "background ✓ task 2", timeout=timeout)  # ended at the idle prompt: a row, at once
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_collapse(width: int = 80, height: int = 22, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A turn with calls under the live default (`child(mode="collapse")`): while it runs the call's row and
    its result are in the window; when the answer lands the turn's tool rows fold and the count row under the
    usage line says what they were (the user, 2026-12-11). Snapshots: `live`, `folded`."""
    t = _Pty(width, height, mode="collapse")
    (t.tmp / "work" / "README.md").write_text("# work\n\nA project with one command and a test.\n")
    t.settle = 0.1  # every wait here is under the turn task: the block redraws every 0.25 s
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("read it")
        t.wait("live", "● Bash (sleep 0.6)", timeout=timeout)  # the first call is slow: the rows are on screen
        t.wait("folded", "2 tool calls · Bash 1 · Read 1 (README.md)", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_offer(width: int = 80, height: int = 24, *, timeout: float = 60.0) -> tuple[dict[str, pyte.Screen], str, bool]:
    """Startup in a folder new to metro (`child(mode="offer")`: no instructions file, not trusted): the menu
    sits on the first prompt — a task of its own, as `/exit`'s worktree menu, nothing waiting on a future with
    no prompt up. Enter takes `Init + trust`: `/trust`, then `/init` reads and writes at once (2026-12-11:
    no confirm menu) and its draft opens in the `/btw` box (Esc closes it). The sentence waits on a row that
    cannot wrap; the trust is read off the marker, not a row (a path wraps where it pleases). Snapshots:
    `menu`, `box`, `written`; returns what was written and whether the folder was trusted."""
    t = _Pty(width, height, mode="offer")
    (t.tmp / "work" / "README.md").write_text("# work\n\nA project with one command and a test.\n")
    t.settle = 0.1  # every wait here is under a task: the block redraws every 0.25 s
    try:
        t.wait("menu", "new to metro", timeout=timeout)  # the sentence's own row: `set it up?` wraps at 80
        t.key(b"\r")  # Enter: the default, `Init + trust`
        t.wait("box", " btw ", timeout=timeout)  # `/trust` ran, then `/init` read and wrote at once
        t.key(b"\x1b")  # Esc: the draft's box closes
        t.gone("closed", " btw ", timeout=timeout)
        t.wait("written", "wrote METRO.md", timeout=timeout)
        written = (t.tmp / "work" / "METRO.md").read_text()
        trusted = any(p.is_file() for p in t.tmp.rglob("trusted"))  # the marker under metro's home, `projects/<slug>/trusted`
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots, written, trusted


def run_init(width: int = 80, height: int = 22, *, timeout: float = 60.0) -> tuple[dict[str, pyte.Screen], str]:
    """`/init` typed at the prompt (`child(mode="init")`: a read, then the draft). The command's work is
    the turn task, as `/btw`'s is — until 2026-12-10 the handler awaited the model inside itself and held
    the one loop that redraws and reads keys: the REPL froze (the user). The reader's first step is a row
    with its result; the file is written at once (the user, 2026-12-11: no confirm menu) and the draft opens
    in the `/btw` box — as tall as the block reserved for it: run at 40 rows, the frame spans 19 (until that
    day a float could not leave the block and every box was cut to its five rows). Esc closes the box.
    Snapshots: `read`, `box`, `written`; returns what was written."""
    t = _Pty(width, height, mode="init")
    (t.tmp / "work" / "README.md").write_text("# work\n\nA project with one command and a test.\n")
    t.settle = 0.1  # every wait here is under the turn task: the block redraws every 0.25 s
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("/init")
        t.wait("read", "● Read (", timeout=timeout)
        t.wait("box", " btw ", timeout=timeout)  # read, written at once, the draft in its box
        written = (t.tmp / "work" / "METRO.md").read_text()
        t.key(b"\x1b")  # Esc: the box closes
        t.gone("closed", " btw ", timeout=timeout)
        t.wait("written", "wrote METRO.md", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots, written


def run_btw_ask(width: int = 80, height: int = 18, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A permission ask arriving under an open `/btw` box (`child(mode="btw-ask")`: the turn's first call
    is slow and read-only, its second asks in ask mode). `/btw` beside the slow call opens the answer's
    box by itself (`box`); the ask then closes it — the question row shows with no frame over the block
    (`asked`) — and `y` answers (`done`: the call's result, the turn's answer). Until 2026-12-09 the box's
    swallow-all ate the y/n/a and the turn stalled until it was closed (the `/btw` sweep, A1)."""
    t = _Pty(width, height, mode="btw-ask")
    t.settle = 0.1  # every wait here is under a turn: the block redraws every 0.25 s
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run")
        t.wait("slow", "● Slow", timeout=timeout)
        t.type("/btw quick one")
        t.wait("box", "╭─ btw", timeout=timeout)
        t.wait("asked", "Allow? [y]es [n]o", timeout=timeout)
        assert not any("╭─ btw" in str(row) for row in t.screen.display), "the /btw box is still up over the ask"
        t.key(b"y")
        t.wait("done", "turn done", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_deny_why(width: int = 80, height: int = 14, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """`n` on an ask over the real keys (N9, 2026-12-19): the reason line opens — the ask's row says what Enter
    does — the words typed land on it, Enter denies with them, and the transcript's result under the call says
    so: "Permission denied: by the user: <the words>". The tool never ran."""
    t = _Pty(width, height, mode="deny-why")
    t.settle = 0.1
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("run")
        t.wait("asked", "Allow? [y]es [n]o", timeout=timeout)
        t.key(b"n")
        t.wait("why", "why not?", timeout=timeout)
        t.raw("not this one")  # the words alone: a user types after the line is up, never in the key's own write
        t.wait("typed", "enter deny with the line", timeout=timeout)
        import copy

        t.shots["before-enter"] = copy.deepcopy(t.screen)
        t.key(b"\r")
        t.wait("done", "turn done", timeout=timeout)
        t.wait("result", "by the user: not this one", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_metro_tg(width: int = 80, height: int = 10, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """Ctrl-G (`/tg`'s key) over the real one, vim mode included, in the suite's world of no daemon: the row
    says there is no inbox to mirror into and the prompt stays live. The footer names no `tg`: it appears
    with the inbox. Snapshot: `said`."""
    t = _Pty(width, height)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.key(b"\x07")  # Ctrl-G
        t.wait("said", "tg: no Telegram inbox in this session", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_metro_exit(width: int = 80, height: int = 12, *, timeout: float = 60.0) -> dict[str, Any]:
    """The exit under `scroll = metro`: the conversation goes into the terminal's scrollback as the
    `terminal` mode's did — the window's own rows printed (`Printer.to_scrollback`: the whole
    transcript, every row padded under the theme's ground), then the `resume:` line, and the shell's
    prompt would follow. The exit frames are fed to the screen here, unlike `close`'s drain.
    Snapshots: `turn` (the window, before), `exit` (the screen after); `scrolled` is the scrollback."""
    t = _Pty(width, height, history=200)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("turn", "api turn", timeout=timeout)
        t.type("/exit")
        deadline = time.monotonic() + 10
        while t.proc.poll() is None and time.monotonic() < deadline:  # the exit frames are this scenario's
            t._pump()
            time.sleep(0.02)
        for _ in range(20):
            try:
                if t._pump() is None:
                    break
            except OSError:
                break
        code = t.proc.wait(timeout=2)
        t.shots["exit"] = copy.deepcopy(t.screen)
        scrolled = ["".join(ch.data for _, ch in sorted(row.items())).rstrip() for row in t.screen.history.top]
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}:\n{dump(t.screen, 'exit')}")
    except BaseException:
        t.close()
        raise
    t.close()  # the good path too: until 2026-12-11 this one scenario kept its master fd and its directory for the process
    return {"shots": t.shots, "scrolled": scrolled, "code": code}


def run_escape(width: int = 80, height: int = 10, *, timeout: float = 60.0) -> dict[str, Any]:
    """Esc at an idle vim prompt (`escape`): normal mode at once — the words must be on screen
    within 0.4 s, inside both of prompt_toolkit's default timers: the half second its input layer
    holds a lone ESC (`ttimeoutlen`) and the one second a key that could prefix a longer binding
    waits for the next (`timeoutlen`, what a binding that starts with Escape costs every Esc);
    `i` is insert mode again (`insert`); Esc with text in the buffer (`normal_again`), then Enter:
    vim's command line accepts, the turn runs (`turn`)."""
    t = _Pty(width, height)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.key(b"\x1b")
        t.wait("escape", "-- NORMAL --", timeout=0.4, settle=0.1)
        t.key(b"i")
        t.wait("insert", "-- INSERT --", timeout=timeout)
        t.raw(PROMPT)
        t.key(b"\x1b")
        t.wait("normal_again", "-- NORMAL --", timeout=0.4, settle=0.1)
        t.key(b"\r")
        t.wait("turn", "api turn", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
        return {"shots": t.shots, "code": code}
    except BaseException:
        t.close()
        raise


def run_inject(width: int = 80, height: int = 14, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A prompt typed during a turn, over the real prompt: echoed at once with "(joins the
    running turn)" while the call is still open (snapshot `joined`: the ● without a result, the
    `> ` line and the note under it, nothing queued in the toolbar) — the model reads it with the
    call's result, and the answer that follows is the turn's own (`done`)."""
    t = _Pty(width, height, mode="inject")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("slow", "sleep 4", timeout=timeout, settle=0.1)  # the call line: the turn is under way
        t.type("and the tests too")
        t.wait("joined", "joins the running turn", timeout=timeout, settle=0.1)  # the turn ticker redraws every 0.25s
        t.wait("done", "first with the addition", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_inject_tg(width: int = 80, height: int = 14, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A plain chat message arriving under a turn, over the real prompt (2026-12-19, the user: "why does this
    message not being added to running queue, like it does from repl?"): echoed at once as `> and from the phone
    too (joins the running turn)` while the call is still open (`joined`) — nothing in `_telegram_taken`, the
    toolbar counts nothing queued — and the answer is the same turn's (`done`), no turn after it."""
    t = _Pty(width, height, mode="inject-tg")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("slow", "sleep 8", timeout=timeout, settle=0.1)  # the call line: the turn is under way
        t.wait("joined", "and from the phone too", timeout=timeout, settle=0.1)  # the turn ticker redraws every 0.25s
        t.wait("done", "first with the addition", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_rewind_picker(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The rewind picker over the real prompt (N5, 2026-12-19): a turn edits `a.txt` and `b.txt` of a git tree
    (`edited`); `/rewind` opens the picker — a row a path, the first in reverse video (`open`); x puts `a.txt`
    back and its row goes, the box stays over `b.txt` (`one`); esc keeps the rest, the box goes (`kept`) —
    `b.txt` still holds the turn's edit."""
    t = _Pty(width, height, mode="rewind")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("edited", "edited both", timeout=timeout, settle=0.1)
        t.type("/rewind")
        t.wait("open", "rewind · 2 paths", timeout=timeout, settle=0.1)
        t.raw("x")  # the picked path back: its row goes, the box stays over the other
        t.wait("one", "rewind · 1 path", timeout=timeout, settle=0.1)
        t.key(b"\x1b")  # esc: the rest kept, the box goes
        t.gone("kept", "rewind ·", timeout=timeout, settle=0.1)
        a, b = (t.tmp / "work" / n for n in ("a.txt", "b.txt"))
        assert a.read_text() == "before\n" and b.read_text() == "the turn too\n", (a.read_text(), b.read_text())
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_resume_picker(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The session picker over the real prompt (H12, 2026-12-20): two other sessions of this directory are
    planted under the child's METRO_DIR; a bare `/resume` opens the picker — a row a session, its first prompt,
    the first in reverse video (`open`); j moves the pick (`moved`); enter resumes the picked one and the box
    goes (`resumed`) — the resumed line names it, and the screen is that session's."""
    t = _Pty(width, height, mode="resume-pick")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type("/resume")
        t.wait("open", "resume · 2 sessions", timeout=timeout, settle=0.1)
        t.raw("j")
        t.wait("moved", "2. ", timeout=timeout, settle=0.1)
        t.key(b"\r")  # enter: the picked session resumed, the box gone
        t.wait("resumed", "resumed 2026", timeout=timeout, settle=0.1)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_queue_picker(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """The queue picker over the real prompt, under a turn (the `inject` turn's sleeping call): `/usage`
    typed during the call queues — the toolbar counts it, nothing is echoed (snapshot `queued`); `/queue`
    opens the picker, one row in a box as wide as the terminal, the picked row in reverse video (`open`);
    enter puts the item on the prompt line as `/queue edit 1 /usage` and the picker closes (`editing`);
    Enter sends it as it stands, the row says what changed and the list opens again (`reopened`); x drops
    the item, the box goes with the queue (`dropped`), and the turn ends (`done`)."""
    t = _Pty(width, height, mode="inject")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("slow", "sleep 4", timeout=timeout, settle=0.1)  # the call line: the turn is under way
        t.type("/usage")  # a command under a turn queues: no echo, the toolbar counts it
        t.wait("queued", "1 queued", timeout=timeout, settle=0.1)
        t.type("/queue")  # and /queue itself runs now: the picker opens over the block
        t.wait("open", "queue · 1 waiting", timeout=timeout, settle=0.1)
        t.key(b"\r")  # enter: the item on the prompt line, the picker closed
        t.wait("editing", "/queue edit 1 /usage", timeout=timeout, settle=0.1)
        t.key(b"\r")  # sent as it stands: item 1 → the same words; the list opens again on it
        t.wait("reopened", "queue: item 1 → /usage", timeout=timeout, settle=0.1)
        t.raw("x")  # the picked one dropped: the queue is empty, the box goes with it
        t.gone("dropped", "queue ·", timeout=timeout, settle=0.1)
        t.wait("done", "first with the addition", timeout=timeout)  # the turn's answer: the dropped command never ran
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_queue_tg(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A chat command that waits for the turn after, in the picker over the real prompt (N10, 2026-12-19): the
    `inject` turn, a `/effort low` from the chat fed under it — `/queue` opens with two rows, the chat's one
    second (`open`); j picks it, Enter puts `/queue edit 2 /effort low` on the prompt line (`editing`), the
    line sent as it stands the row says the item changed and the picker reopens (`reopened`), and the turn
    ends (`done`) with the chat's command still waiting — the toolbar counts inputs alone."""
    t = _Pty(width, height, mode="queue-tg")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("slow", "sleep 8", timeout=timeout, settle=0.1)  # the call line: the turn is under way
        t.type("/usage")  # a queued input: the picker's first row
        t.wait("queued", "1 queued", timeout=timeout, settle=0.1)
        t.type("/queue")  # opens on the one input; a second later the chat's command arrives and the picker grows
        t.wait("open", "queue · 2 waiting", timeout=timeout, settle=0.1)  # the block redraws every 0.25 s under a turn
        t.key(b"j")
        t.wait("picked", "queue · 2 waiting", timeout=timeout, settle=0.1)  # a redraw with row 2 picked
        t.key(b"\r")
        t.wait("editing", "/queue edit 2 /effort low", timeout=timeout, settle=0.1)
        t.key(b"\r")
        t.wait("reopened", "queue: item 2 → /effort low", timeout=timeout, settle=0.1)
        t.key(b"\x1b")  # esc: the picker closes, the turn goes on
        t.gone("closed", "queue ·", timeout=timeout, settle=0.1)
        t.wait("done", "first with the addition", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_inject_multiline(width: int = 80, height: int = 16, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """A prompt typed with Ctrl-J during a turn, two lines of it: echoed as two rows — `> got another`,
    the second line indented under it with "(joins the running turn)" — never one row with a raw
    `^J` in it (the user, 2026-12-05). Snapshot `joined` is the pending rows while the call is open."""
    t = _Pty(width, height, mode="inject")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("slow", "sleep 4", timeout=timeout, settle=0.1)  # the call line: the turn is under way
        t.raw("got another")
        t.key(b"\x0a")  # Ctrl-J: the newline binding
        t.raw("second line")
        t.key(b"\r")
        t.wait("joined", "joins the running turn", timeout=timeout, settle=0.1)
        t.wait("done", "first with the addition", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_btw(width: int = 80, height: int = 26, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """/btw during a turn, over the real prompt (the turn: `sleep 2`, then `echo second`, then its
    answer). The question is echoed at once, while the first call is still open (snapshot
    `asked`: the ● without a result, the `> /btw` line under it) — sent beside the turn, not
    queued. The answer comes as a box over the input block the moment the side request is done
    (snapshot `box`: the `╭─ btw` frame with `side answer` in it, the conversation window not moved
    — the turn's call line still where it was); `j` on a short answer scrolls nothing (`scrolled`);
    Esc closes the box (`closed`: the frame gone, the block back) and the turn's answer (`done`) is
    in the transcript as before. Under `metro` the question is a kept row: it lands with the next
    frame, so `asked` is taken the instant it shows."""
    t = _Pty(width, height, mode="btw")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("slow", "sleep 2", timeout=timeout, settle=0.1)  # the call line: the turn is under way
        t.type("/btw quick one")
        t.wait("asked", "quick one", timeout=timeout, settle=0.05)  # the kept row lands with a frame: caught before the turn's next call
        t.wait("box", "╭─ btw", timeout=timeout, settle=0.1)  # the side request is done: its answer in the box
        t.key(b"j")
        t.wait("scrolled", "╭─ btw", timeout=timeout, settle=0.1)
        t.key(b"\x1b")  # Esc: a lone escape is flushed by prompt_toolkit after a short delay
        t.gone("closed", "╭─ btw", timeout=timeout)
        t.wait("done", "turn done", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_status(width: int = 80, height: int = 26, *, timeout: float = 60.0) -> dict[str, pyte.Screen]:
    """/status during a turn, over the real prompt (the turn as run_btw's). Asked while the first call is
    open: echoed at once as a kept row (`asked`), sent beside the turn with the session as its context,
    its answer in the box under its own title the moment it is done (`box`: `╭─ status`, the window not
    moved); Esc closes it (`closed`) and the turn's answer (`done`) is where it would be."""
    t = _Pty(width, height, mode="status")
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.type(PROMPT)
        t.wait("slow", "sleep 2", timeout=timeout, settle=0.1)  # the call line: the turn is under way
        t.type("/status")
        t.wait("asked", "/status", timeout=timeout, settle=0.05)  # the kept row lands with a frame
        t.wait("box", "╭─ status", timeout=timeout, settle=0.1)  # the side request is done: its answer in the box
        t.key(b"\x1b")  # Esc: a lone escape is flushed by prompt_toolkit after a short delay
        t.gone("closed", "╭─ status", timeout=timeout)
        t.wait("done", "turn done", timeout=timeout)
        t.type("/exit")
        code = t.close()
        if code != 0:
            raise RuntimeError(f"the REPL exited with {code}")
    except BaseException:
        t.close()
        raise
    return t.shots


def run_ctrl_d(width: int = 80, height: int = 10, *, timeout: float = 60.0) -> dict[str, Any]:
    """Ctrl-D on the empty prompt, over the real one: the first press prints the warning and the
    prompt stays (snapshot `warned`); the second press within the window exits with 0."""
    t = _Pty(width, height)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.key(b"\x04")
        t.wait("warned", "press Ctrl-D again to quit", timeout=timeout)
        t.key(b"\x04")
        code = t.close()
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "code": code}


def run_ctrl_c(width: int = 80, height: int = 10, *, timeout: float = 60.0) -> dict[str, Any]:
    """Ctrl-C over the real key path: with text on the line it clears it and the prompt stays
    (`cleared`); the press right after lands on the empty prompt and only warns (`warned`); the
    next press quits with 0. A third press is not sent: the exit line is the proof."""
    t = _Pty(width, height)
    try:
        t.wait("startup", "/help", timeout=timeout)
        t.raw("half a prompt")
        t.wait("typed", "half a prompt", timeout=timeout)
        t.key(b"\x03")
        t.gone("cleared", "half a prompt", timeout=timeout)
        t.wait("stays", "/help", timeout=timeout)  # the banner is still on screen: no exit
        t.key(b"\x03")
        t.wait("warned", "press Ctrl-C again to quit", timeout=timeout)
        t.key(b"\x03")
        code = t.close()
    except BaseException:
        t.close()
        raise
    return {"shots": t.shots, "code": code}


def main(argv: list[str]) -> int:
    if argv[:1] == ["--child"]:
        rest = argv[4:]
        if "--scroll" in rest:  # [--scroll S] after the three paths, the mode (if any) before it
            at = rest.index("--scroll")
            return child(*argv[1:4], *rest[:at], scroll=rest[at + 1])
        return child(*argv[1:4], *rest[:1])
    if argv[:1] == ["--btw"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 26
        for label, screen in run_btw(width, height).items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--wide"]:
        width = int(argv[1]) if len(argv) > 1 else 60
        height = int(argv[2]) if len(argv) > 2 else 14
        for label, screen in run_wide(width, height).items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--ctrl-d"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 10
        r = run_ctrl_d(width, height)
        for label, screen in r["shots"].items():
            print(dump(screen, label))
        print(f"=== exit code {r['code']} ===")
        return 0
    if argv[:1] == ["--inject"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 14
        for label, screen in run_inject(width, height).items():
            print(dump(screen, label))
        return 0
    if argv[:1] in (["--transcript"], ["--transcript-keys"], ["--transcript-search"]):
        run = {"--transcript-keys": run_vim_keys, "--transcript-search": run_search}.get(argv[0], run_transcript)
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else (18 if run is run_transcript else 12)
        for label, screen in run(width, height).items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--wheel"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 12
        r = run_wheel(width, height)
        print(f"=== mouse reporting asked: {r['mouse_asked']} ===")
        for label, screen in r["shots"].items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--btw-ask"]:
        for label, screen in run_btw_ask(int(argv[1]) if len(argv) > 1 else 80, int(argv[2]) if len(argv) > 2 else 18).items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--tg"]:
        for label, screen in run_metro_tg(int(argv[1]) if len(argv) > 1 else 80, int(argv[2]) if len(argv) > 2 else 10).items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--trust"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 18
        for label, screen in run_metro_trust(width, height).items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--resume"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 24
        for label, screen in run_resume(width, height)["shots"].items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--restart"]:
        r = run_restart(int(argv[1]) if len(argv) > 1 else 80, int(argv[2]) if len(argv) > 2 else 24)
        print("=== scrolled ===")
        print("\n".join(r["scrolled"]))
        for label, screen in r["shots"].items():
            print(dump(screen, label))
        return 0
    if argv[:1] == ["--completion"]:
        width = int(argv[1]) if len(argv) > 1 else 80
        height = int(argv[2]) if len(argv) > 2 else 10
        for label, screen in run_completion(width, height).items():
            print(dump(screen, label))
        return 0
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


def run_search_paint(width: int = 100, height: int = 14, *, timeout: float = 60.0) -> dict[str, Any]:
    """`/` in the viewer paints every kept match, the one under the cursor included (N12, 2026-12-19). The user:
    "for grey text highlight is correct, for white thought text highlight is not present, only text is colored" —
    `n` had put the cursor on each match in turn, and the current one was `reverse`: cyan text on the dark row.
    Returns the cells of a match per kind of row — the thinking's (white), the result's (grey) — with the cursor on
    it and off it: all the accent's ground."""
    out: dict[str, Any] = {}
    for needle, label in (("Plan", "thinking"), ("ok", "result")):
        t = _Pty(width, height, mode="transcript")
        t.settle = 0.1
        try:
            _open_viewer(t, timeout)
            t.raw("/" + needle)
            t.wait("search", "/" + needle, timeout=timeout)
            t.key(b"\r")
            t.gone("accepted", "/" + needle, timeout=timeout)
            t.wait("on", needle, timeout=timeout, settle=0.1)  # Enter put the cursor on the first match
            # bound as defaults: the lambda must not close over the loop's variables (B023)
            _until(lambda screen=t.screen, word=needle: any(c[2] and c[3] for c in _cells(screen, word)), timeout)  # bold AND underlined
            on = _cells(t.screen, needle)
            t.key(b"gg")
            t.wait("top", "run the command", timeout=timeout)
            t.key(b"j")  # the cursor off it
            t.wait("off", needle, timeout=timeout, settle=0.3)
            out[label] = {"on": on, "off": _cells(t.screen, needle)}
            out[label]["shots"] = {"on": t.shots["on"], "off": t.shots["off"]}
        finally:
            t.close()
    return out


def _until(condition, timeout: float, step: float = 0.05) -> None:
    """A bounded wait on a condition of the screen (never a bare sleep): its cells settle a frame after its text."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise TimeoutError("the condition never held")
        time.sleep(step)


def _cells(screen: pyte.Screen, needle: str) -> list[tuple[str, str, bool, bool]]:
    """Every `needle` on screen as (fg, bg, bold, underline) — its first cell's, per occurrence."""
    found = []
    for y in range(screen.lines):
        row = screen.buffer[y]
        text = "".join(c.data for c in row.values())
        if needle in text:
            c = row[text.index(needle)]
            found.append((c.fg, c.bg, bool(c.bold), bool(c.underscore)))  # pyte's name for underline
    return found
