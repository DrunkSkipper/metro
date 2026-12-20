"""REPL: slash parsing, banner, a scripted session with an injected runtime, Ctrl-C-free flows."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import AllowAll, Call, Fail, FakeMCP, FakeProvider, FakeTool, Hold, Say, ScriptedRepl, Tty, collect, driver
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.layout import ConditionalContainer

from metro import __version__
from metro.app import build_runtime, resume_runtime
from metro.commands import from_telegram, parse_shell, parse_slash, shell_body, telegram_echo
from metro.config import EFFORT_LEVELS, Config, load_config, session_label
from metro.layout import GLYPH
from metro.provider import ProviderError
from metro.repl import _NOTICES, Repl
from metro.session import SessionMeta, find_session, list_sessions, read_records, scan_session
from metro.status import StatusTheme, render_toolbar
from metro.theme import MONOKAI
from metro.types import (
    CompactionProgress,
    Message,
    MessageDone,
    MessageStart,
    ModelInfo,
    PermissionRequest,
    Plan,
    Prices,
    ProgressUpdate,
    ProviderEvent,
    QuestionRequest,
    Role,
    StopReason,
    TextBlock,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolInputDelta,
    ToolResultBlock,
    ToolUseBlock,
    ToolUseStart,
    UIEvent,
    Usage,
    user_message,
)


def btw_text(repl: ScriptedRepl) -> str:
    """The /btw answer box's rows as plain text ("" when nothing was shown)."""
    return "\n".join(fragment_list_to_text(row) for row in repl.btw_answer)


async def _noop() -> None:
    return None  # a fake bus's start/stop


def test_parse_slash() -> None:
    assert parse_slash("hello") is None
    assert parse_slash("/unknown x") is None
    c = parse_slash("/model glm-5.3-flash")
    assert c is not None and c.name == "model" and c.args == "glm-5.3-flash"
    c = parse_slash("/retry\nmore")
    assert c is not None and c.args == "more"
    assert parse_slash("/compact") is not None


def test_parse_shell() -> None:
    assert parse_shell("hello") is None and parse_shell("/help") is None
    assert parse_shell("!ls -la") == "ls -la"  # the space is optional
    assert parse_shell("! echo hi") == "echo hi"
    assert parse_shell("!") == "" and parse_shell("!   ") == ""  # usage


def test_shell_body() -> None:
    assert shell_body("a\nb\n[1.2s]") == "a\nb"  # the tool's timing line goes
    assert shell_body("[1.2s]\n[0.3s]") == "[1.2s]"  # an output line of that shape stays
    assert shell_body("") == ""


async def test_repl_bang_runs_the_command_then_asks_the_model(tmp_path: Path) -> None:
    """`! command`: the bash tool's run in the REPL's directory, the output in whole under the
    echoed `> ! …` line, the tool's notes kept and its timing line replaced by the dim duration;
    a failed command is a red `✗` block. Then the command and the output are the user's prompt —
    a turn of its own, the model's answer after the block; `!` alone is usage, no run, no turn."""
    fake = FakeProvider([Say("read it"), Say("read it"), Say("read it")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["! echo hi", "!false", "! printf 'a\\nb\\n'", "!", "!   "],
        runtime=rt,
        out=out,
        history=None,
    )
    assert await repl.run() == 0
    text = out.getvalue()
    assert "> ! echo hi" in text and "⎿ hi\n" in text
    assert "✗ [exit 1]" in text  # red mark, the tool's note
    assert "⎿ a\n" in text and "    b\n" in text  # every line, the rest at the time's column
    assert text.count("usage: ! <command>") == 2
    assert re.search(r"⎿ hi\n    \d+\.\ds\n\n", text)  # the duration's own row, then the blank
    assert text.index("⎿ hi") < text.index("read it") < text.index("✗ [exit 1]")  # the answer after the block
    assert len(fake.requests) == 3 and rt.loop.turn == 3  # one turn per run, none for the usage
    last = fake.requests[0]["messages"][-1].text
    assert last.startswith("The user ran `! echo hi` in the shell themselves") and "do not run it again" in last
    assert last.endswith("again.\n<shell-output>\nhi\n</shell-output>")  # the run without its timing line, marked
    assert fake.requests[1]["messages"][-1].text.endswith("<shell-output>\n[exit 1]\n</shell-output>")


async def test_bang_cancel_is_130_and_a_tool_fault_is_a_line(tmp_path: Path) -> None:
    """Ctrl-C during a `! command` is the turn's 130 and leaves nothing running; a prompt typed
    meanwhile is noted as joining the command's turn; a fault in the tool is the `✗` line a
    turn's fault is — and no turn follows it."""
    fake = FakeProvider([Say("never asked")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("! sleep 30")
    async with asyncio.timeout(5):
        while not repl.in_shell:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    assert repl._injection_note() == "joins the command's turn"
    repl._cancel()
    await repl._wait_idle()
    assert repl.exit_code == 130 and not repl.in_shell and fake.requests == []

    class Broken:
        name = "Bash"

        async def run(self, args: dict[str, Any], ctx: Any) -> None:
            raise RuntimeError("no shell today")

    rt.loop.tools.add(Broken())  # type: ignore[arg-type]  # under bash's name
    repl._start_turn("! echo hi")
    await repl._wait_idle()
    assert "✗ RuntimeError: no shell today" in out.getvalue() and fake.requests == []


async def test_repl_session(tmp_path: Path) -> None:
    tool = FakeTool("Write", output="Wrote x")
    fake = FakeProvider(
        [
            Call("Write", {"path": "x.txt", "content": "x"}),
            Say("done"),
            Call("Write", {"path": "x.txt", "content": "x"}),
            Say("redone"),
            Say("second answer"),
        ]
    )
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.loop.tools.add(tool)
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["/help", "/usage", "/skills", "/nope", "write x", "/retry", "second"],
        runtime=rt,
        out=out,
        history=None,
    )
    code = await repl.run()
    text = out.getvalue()
    assert code == 0 and repl.prompts == 8  # 7 inputs + the exiting prompt
    assert f"metro {__version__}" in text and "/help" in text
    assert "commands:" in text and "turns 0" in text
    assert "no skills found" in text
    assert "unknown command or skill: /nope" in text
    assert "[no terminal to ask — denied]" in text and "[denied] Permission denied" in text
    assert "done" in text
    assert "retrying the last prompt" in text and "redone" in text
    assert "second answer" in text
    assert "api turn" in text


async def test_repl_slash_skill_expansion(tmp_path: Path) -> None:
    fake = FakeProvider([Say("skill ran")])
    rt = build_runtime(Config(), tmp_path, provider=fake)

    class Reg:
        def for_user(self, name: str) -> object:
            return object() if name == "x" else None

        def load(self, skill: object, args: str) -> str:
            return f"SKILL BODY x {args}"

        def __len__(self) -> int:
            return 1

    rt.skills = Reg()  # type: ignore[assignment]
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/x 42"], runtime=rt, out=out, history=None)
    await repl.run()
    assert "skill ran" in out.getvalue()
    assert fake.requests[0]["messages"][0].text.startswith("SKILL BODY x 42")


async def test_an_mcp_prompt_runs_as_a_turn(tmp_path: Path) -> None:
    """`/server:prompt args`: the server is asked for its prompt, and what comes back is the turn's. A bare
    word fills the prompt's first declared argument, `name=value` one by name; a missing required argument,
    an unknown prompt or an unknown server is a row and no turn; `/mcp` lists the prompts under the server."""
    from conftest import PromptMCP

    fake = FakeProvider([Say("hello to you"), Say("again")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    mcp = rt.mcp = PromptMCP()
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=[
            "/echo:greet world",
            "/echo:greet punctuation=? name=metro",
            "/echo:greet",
            "/echo:other x",
            "/nowhere:greet x",
            "/mcp",
            "",
        ],
        runtime=rt,
        out=out,
        history=None,
    )
    assert await repl.run() == 0
    assert [m.text for m in rt.loop.messages if m.role is Role.USER] == ["Say hello to world!", "Say hello to metro?"]
    assert mcp.asked == [("echo", "greet", {"name": "world"}), ("echo", "greet", {"punctuation": "?", "name": "metro"})]
    text = out.getvalue()
    assert "/echo:greet name [punctuation]: missing: name=…" in text
    assert "MCP server 'echo' has no prompt 'other' — /mcp lists them" in text
    assert "unknown command or skill: /nowhere:greet" in text
    assert "  prompt /echo:greet name [punctuation] — Greet someone by name." in text
    assert rt.loop.turn == 2


async def test_an_mcp_prompt_s_pictures_ride_the_turn_and_a_failed_one_is_a_row(tmp_path: Path) -> None:
    """A prompt's pictures are the turn's images, as a photo's are; a prompt the server cannot give — or a
    server that is down — is one row, and no turn starts."""
    from conftest import PromptMCP

    from metro.mcp_client import PromptReply
    from metro.types import ImageBlock

    picture = ImageBlock("image/png", "AAAA")
    fake = FakeProvider([Say("seen")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.mcp = PromptMCP(reply=PromptReply(text="What is in the picture?", images=[picture]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/echo:greet world", ""], runtime=rt, out=out, history=None)
    await repl.run()
    (user,) = [m for m in rt.loop.messages if m.role is Role.USER]
    assert user.text == "What is in the picture?" and [b for b in user.content if isinstance(b, ImageBlock)] == [picture]

    for mcp, row in (
        (PromptMCP(reply=PromptReply(error="MCP error from echo/greet: boom")), "/echo:greet: MCP error from echo/greet: boom"),
        (PromptMCP(down=True), "MCP server 'echo' is not connected — /mcp"),
    ):
        fake = FakeProvider([Say("never")])
        rt = build_runtime(Config(), tmp_path, provider=fake)
        rt.mcp = mcp
        out = io.StringIO()
        repl = ScriptedRepl(Config(), tmp_path, script=["/echo:greet world", ""], runtime=rt, out=out, history=None)
        await repl.run()
        assert rt.loop.messages == [] and fake.requests == [] and row in out.getvalue()


async def test_an_mcp_prompt_typed_under_a_turn_queues_like_a_command(tmp_path: Path) -> None:
    """Enter while something runs: a skill joins the turn, an MCP `/server:prompt` waits behind it — it asks
    a server, and what it fetches is a prompt of its own — and runs then, as the next turn."""
    from conftest import PromptMCP

    gate = asyncio.Event()
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("done"), Say("hello to you too")])
    rt = build_runtime(replace(Config(), permission_mode="yolo"), tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("slow", block=gate))
    mcp = rt.mcp = PromptMCP()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl._start_turn("first")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("/echo:greet world")
    assert rt.loop.pending_injections == [] and list(repl.queue) == ["/echo:greet world"]
    gate.set()
    await repl._wait_idle()
    typed = [m.text for m in rt.loop.messages if m.role is Role.USER and m.text]  # the tool result is a user message too
    assert typed == ["first", "Say hello to world!"]
    assert mcp.asked == [("echo", "greet", {"name": "world"})] and rt.loop.turn == 2


class _PromptUp:
    """prompt_toolkit's app with the prompt up, as the REPL has it: `exit` keeps its result for the scripted
    prompt to raise — what the real prompt does with it (`test_a_telegram_message_taken_under_a_running_turn…`
    has its own, under a turn)."""

    def __init__(self) -> None:
        self.exited: asyncio.Queue[BaseException] = asyncio.Queue()
        self.future = SimpleNamespace(done=lambda: False)

    is_running = True

    def exit(self, result: BaseException | None = None, **_: Any) -> None:
        assert result is not None
        self.exited.put_nowait(result)

    def invalidate(self) -> None:
        pass


def _from_the_chat(rt: Any, cwd: Path, line: str, *, out: io.StringIO | None = None) -> ScriptedRepl:
    """A REPL whose first prompt is ended by a Telegram message, as the inbox ends it (`_telegram_input`,
    then the signal the app was exited with); its last prompt exits. `rt`'s loop then holds what the line
    became."""
    import metro.repl as repl_mod

    app = _PromptUp()

    class Prompt(ScriptedRepl):
        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:
                self._telegram_input(line)  # the idle poll in flight came back with it
                raise await app.exited.get()
            raise repl_mod._ExitSignal

    repl = Prompt(Config(), cwd, script=[], runtime=rt, out=out if out is not None else io.StringIO(), history=None)
    repl.pt.app = app  # type: ignore[method-assign]  # the prompt is "up": its ending with the signal is the fake app's to hand back
    return repl


async def test_a_skill_from_the_chat_loads_as_if_typed(tmp_path: Path) -> None:
    """`/x 42` sent from the chat loads the skill, as it does typed: the model reads the skill's body with
    the Telegram mark, never the line. Until 2026-12-09 every `/name` outside the command table was marked
    and sent as the prompt itself, so the model read `/x 42` as words."""

    class Reg:
        def for_user(self, name: str) -> object:
            return object() if name == "x" else None

        def load(self, skill: object, args: str) -> str:
            return f"SKILL BODY x {args}"

        def __len__(self) -> int:
            return 1

    fake = FakeProvider([Say("skill ran")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.skills = Reg()  # type: ignore[assignment]
    repl = _from_the_chat(rt, tmp_path, "/x 42")
    await repl.run()
    assert [m.text for m in rt.loop.messages if m.role is Role.USER] == ["[from telegram] SKILL BODY x 42"]
    assert rt.loop.turn == 1


async def test_an_mcp_prompt_in_telegram_s_spelling_runs_from_the_chat_and_the_terminal(tmp_path: Path) -> None:
    """`/echo_greet world` — Telegram's spelling, its bot commands being letters, digits and underscores — is
    the same prompt as `/echo:greet world`: from the chat it is a command, not a prompt, and what it fetches
    carries the mark; typed at the terminal it runs too (the completion there offers the colon form alone)."""
    from conftest import PromptMCP

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("hello from the phone")]))
    mcp = rt.mcp = PromptMCP()
    await _from_the_chat(rt, tmp_path, "/echo_greet world").run()
    assert [m.text for m in rt.loop.messages if m.role is Role.USER] == ["[from telegram] Say hello to world!"]
    assert mcp.asked == [("echo", "greet", {"name": "world"})]
    rt = build_runtime(
        Config(), tmp_path, provider=FakeProvider([Say("hello from the terminal")])
    )  # its own: the first REPL's exit closed that one
    mcp = rt.mcp = PromptMCP()
    repl = ScriptedRepl(Config(), tmp_path, script=["/echo_greet metro punctuation=?", ""], runtime=rt, out=io.StringIO(), history=None)
    await repl.run()
    assert [m.text for m in rt.loop.messages if m.role is Role.USER] == ["Say hello to metro?"]
    assert mcp.asked == [("echo", "greet", {"name": "metro", "punctuation": "?"})]


async def test_an_mcp_prompt_from_the_chat_is_fetched_and_its_prompt_carries_the_mark(tmp_path: Path) -> None:
    """`/echo:greet world` sent from the chat is a command, not a prompt: the typed line never reaches the
    model — an unknown `/name` from the chat used to be marked and sent as the prompt itself — what it
    fetches does, and that prompt carries the Telegram mark as a prompt from the chat does."""
    from conftest import PromptMCP

    fake = FakeProvider([Say("hello from the phone")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    mcp = rt.mcp = PromptMCP()
    repl = _from_the_chat(rt, tmp_path, "/echo:greet world")
    await repl.run()
    (user,) = [m for m in rt.loop.messages if m.role is Role.USER]
    assert user.text == "[from telegram] Say hello to world!" and rt.loop.turn == 1
    assert mcp.asked == [("echo", "greet", {"name": "world"})]


async def test_a_resolved_line_s_fetch_is_the_turn_task_s_and_its_text_is_never_dispatched_again(tmp_path: Path) -> None:
    """Enter on `/server:prompt` returns at once: the fetch runs in the turn task, as a turn does, so the
    prompt is not held for a slow server and Ctrl-C cancels it there, nothing reaching the loop. What comes
    back goes to the turn as it is — a fetched text starting with `!` is the model's to read, never a shell
    command (the first cut handed it back through the dispatch, as a typed line)."""
    from conftest import PromptMCP, driver

    from metro.mcp_client import PromptReply

    class Slow(PromptMCP):
        def __init__(self) -> None:
            super().__init__(PromptReply(text="!print never-run\n/usage"))
            self.gate = asyncio.Event()

        async def get_prompt(self, server: str, name: str, arguments: dict[str, str]) -> PromptReply:
            await self.gate.wait()
            return await super().get_prompt(server, name, arguments)

    ran: list[str] = []

    async def shell(command: str) -> None:
        ran.append(command)

    for cancelled in (False, True):
        fake = FakeProvider([Say("read, not run")])
        rt = build_runtime(Config(), tmp_path, provider=fake)
        mcp = rt.mcp = Slow()
        out = io.StringIO()
        repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
        repl._shell = shell  # type: ignore[method-assign]
        d = driver(repl)
        assert await d.run_input("/echo:greet world") is False  # back before the fetch ends: the prompt loop is free
        await asyncio.sleep(0.01)
        assert rt.loop.messages == [] and fake.requests == []  # the fetch is under way, in the turn task
        if cancelled:
            d.cancel()
            await d.wait_idle()
            assert rt.loop.messages == [] and "cancelled" in out.getvalue()
        else:
            mcp.gate.set()
            await d.wait_idle()
            (user,) = [m for m in rt.loop.messages if m.role is Role.USER]
            assert user.text == "!print never-run\n/usage" and rt.loop.turn == 1
    assert ran == []  # the fetched text was never a typed line: no shell ran, no command did


async def test_repl_toolbar_follows_the_theme_and_no_status(tmp_path: Path) -> None:
    """The session's style replaces prompt_toolkit's default `reverse`: coloured text on the
    terminal bg by default, an optional theme bg on the toolbar row, segment overrides in the
    fragments; `--no-status` drops the bar. The colour theme's text colour and ground go under the
    whole prompt block (the base rule), the toolbar row included when `[status] bg` is unset."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    theme = StatusTheme(bg="#123456", styles={"green": "#0f0"})
    repl = ScriptedRepl(
        replace(Config(), status=theme),
        tmp_path,
        script=[],
        runtime=rt,
        out=io.StringIO(),
        history=None,
    )
    assert repl.pt.bottom_toolbar()[0] == ("#0f0 bold", "✻ ")  # the override keeps the arrow's bold
    attrs = repl.pt.app.style.get_attrs_for_style_str("class:bottom-toolbar")
    assert attrs.bgcolor == "123456" and attrs.reverse is False
    plain = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    attrs = plain.pt.app.style.get_attrs_for_style_str("class:bottom-toolbar")
    assert attrs.bgcolor == "272822" and attrs.reverse is False  # monokai's ground, [status] bg unset
    attrs = plain.pt.app.style.get_attrs_for_style_str("")  # the base rule: text and ground under everything
    assert attrs.color == MONOKAI.fg[1:] and attrs.bgcolor == MONOKAI.bg[1:]  # prompt_toolkit's attrs: the hex without its #
    hidden = ScriptedRepl(
        replace(Config(), no_status=True),
        tmp_path,
        script=[],
        runtime=rt,
        out=io.StringIO(),
        history=None,
    )
    assert hidden.pt.bottom_toolbar is None


async def test_repl_yolo_banner_and_commands(tmp_path: Path) -> None:
    from dataclasses import replace

    fake = FakeProvider([Say("ok")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(
        cfg,
        tmp_path,
        script=["/permissions", "/model", "/model glm-x", "/model", "/compact", "hi", "/usage"],
        runtime=rt,
        out=out,
        history=None,
    )
    await repl.run()
    text = out.getvalue()
    assert "yolo mode" in text
    assert "mode yolo" in text
    assert "model: glm-5.4" in text and "model set to glm-x" in text and "model: glm-x" in text
    assert "nothing to compact yet" in text
    assert "turns 1" in text and "in 150" in text


async def test_repl_clear_starts_a_new_session(tmp_path: Path) -> None:
    fake = FakeProvider([Say("one"), Say("two")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["hi", "/usage", "/clear", "/usage"],
        runtime=rt,
        out=out,
        history=None,
    )
    # after /clear the runtime is rebuilt with a real provider; stub the rebuild to keep the fake
    import metro.repl as repl_mod

    async def no_close(self):
        return None

    orig_build = repl_mod.build_runtime
    repl_mod.build_runtime = lambda cfg, cwd, on_activity=None, **kw: build_runtime(
        cfg, cwd, provider=FakeProvider([Say("two")]), on_activity=on_activity
    )  # type: ignore[assignment]
    try:
        rt.provider.__class__.close = no_close  # type: ignore[method-assign]
        await repl.run()
    finally:
        repl_mod.build_runtime = orig_build  # type: ignore[assignment]
    text = out.getvalue()
    assert "started a new session" in text
    assert text.count("turns 0") == 1 and "turns 1" in text


def test_exit_via_command(tmp_path: Path) -> None:
    assert parse_slash("/exit") is not None and parse_slash("/quit") is not None


async def test_exit_line_says_how_to_resume_and_the_apps_wait_like_vim(tmp_path: Path) -> None:
    """The last line of a REPL run names the session and the two ways back (`--resume <id>`,
    `--session` for the latest here); the prompt's and the viewer's apps get Vim's short timers."""
    from unittest import mock

    from metro.layout import KEY_FLUSH_TIMEOUT, KEY_PREFIX_TIMEOUT

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("ok")]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["hi", "/usage"], runtime=rt, out=out, history=None)
    code = await repl.run()
    text = out.getvalue()
    last = text.rstrip().split("\n")[-1]
    sid = rt.session.id
    assert code == 0 and last == f"resume: metro --resume {sid}  ·  the latest here: metro --resume  ·  all of them: metro sessions"
    assert "turns 1" in text  # the command ran after the turn
    assert (repl.pt.app.timeoutlen, repl.pt.app.ttimeoutlen) == (KEY_PREFIX_TIMEOUT, KEY_FLUSH_TIMEOUT)
    from prompt_toolkit.application import Application

    from metro.viewer import show_transcript

    seen: list[Application[None]] = []

    async def run_async(app: Application[None]) -> None:  # the real app, built and not run
        seen.append(app)

    with mock.patch.object(Application, "run_async", run_async):
        await show_transcript([], theme=None)
    assert (seen[0].timeoutlen, seen[0].ttimeoutlen) == (KEY_PREFIX_TIMEOUT, KEY_FLUSH_TIMEOUT)


async def test_a_repl_that_recorded_nothing_saves_no_session(tmp_path: Path) -> None:
    """No turn, no saved context: the session file is never created — not by `/usage`, by
    `/clear` (its `session_end` record included) or on exit — `/sessions` does not list it, and
    the exit line names no way back, there being nothing to resume. The first turn creates it,
    the `session_start` header first."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("ok")]))
    first = rt.session
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/usage", "/clear", "/sessions", "hi"], runtime=rt, out=out, history=None)
    import metro.repl as repl_mod

    orig_build = repl_mod.build_runtime
    repl_mod.build_runtime = lambda cfg, cwd, on_activity=None, **kw: build_runtime(  # type: ignore[assignment]
        cfg, cwd, provider=FakeProvider([Say("ok")]), on_activity=on_activity
    )
    try:
        assert await repl.run() == 0
    finally:
        repl_mod.build_runtime = orig_build  # type: ignore[assignment]
    text = out.getvalue()
    assert "turns 0" in text and "started a new session" in text and "no sessions for this directory" in text
    assert not first.path.exists() and not first.started
    assert repl.rt.session.started and [r["type"] for r in read_records(repl.rt.session.path)[:2]] == ["session_start", "turn_start"]
    assert text.count("resume: metro --resume") == 1 and f"resume: metro --resume {repl.rt.session.id}" in text


async def test_sessions_lists_this_directory_and_all_of_them(tmp_path: Path) -> None:
    """`/sessions`: this directory's sessions, the id `/resume` takes, the first prompt; `/sessions
    all`: every directory's, each with its directory (`~` for home). A session started elsewhere
    is not in the bare list; the REPL's own is, once a turn saved it."""
    from metro.session import SessionStore

    elsewhere = SessionStore.create(cwd=tmp_path / "elsewhere", model="fake", provider="fake", system_prompt="s")
    elsewhere.append("turn_start", turn=1)
    elsewhere.close()
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("ok")]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["hi", "/sessions", "/sessions all", "/sessions x"], runtime=rt, out=out, history=None)
    await repl.run()
    rows = [ln for ln in out.getvalue().split("\n") if " turns · " in ln]
    bare, every = rows[:1], rows[1:]  # this directory's one session; then both, newest first
    assert bare[0].startswith(rt.session.id) and "terminal · 1 turns" in bare[0] and "elsewhere" not in bare[0]
    assert [r.split(" · ")[0] for r in every] == [rt.session.id, elsewhere.id]  # created second, listed second
    assert f" · {tmp_path} · " in every[0] and f" · {tmp_path / 'elsewhere'} · " in every[1]  # the directory after the id
    assert "usage: /sessions [all]" in out.getvalue()


async def test_the_repl_starts_on_a_fresh_page_unless_told_not_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The REPL's first bytes clear the terminal (the shell's page into the scrollback); a
    non-terminal output stream is never cleared; `[repl] clear_screen = false` / `--no-clear` keep it."""

    monkeypatch.setattr("metro.render.terminal_size", lambda: (80, 3))
    opener = "\x1b[3;1H"  # the cursor to the bottom row; the grounded newlines are the render test's to spell out
    for cfg, cleared in ((Config(), True), (replace(Config(), clear_screen=False), False)):
        rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
        out = Tty()
        await ScriptedRepl(cfg, tmp_path, script=["/exit"], runtime=rt, out=out, history=None).run()
        assert out.getvalue().startswith(opener) is cleared
    pipe = io.StringIO()  # a terminal only: with clearing on, a pipe still keeps its bytes
    rt_pipe = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    await ScriptedRepl(Config(), tmp_path, script=["/exit"], runtime=rt_pipe, out=pipe, history=None).run()
    assert not pipe.getvalue().startswith(opener) and pipe.getvalue().startswith("metro ")


_ = pytest


def test_help_lists_every_command() -> None:
    """One table drives /help, the popup and the dispatch: every command has its help line (the
    popup would break without one) and its handler (checked at import too)."""
    from metro.commands import COMMAND_HELP, COMMANDS, help_text
    from metro.repl import _HANDLERS

    assert set(COMMAND_HELP) == set(COMMANDS) == set(_HANDLERS)
    text = help_text()
    for name in COMMANDS:
        assert f"/{name}" in text, name
    assert "/<skill-name> args" in text and "/skill args" not in text


async def test_clear_and_resume_swap_the_runtime_completely(tmp_path: Path) -> None:
    """Regression: /clear and /resume used to close only the provider — MCP servers leaked and
    the new runtime's MCP was never connected; the model kept the old session's numbers."""
    from conftest import Say

    import metro.repl as repl_mod

    fake = FakeProvider([Say("one")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    old_mcp = FakeMCP()
    rt.mcp = old_mcp
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["hi", "/usage", "/clear", "/mcp", "/usage", "/retry", ""],
        runtime=rt,
        out=out,
        history=None,
    )
    repl._prompt = ScriptedRepl._prompt.__get__(repl)  # keep the scripted exit
    built: list = []

    def fake_build(cfg, cwd, on_activity=None, **kw):
        new = build_runtime(cfg, cwd, provider=FakeProvider([Say("two")]), on_activity=on_activity)
        new.mcp = FakeMCP()
        built.append(new)
        return new

    real_build = repl_mod.build_runtime
    repl_mod.build_runtime = fake_build
    try:
        await repl.run()
    finally:
        repl_mod.build_runtime = real_build
    new = built[0]
    assert old_mcp.closes == 1 and new.mcp.connects == 1  # old closed, new connected
    text = out.getvalue()
    assert "MCP is disabled" not in text
    assert text.count("turns 0") == 1 and "turns 1" in text
    assert "nothing to retry" in text  # last_prompt reset by /clear
    assert repl.model.tokens_in == 0 and repl.model.cost_usd == 0.0


async def test_resume_resets_model_and_closes_old_runtime(tmp_path: Path) -> None:
    from conftest import driver

    first = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=first, out=out, history=None)  # never run(): the swap ends it
    old_mcp = FakeMCP()
    repl.rt.mcp = old_mcp
    repl.model.tokens_out = 999
    repl.model.cost_usd = 5.0
    repl.model.ctx_used = 12345
    repl.last_prompt = "hi"
    second = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("two")]))
    second.mcp = FakeMCP()
    second.loop.messages = list(first.loop.messages)
    await driver(repl).rebuild(second)
    assert old_mcp.closes == 1 and second.mcp.connects == 1
    assert repl.model.tokens_out == 0 and repl.model.cost_usd == 0.0 and repl.last_prompt is None


async def test_a_keyboard_is_posted_under_the_session_the_inbox_polls_with(tmp_path: Path, monkeypatch) -> None:
    """A `/clear`, `/new` or `/resume` swaps the runtime under the inbox (`_swap`) — and the inbox goes on
    polling under the id it was built with. So a keyboard is posted under that id: under the new session's,
    the daemon routes the taps to a session nothing polls and sweeps each at once ("No metro instance took a
    button press", 2026-12-08: dead buttons from a `/clear` until a restart, while plain messages — the
    chat's default, the old id — kept arriving)."""
    from conftest import driver

    class MCP(FakeMCP):
        """A manager with a telegram server: every call recorded, a poll answered with nothing."""

        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            self.calls.append((name, args))
            return ToolOutput("[]")

    first = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    first.mcp = MCP()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=first, out=io.StringIO(), history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=MCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    monkeypatch.setattr("metro.repl.telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    repl.exiting = True  # the inbox is built, its loop never started: nothing polls a daemon that is not there
    repl._start_inbox()
    polled = repl.telegram.session
    assert polled == first.session.id
    second = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    second.mcp = MCP()
    await driver(repl).rebuild(second)  # as /clear does
    assert repl.rt.session.id != polled and repl.telegram.session == polled  # the inbox kept its key
    await repl._answer_to_chat("done", None)
    send = next(a for n, a in second.mcp.calls if n == "send_telegram")
    assert send["session"] == polled  # the daemon's key: what a reply — and a tap — is routed by


async def test_a_restart_carries_the_inbox_s_key_and_the_successor_polls_under_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon routes a chat's plain messages by its default — the first live session, never displaced while
    it counts that one live (600 s idle). The key is the inbox's, and after a `/clear` it is not the session a
    restart resumes: so the successor polled under a new key, the dead one stayed the default until the daemon
    aged it out, and the chat's messages meanwhile were swept — 2026-12-18, "Continue" eight minutes after a
    restart that followed a `/clear`: "No metro instance took …" with two instances running. The key goes
    along through the carry — only when it is not the session resumed; a session that recorded nothing has
    none to resume, and its successor keeps the key."""
    from conftest import driver

    import metro.repl as repl_mod
    from metro.restart import RESTART_TG_SESSION_ENV

    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(os, "execve", lambda p, a, e: calls.append((p, list(a), dict(e))))
    monkeypatch.setattr(sys, "argv", ["metro", "--no-mcp"])
    monkeypatch.setattr(repl_mod, "startable", lambda root: None)
    monkeypatch.setattr("metro.repl.telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    cfg = replace(Config(), no_hooks=True)

    async def with_inbox(rt: Any = None) -> ScriptedRepl:
        """A REPL with its inbox built — over `rt`, or a runtime whose session recorded nothing."""
        rt = rt or build_runtime(cfg, tmp_path, provider=FakeProvider([Say("one")]))
        rt.mcp = FakeMCP()
        repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
        repl.inbox_bus_factory = lambda: SimpleNamespace(manager=FakeMCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
        repl.exiting = True  # the inbox is built, its loop never started: nothing polls a daemon that is not there
        repl._start_inbox()
        return repl

    async def started_runtime(word: str) -> Any:
        rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say(word)]))
        await collect(rt.loop, "go")
        return rt

    plain = await with_inbox(await started_runtime("one"))
    await plain._restart("test")
    assert RESTART_TG_SESSION_ENV not in calls[0][2]  # the key is the session resumed: nothing to carry
    fresh = await with_inbox()  # a session that recorded nothing: a restart resumes none of it
    await fresh._restart("test")
    assert calls[1][2][RESTART_TG_SESSION_ENV] == fresh.telegram.session  # …so the successor keeps the key

    cleared = await with_inbox(await started_runtime("two"))
    key = cleared.telegram.session
    second = await started_runtime("three")
    await driver(cleared).rebuild(second)  # as /clear does
    assert second.session.id != key
    await cleared._restart("test")
    env = calls[2][2]
    assert env[RESTART_TG_SESSION_ENV] == key  # not the session resumed: carried
    for name, value in env.items():  # the successor finds the carry in its environment
        if name.startswith("METRO_RESTART"):
            monkeypatch.setenv(name, value)
    successor = await with_inbox()
    assert successor.telegram.session == key != successor.rt.session.id  # polls under the carried key: the default is polled again
    assert RESTART_TG_SESSION_ENV not in os.environ


async def test_trust_loads_the_project_s_config_into_the_same_session(tmp_path: Path) -> None:
    """Untrusted, the project's settings hooks and its declared check are not loaded and a note says so.
    `/trust` writes the marker under metro's home and loads them into the running session — the same
    runtime, transcript and context (it swapped in a new session until 2026-12-08, and the conversation
    left the screen; the user: "trust command should not clear the session"): the hooks live on the loop,
    the note gone, the prompt and the Bash tool name the check; a second `/trust` has nothing to do."""
    from metro.config import cwd_trusted
    from metro.tools.bash import Bash

    (tmp_path / ".metro").mkdir()
    (tmp_path / ".metro" / "settings.json").write_text('{"check": "make fast", "hooks": {"Stop": [{"hooks": [{"command": "true"}]}]}}')
    rt = build_runtime(Config(no_mcp=True), tmp_path, provider=FakeProvider([Say("kept in the transcript")]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(no_mcp=True), tmp_path, script=["hello", "/trust", "/trust", ""], runtime=rt, out=out, history=None)
    session_id = rt.session.id
    assert not rt.hooks.has("Stop") and any("not trusted" in n for n in rt.hook_notes)
    assert "- Check:" not in rt.loop.system
    await repl.run()
    text = out.getvalue()
    assert cwd_trusted(tmp_path) and repl.rt is rt and repl.rt.trusted and repl.rt.session.id == session_id
    assert rt.hooks.has("Stop") and rt.loop.hooks is rt.hooks and rt.hook_notes == []
    bash = rt.loop.tools.get("Bash")
    assert "- Check: this project's check is `make fast`" in rt.loop.system
    assert isinstance(bash, Bash) and bash.check == "make fast"
    said = [m.content[0].text if isinstance(m.content[0], TextBlock) else "" for m in rt.loop.messages]
    assert [(m.role, t) for m, t in zip(rt.loop.messages, said, strict=True)] == [
        (Role.USER, "hello"),
        (Role.ASSISTANT, "kept in the transcript"),
    ]  # the transcript as the turn left it: no new session, nothing filed under another
    assert text.count("live in this session") == 1 and "hooks: loaded" in text and "check: make fast" in text
    assert text.count("already trusted") == 1
    ends = [r["reason"] for r in read_records(rt.session.path) if r["type"] == "session_end"]
    assert ends == ["exit"]  # no session was ended to load the config


async def test_untrust_takes_the_project_s_config_out_of_the_same_session(tmp_path: Path) -> None:
    """`/untrust`, `/trust`'s opposite and in place too: the marker gone, and the hooks, the check and the
    `[sandbox]` table it allowed leave this session — the same runtime, transcript and id. A session that never
    loaded them only loses the marker; `/trust` loads it all again afterwards."""
    from metro.config import cwd_trusted, project_sandbox
    from metro.tools.bash import Bash

    (tmp_path / ".metro").mkdir()
    (tmp_path / ".metro" / "settings.json").write_text(
        '{"check": "make fast", "sandbox": {"network": true}, "hooks": {"Stop": [{"hooks": [{"command": "true"}]}]}}'
    )
    rt = build_runtime(Config(no_mcp=True), tmp_path, provider=FakeProvider([Say("kept in the transcript")]))
    out = io.StringIO()
    script = ["hello", "/untrust", "/trust", "/untrust", "/untrust", ""]  # a turn first: the transcript must survive the three
    repl = ScriptedRepl(Config(no_mcp=True), tmp_path, script=script, runtime=rt, out=out, history=None)
    session_id = rt.session.id
    bash = rt.loop.tools.get("Bash")
    assert isinstance(bash, Bash)  # the suite's world has no sandbox (`METRO_NO_SANDBOX`): the table is read below where trust decides it
    before = (bash.check, rt.loop.system)
    await repl.run()
    text = out.getvalue()
    assert repl.rt is rt and rt.session.id == session_id and not rt.trusted and not cwd_trusted(tmp_path)
    assert not rt.hooks.has("Stop") and rt.loop.hooks is rt.hooks
    assert (bash.check, rt.loop.system) == before  # as the session began
    assert project_sandbox(rt.cfg, tmp_path, trusted=True) == {"network": True}  # what trust puts on the Bash tool…
    assert (
        project_sandbox(rt.cfg, tmp_path, trusted=rt.trusted) == {}
    )  # …and what `/untrust` took off it: the table follows the session's trust
    assert text.count("not trusted: ") == 2  # never trusted, and trusted no more
    assert text.count("left this session") == 1 and "hooks: not loaded, the directory is not trusted" in text and "check: none" in text
    assert text.count("live in this session") == 1
    assert [m.role for m in rt.loop.messages] == [Role.USER, Role.ASSISTANT]  # the transcript as the turn left it


@pytest.mark.slow
async def test_trust_connects_the_project_s_mcp_servers_into_the_same_session(tmp_path: Path) -> None:
    """The servers of `<cwd>/.mcp.json` are trust's to start: untrusted they are skipped with a note, and
    `/trust` connects them in the running session — every server reconnected as `/mcp reload` does, the
    tools registered on the same runtime. `/untrust` reconnects without them: the tools are gone, the note back."""
    from metro.config import cwd_trusted

    fixture = Path(__file__).parent / "fixtures" / "servers" / "echo_mcp_server.py"
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"echo": {"command": sys.executable, "args": [str(fixture)]}}}))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/trust", "/untrust", ""], out=out, history=None)
    rt = repl.rt
    assert rt.loop.tools.get("mcp__echo__echo") is None and any("not trusted" in n for n in rt.mcp_notes)
    await repl.run()
    text = out.getvalue()
    assert repl.rt is rt and not rt.trusted and not cwd_trusted(tmp_path)
    assert rt.loop.tools.get("mcp__echo__echo") is None  # `/untrust` reconnected without the project's server
    assert "live in this session" in text and text.count("left this session") == 1
    assert "skipped, the directory is not trusted" in text.split("left in this session" if False else "left this session", 1)[1]


def test_popups_exclude_each_other(tmp_path: Path) -> None:
    """One popup at a time, written in one place: opening the slider closes the menu and the other way
    round; the Repl's `effort_pick` / `agents_pick` are the same state."""
    from metro.repl import Popups

    popups = Popups()
    assert popups.none_open
    popups.open_agents(2)
    popups.open_effort(1)
    assert (popups.effort, popups.agents, popups.none_open) == (1, None, False)
    popups.open_agents()
    assert (popups.effort, popups.agents) == (None, 0)
    popups.agents = None
    assert popups.none_open
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], out=out, history=None)
    repl.effort_pick = 2  # what the slider test does to prove a binding's filter: the pick is the popup's state
    assert repl.popups.effort == 2 and not repl.popups.none_open
    # the three names are one state (2026-12-09): a write through any of them is the one popup's
    popups.open_btw()
    assert popups.btw and popups.effort is None and popups.agents is None and not popups.none_open
    popups.effort = None  # closing what is not open closes nothing
    assert popups.btw
    popups.effort = 3
    assert not popups.btw and popups.effort == 3
    popups.btw = True
    assert popups.effort is None and popups.btw
    popups.btw = False
    assert popups.none_open


async def test_compact_is_cancel_safe_and_refreshes_ctx(tmp_path: Path) -> None:
    from conftest import Say

    fake = FakeProvider([Say("x")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/compact", ""], runtime=rt, out=out, history=None)
    for i in range(3):
        rt.loop.messages.append(user_message(f"q{i}"))
        rt.loop.messages.append(
            Message(
                role=Role.ASSISTANT,
                content=[TextBlock(f"a{i}")],
                usage=Usage(input_tokens=500, output_tokens=10),
            )
        )
    rt.loop.context_used = 1500
    repl.model.ctx_used = 1500
    await repl.run()
    assert "compacted" in out.getvalue()
    assert repl.model.ctx_used == rt.loop.context_used != 1500


async def test_a_compaction_asked_from_the_chat_reports_back_there(tmp_path: Path) -> None:
    """`/compact` taken from Telegram ran in the terminal alone: the chat saw `typing`, then nothing, and
    "did /compact run?" was answered from the session record (2026-12-07; the user: "compacting success
    report should be duplicated to tg, if request originated there"). The report is the row the terminal
    keeps — one builder, `status.compacted_row`. Typed, nothing is sent; a failure goes back as a turn's
    does (`✗ …`), and so does "nothing to compact yet"."""
    from metro.types import CompactionStarted, ToolOutput

    class TelegramMCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            self.calls.append((name, args))
            return ToolOutput("ok")

    class Boom:
        """A compactor whose summary request fails outright."""

        def split_index(self, messages: list[Message]) -> int:
            return 2

        async def compact(self, loop: Any, *, focus: str = "") -> Any:
            yield CompactionStarted()
            raise RuntimeError("boom")

    async def compact(origin: str, *, filled: bool = True, compactor: Any = None) -> tuple[Any, str, list[dict]]:
        rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("x")]))
        mcp = TelegramMCP()
        rt.mcp = mcp  # type: ignore[assignment]
        if compactor is not None:
            rt.loop.compactor = compactor  # type: ignore[assignment]
        out = io.StringIO()
        repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
        for i in range(3 if filled else 0):
            rt.loop.messages.append(user_message(f"q{i}"))
            rt.loop.messages.append(
                Message(
                    role=Role.ASSISTANT,
                    content=[TextBlock(f"a{i}")],
                    usage=Usage(input_tokens=500, output_tokens=10),
                )
            )
        rt.loop.context_used = 1500
        repl.turn_origin = origin
        await driver(repl).run_input("/compact")
        await driver(repl).wait_idle()
        return rt, out.getvalue(), [a for n, a in mcp.calls if n == "send_telegram"]

    rt, said, sent = await compact("telegram")
    (message,) = sent  # one message: the row the terminal keeps, to this session's chat
    assert message["session"] == rt.session.id and message["text"] in said
    assert re.fullmatch(r"⚙ compacted 1\.5k → [\d.kM]+ tokens", message["text"])
    _, said, sent = await compact("terminal")
    assert "⚙ compacted" in said and sent == []  # typed: the terminal's row is the report
    _, said, sent = await compact("telegram", filled=False)
    assert "nothing to compact yet" in said and [m["text"] for m in sent] == ["nothing to compact yet"]
    _, said, sent = await compact("telegram", compactor=Boom())
    assert "compaction failed: boom" in said and [m["text"] for m in sent] == ["✗ compaction failed: boom"]


async def test_permission_ask_is_answered_at_the_live_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The prompt stays up during the turn; a pending ask is resolved by the y/n/a keys."""
    from conftest import Call

    tool = FakeTool("Write", output="Wrote")
    fake = FakeProvider([Call("Write", {"text": "x"}), Say("done")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.loop.tools.add(tool)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    repl = ScriptedRepl(Config(), tmp_path, script=["go", ""], runtime=rt, out=out, history=None)
    seen: list[object] = []

    async def answerer() -> None:
        async with asyncio.timeout(5):
            while repl.pending is None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        seen.append(repl.pending.call.name)
        seen.append(str(repl._prompt_message()))  # the question is a layout row above the input
        repl._answer("y")

    async def run() -> int:
        task = asyncio.create_task(answerer())
        try:
            return await repl.run()
        finally:
            task.cancel()

    assert await run() == 0
    assert seen[0] == "Write" and "Allow? [y]es [n]o [a]lways this session · a no may say why" in seen[1]  # type: ignore[operator]
    tool_calls = tool.calls
    assert tool_calls == [{"text": "x"}]
    text = out.getvalue()
    assert "Allow?" not in text  # never a printed line — it lives in the layout while pending
    assert "no terminal to ask" not in text and "done" in text


async def test_ctrl_c_binding_cancels_a_running_turn(tmp_path: Path) -> None:
    from conftest import Call

    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("never")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["go", ""], runtime=rt, out=out, history=None)
    repl._start_turn("go")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl._cancel()  # what the c-c binding does
    await repl._wait_idle()
    assert "cancelled" in out.getvalue() and "never" not in out.getvalue()
    assert rt.loop.messages[-1].tool_results()[0].is_error


async def test_input_during_a_turn_is_queued(tmp_path: Path) -> None:
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("first"), Say("second")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl.queue.append("two")  # Enter while the turn runs
    gate.set()
    await repl._wait_idle()
    assert "first" in out.getvalue() and "second" in out.getvalue() and rt.loop.turn == 2


async def test_queued_inputs_get_their_row_at_once_and_their_echo_when_dispatched(tmp_path: Path) -> None:
    """Enter mid-turn: no `> ` line yet (the drain echoes each item as it runs it, so the transcript shows a
    command's run once) — but a dim `(queued #n: … — waits for the turn)` row at once, or Enter gave no sign
    the command was taken (the user, 2026-12-18; silent until then, the toolbar's count the only word)."""
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("first"), Say("second"), Say("third")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl._enqueue("/usage")
    repl._enqueue("two")
    assert repl.model.queued == 2 and "> " not in out.getvalue()  # the call line, no echo yet
    assert "(queued #1: /usage — waits for the turn)" in out.getvalue() and "(queued #2: two — waits for the turn)" in out.getvalue()
    gate.set()
    await repl._wait_idle()
    text = out.getvalue()
    order = [text.index(s) for s in ("(queued #1", "first", "> /usage", "turns 1 · in", "> two", "second")]
    assert order == sorted(order)  # the rows at Enter, the echoes when run


async def test_queued_command_runs_as_a_command_not_a_prompt(tmp_path: Path) -> None:
    """A slash command typed during a turn executes after it; the model never sees it as text."""
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("first"), Say("second")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl.queue.extend(["/usage", "two"])  # Enter twice while the turn runs
    gate.set()
    await repl._wait_idle()
    text = out.getvalue()
    assert "turns 1 · in" in text  # /usage ran between the two turns, as a command
    assert "first" in text and "second" in text and rt.loop.turn == 2
    assert len(fake.requests) == 3 and not repl.queue and repl.model.queued == 0  # 2 + 1


async def test_bang_typed_during_a_turn_queues_then_runs_and_asks_the_model(tmp_path: Path) -> None:
    """`! command` typed while a turn runs waits behind it like a command — never injected as a
    prompt — is echoed when the drain runs it, runs in the shell, and its output is a turn."""
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("first"), Say("read it")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("! echo late")  # Enter while the tool is blocked
    gate.set()
    await repl._wait_idle()
    text = out.getvalue()
    assert text.index("(queued #1: ! echo late") < text.index("first")  # said at Enter, while the tool was blocked
    assert text.index("first") < text.index("> ! echo late") < text.index("⎿ late") < text.index("read it")
    assert len(fake.requests) == 3 and rt.loop.turn == 2  # the call, the answer, the shell's turn
    assert fake.requests[2]["messages"][-1].text.startswith("The user ran `! echo late` in the shell")


async def test_queue_command_lists_and_clears(tmp_path: Path) -> None:
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["/queue list", "/queue clear", "/queue"],  # `list` is the numbered rows; the bare form is the picker (test_queue.py)
        runtime=rt,
        out=out,
        history=None,
    )
    repl.queue.extend(["first prompt", "/usage"])
    repl.model.queued = 2
    assert await repl.run() == 0
    text = out.getvalue()
    assert "1. first prompt" in text and "2. /usage" in text
    assert "queue cleared (2 dropped)" in text and "queue is empty" in text
    assert not repl.queue and repl.model.queued == 0 and repl.queue_pick is None


async def test_bottom_prompt_pins_the_input_above_the_toolbar_outlined_by_rules(
    tmp_path: Path,
) -> None:
    """Filler rows on top; then rule / input / rule / toolbar — the prompt sits at the bottom."""
    from prompt_toolkit.layout import ConditionalContainer, FloatContainer, HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        repl = Repl(replace(Config(), scroll="terminal"), tmp_path, runtime=rt, out=io.StringIO(), history=None)
        layout = repl.pt.app.layout
        assert layout.current_window.dont_extend_height()  # the input takes only its own rows
        filler, block = layout.container.children
        assert isinstance(layout.container, HSplit)
        assert isinstance(filler, Window)  # the spare rows above the block
        # two popups float over the block, anchored to its bottom rows: the effort slider and the
        # sub-agent menu (both cover the input); the completion list is a row of the block above
        # the input instead
        assert (
            isinstance(block, FloatContainer) and len(block.floats) == 6
        )  # the effort slider, the sub-agents menu, the /btw box, the queue picker, the rewind picker (N5), the session picker (H12)
        assert all(f.bottom == 0 and f.left == 0 and f.right == 0 for f in block.floats)
        inner = block.content
        assert isinstance(inner, ConditionalContainer)  # hidden until the rows below are known
        reserve, *own = inner.content.children  # the block's first child: the rows it keeps for an open float
        assert isinstance(reserve, Window) and reserve.preferred_height(80, 24).max == 0  # nothing open: none
        main = next(c for c in own if isinstance(c, ConditionalContainer))  # by kind, not by index
        lower_rule, *toolbars = [c for c in own if c is not main]
        rows = main.alternative_content.content.children  # prompt rows, popup, rule, input, search
        assert isinstance(rows[1], ConditionalContainer) and rows[1] is repl.pt.menu
        assert isinstance(rows[2], Window) and rows[2].char == "─"  # hugs the input row
        assert isinstance(lower_rule, Window) and lower_rule.char == "─"
        # the lower rule carries vim's mode words over its fill: the control is the Repl's callable
        assert isinstance(lower_rule.content, FormattedTextControl) and lower_rule.content.text == repl._showmode
        dim = repl.theme.pt_style("dim")
        assert rows[2].style == lower_rule.style == dim and toolbars
        # prompt_toolkit's own completion menus (at the cursor, two rows of room here) are gone;
        # only its right-prompt float, which nothing uses, is left in the input container
        from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu

        menus = (CompletionsMenu, MultiColumnCompletionsMenu)
        assert not any(isinstance(f.content, menus) for f in main.alternative_content.floats)
        assert len(main.alternative_content.floats) == 1
    finally:
        await rt.aclose()


async def test_closed_terminal_at_the_prompt_exits_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """EOF/Ctrl-D on the main prompt exits the REPL instead of a traceback."""
    from metro.repl import _ExitSignal

    async def boom(self: object, **kw: object) -> str:
        raise EOFError

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(PromptSession, "prompt_async", boom)
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("x")]))
    repl = ScriptedRepl(Config(), tmp_path, script=["unused"], runtime=rt, out=io.StringIO(), history=None)
    with pytest.raises(_ExitSignal):
        await Repl._prompt(repl)  # the scripted subclass overrides _prompt


async def test_prompt_patches_stdout_raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: patch_stdout() defaults to raw=False, whose Vt100_Output.write replaces every
    ESC with '?', so the REPL printed its own ANSI as `?[2m…?[0m`."""
    import metro.repl as repl_mod
    from metro.repl import _ExitSignal

    seen: list[bool] = []
    real = repl_mod.patch_stdout

    def spy(*, raw: bool = False):
        seen.append(raw)
        return real(raw=raw)

    async def boom(self: object, **kw: object) -> str:
        raise EOFError

    monkeypatch.setattr(repl_mod, "patch_stdout", spy)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(PromptSession, "prompt_async", boom)
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("x")]))
    try:
        repl = ScriptedRepl(Config(), tmp_path, script=["unused"], runtime=rt, out=io.StringIO(), history=None)
        with pytest.raises(_ExitSignal):
            await Repl._prompt(repl)
    finally:
        await rt.aclose()
    assert seen == [True]


# --- thinking: a running line above the prompt; Ctrl-O expands it -------------------------------


async def test_ctrl_opens_the_transcript_and_keeps_the_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl-O leaves the prompt with a sentinel; the loop shows the transcript and the typed
    draft is restored for the next prompt. The block shows no thinking (2026-12-03): the thought
    is the viewer's alone."""
    import metro.repl as repl_mod
    from metro.repl import _TRANSCRIPT, _TranscriptSignal

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        out = io.StringIO()
        repl = Repl(replace(Config(), scroll="terminal"), tmp_path, runtime=rt, out=out, history=None)
        assert repl._prompt_message() == "› "  # noqa: RUF001 — the prompt glyph, thinking or not: the block shows completed text only
        await repl.printer.handle(ThinkingDelta("first part\n\nsecond part"))
        assert repl._prompt_message() == "› "  # noqa: RUF001
        assert out.getvalue() == ""  # never printed
        assert "second part" in repl.printer.thinking_all  # buffered still: Ctrl-O has it

        async def transcript(self: object, **kw: object) -> object:
            return _TRANSCRIPT  # what the c-o binding makes prompt_async return

        monkeypatch.setattr(PromptSession, "prompt_async", transcript)
        repl.pt.default_buffer.text = "typed before Ctrl-O"
        with pytest.raises(_TranscriptSignal):
            await repl._prompt()
        assert repl._draft == "typed before Ctrl-O"

        shown: list[str] = []

        async def fake_viewer(lines: object, *, title: str = "", theme: object = None, refresh: object = None, **kw: object) -> None:
            shown.append("\n".join(fragment_list_to_text(line) for line in lines))  # type: ignore[arg-type]
            if refresh is not None:  # the sub-agent's viewer has no live refresh
                shown.append("\n".join(fragment_list_to_text(line) for line in refresh()))  # type: ignore[operator]
            repl.printer.message("written behind the viewer")  # held while the viewer is open

        monkeypatch.setattr(repl_mod, "show_transcript", fake_viewer)
        await repl._show_transcript()
        assert "✻ first part" in shown[0] and "second part" in shown[0]  # the live thinking
        assert shown[1] == shown[0]  # the refresh hands the lines as they are, for the live view
        assert out.getvalue() == "written behind the viewer\n"  # released after the viewer, never on it

        seen: dict[str, object] = {}

        async def prompt(self: object, **kw: object) -> str:
            seen.update(kw)
            return "hello"

        monkeypatch.setattr(PromptSession, "prompt_async", prompt)
        assert await repl._prompt() == "hello" and seen["default"] == "typed before Ctrl-O"
        assert repl._draft == ""  # consumed

        # the first `lines()` raises (a broken message, a renderer fault): the Printer is still resumed and
        # the viewer marked closed — `suspend()` sat outside the try, and a row written after was held in
        # `_held` for the rest of the session (a lead of the viewer's architecture sweep, 2026-12-06).
        # And the fault costs the view alone: a note, the prompt returns (A2) — until 2026-12-07 it left
        # the prompt loop uncaught and ended the session
        def broken() -> object:
            raise RuntimeError("the renderer faulted")

        monkeypatch.setattr(repl.viewer, "lines", broken)
        await repl._show_transcript()
        assert "transcript viewer failed: RuntimeError: the renderer faulted" in out.getvalue()
        assert repl.printer._held is None and repl.viewer.open is False
        repl.printer.message("after the fault")
        assert "after the fault" in out.getvalue()  # written at once, not held

        # a sub-agent's transcript: the Printer is held while the viewer is up, and a fault is a note too
        async def broken_viewer(*a: object, **kw: object) -> None:
            raise RuntimeError("the renderer faulted")

        shown.clear()
        monkeypatch.setattr(repl_mod, "show_transcript", fake_viewer)
        repl._agent_history = SimpleNamespace(id="a1", description="d", loop=rt.loop)
        await repl._show_agent_history()
        assert len(shown) == 1 and out.getvalue().endswith("written behind the viewer\n")  # its own rows, no refresh; the Printer held
        monkeypatch.setattr(repl_mod, "show_transcript", broken_viewer)
        repl._agent_history = SimpleNamespace(id="a1", description="d", loop=rt.loop)
        await repl._show_agent_history()
        assert "sub-agent transcript failed: RuntimeError: the renderer faulted" in out.getvalue()
        assert repl.printer._held is None
    finally:
        await rt.aclose()


@pytest.mark.slow  # the viewer's own 0.4 s poll period, three times: the clock is its subject
async def test_a_fault_in_the_viewer_s_live_refresh_is_said_in_its_footer_and_the_poll_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn runs behind the viewer and its rows raise as they are re-read: the poll dies silently no
    more — the footer says the fault, the viewer stays, and the poll goes on (the rows moved on: the
    footer is itself again). Until 2026-12-07 the task died with the fault unseen and the viewer stayed
    open on stale rows (the viewer's sweep, A2)."""
    from metro.viewer import show_transcript

    calls = 0

    def refresh() -> list:
        nonlocal calls
        calls += 1
        if 1 <= calls <= 2:
            raise RuntimeError("the renderer faulted")
        return [[("", "row")]]

    footers: list[str] = []

    async def run_async(self: object, **kw: object) -> None:  # the viewer's app: three polls, the footer read after each
        layout = self.layout  # type: ignore[attr-defined]
        for _ in range(3):
            await asyncio.sleep(0.45)
            window = layout.container.children[-1].content  # the HSplit's last window: the footer
            footers.append(fragment_list_to_text(window.text))
        # return: the viewer's own `finally` cancels the poll, as a q would

    monkeypatch.setattr("metro.viewer.Application.run_async", run_async)
    await show_transcript([[("", "old")]], refresh=refresh)
    assert footers[0].count("live view failed") == 1 and "the renderer faulted" not in footers[0]  # said by its type, once
    assert footers[-1].count("live view failed") == 0  # the rows moved on: the fault is over, the footer is itself again
    assert calls == 3  # the poll went on


async def test_a_rebuilt_repl_keeps_nothing_of_the_old_session_but_the_inbox_s_key(tmp_path: Path, monkeypatch) -> None:
    """The class of the dead buttons (2026-12-08: after a `/clear` a keyboard went out under the new session's
    id while the inbox kept polling under the old one's): whatever a `/clear`, `/new` or `/resume` swaps in,
    nothing that hangs off the Repl names the old session afterwards — but the inbox's routing key, which is
    the process's, held by the inbox and its own connection and nothing else. Read off the object itself: a
    holder added tomorrow is caught (this found the bus on its first run)."""
    from conftest import driver

    class MCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls = []

        async def call(self, server: str, name: str, args: dict) -> object:
            from metro.types import ToolOutput

            self.calls.append((name, args))
            return ToolOutput("[]")

    first = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=first, out=io.StringIO(), history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=MCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    monkeypatch.setattr("metro.repl.telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    repl.exiting = True  # the inbox is built, its loop never started
    repl._start_inbox()
    old = repl.rt.session.id
    second = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    await driver(repl).rebuild(second)
    try:
        new = repl.rt.session.id

        def names_old(value: object) -> bool:
            return value == old or getattr(value, "session", None) == old or getattr(value, "session_id", None) == old

        assert new != old and repl.model.session_id == new and repl.telegram.session == old  # the daemon's key: the process's
        assert [name for name, value in vars(repl).items() if name not in ("telegram", "telegram_bus") and names_old(value)] == []
        # …and what hangs off the runtime, on the runtime's own objects (2026-12-12: `__init__` wired these once,
        # and the swap redid none — the guard above reads the Repl's attributes and cannot see a callback)
        assert second.catalog is None or second.catalog.on_update == repl._models_arrived
        assert second.agents.on_change == repl._agents_changed and second.loop.on_activity == repl._on_activity
        assert second.loop.notice_event is not None  # a notice that lands before the watcher's next look still wakes it
    finally:
        await second.aclose("exit")


async def test_a_notice_under_a_turn_keeps_the_watcher_and_the_next_one_wakes_the_prompt(tmp_path: Path) -> None:
    """The regression of 2026-12-12: the watcher that wakes an idle prompt for a background task's end waited
    on `self._idle`, an attribute the class never had — so the first task that ended under a turn killed it
    (an AttributeError, swallowed: nobody awaited the task), and every later end waited for the next prompt.
    The notice itself rode the turn's tool results; the watcher lives on, and a second notice at idle ends
    the prompt with `_NOTICES`. Driven as a real terminal would: a blocking tool holds the turn, the prompt's
    app is a stand-in whose `exit` records the result."""
    from conftest import driver

    gate = asyncio.Event()
    rt = build_runtime(
        replace(Config(), permission_mode="yolo"), tmp_path, provider=FakeProvider([Call("slow", {"text": "x"}), Say("done")])
    )
    rt.loop.tools.add(FakeTool("slow", block=gate))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl.pt = SimpleNamespace(app=_PromptUp())
    app = repl.pt.app
    repl._watch_notices()
    await asyncio.sleep(0.01)
    watcher = next(iter(repl._tasks))
    try:
        repl._start_turn("go")
        async with asyncio.timeout(5):
            while rt.loop._active_tools == 0:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        rt.loop.notify("under the turn: background ✓ task 1 · exit 0")
        await asyncio.sleep(0.02)
        assert not watcher.done(), "the watcher died on a notice under a turn"
        gate.set()
        await driver(repl).wait_idle()
        await asyncio.sleep(0.02)  # the watcher's look after the turn: it waits on the event again
        assert app.exited.empty()  # the under-turn notice rode the tool results: no prompt was ended for it
        rt.loop.notify("at idle: background ✓ task 2 · exit 0")
        assert await asyncio.wait_for(app.exited.get(), 5) is _NOTICES  # the prompt ends once; its loop prints the row
    finally:
        repl.exiting = True
        repl._stop_tasks()
        await repl._gather_tasks()
        await rt.aclose(reason="test")


async def test_a_notice_after_a_clear_reaches_the_watcher(tmp_path: Path) -> None:
    """The watcher read `self.rt.loop` once, at its start: after a `/clear` the new runtime's notices set an
    event nobody waited on (2026-12-12). Now the loop is read on every look, and `_bind_runtime` gives the
    new one its event."""
    from conftest import driver

    repl = ScriptedRepl(
        Config(), tmp_path, script=[], runtime=build_runtime(Config(), tmp_path, provider=FakeProvider([])), out=io.StringIO(), history=None
    )
    repl.pt = SimpleNamespace(app=_PromptUp())
    app = repl.pt.app
    repl._watch_notices()
    await asyncio.sleep(0.01)
    second = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        await driver(repl).rebuild(second)
        assert repl.rt.loop.notice_event is not None  # `_bind_runtime`: the new loop's own
        repl.rt.loop.notify("after the clear: background ✓ task 2 · exit 0")
        assert await asyncio.wait_for(app.exited.get(), 5) is _NOTICES  # the watcher reads the loop per look
    finally:
        repl.exiting = True
        repl._stop_tasks()
        await repl._gather_tasks()
        await second.aclose(reason="test")


async def test_a_clear_says_the_tasks_it_stopped(tmp_path: Path) -> None:
    """`Runtime.aclose` stops the session's background tasks and keeps their rows for the front-ends — and until
    2026-12-12 no front-end read them: a build running in the background was gone after a `/clear`, unsaid."""
    from conftest import driver

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    await rt.tasks.start_host(["/bin/sh", "-c", "sleep 30"], "sleep 30", cwd=None, env=None)
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    second = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        await driver(repl).rebuild(second)
        assert [line for line in repl.out.getvalue().splitlines() if "stopped task" in line] == ["stopped task 1"]
    finally:
        await second.aclose(reason="test")


async def test_the_exit_cancels_the_tasks_nobody_owns_and_says_the_tasks_it_stopped(tmp_path: Path) -> None:
    """`run()`'s exit stops the tasks nobody owns — until 2026-12-12 the set was never cancelled by the class, and a
    comment said the exit did it — and says the rows of the background tasks the close stopped, which no
    front-end read. `_tasks` holds a real sleeping task; the scripted REPL's exit runs by `repl.run()`.
    """

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("bye")]))
    await rt.tasks.start_host(["/bin/sh", "-c", "sleep 30"], "sleep 30", cwd=None, env=None)
    repl = ScriptedRepl(Config(), tmp_path, script=["hi"], runtime=rt, out=io.StringIO(), history=None)
    stray = asyncio.ensure_future(asyncio.sleep(30))  # one of the set, as a toast or the inbox's handshake is
    repl._tasks.add(stray)
    stray.add_done_callback(repl._tasks.discard)
    await asyncio.wait_for(repl.run(), 20)
    await asyncio.sleep(0)
    assert stray.cancelled() or stray.done()
    assert [line for line in repl.out.getvalue().splitlines() if "stopped task" in line] == ["stopped task 1"]


async def test_a_summary_in_flight_is_filed_under_the_session_the_turn_ran_in(tmp_path: Path) -> None:
    """A `/clear` right after an answer: the recap's request is still out. Its record belongs to the session
    ending — written before `session_end`, never under the next one (2026-12-08: the task wrote through
    `self.rt`, which the swap had already replaced)."""
    gate = asyncio.Event()

    class SlowRecap(FakeProvider):
        async def complete(self, *, model: str, system: str, messages: list, max_tokens: int, on_text: object = None) -> Message:
            if not system.lstrip().startswith("# The recap"):
                return await super().complete(model=model, system=system, messages=messages, max_tokens=max_tokens)
            self.complete_requests.append({"model": model, "system": system, "messages": list(messages)})
            await gate.wait()
            return Message(role=Role.ASSISTANT, content=[TextBlock("Filed: the line.")], stop_reason=StopReason.END_TURN, usage=Usage())

    fake = SlowRecap([Say("done")])
    cfg = replace(Config(), no_hooks=True)
    first = build_runtime(cfg, tmp_path, provider=fake)
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=first, out=io.StringIO(), history=None)
    repl._start_turn("do it")
    await repl._wait_idle()
    assert repl._recap_task is not None and not repl._recap_task.done()  # out: the answer is on screen, its line is not
    second = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    swapping = asyncio.ensure_future(repl._rebuild(second))  # as a queued /clear does
    await asyncio.sleep(0.05)
    assert not swapping.done()  # the swap waits for the line: the session's last record before it ends
    gate.set()
    await swapping
    try:
        kinds = [r["type"] for r in read_records(first.session.path)]
        assert kinds.index("recap") < kinds.index("session_end")
        assert not (second.session.path.exists() and [r for r in read_records(second.session.path) if r["type"] == "recap"])
    finally:
        await second.aclose("exit")


async def test_the_turn_s_kind_rides_the_recap_s_reply_into_a_record(tmp_path: Path) -> None:
    """What the turn was asked to be — the fast model's second line on the recap's reply, one request carrying
    both — is a `turn_kind` record: the kind, the size, where the prompt came from (2026-12-08: until then a
    turn's kind was nowhere in the record, and "the median steps of a small change" had no turn to count)."""
    fake = FakeProvider([Call("nope", {"text": "x"}), Say("Done.")])
    fake.complete_line = 'Bullet green.\n{"kind": "change", "size": "small"}'
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("nope"))
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    repl._start_turn("[from telegram] make the bullet green")
    await repl._wait_idle()
    await asyncio.wait_for(repl._recap_task, 5)
    (kinds,) = [r for r in read_records(rt.session.path) if r["type"] == "turn_kind"]
    assert (kinds["turn"], kinds["kind"], kinds["size"], kinds["origin"]) == (1, "change", "small", "telegram")
    (recap,) = [r for r in read_records(rt.session.path) if r["type"] == "recap"]
    assert recap["recap"] == "Bullet green." and len(fake.complete_requests) == 1  # one request carried both


async def test_the_plan_is_a_row_of_the_block_and_a_status_line_in_the_chat(tmp_path: Path, monkeypatch) -> None:
    """While the turn runs the prompt block carries the plan as one dim row under the activity; with the inbox on,
    the chat gets one status line, posted once and edited in place as the plan moves (2026-12-08: a reader away
    from the terminal saw `typing` and nothing else — a 24-minute turn ended with the user asking for `status`)."""
    from types import SimpleNamespace

    from metro.types import Plan, ToolOutput

    class MCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls = []

        async def call(self, server: str, name: str, args: dict) -> ToolOutput:
            self.calls.append((name, args))
            return ToolOutput("77" if name == "post_status" else "ok")

    fake = FakeProvider(
        [
            Call("Progress", {"steps": ["Read the router", "Fix the bug", "Check"], "done": 0, "note": "reading"}),
            Call("Progress", {"done": 1, "note": "fixing\u001b[31m the bug"}),
            Say("done"),
        ]
    )
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    first = build_runtime(cfg, tmp_path, provider=fake)
    first.mcp = MCP()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=first, out=io.StringIO(), history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=MCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    monkeypatch.setattr("metro.repl.telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    repl.exiting = True  # the inbox is built, its loop never started
    repl._start_inbox()
    repl._start_turn("fix the router bug")
    await repl._wait_idle()
    await asyncio.gather(*list(repl._tasks))
    repl.model.set_activity("thinking…")  # idle now: the row is the turn's, shown here as while it ran
    repl.model.observe(ProgressUpdate(Plan(("Read the router", "Fix the bug", "Check"), 1, "fixing[31m the bug")))
    text = fragment_list_to_text(repl._prompt_message())
    assert "▸ 1/3 fixing[31m the bug" in text and text.index("▸") > text.index("thinking")  # under the activity
    calls = first.mcp.calls
    assert [name for name, _ in calls] == ["post_status", "edit_telegram"]  # one line, edited in place
    assert calls[0][1]["text"].endswith("`0/3 reading`") and calls[1][1]["message_id"] == 77
    repl.model.end_turn()
    assert repl.model.plan == "" and "▸" not in fragment_list_to_text(repl._prompt_message())


async def test_a_photo_a_telegram_message_carried_is_its_turn_s_prompt_picture(tmp_path: Path) -> None:
    """The inbox keeps a taken message's photo with its words (`TelegramInbox.photos`); the turn it starts sends the
    picture on the prompt's message, once — a retried prompt does not resend it — and the window shows its line
    under the words (2026-12-08)."""
    import base64

    from metro.transcript import render_transcript_lines
    from metro.types import ImageBlock

    fake = FakeProvider([Say("a red disc")])
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    repl._turn_images = [ImageBlock("image/jpeg", base64.b64encode(b"\xff\xd8jpeg-bytes").decode())]
    repl._start_turn("[from telegram] what is this?")
    await repl._wait_idle()
    (first,) = [m for m in rt.loop.messages if m.role is Role.USER]
    assert [type(b).__name__ for b in first.content] == ["TextBlock", "ImageBlock"] and repl._turn_images == []
    rows = render_transcript_lines(rt.loop.messages)
    shown = fragment_list_to_text([frag for row in rows for frag in row])
    assert "> what is this?" in shown and "[image jpeg," in shown and "jpeg-bytes" not in shown


async def test_worktree_moves_the_session_into_a_worktree_of_its_own_and_asks_before_leaving(tmp_path: Path) -> None:
    """`/worktree` (2026-12-08, the user's choice: ask at exit): a fresh runtime in the worktree — the session's
    directory is it, the status line's too; `end keep` says what it holds; `end merge` brings the session back to the
    main tree; `/exit` asks first, and with no terminal to ask on the worktree is kept and said."""
    import subprocess

    from metro.worktree import linked

    repo = tmp_path / "repo"  # a directory of its own: metro's home in the tests is tmp_path/metro
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", *args], capture_output=True, check=True)

    git("init", "-q")
    (repo / "a.txt").write_text("one\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "one")
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    first = build_runtime(cfg, repo, provider=FakeProvider([Say("hello")]))
    repl = ScriptedRepl(cfg, repo, script=[], runtime=first, out=io.StringIO(), history=None)
    try:
        repl._start_turn("hi")  # a record: the session before is on disk, and named on the way into the worktree
        await repl._wait_idle()
        assert await repl._cmd_worktree("feat") is False and repl.worktree is not None and linked(repl.cwd)
        assert repl.rt is not first and repl.rt.cwd.samefile(repl.cwd) and repl.model.cwd == repl.cwd
        said = repl.out.getvalue()
        assert "worktree metro/feat at" in said and f"the session before: /resume {first.session.id}" in said
        second = repl.rt
        assert await repl._cmd_worktree("end keep") is False and repl.rt is second and "worktree kept:" in repl.out.getvalue()
        assert (
            await repl._cmd_worktree("end merge") is False
            and repl.worktree is None
            and repl.cwd == repo
            and "fast-forward" in repl.out.getvalue()
        )
        assert await repl._cmd_worktree("again") is False and linked(repl.cwd)
        assert await repl._cmd_exit("") is False and not repl.exiting  # the menu is up: the prompt stays
        await asyncio.gather(*list(repl._tasks))
        assert repl.exiting and repl.out.getvalue().count("worktree kept:") == 2  # nobody to ask: kept, and said
    finally:
        await repl.rt.aclose("exit")


async def test_cwd_changed_fires_when_the_session_moves_to_a_worktree(tmp_path: Path) -> None:
    """`CwdChanged` (metro's own, 2026-12-10): the session leaves its tree — here into a worktree — and the
    hooks of the runtime that is about to close are told first, with both directories; a hook's trouble is a
    dim row, the move goes on. The chat's `/cd` fires it the same way."""
    import subprocess

    from metro.hooks import Hook, HookGroup, Hooks

    repo = tmp_path / "repo"  # a directory of its own: metro's home in the tests is tmp_path/metro
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", *args], capture_output=True, check=True)

    git("init", "-q")
    (repo / "a.txt").write_text("one\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "one")
    log = tmp_path / "moved.json"
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    first = build_runtime(cfg, repo, provider=FakeProvider([]))
    first.hooks = Hooks(
        {"CwdChanged": (HookGroup(None, (Hook(f"sh -c 'cat >{log}; exit 7'", 5.0),)),)},
        cwd=repo,
        session_id="s",
        transcript_path=tmp_path / "t.jsonl",
    )
    repl = ScriptedRepl(cfg, repo, script=[], runtime=first, out=io.StringIO(), history=None)
    try:
        assert await repl._cmd_worktree("feat") is False and repl.worktree is not None
        payload = json.loads(log.read_text())
        assert payload["hook_event_name"] == "CwdChanged" and payload["old_cwd"] == str(repo)
        assert payload["new_cwd"] == str(repl.cwd) and repl.cwd != repo
        assert "CwdChanged hook:" in repl.out.getvalue()  # the exit 7: said once, the move went on
    finally:
        await repl.rt.aclose("exit")


async def test_the_running_turn_s_row_sits_above_the_thinking_line(tmp_path: Path) -> None:
    """While a turn runs, the prompt block's first row is what the turn is doing with the step's
    tokens: `… thinking…` as soon as the API takes the request — its uncached input counted, the
    output estimated from the chars streamed so far, thinking included — then `⏵ executing <tool>`
    once the step is done, its output the API's count; the thinking tail line sits under it. Idle,
    nothing — and the toolbar carries neither the activity nor the totals."""
    streaming, running = asyncio.Event(), asyncio.Event()
    args = '{"text": "x"}'  # the tool input as the API streams it: 14 chars, counted like text
    # 140 and 240 chars, nothing repeating: the degenerate guard is on by default, and a word six times over is a loop
    thought, said = "".join(f"t{i:06d} " for i in range(20)), "".join(f"h{i:04d} " for i in range(40))
    streamed = len(thought) + len(said) + len(args)  # 394: 98 tokens at four a token

    class SlowSay(FakeProvider):
        async def stream(self, **kw: Any) -> AsyncIterator[ProviderEvent]:
            if not self.requests:  # the first response streams, then waits
                self.requests.append(kw)
                yield MessageStart(Usage(input_tokens=10))
                yield ThinkingDelta(thought)
                yield TextDelta(said)
                yield ToolUseStart("t1", "slow")
                yield ToolInputDelta("t1", args)
                await streaming.wait()
                yield MessageDone(
                    Message(
                        role=Role.ASSISTANT,
                        content=[TextBlock(said), ToolUseBlock("t1", "slow", {"text": "x"})],
                        stop_reason=StopReason.TOOL_USE,
                        usage=Usage(input_tokens=100, output_tokens=50, cache_read_input_tokens=50),
                    )
                )
                return
            async for ev in super().stream(**kw):
                yield ev

    slow = FakeTool("slow", block=running)
    fake = SlowSay([Call("slow", {"text": "x"}), Say("done")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    try:
        repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
        assert repl._prompt_message() == GLYPH  # idle: no row
        repl._start_turn("hi")
        async with asyncio.timeout(5):
            while rt.loop.streamed_chars == 0:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        yellow, dim = repl.theme.pt_style("yellow"), repl.theme.pt_style("dim")
        assert repl.printer.thinking_lines(shutil.get_terminal_size().columns - 2, 1)  # buffered for Ctrl-O…
        assert repl._prompt_message() == [
            (yellow, "… thinking…"),
            (dim, f" · ↓ 10 · ↑ {streamed // 4}"),
            ("", "\n"),
            ("", GLYPH),
        ]  # …and not in the block: the activity row and the counts, no thinking tail (2026-12-03)
        assert "thinking" not in fragment_list_to_text(render_toolbar(repl.model, theme=repl.theme))
        streaming.set()  # the first step finishes: its output is the API's 50; the call it made blocks
        async with asyncio.timeout(5):
            while rt.loop._active_tools == 0:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        # ↓ is the uncached input alone (100, not 150 with the 50 read from the cache), kept through the tool phase
        assert repl._prompt_message()[:3] == [(yellow, "⏵ executing slow"), (dim, " · ↓ 100 · ↑ 50"), ("", "\n")]
        assert repl.model.cached == 50 and repl.model.chars_per_token == pytest.approx(streamed / 50)  # measured on the finished step
        repl._cancel()
        await repl._wait_idle()
        assert repl._prompt_message() == GLYPH  # the counts were the turn's
    finally:
        await rt.aclose()


async def test_the_input_line_turns_the_shell_colour_with_a_leading_bang(tmp_path: Path) -> None:
    """The input Window's style is a callable read per render (`BottomPromptSession.input_style`):
    the block's, plus the theme's `shell` class while the buffer starts with `!` — the dispatch's
    own test (`parse_shell`), so the line turns pink exactly when Enter would run a shell — and
    the class has its rule in the app's style (`_ui_style`), so `/theme` moves it with the rest."""
    from prompt_toolkit.layout import ConditionalContainer, Window
    from prompt_toolkit.layout.controls import BufferControl
    from prompt_toolkit.styles import default_ui_style, merge_styles

    from metro.layout import BLOCK, SHELL

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    try:
        # the block's main container: its alternative (the input, not the done-frame) holds the rows;
        # the input is the Window whose BufferControl shows the default buffer, wherever it sits
        main = next(c for c in repl.pt.app.layout.container.children[1].content.content.children if isinstance(c, ConditionalContainer))
        window = next(
            c.content
            for c in main.alternative_content.content.children
            if isinstance(c, ConditionalContainer)
            and isinstance(c.content, Window)
            and isinstance(c.content.content, BufferControl)
            and c.content.content.buffer is repl.pt.default_buffer
        )
        assert callable(window.style)
        buf = repl.pt.default_buffer
        assert window.style() == BLOCK
        buf.text = "!ls -la"
        assert window.style() == f"{BLOCK} {SHELL}" and parse_shell(buf.text) == "ls -la"
        buf.text = " !ls"  # a leading space: a prompt, not a command — for the dispatch as for the colour
        assert window.style() == BLOCK and parse_shell(buf.text) is None
        style = merge_styles([default_ui_style(), repl._ui_style()])
        attrs = style.get_attrs_for_style_str(SHELL)
        assert attrs.color == MONOKAI.shell[1:] and attrs.bgcolor == MONOKAI.bg[1:]  # the shell colour on the base rule's ground
        buf.text = "!"  # the bare `!` prints the usage line: pink all the same — it is the dispatch's test
        both = style.get_attrs_for_style_str(window.style())  # the two-class string the renderer is handed
        assert both.color == MONOKAI.shell[1:] and both.bgcolor == MONOKAI.bg[1:]
    finally:
        await rt.aclose()


async def test_run_loop_shows_the_transcript_then_reprompts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import metro.repl as repl_mod
    from metro.repl import _TranscriptSignal

    shown: list[str] = []

    async def fake_viewer(text: str, *, title: str = "", theme: object = None, refresh: object = None, **kw: object) -> None:
        shown.append(text)

    monkeypatch.setattr(repl_mod, "show_transcript", fake_viewer)

    class Once(ScriptedRepl):
        raised = False

        async def _prompt(self) -> str | None:
            if not self.raised:
                self.raised = True
                raise _TranscriptSignal  # Ctrl-O on the first prompt
            return await super()._prompt()

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = Once(Config(), tmp_path, script=["/help", ""], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    assert len(shown) == 1 and "commands:" in out.getvalue()  # the detour, then the prompt back


async def test_repl_thinking_is_collapsed_by_default(tmp_path: Path) -> None:
    fake = FakeProvider(
        [
            Call("Write", {"text": "x"}, think="planning the change"),  # FakeTool wants `text`
            Say("done", think="wrapping up"),
        ]
    )
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.loop.permissions = AllowAll()
    rt.loop.tools.add(FakeTool("Write", output="Wrote x"))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["go", "/nope"], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    text = out.getvalue()
    assert "planning the change" not in text and "wrapping up" not in text
    assert "Wrote x" in text and "done" in text


async def test_pane_shows_the_running_turn_s_thinking_only(tmp_path: Path) -> None:
    """The thinking pane is the running turn's: `TurnFinished` clears it, so nothing of a finished
    turn sits above the idle prompt as a `✻ …` row (the thought is Ctrl-O's, in the message list)
    — and nothing of either turn's thinking is ever printed."""
    fake = FakeProvider([Say("one", think="first plan"), Say("two", think="second plan")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["go", "go"], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    assert "first plan" not in out.getvalue() and "second plan" not in out.getvalue()
    assert repl._prompt_message() == GLYPH and repl.printer.thinking_lines(80, 1) == []


async def test_allow_question_is_a_yellow_layout_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeProvider([Call("Write", {"text": "x"}), Say("done")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("Write", output="Wrote"))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    repl = ScriptedRepl(Config(), tmp_path, script=["go", ""], runtime=rt, out=out, history=None)
    repl.printer.color = True  # force ANSI on the StringIO
    seen: list[object] = []

    async def denier() -> None:
        async with asyncio.timeout(5):
            while repl.pending is None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        seen.append(repl._prompt_message())  # type: ignore[arg-type]
        repl._answer("n")

    async def run() -> int:
        task = asyncio.create_task(denier())
        try:
            return await repl.run()
        finally:
            task.cancel()

    assert await run() == 0
    question = "  Allow? [y]es [n]o [a]lways this session · a no may say why\n"
    assert seen and (f"bold {MONOKAI.warn}", question) in seen[0]  # a layout row above the glyph
    assert "Allow?" not in out.getvalue()  # the question is layout, not a printed line


async def test_an_always_asks_question_offers_no_always(tmp_path: Path) -> None:
    """`a` on a call that asks whatever the grants say (`!host`, a push) granted nothing that covered the next
    question (2026-12-10): the row reads `[y]es [n]o`, the `a` key is not bound while it waits, and the chat's
    keyboard has Allow and Deny alone. `PermissionRequest.always` says it, read off the tool by the loop
    (`test_permissions`)."""
    from metro.types import PermissionRequest, ToolCall, ToolOutput

    class MCP:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def call(self, server: str, name: str, args: dict[str, Any]) -> ToolOutput:
            self.calls.append((name, args))
            return ToolOutput("4242")

    rt = build_runtime(replace(Config(), no_hooks=True), tmp_path, provider=FakeProvider([Say("unused")]))
    rt.mcp = MCP()  # type: ignore[assignment]
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)

    def bound(key: str) -> bool:  # our answer binding for the key, and whether it is live now
        # `n` opens the reason line since N9 (2026-12-19): its binding is `_deny`, live while the ask waits all the same
        return any(
            getattr(b.handler, "__name__", "") in ("_answer", "_deny") and b.filter()
            for b in repl.pt.app.key_bindings.get_bindings_for_keys(key)
        )

    async def ask(req: PermissionRequest) -> tuple[list[str], dict[str, bool], list[str]]:
        repl.pending = req  # as `_ask` leaves it while the question waits
        rows = [t[1] for t in repl._prompt_message()]
        keys = {key: bound(key) for key in ("y", "n", "a")}
        await repl._post_telegram_ask(req)
        labels = [b[0] for b in rt.mcp.calls[-1][1]["buttons"]]  # the keyboard this ask posted
        repl._answer("deny")  # the binding's value for the `n` key
        return rows, keys, labels

    running = asyncio.get_running_loop()
    host = PermissionRequest(ToolCall("t1", "Bash", {"command": "!host ls"}), "!host ls", running.create_future(), always=False)
    rows, keys, labels = await ask(host)
    assert "  Allow? [y]es [n]o · a no may say why\n" in rows and not any("[a]lways" in r for r in rows)
    assert keys == {"y": True, "n": True, "a": False}
    assert labels == ["Allow", "Deny"] and host.future.result() is False

    plain = PermissionRequest(ToolCall("t2", "Bash", {"command": "rm x.py"}), "rm x.py", running.create_future())
    rows, keys, labels = await ask(plain)
    assert any("[a]lways rm… this session" in r for r in rows)  # a grant holds for the next one: offered
    assert keys == {"y": True, "n": True, "a": True}
    assert labels == ["Allow", "Deny", "Always (session)"]


async def test_a_bash_ask_spells_out_the_prefix_and_the_classifier_s_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`a` on a bash command grants its first plain word: the question says so (`always rm… this
    session`); and the classifier's own "ask" is explained under the call line (`auto-check: …`),
    here the fake provider's verdict-less answer."""
    from conftest import Call

    fake = FakeProvider([Call("Bash", {"command": "rm x.py"}), Say("done")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("Bash", output="removed"))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    repl = ScriptedRepl(Config(), tmp_path, script=["go", ""], runtime=rt, out=out, history=None)
    seen: list[object] = []

    async def answerer() -> None:
        async with asyncio.timeout(5):
            while repl.pending is None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        seen.append(repl.pending.reason)
        seen.append(str(repl._prompt_message()))
        repl._answer("always")  # the `a` key's value

    async def run() -> int:
        task = asyncio.create_task(answerer())
        try:
            return await repl.run()
        finally:
            task.cancel()

    assert await run() == 0
    assert seen[0] == "no verdict" and "[a]lways rm… this session" in seen[1]  # type: ignore[operator]
    assert "  auto-check: no verdict" in out.getvalue()
    assert rt.loop.permissions.describe()["session_allow_bash"] == ["rm"]  # what `a` (always) granted


async def test_accepted_inputs_are_echoed_as_bold_transcript_lines(tmp_path: Path) -> None:
    fake = FakeProvider([Say("done")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["go\nsecond line", "/usage", ""],
        runtime=rt,
        out=out,
        history=None,
    )
    repl.printer.color = True
    assert await repl.run() == 0
    text = out.getvalue()
    bar = repl.printer.theme.prompt_code  # bold on the theme's prompt ground, a bar of the width
    width = shutil.get_terminal_size().columns
    for prompt in ("> go", "  second line", "> /usage"):  # the prompt, and commands too
        # the theme's text colour and ground open the row (the REPL's Printer paints them), then the bar
        row = next(ln for ln in text.split("\n") if ln.startswith(repl.printer.theme.base_code + bar + prompt))
        assert row.endswith("\x1b[0m") and len(re.sub(r"\x1b\[[0-9;]*m", "", row)) == width
    assert repl.pt.app.erase_when_done  # the input block is erased on accept; `> ` replaces it


async def test_theme_command_lists_and_switches_for_the_session(tmp_path: Path) -> None:
    """`/theme` lists the themes with the current one marked; `/theme <name>` swaps the Printer's
    colours and, while the code blocks follow the theme, their style too; unknown names say so."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["/theme nope", "/theme terminal", "/theme", ""],
        runtime=rt,
        out=out,
        history=None,
    )
    assert await repl.run() == 0
    assert repl.printer.theme.name == "terminal" and repl.printer.code_theme == "ansi_dark"
    text = out.getvalue()
    assert "theme: unknown 'nope'" in text and "theme: terminal · code blocks: ansi_dark" in text
    assert "themes: monokai  terminal ●" in text
    # the `!` line's rule moved with the theme: the app style is the new one, the class is terminal's pink
    from prompt_toolkit.styles import default_ui_style, merge_styles

    from metro.layout import SHELL

    shell = merge_styles([default_ui_style(), repl.pt.app.style]).get_attrs_for_style_str(SHELL)
    assert shell.color == "ff00ff" and shell.bgcolor == ""  # no ground under `terminal`
    repl.printer.code_theme = "dracula"  # set apart from the theme: a switch leaves it alone
    await repl._command(parse_slash("/theme monokai"))  # type: ignore[arg-type]
    assert repl.printer.theme.name == "monokai" and repl.printer.code_theme == "dracula"
    shell = merge_styles([default_ui_style(), repl.pt.app.style]).get_attrs_for_style_str(SHELL)
    assert shell.color == MONOKAI.shell[1:] and shell.bgcolor == MONOKAI.bg[1:]  # and back


async def test_theme_file_is_read_again_on_switch(tmp_path: Path) -> None:
    """`/theme <name>` of a theme that came from a file reads the file again, so an edit applies
    without a restart; a broken file says so and the session keeps its colours; the listing names
    the directory."""
    d = tmp_path / "themes"
    d.mkdir()
    (d / "base.toml").write_text('extends = "terminal"\nwarn = "#abcdef"\n')
    (d / "mine.toml").write_text('extends = "terminal"\naccent = "#112233"\n')
    (tmp_path / "config.toml").write_text("")
    cfg = load_config([tmp_path / "config.toml"])
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["/theme mine", "/theme", ""], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    assert repl.printer.theme.name == "mine" and repl.printer.theme.accent == "#112233"
    assert repl.printer.code_theme == "ansi_dark"  # the theme's own, followed
    text = out.getvalue()
    assert "themes: monokai  terminal  base  mine ●" in text and f"a <name>.toml in {d}/ defines one" in text
    assert f"theme: mine · code blocks: ansi_dark · read again from {d / 'mine.toml'}" in text
    (d / "mine.toml").write_text('extends = "base"\naccent = "#445566"\n')  # edited elsewhere: another file's theme now
    await repl._command(parse_slash("/theme mine"))  # type: ignore[arg-type]
    assert repl.printer.theme.accent == "#445566" and repl.printer.theme.warn == "#abcdef"  # base's
    assert repl.cfg.themes["mine"].accent == "#445566"  # the list knows the new one too
    (d / "mine.toml").unlink()
    await repl._command(parse_slash("/theme mine"))  # type: ignore[arg-type]
    assert repl.printer.theme.accent == "#445566" and f"{d / 'mine.toml'}:" in repl.out.getvalue()  # type: ignore[union-attr]
    (d / "mine.toml").write_text('accent = "red"\n')
    await repl._command(parse_slash("/theme mine"))  # type: ignore[arg-type]
    assert repl.printer.theme.accent == "#445566" and "accent: expected #rrggbb" in repl.out.getvalue()  # type: ignore[union-attr]


# --- sub-agents: the bar under the hint row, the menu, the history detour ------------------------------


class _App:
    def __init__(self) -> None:
        self.result: object = None

    def exit(self, result: object = None) -> None:
        self.result = result


async def test_the_sub_agent_bar_shows_in_flight_agents_and_the_menu_controls_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bar is in the layout only while sub-agents are in flight — glyph, number, description,
    state, steps, age, the menu's key; `/agents` opens the menu on the first one (a message when
    there is none), j / k move the pick, p pauses or resumes, x cancels; Enter hands that
    sub-agent's transcript to the viewer on the Ctrl-O detour's path."""
    import metro.repl as repl_mod

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(Config(), tmp_path, script=[""], runtime=rt, out=io.StringIO(), history=None)
    bar = repl.pt.agents_bar
    assert isinstance(bar, ConditionalContainer) and not bar.filter()  # nothing in flight
    await repl._command(parse_slash("/agents"))
    assert repl.agents_pick is None and "no sub-agents running" in repl.out.getvalue()

    rec = rt.agents.add("survey the code", "look around")
    text = fragment_list_to_text(repl._agents_bar())
    assert bar.filter() and "⋯ 1 survey the code" in text and "waiting" in text and "↓ or Ctrl-A manage" in text
    rec.state = "running"
    # ↓ on the empty prompt opens the menu on the first one in flight; with something typed, the
    # slider open or nothing in flight the key is not metro's and keeps prompt_toolkit's meaning
    down = next(b for b in repl.pt.key_bindings.bindings if b.keys == ("down",) and b.handler.__name__ == "_agents_from_prompt")
    assert down.filter()
    repl.pt.default_buffer.text = "typed"
    assert not down.filter()
    repl.pt.default_buffer.text = ""
    repl.effort_pick = 2
    assert not down.filter()
    repl.effort_pick = None
    down.handler(None)  # type: ignore[arg-type]
    assert repl.agents_pick == 0
    # ↑ (k) on the top one closes it: the cursor is back in the prompt; ↓ opens it again
    repl._agents_move(-1)
    assert repl.agents_pick is None
    down.handler(None)  # type: ignore[arg-type]
    assert repl.agents_pick == 0
    await repl._command(parse_slash("/agents"))
    assert repl.agents_pick is None  # /agents on an open menu closes it, like Ctrl-A
    await repl._command(parse_slash("/agents"))
    assert repl.agents_pick == 0
    repl._agents_move(1)
    assert repl.agents_pick == 0  # clamped: one record
    assert "▸ 1 survey the code" in fragment_list_to_text(repl._agents_bar())
    repl._agents_pause()
    assert rec.state == "paused" and not rec.gate.is_set()
    assert "⏸ 1 survey the code" in fragment_list_to_text(repl._agents_bar())
    row = fragment_list_to_text(repl._agents_menu_rows()[0])
    assert "1  survey the code" in row and "paused" in row
    repl._agents_pause()
    assert rec.state == "running" and rec.gate.is_set()

    shown: list[tuple[str, int]] = []

    async def fake_viewer(lines: object, *, title: str = "", theme: object = None, **kw: object) -> None:
        shown.append((title, len(lines)))  # type: ignore[arg-type]

    monkeypatch.setattr(repl_mod, "show_transcript", fake_viewer)
    app = _App()
    repl._agents_history(app)
    assert app.result is None  # nothing to show yet: no loop under the record
    rec.loop = rt.loop
    repl.agents_pick = 0
    repl._agents_history(app)
    assert app.result is repl_mod._AGENT_HISTORY and repl.agents_pick is None
    await repl._show_agent_history()
    assert shown == [(" sub-agent 1 · survey the code ", len(rt.loop.messages))]

    repl.agents_pick = 0
    repl._agents_cancel()
    assert rec.state == "cancelled" and not bar.filter()
    other = rt.agents.add("second", "p")
    third = rt.agents.add("third", "a description long enough to be cut on a narrow terminal, twice over " * 2)
    repl.agents_pick = 0
    repl._agents_move(1)
    assert repl.agents_pick == 1  # two in flight: down the list
    repl._agents_move(-1)
    assert repl.agents_pick == 0
    repl._agents_move(-1)
    assert repl.agents_pick is None  # off the top: back in the prompt
    # one sub-agent per row, each cut to the box's inner width: no row wraps or clips
    from metro.widgets import AGENTS_HINT, menu_box

    inner = shutil.get_terminal_size().columns - 4
    rows = repl._agents_menu_rows()
    assert len(rows) == 2 and all(fragment_list_to_text(r).endswith(" ") for r in rows)
    assert all(len(fragment_list_to_text(r)) == inner for r in rows)
    assert "third" in fragment_list_to_text(rows[1]) and "twice over" not in fragment_list_to_text(rows[1])  # the description gave way
    box = fragment_list_to_text(menu_box("sub-agents · 2 in flight", rows, AGENTS_HINT, ""))
    assert all(len(line) <= shutil.get_terminal_size().columns for line in box.splitlines()) and len(AGENTS_HINT) + 2 <= inner + 4
    repl.agents_pick = 0
    rt.agents.cancel(other.id)  # the registry's change keeps the pick on a record still in flight
    assert repl.agents_pick == 0
    rt.agents.cancel(third.id)  # …and closes the menu with the last one
    assert repl.agents_pick is None


# --- the queue: /queue acts at once, Ctrl-C drops it, commands run from the drain ---------------


async def test_queue_commands_act_at_once_mid_turn(tmp_path: Path) -> None:
    """/queue and /queue clear are never queued behind the turn: they act on it immediately (the bare form opens
    the picker — `test_queue.py`, `test_pty.py`; `list` is its rows as text)."""
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("never")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()

    class LiveRepl(ScriptedRepl):
        async def _prompt(self) -> str | None:
            await asyncio.sleep(0.01)  # real input yields, so the turn task gets to start
            return await super()._prompt()

    repl = LiveRepl(
        cfg,
        tmp_path,
        script=["one", "/queue", "/usage", "/queue list", "/queue clear", "/queue"],
        runtime=rt,
        out=out,
        history=None,
    )
    repl.serialize_prompts = False  # the real REPL keeps reading input while the turn runs
    await repl.run()  # the script runs out mid-turn: the turn is cancelled on exit
    text = out.getvalue()
    assert text.count("queue is empty") == 2  # before anything was queued, and after the clear
    assert "1. /usage" in text  # /queue on the live queue — a command waits; a prompt would join
    assert (
        "(queued #1: /usage — waits for the turn)" in text and "> /usage" not in text
    )  # its row at once; its echo only when it runs — and it never did: dropped
    assert "queue cleared (1 dropped)" in text
    assert not repl.queue and repl.model.queued == 0
    assert len(fake.requests) == 1  # it never reached the model: it was dropped, not sent


async def test_a_queued_enter_keeps_the_toolbar_activity(tmp_path: Path) -> None:
    """The prompt loop clears the activity only at an idle prompt: Enter during a turn must not
    blank the `⏵ tool …` indicator of the turn still running."""

    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("done")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    seen: list[str | None] = []  # the activity at each prompt

    class LiveRepl(ScriptedRepl):
        async def _prompt(self) -> str | None:
            if len(seen) == 1:  # the second prompt: wait until the slow tool is under way
                async with asyncio.timeout(5):
                    while rt.loop._active_tools == 0:  # noqa: ASYNC110
                        await asyncio.sleep(0.01)
            seen.append(self.model.activity)
            return await super()._prompt()

    repl = LiveRepl(cfg, tmp_path, script=["one", "two"], runtime=rt, out=io.StringIO(), history=None)
    repl.serialize_prompts = False  # the real REPL keeps reading input while the turn runs
    await repl.run()  # the script runs out right after "two" was queued: the turn is cancelled
    assert seen[0] is None  # idle
    assert seen[1] is not None and seen[1].startswith("⏵ executing slow")  # the tool runs
    assert seen[2] == seen[1]  # and still is after Enter queued "two"


async def test_ctrl_c_drops_the_queue_with_the_turn(tmp_path: Path) -> None:
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("never")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl.queue.extend(["/usage", "two"])
    repl.model.queued = 2
    repl._cancel()
    await repl._wait_idle()
    assert "cancelled (2 queued dropped)" in out.getvalue()
    assert not repl.queue and repl.model.queued == 0
    assert "turns 1 · in" not in out.getvalue()  # the queued /usage did not run
    assert "> /usage" not in out.getvalue() and "> two" not in out.getvalue()  # nor was echoed


async def test_queued_clear_usage_and_exit_run_from_the_drain(tmp_path: Path) -> None:
    """/clear rebuilds the runtime from inside the drain task (it must not await itself)."""
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("done")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl.queue.extend(["/clear", "/usage", "/exit"])
    gate.set()
    await repl._wait_idle()
    text = out.getvalue()
    assert "started a new session" in text and "turns 0 · in 0" in text
    assert repl.exiting and repl.rt is not rt
    await repl.rt.aclose()


async def test_input_typed_during_compaction_runs_after_it(tmp_path: Path) -> None:
    """/compact from the idle prompt is a task like a turn: input typed meanwhile waits."""
    gate = asyncio.Event()

    class SlowComplete(FakeProvider):
        async def complete(self, **kw: object) -> Message:
            await gate.wait()
            return await super().complete(**kw)  # type: ignore[arg-type]

    fake = SlowComplete([Say("second answer")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    for i in range(3):
        rt.loop.messages.append(user_message(f"q{i}"))
        rt.loop.messages.append(
            Message(
                role=Role.ASSISTANT,
                content=[TextBlock(f"a{i}")],
                usage=Usage(input_tokens=500, output_tokens=10),
            )
        )
    await repl._run_input("/compact", drain=False)
    repl._enqueue("next")  # Enter while the compaction runs
    gate.set()
    await repl._wait_idle()
    assert "compacted" in out.getvalue() and "second answer" in out.getvalue()
    assert rt.loop.turn == 1 and not repl.queue and repl.model.queued == 0


async def test_compact_shows_the_percent_on_the_row(tmp_path: Path) -> None:
    """`/compact`'s row carries the summary's % complete beside the timer while it streams, and
    nothing of it once the compaction is over. The fake's second chunk waits until the row shows
    a %: a handshake, not a timed sleep."""
    gate = asyncio.Event()

    class Streaming(FakeProvider):
        async def complete(self, *, on_text: Callable[[str], None] | None = None, **kw: object) -> Message:
            assert on_text is not None
            on_text("## Goal\n")
            await gate.wait()
            return await super().complete(**kw)  # type: ignore[arg-type]

    fake = Streaming([Say("second answer")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    for i in range(3):
        rt.loop.messages.append(user_message(f"q{i}"))
        rt.loop.messages.append(
            Message(
                role=Role.ASSISTANT,
                content=[TextBlock(f"a{i}")],
                usage=Usage(input_tokens=500, output_tokens=10),
            )
        )
    seen = asyncio.Event()  # the row has observed a progress event: a handshake, not a timed sleep
    observe = repl.model.observe

    def watching(ev: UIEvent, **kw: object) -> None:
        observe(ev, **kw)  # type: ignore[arg-type]
        if isinstance(ev, CompactionProgress):
            seen.set()

    repl.model.observe = watching  # type: ignore[method-assign]
    await repl._run_input("/compact", drain=False)
    await asyncio.wait_for(seen.wait(), 5)
    pct = repl.model.progress
    assert pct is not None
    text = repl.model.activity_text()
    assert text.startswith("compacting ") and f" {pct}%" in text
    gate.set()
    await repl._wait_idle()
    assert repl.model.progress is None and repl.model.activity_text() == ""
    assert "compacted" in out.getvalue()


async def test_cancel_during_a_runtime_swap_still_completes_it(tmp_path: Path) -> None:
    """Ctrl-C while a queued /clear reconnects: the swap finishes, then the cancel takes effect."""
    gate = asyncio.Event()

    class SlowMCP(FakeMCP):
        async def connect_all(self):
            await gate.wait()
            return await super().connect_all()

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("x")]))
    old = FakeMCP()
    rt.mcp = old
    new = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("y")]))
    new.mcp = SlowMCP()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    task = asyncio.create_task(repl._rebuild(new))
    await asyncio.sleep(0.01)  # the swap is inside connect_mcp, waiting on the gate
    task.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repl.rt is new and new.mcp.connected and old.closes == 1
    assert repl.model.session_id == new.session.id
    await repl.rt.aclose()


async def test_ctrl_t_opens_the_effort_slider_popup_enter_sets_esc_cancels(tmp_path: Path) -> None:
    """The slider is a Float over the input block, never a prompt row; h / l move the pick,
    Enter sets it, Esc / Ctrl-C close with the level untouched, and nothing is printed."""
    cfg = replace(Config(), effort="high")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    try:
        out = io.StringIO()
        rt.provider.effort = "high"  # the real provider starts with the config's level
        repl = Repl(replace(cfg, scroll="terminal"), tmp_path, runtime=rt, out=out, history=None)
        assert repl.model.effort == "high" and repl.effort_pick is None
        popup = repl.pt.app.layout.container.children[1].floats[0].content  # a ConditionalContainer
        assert not popup.filter()
        repl._toggle_effort_slider()
        assert repl.effort_pick == 2  # EFFORT_LEVELS.index("high")
        assert popup.filter() and repl._prompt_message() == "› "  # noqa: RUF001 — a float, not a row
        assert not repl.pt.app.layout.current_control.show_cursor()  # hidden under the box
        for _ in range(3):
            repl._slide_effort(1)
        assert repl.effort_pick == 4 and repl.model.effort == "high"  # clamped; nothing applied yet
        repl._slide_effort(-1)
        assert repl.effort_pick == 3 and repl.model.effort == "high"
        repl._confirm_effort()  # Enter
        assert repl.effort_pick is None and repl.model.effort == rt.provider.effort == "xhigh"
        assert not popup.filter() and repl.pt.app.layout.current_control.show_cursor()
        repl._toggle_effort_slider()
        repl._slide_effort(-2)
        assert repl.effort_pick == 1 and repl.model.effort == "xhigh"
        repl._cancel_effort_slider()  # Esc
        assert repl.effort_pick is None and repl.model.effort == rt.provider.effort == "xhigh"
        repl._toggle_effort_slider()
        repl._slide_effort(-2)
        repl._toggle_effort_slider()  # closes without applying
        assert repl.effort_pick is None and repl.model.effort == "xhigh"
        assert out.getvalue() == ""  # the slider is layout: nothing is printed
        assert await repl._run_input("/effort medium", drain=False) is False
        assert repl.model.effort == "medium" and "effort: medium" in out.getvalue()
        await repl._run_input("/effort ultra", drain=False)
        assert repl.model.effort == "medium" and "effort must be one of" in out.getvalue()
    finally:
        await rt.aclose()


async def test_vim_keys_by_default_j_k_walk_history_and_keys_command(tmp_path: Path) -> None:
    from prompt_toolkit.application.current import set_app
    from prompt_toolkit.enums import EditingMode
    from prompt_toolkit.key_binding.vi_state import InputMode

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        repl = Repl(replace(Config(), scroll="terminal"), tmp_path, runtime=rt, out=io.StringIO(), history=None)
        app = repl.pt.app
        assert app.editing_mode == EditingMode.VI
        # the history bindings, not the sub-agent menu's j / k (active only while it is open)
        j = next(b for b in repl.pt.key_bindings._bindings if b.keys == ("j",) and b.handler.__name__ == "_newer")
        k = next(b for b in repl.pt.key_bindings._bindings if b.keys == ("k",) and b.handler.__name__ == "_older")
        with set_app(app):  # filters read the current app
            app.vi_state.input_mode = InputMode.NAVIGATION  # after Esc
            assert j.filter() and k.filter()  # one-line prompt: j / k are history
            app.current_buffer.insert_text("a\nb")
            assert not j.filter()  # a multi-line buffer: j / k move between lines
            app.editing_mode = EditingMode.EMACS
            assert not j.filter()  # emacs: arrows / Ctrl-P / Ctrl-N, as before
        await repl._run_input("/keys emacs", drain=False)
        assert app.editing_mode == EditingMode.EMACS and repl.cfg.editing_mode == "emacs"
        await repl._run_input("/keys vi", drain=False)
        assert app.editing_mode == EditingMode.VI and repl.cfg.editing_mode == "vi"
        await repl._run_input("/keys dumb", drain=False)
        assert "keys: vi or emacs" in repl.out.getvalue() and app.editing_mode == EditingMode.VI
    finally:
        await rt.aclose()


async def test_lower_rule_carries_vim_s_mode_in_vim_s_words(tmp_path: Path) -> None:
    """The outline's lower rule: `─ -- INSERT -- ───…`, bold on the rule; nothing under emacs."""
    from prompt_toolkit.enums import EditingMode
    from prompt_toolkit.key_binding.vi_state import InputMode

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        repl = Repl(replace(Config(), scroll="terminal"), tmp_path, runtime=rt, out=io.StringIO(), history=None)
        app = repl.pt.app
        app.editing_mode = EditingMode.VI

        def rule() -> str:
            return "".join(t for _, t in repl._showmode())

        app.vi_state.input_mode = InputMode.INSERT
        assert rule() == "─ -- INSERT -- "  # a rule char, the words at the input text's column
        assert repl._showmode()[1] == ("bold nodim", "-- INSERT --")  # off the rule's dim
        app.vi_state.input_mode = InputMode.NAVIGATION
        assert rule() == "─ -- NORMAL -- "
        app.vi_state.input_mode = InputMode.REPLACE
        assert rule() == "─ -- REPLACE -- "
        app.editing_mode = EditingMode.EMACS
        assert rule() == ""  # no vim mode under emacs: the plain rule, the fill alone
    finally:
        await rt.aclose()


async def test_footer_shows_the_permission_mode_and_its_keys(tmp_path: Path) -> None:
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        repl = Repl(replace(Config(), scroll="terminal"), tmp_path, runtime=rt, out=io.StringIO(), history=None)

        def footer() -> str:
            return "".join(t for _, t in repl._footer())

        assert footer().startswith("  ⏵ auto mode · ")  # vim's mode is in the outline, not here
        assert "safe calls" not in footer() and "(y/n/a)" not in footer()  # the memo gone, keys and all
        assert "Shift+Tab" in footer()
        assert any(style == "ansiyellow" for style, _ in repl._footer())  # auto: a classifier decides
        repl._cycle_permission_mode()  # Shift+Tab: auto → ask → yolo → auto
        assert repl.model.mode == "ask" and repl.cfg.permission_mode == "ask"
        assert rt.loop.permissions is not None and rt.loop.permissions.mode == "ask"
        assert footer().startswith("  ⏵ ask mode · every risky call asks (y/n/a) · ")
        repl._cycle_permission_mode()
        assert repl.model.mode == "yolo" and any(style == "ansibrightred" for style, _ in repl._footer())
        repl._cycle_permission_mode()
        assert repl.model.mode == "auto"
    finally:
        await rt.aclose()


async def test_btw_answers_outside_the_session(tmp_path: Path) -> None:
    """/btw: the session's prompt and model, no tools, no transcript — nothing is recorded."""
    fake = FakeProvider([Say("side answer", think="hm")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(),
        tmp_path,
        script=["/btw what is a monad", ""],
        runtime=rt,
        out=out,
        history=None,
    )
    assert await repl.run() == 0
    text = out.getvalue()
    assert "side answer" not in text  # the answer is in the box over the input block, never in the window
    assert btw_text(repl) == "side answer" and "1 api turn" in text  # …with its usage line under the question
    assert repl.popups.btw and repl.btw_scroll == 0
    (req,) = fake.requests
    assert req["model"] == rt.loop.model and req["tools"] == []
    assert [m.text for m in req["messages"]] == ["what is a monad"]
    assert req["system"].startswith(rt.loop.system)  # …plus SIDE_QUESTION_PROMPT
    assert "Side question" in req["system"][len(rt.loop.system) :]
    assert rt.loop.messages == [] and rt.loop.turn == 0 and repl.model.turn == 0
    assert not rt.session.path.exists()  # nothing recorded: the session was never saved at all


async def test_status_answers_from_the_transcript_and_keeps_nothing(tmp_path: Path) -> None:
    """`/status` (the user, 2026-12-19: like /btw, but with the current transcript): a side question whose
    request carries the session — the answer in the box under its own title, nothing kept in the transcript."""
    fake = FakeProvider([Say("first answer"), Say("one turn done, nothing running")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["do it", "/status", ""], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    text = out.getvalue()
    assert "nothing running" not in text  # the box over the input block, never the window
    assert btw_text(repl) == "one turn done, nothing running" and "status · " in text and "1 api turn" in text
    assert repl.popups.btw and repl.btw_kind == "status"
    turn, status = fake.requests
    assert [m.text for m in turn["messages"]] == ["do it"]
    assert status["system"] == rt.loop.system and status["tools"] == []  # the turn's own prompt: its cache still holds
    assert [m.text for m in status["messages"]][:-1] == ["do it", "first answer"]
    assert status["messages"][-1].text.endswith("Question: current status") and "- no turn is running" in status["messages"][-1].text
    assert "- no background tasks" in status["messages"][-1].text  # the REPL's own rows ride along
    assert len(rt.loop.messages) == 2 and rt.loop.turn == 1 and rt.loop.side_questions == 1


async def test_metro_status_is_the_harness_s_one_line(tmp_path: Path) -> None:
    """`/metro_status` (2026-12-19): the harness's one line — the chat's `/status` until the session took that
    name — as a row; nothing asked of the model."""
    fake = FakeProvider([])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/metro_status", ""], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    assert f"idle · cwd `{tmp_path}` · mode {rt.loop.permissions.mode}" in out.getvalue()
    assert fake.requests == []


async def test_btw_typed_during_a_turn_goes_out_beside_it(tmp_path: Path) -> None:
    """/btw behind a running turn is sent at once — it shares nothing with the turn (no tools, no
    transcript) — and printed as a block beside it: before the turn's own answer, under a `btw`
    marker; nothing is kept, and the question never joins the transcript the next turn carries."""
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("side answer"), Say("turn one done"), Say("turn two")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("/btw quick one")  # Enter while the tool is blocked
    async with asyncio.timeout(5):
        while len(fake.requests) < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)  # sent beside the turn, the gate still closed
    assert not gate.is_set() and repl._running()
    repl._enqueue("two")
    gate.set()
    await repl._wait_idle()
    text = out.getvalue()
    assert "side answer" not in text and btw_text(repl) == "side answer"  # the box, not the window
    assert text.index("turn one done") < text.index("turn two") and "btw · in" in text  # the usage line, counted like any row
    side, last = fake.requests[1], fake.requests[3]
    assert [m.text for m in side["messages"]] == ["quick one"] and side["tools"] == []
    assert all("quick one" not in m.text for m in last["messages"])
    assert rt.loop.turn == 2 and repl.model.turn == 2  # the side question is not a turn
    assert not repl.btw_tasks and not repl._running()


async def test_btw_typed_during_a_side_question_waits_for_it(tmp_path: Path) -> None:
    """/btw while another side question streams is queued like any input (one live buffer) and runs
    from the drain after it: the request order is the display order."""
    fake = FakeProvider([Say("first answer"), Say("second answer")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    await repl._run_input("/btw one", drain=False)  # a task from the idle prompt
    repl._enqueue("/btw two")  # Enter while it streams
    await repl._wait_idle()
    assert btw_text(repl) == "second answer"  # the box shows the latest; the request order is the display order
    assert [m.text for r in fake.requests for m in r["messages"]] == ["one", "two"]


async def test_ctrl_d_warns_first_and_quits_on_the_second_press(tmp_path: Path) -> None:
    """Ctrl-D on an empty prompt prints "press Ctrl-D again to quit" and stays; the second press
    within the window exits; an edit in between — even one undone again — disarms
    (`on_text_changed`), so the next press warns again."""
    from types import SimpleNamespace

    import metro.repl as repl_mod

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    exits: list[dict[str, Any]] = []
    app = SimpleNamespace(exit=lambda **kw: exits.append(kw), invalidate=lambda: None)
    empty = SimpleNamespace(text="", delete=lambda n: None)
    repl._ctrl_d(empty, app)
    assert not exits and "press Ctrl-D again to quit" in out.getvalue()
    buf = repl.pt.default_buffer  # the real one: typing and deleting again is still an edit
    buf.insert_text("x")
    buf.delete_before_cursor(1)
    assert buf.text == ""
    repl._ctrl_d(empty, app)
    assert not exits and out.getvalue().count("press Ctrl-D again") == 2  # a warning, not an exit
    repl._ctrl_d(empty, app)
    assert exits == [{"result": repl_mod._EXIT}]


async def test_ctrl_c_clears_the_line_and_never_quits_without_a_warning(tmp_path: Path) -> None:
    """Regression: Ctrl-C with text cleared it, and the Ctrl-C right after — one gesture, the
    usual "clear" — landed on the empty prompt and quit metro without a word. Now the clearing
    press does not arm the guard: the next press warns like Ctrl-D, the one after it quits, and
    either quit key completes the other's warning."""
    from types import SimpleNamespace

    import metro.repl as repl_mod

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    exits: list[dict[str, Any]] = []
    app = SimpleNamespace(exit=lambda **kw: exits.append(kw), invalidate=lambda: None)
    buf = repl.pt.default_buffer
    buf.insert_text("half a prompt")
    repl._ctrl_c(buf, app)
    assert buf.text == "" and not exits and "again" not in out.getvalue()  # cleared, nothing said
    repl._ctrl_c(buf, app)
    assert not exits and "press Ctrl-C again to quit" in out.getvalue()  # a warning, not an exit
    repl._ctrl_d(SimpleNamespace(text="", delete=lambda n: None), app)  # the other quit key completes it
    assert exits == [{"result": repl_mod._EXIT}]


async def test_btw_beside_the_turn_leaves_the_toolbar_to_it(tmp_path: Path) -> None:
    """A side question beside a turn reports no activity: the toolbar keeps the running tool's
    `⏵ …` instead of flipping to `thinking…` for the side request and then to nothing."""
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("side answer"), Say("turn one done")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("/btw quick one")
    async with asyncio.timeout(5):
        while repl.btw_tasks:  # noqa: ASYNC110 — until the side block is out
            await asyncio.sleep(0.01)
    assert not gate.is_set()  # the tool still runs…
    assert (repl.model.activity or "").startswith("⏵ executing slow")  # …and the toolbar says so
    # …and the step's count is still the turn's own: the side question's usage events never reached the model
    assert repl.model.step_counts(0) == (100, 5) and repl.model.cached == 50
    assert repl._prompt_message()[1] == (repl.theme.pt_style("dim"), " · ↓ 100 · ↑ 5")
    gate.set()
    await repl._wait_idle()


async def test_an_ask_arriving_under_the_btw_box_closes_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The `/btw` box is a modal: its swallow-all is the last of a key's matches, so over a waiting
    permission ask it ate the `y`/`n`/`a` and the turn stalled until the box was closed (the `/btw`
    sweep, A1; the pty scenario is the proof over the real keys). An ask that arrives under an open
    box closes it, and nothing is held — the answer is gone, as after Esc."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    gate = asyncio.Event()
    slow, noisy = FakeTool("Slow", is_read_only=True, block=gate), FakeTool("Noisy")
    fake = FakeProvider([Call("Slow", {"text": "wait"}), Say("side answer"), Call("Noisy", {"text": "bang"}), Say("done")])
    cfg = replace(Config(), no_hooks=True, permission_mode="ask")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    rt.loop.tools.add(noisy)
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    d = driver(repl)
    try:
        d.start_turn("go")
        async with asyncio.timeout(5):
            while not slow.calls:  # noqa: ASYNC110 — the turn's first call is under way: its request is spent
                await asyncio.sleep(0.01)
        await d.submit_during_turn("/btw quick one")
        async with asyncio.timeout(5):
            while not repl.popups.btw:  # noqa: ASYNC110 — the side answer's box, open by itself
                await asyncio.sleep(0.01)
        assert btw_text(repl) == "side answer"
        gate.set()
        async with asyncio.timeout(5):
            while repl.pending is None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert not repl.popups.btw and not repl.btw_deferred  # closed for the ask, nothing held
        d.answer("y")  # the key the box would have swallowed
        await d.wait_idle()
        async with asyncio.timeout(5):
            while repl.turn_task is None or not repl.turn_task.done():  # noqa: ASYNC110 — a failed wait must fail, never hang
                await asyncio.sleep(0.01)
        assert noisy.calls == [{"text": "bang"}] and "done" in repl.out.getvalue()
    finally:
        await repl.rt.aclose()


async def test_a_side_answer_ending_under_a_waiting_question_is_shown_when_it_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other way round: a `/btw` typed while a Question waits. Its answer's box must not open over
    the menu (the same swallowed keys), so the answer is held — a row says so — and its box opens when
    the question is answered (`_btw_show_deferred`)."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Call("Question", SPEC), Say("side answer"), Say("the answer")]))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    d = driver(repl)
    try:
        d.start_turn("go")
        req = await _asked(repl)
        await d.submit_during_turn("/btw side")
        async with asyncio.timeout(5):
            while not repl.btw_deferred:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert not repl.popups.btw and repl.question is req  # held: the menu's keys are its own
        assert "shown when the waiting ask is answered" in repl.out.getvalue()
        d.choose_question()  # Enter
        assert req.future.result() == "Unbounded"
        await d.wait_idle()
        assert repl.popups.btw and not repl.btw_deferred  # the question's `finally` showed the held answer
        assert btw_text(repl) == "side answer"
        assert [b.content for b in _results(repl)] == ["Unbounded"]
    finally:
        await repl.rt.aclose()


async def test_oneshot_is_the_chat_s_name_for_a_side_question(tmp_path: Path) -> None:
    """`/oneshot <question>` runs as `/btw` in a REPL session. The bot's command menu advertises it as
    "ask outside the session; nothing is kept", but only the headless client ran it: here the words
    went to the model as a prompt, tools and transcript and all (the `/btw` sweep, A3; 2026-12-09)."""
    fake = FakeProvider([Say("four")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    d = driver(repl)
    await d.run_input("/oneshot two plus two")
    await d.wait_idle()
    assert btw_text(repl) == "four" and rt.loop.messages == [] and "  oneshot · " in repl.out.getvalue()
    assert len(fake.requests) == 1 and fake.requests[0]["tools"] == []  # a side question: no tools
    await d.run_input("/oneshot")
    assert "usage: /oneshot <question>" in repl.out.getvalue()


async def test_usage_shows_the_side_questions_apart_from_the_turns(tmp_path: Path) -> None:
    """A side question is the whole system prompt each, and was in no total. The loop keeps the side
    questions' spend apart (`side_usage`) and `/usage` shows it under the turns' line, which it does not
    move (the `/btw` sweep, A2; the user's choice: no record in the session file)."""
    fake = FakeProvider([Say("one"), Say("side"), Say("side again")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    d = driver(repl)
    d.start_turn("hello")
    await d.wait_idle()
    await d.run_input("/usage")
    assert "turns 1 · in 150 · out 5" in repl.out.getvalue() and "side questions" not in repl.out.getvalue()
    for question in ("quick", "another"):
        await d.run_input(f"/btw {question}")
        await d.wait_idle()
    repl.out.seek(0)
    repl.out.truncate()
    await d.run_input("/usage")
    said = repl.out.getvalue()
    assert "turns 1 · in 150 · out 5" in said  # the turns' line, as it was
    assert "side questions 2 · in 300 · out 10 · cache 100" in said and "not in the turns' totals" in said


async def test_btw_reports_a_broken_stream_as_a_line(tmp_path: Path) -> None:
    """A fault in the side request that is not a ProviderError becomes a `✗ …` line, as in a
    turn (`run_turn`'s rule): the side-question task ends cleanly, never silently."""

    class Boom(FakeProvider):
        async def stream(self, **kw: Any) -> AsyncIterator[ProviderEvent]:
            self.requests.append(kw)
            raise RuntimeError("sdk exploded")
            yield  # never reached: it makes this an async generator

    rt = build_runtime(Config(), tmp_path, provider=Boom([]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    await repl._run_input("/btw what", drain=False)  # a task from the idle prompt
    await repl._wait_idle()
    assert repl.turn_task is not None and repl.turn_task.exception() is None
    assert btw_text(repl) == "✗ RuntimeError: sdk exploded"  # the box, in the theme's red
    repl._close_btw()
    assert not repl.popups.btw


async def test_btw_beside_the_turn_shows_a_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A retrying side request says so in a dim `btw: retry …` line (a turn's `⟳ retry`), then
    answers. The backoff is patched to zero rather than `asyncio.sleep`: the REPL's ticker
    sleeps too, and a stub that never suspends starves the loop."""
    from conftest import Fail, retryable

    monkeypatch.setattr("metro.loop.backoff_delay", lambda attempt: 0.0)

    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    fake = FakeProvider([Call("slow", {"text": "x"}), Fail(retryable("429")), Say("side answer"), Say("done")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(slow)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("/btw quick one")
    async with asyncio.timeout(5):
        while repl.btw_tasks:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    text = out.getvalue()
    assert "btw: ⟳ retry 1 in" in text and "429" in text and btw_text(repl) == "side answer"
    gate.set()
    await repl._wait_idle()


async def test_a_turn_dying_in_the_handler_releases_a_side_question(tmp_path: Path) -> None:
    """A fault in the frontend's own handling kills the turn without its `TurnFinished`: the ●
    it leaves is nobody's to recolour, so `_turn`'s finally closes it, and a side question
    asked beside it still prints — the REPL is not left reading "running"."""
    from metro.types import ToolCallStarted

    fake = FakeProvider([Call("slow", {"text": "x"}), Say("side answer")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("slow"))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl.printer.color = True  # the ●s are only registered with colour on
    orig = repl.printer.handle

    async def handle(ev: Any) -> None:
        await orig(ev)
        if isinstance(ev, ToolCallStarted):  # the call line and its ● are out, the tool never runs
            raise RuntimeError("render bug")

    repl.printer.handle = handle  # type: ignore[method-assign]
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while not repl.turn_task.done():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    assert isinstance(repl.turn_task.exception(), RuntimeError)  # the turn died, as designed
    assert repl.printer.calls_in_flight is False  # …and did not leave its ● open
    await repl._submit_during_turn("/btw quick one")
    async with asyncio.timeout(5):
        while repl.btw_tasks:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    assert btw_text(repl) == "side answer" and not repl._running()


async def test_no_status_prints_the_queue_count(tmp_path: Path) -> None:
    """Without a toolbar (`--no-status`) the queue's row is the only sign that Enter during a turn was taken —
    the same row as with one (until 2026-12-18 it was the bare count here, nothing with a toolbar)."""
    fake = FakeProvider([Say("done")])
    cfg = replace(Config(), no_status=True)
    rt = build_runtime(cfg, tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._enqueue("later")
    assert "(queued #1: later — waits for the turn)" in out.getvalue()


async def test_resume_choices_are_scanned_off_the_keystroke(tmp_path: Path) -> None:
    """`/resume` completion never scans transcripts on the keystroke: the first call returns at
    once (empty), the scan runs in a thread and lands for the next keystroke; a prompt change
    while it runs drops its result, and the next call scans again."""
    from conftest import collect

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("ok")]))
    await collect(rt.loop, "q")  # the runtime's own session, on disk
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    assert repl._session_choices() == []  # nothing on the keystroke
    await asyncio.gather(*repl._tasks)
    choices = repl._session_choices()
    assert [c[0] for c in choices] == [m.id for m in list_sessions(cwd=tmp_path, limit=8)]
    assert choices == [(rt.session.id, "1 turns · q")]  # its own session, saved by the turn
    repl._sessions = None
    repl._session_choices()  # a scan on its way…
    repl._sessions = None  # …the prompt changed again before it landed
    await asyncio.gather(*repl._tasks)
    assert repl._sessions is None  # dropped, not landed into the newer prompt
    assert repl._session_choices() == []  # a fresh scan
    await asyncio.gather(*repl._tasks)
    assert repl._sessions


async def test_btw_without_a_question_prints_usage(tmp_path: Path) -> None:
    fake = FakeProvider([])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/btw", ""], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    assert "usage: /btw <question>" in out.getvalue() and not fake.requests


async def test_btw_is_cancel_safe(tmp_path: Path) -> None:
    """Ctrl-C during a side question ends it like a turn: the partial answer is rendered, the
    line is marked cancelled, and nothing is kept either way."""
    gate = asyncio.Event()

    class SlowSay(FakeProvider):
        async def stream(self, **kw: Any) -> AsyncIterator[ProviderEvent]:
            self.requests.append(kw)
            yield MessageStart(Usage(input_tokens=10))
            yield TextDelta("partial")
            await gate.wait()
            yield MessageDone(Message(role=Role.ASSISTANT, content=[TextBlock("partial never")]))

    fake = SlowSay([])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    await repl._run_input("/btw slow one", drain=False)  # a task from the idle prompt
    async with asyncio.timeout(5):
        while not fake.requests:  # noqa: ASYNC110 — the request is out: the cancel lands mid-stream
            await asyncio.sleep(0.01)
    repl._cancel()  # what the c-c binding does
    await repl._wait_idle()
    assert btw_text(repl) == "partial" and "never" not in btw_text(repl) and rt.loop.messages == [] and not repl._running()
    assert repl.popups.btw and repl.btw_cancelled  # the partial answer is shown, its title marked `⏹`


async def test_the_btw_box_takes_half_the_screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`/btw`'s box is half the terminal's rows, less its frame (the user, 2026-12-10: a fixed twelve rows
    was a slit on a tall terminal and most of a small one) — four at the least; PgDn pages by the same number."""
    from prompt_toolkit.data_structures import Size

    repl = ScriptedRepl(
        Config(), tmp_path, script=[], runtime=build_runtime(Config(), tmp_path, provider=FakeProvider([])), out=io.StringIO(), history=None
    )
    try:
        monkeypatch.setattr(repl.pt.app.output, "get_size", lambda: Size(rows=40, columns=80))
        assert repl._btw_rows() == 17  # half of forty, less the frame's three rows
        monkeypatch.setattr(repl.pt.app.output, "get_size", lambda: Size(rows=8, columns=80))
        assert repl._btw_rows() == 4
    finally:
        await repl.rt.aclose("exit")


async def test_the_btw_box_scrolls_a_long_answer_and_closes_like_the_other_popups(tmp_path: Path) -> None:
    """A long side answer is a window of `ANSWER_ROWS` rows: `j`/`k` move it (never above the top),
    the box closes with Esc (`_close_btw`, what the binding does), and opening the effort slider
    closes it — one popup at a time. The box's rows are the markdown's, so the text is read off them."""
    from metro.widgets import ANSWER_ROWS, answer_text

    answer = "\n".join(f"- item {i}" for i in range(40))  # a list: one row an item (rich's own blank row above it)
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say(answer)]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    await repl._run_input("/btw long one", drain=False)
    await repl._wait_idle()
    assert repl.popups.btw and len(repl.btw_answer) == 41 and repl.btw_scroll == 0  # rich's blank row, then the forty items

    def shown() -> list[str]:
        return fragment_list_to_text(answer_text(repl.btw_answer, repl.btw_scroll, "")).split("\n")

    first = shown()
    assert "item 0" in first[2] and first[-2].strip(" │") == "…" and len(first) == ANSWER_ROWS + 2  # the frame's two
    repl._scroll_btw(-5)  # k above the top: nowhere to go
    assert repl.btw_scroll == 0
    repl._scroll_btw(1)  # j
    assert repl.btw_scroll == 1 and shown()[1].strip(" │") == "…" and "item 0" in shown()[2]
    for _ in range(40):
        repl._scroll_btw(ANSWER_ROWS)  # PgDn to the end
    end = shown()
    assert "item 39" in end[-2] and "…" not in end[-2] and end[1].strip(" │") == "…"  # the last page: more above, none below
    repl._toggle_effort_slider()  # Ctrl-T: the slider opens, the box gives way
    assert repl.effort_pick is not None and not repl.popups.btw
    repl._cancel_effort_slider()
    repl._show_btw("again", None)
    assert fragment_list_to_text(repl.btw_answer[0]) == "again" and repl.btw_scroll == 0  # a new answer: the top again
    repl._close_btw()  # Esc
    assert not repl.popups.btw


# -- a prompt typed during the turn joins it ------------------------------------------------------


async def test_a_prompt_typed_during_a_turn_joins_it(tmp_path: Path) -> None:
    """A plain prompt typed while a tool runs is echoed at once with "(joins the running turn)"
    and handed to the loop: the model reads it with the tool's result, no turn is queued, and
    the drain finds nothing to run afterwards. A slash command still waits in the queue, and
    `/queue list` lists both kinds (the bare form is the picker: `test_queue.py`)."""
    gate = asyncio.Event()
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("done with both")])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("slow", block=gate))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("first")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("also check the tests")
    await repl._submit_during_turn("/usage")  # a command: queued, as before
    await repl._submit_during_turn("/nope")  # an unknown one: not a prompt, not queued
    assert rt.loop.pending_injections == ["also check the tests"]
    assert list(repl.queue) == ["/usage"]
    text = out.getvalue()
    assert "> also check the tests" in text and "(joins the running turn)" in text
    assert "unknown command or skill: /nope" in text
    queue_cmd = parse_slash("/queue list")
    assert queue_cmd is not None
    await repl._command(queue_cmd)
    assert "1. also check the tests  (joins the running turn)" in out.getvalue()
    assert "2. /usage" in out.getvalue()
    gate.set()
    await repl._wait_idle()
    second = fake.requests[1]["messages"]  # the request after the tool result
    assert any("The user sent this while you were working: also check the tests" in m.text for m in second)
    assert rt.loop.turn == 1 and rt.loop.pending_injections == [] and not repl.queue


async def test_a_prompt_the_turn_never_delivered_runs_as_the_next_turn(tmp_path: Path) -> None:
    """Typed while the model's final response streams: no tool step follows, nothing delivers it,
    so the drain runs it as the next turn — already echoed, once."""
    gate = asyncio.Event()

    class SlowSay(FakeProvider):
        async def stream(self, **kw: Any) -> AsyncIterator[ProviderEvent]:
            if not self.requests:  # the first response streams, then waits
                self.requests.append(kw)
                yield MessageStart(Usage(input_tokens=10))
                yield TextDelta("first")
                await gate.wait()
                yield MessageDone(Message(role=Role.ASSISTANT, content=[TextBlock("first")]))
                return
            async for ev in super().stream(**kw):
                yield ev

    fake = SlowSay([Say("second answer")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("first")
    async with asyncio.timeout(5):
        while repl.printer.buffered_chars == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("and this too")
    gate.set()
    await repl._wait_idle()
    assert rt.loop.turn == 2 and rt.loop.pending_injections == []
    assert fake.requests[1]["messages"][-1].text == "and this too"  # a turn of its own
    assert out.getvalue().count("> and this too") == 1


async def test_ctrl_c_drops_a_pending_injection_with_the_queue(tmp_path: Path) -> None:
    gate = asyncio.Event()
    fake = FakeProvider([Call("slow", {"text": "x"})])
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("slow", block=gate))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("first")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("late")
    repl._cancel()
    await repl._wait_idle()
    assert rt.loop.pending_injections == []
    assert "cancelled (1 queued dropped)" in out.getvalue()


async def test_an_injection_typed_during_a_turn_the_drain_started_runs_too(tmp_path: Path) -> None:
    """The drain runs a pending injection as a turn of its own — and a prompt typed during *that*
    turn is not stranded: the drain takes pending injections again after every turn and command,
    until nothing is left."""
    gates = [asyncio.Event(), asyncio.Event()]  # one per turn whose final stream waits

    class SlowSay(FakeProvider):
        async def stream(self, **kw: Any) -> AsyncIterator[ProviderEvent]:
            n = len(self.requests)
            if n <= 1:  # the first two turns stream, then wait on their gate
                self.requests.append(kw)
                yield MessageStart(Usage(input_tokens=10))
                yield TextDelta(f"turn {n + 1}")
                await gates[n].wait()
                yield MessageDone(Message(role=Role.ASSISTANT, content=[TextBlock(f"turn {n + 1}")]))
                return
            async for ev in super().stream(**kw):
                yield ev

    fake = SlowSay([Say("turn 3")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    repl._start_turn("one")
    async with asyncio.timeout(5):
        while repl.printer.buffered_chars == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await repl._submit_during_turn("two")  # no tool step follows: pending for the drain
    gates[0].set()
    async with asyncio.timeout(5):
        while len(fake.requests) < 2 or repl.printer.buffered_chars == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)  # the drain started turn two, which is streaming
    await repl._submit_during_turn("three")  # typed during the turn the drain started
    gates[1].set()
    await repl._wait_idle()
    assert rt.loop.turn == 3 and not rt.loop.pending_injections and not repl._running()
    assert fake.requests[2]["messages"][-1].text == "three"
    assert out.getvalue().count("> three") == 1


async def test_the_injection_note_names_the_next_turn_when_no_turn_runs(tmp_path: Path) -> None:
    """Typed while only a side question streams, a prompt can join nothing: it runs as the next
    turn once the side question is done, and the note says so."""
    fake = FakeProvider([Say("side answer"), Say("then this")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    await repl._run_input("/btw quick one", drain=False)  # a side question from the idle prompt
    await repl._submit_during_turn("later")
    assert "(runs as the next turn)" in out.getvalue()
    await repl._wait_idle()
    assert rt.loop.turn == 1 and not rt.loop.pending_injections
    assert fake.requests[1]["messages"][-1].text == "later"


async def test_repl_save_and_resume_a_context(tmp_path: Path) -> None:
    """/save <name> keeps the context here; /resume <name> puts it back — the model's next turn
    carries the restored list only; a bare /save lists what is saved; a name that is neither a
    context nor a session is said so; a later resume of the session lands on the restored list."""
    fake = FakeProvider([Say("first"), Say("second"), Say("third")])
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(
        cfg,
        tmp_path,
        script=["one", "/save a", "two", "/resume a", "three", "/save", "/resume nope"],
        runtime=rt,
        out=out,
        history=None,
    )
    assert await repl.run() == 0
    text = out.getvalue()
    assert "saved the context a (2 messages)" in text and "resumed the context a (2 messages)" in text
    assert [m.text for m in fake.requests[2]["messages"]] == ["one", "first", "three"]  # "two" is behind
    assert "saved here: a (2 messages, after 'one')" in text
    assert "cannot resume: " in text
    assert repl._session_choices()[0] == ("a", "saved context · 2 messages")  # offered first
    rt2 = resume_runtime(cfg, find_session(rt.session.id), cwd=tmp_path)
    assert [m.text for m in rt2.loop.messages] == ["one", "first", "three", "third"]  # the restored list, then the turn
    assert set(rt2.loop.checkpoints) == {"a"}
    await rt2.aclose()


async def test_hooks_command_lists_them(tmp_path: Path) -> None:
    """/hooks: the configured hooks per event with their matcher, a non-default timeout and the
    async ones marked, the loading problems after; off with --no-hooks, a line when there are none."""
    from metro.hooks import Hook, HookGroup, Hooks

    cfg = replace(Config(), no_hooks=True)  # the user's settings are not the test's
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["/hooks"], runtime=rt, out=out, history=None)
    await repl.run()
    assert "hooks are off (--no-hooks)" in out.getvalue()

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    rt.hooks = Hooks(  # type: ignore[assignment]
        {
            "PreToolUse": (HookGroup("Bash", (Hook("echo pre", timeout=5),)),),
            "Stop": (HookGroup(None, (Hook("notify.sh", async_=True),)),),
        },
        cwd=tmp_path,
        session_id="s",
        transcript_path=tmp_path / "t.jsonl",
    )
    rt.hooks.problems.append("settings.json: PreToolUse: a hook without a command")
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/hooks"], runtime=rt, out=out, history=None)
    await repl.run()
    text = out.getvalue()
    assert "PreToolUse · Bash: echo pre  [5s]" in text and "Stop: notify.sh  [async]" in text
    assert "! settings.json: PreToolUse: a hook without a command" in text


async def test_a_resumed_start_says_so_and_a_fresh_one_does_not(tmp_path: Path) -> None:
    """`metro --resume` opens on a fresh page with the banner, the line under it naming the session,
    its turns and its messages — and then the transcript itself in the scrollback, as the live REPL
    drew it, for the terminal to scroll; a fresh session prints no such line and no rows."""
    from conftest import collect

    from metro.app import resume_runtime
    from metro.session import find_session

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("done")]))
    await collect(rt.loop, "first")
    await rt.aclose()
    meta = find_session("latest", cwd=tmp_path)
    resumed = resume_runtime(Config(), meta, provider=FakeProvider([]))
    out = io.StringIO()
    await ScriptedRepl(Config(), tmp_path, script=["/exit"], runtime=resumed, out=out, history=None).run()
    n = len(resumed.loop.messages)  # the prompt and the answer
    text = out.getvalue()
    assert f"resumed session {meta.id} · 1 turns · {n} messages" in text and n == 2
    assert "> first\ndone\n" in text and "in 150  · out 5  · ctx 155/1.0M  · cache 50  · 1 api turn" in text  # `Printer.replay`
    fresh = io.StringIO()
    rt2 = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    await ScriptedRepl(Config(), tmp_path, script=["/exit"], runtime=rt2, out=fresh, history=None).run()
    assert "resumed session" not in fresh.getvalue() and "api turn" not in fresh.getvalue()


async def test_resume_by_id_draws_a_transcript_this_screen_has_not_shown(tmp_path: Path) -> None:
    """/resume <id>: the other session's transcript is drawn under the `resumed` line, as `--resume`
    draws it at the start; a session this screen already shows — reloaded by id, or bare /resume
    landing on the one whose rows were printed live — is not drawn twice."""
    from conftest import Say, collect

    a = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one")]))
    await collect(a.loop, "hi")
    await a.aclose()
    b = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("two")]))
    out = io.StringIO()
    script = ["hey", f"/resume {a.session.id}", f"/resume {a.session.id}", "/resume", "/exit"]
    repl = ScriptedRepl(Config(), tmp_path, script=script, runtime=b, out=out, history=None)
    assert await repl.run() == 0
    text = out.getvalue()
    assert f"resumed {a.session.id} (2 messages)\n> hi\none\n" in text
    assert text.count("> hi\n") == 1 and text.count("> hey\n") == 1  # the reloads of what is on screen add nothing


def test_restart_argv_names_the_session_afresh_and_keeps_the_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """`os.execve`'s command: this interpreter, `-m metro`, the start's flags — any `--resume` (with
    its id, as `--resume=id`, or bare before another flag) dropped — and the session named afresh
    at the end; None resumes nothing (a session that recorded nothing)."""
    from metro.repl import restart_argv

    monkeypatch.setattr(sys, "argv", ["metro", "--no-mcp", "--resume", "abc", "--model", "m"])
    assert restart_argv("sid") == [sys.executable, "-m", "metro", "--no-mcp", "--model", "m", "--resume", "sid"]
    monkeypatch.setattr(sys, "argv", ["metro", "--resume=abc", "--no-hooks"])
    assert restart_argv(None) == [sys.executable, "-m", "metro", "--no-hooks"]
    monkeypatch.setattr(sys, "argv", ["metro", "--resume", "--no-mcp"])
    assert restart_argv("sid") == [sys.executable, "-m", "metro", "--no-mcp", "--resume", "sid"]
    monkeypatch.setattr(sys, "argv", ["metro"])
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert restart_argv("sid") == [sys.executable, "--resume", "sid"]


def test_source_fingerprint_reads_the_package_and_nothing_without_a_dir(tmp_path: Path) -> None:
    from metro.repl import source_fingerprint

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / "src" / "notes.txt").write_text("not code\n")
    assert source_fingerprint(tmp_path / "src") == {"a.py": ((tmp_path / "src" / "a.py").stat().st_mtime_ns, 6)}
    assert source_fingerprint(tmp_path / "elsewhere") is None and source_fingerprint(None) is None


async def test_restart_execs_the_successor_with_the_session_and_closes_the_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """/restart at an idle prompt: the runtime is closed as an exit closes it (MCP down, the SessionEnd
    hooks with the reason "restart"), the note names the session, and `os.execve` replaces the
    process by `python -m metro --resume <id>` with `RESTART_ENV` set for the successor. When the
    sources do not import, the restart is refused and said so, nothing is closed, and the REPL
    goes on to its `/exit`."""
    import metro.repl as repl_mod

    calls: list[tuple[str, list[str], dict[str, str]]] = []

    def fake_execve(path: str, argv: list[str], env: dict[str, str]) -> None:
        calls.append((path, argv, env))
        raise OSError("no exec in a test")

    monkeypatch.setattr(os, "execve", fake_execve)
    monkeypatch.setattr(sys, "argv", ["metro", "--no-mcp"])
    monkeypatch.setattr(repl_mod, "startable", lambda root: None)
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("one")]))
    rt.mcp = FakeMCP()
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["hi", "/restart", "/exit"], runtime=rt, out=out, history=None)
    assert await repl.run() == 1  # the exec failed in the test: the REPL exits, saying how to come back
    sid = rt.session.id
    path, argv, env = calls[0]
    assert len(calls) == 1 and path == sys.executable
    assert argv == [sys.executable, "-m", "metro", "--no-mcp", "--resume", sid]
    assert env == {**os.environ, repl_mod.RESTART_ENV: "1"}
    assert rt.mcp.closes == 1
    text = out.getvalue()
    assert f"restarting metro (requested) · session {sid}" in text and "restart failed" in text
    assert f"resume: metro --resume {sid}" in text

    monkeypatch.setattr(repl_mod, "startable", lambda root: "SyntaxError: the tree is broken")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("two")]))
    rt.mcp = FakeMCP()
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["hey", "/restart", "/exit"], runtime=rt, out=out, history=None)
    assert await repl.run() == 0
    assert "not restarting: the sources do not import — SyntaxError: the tree is broken" in out.getvalue()
    assert repl.restart_why is None and rt.mcp.closes == 1  # closed by the exit, once
    assert repl._script == []  # the REPL went on to its /exit — a refusal never ends the session


async def test_a_turn_that_changed_the_sources_restarts_at_once_carrying_a_draft(tmp_path: Path) -> None:
    """The turn task's end is when `auto_restart` looks at the fingerprint: it moved → `restart_why`
    is set and the prompt app is told to return `_RESTART` — a draft on the line does not hold it
    back (`_restart` reads it off the buffer and the successor gets it back on the line), something
    still running does; `[repl] auto_restart = false` never looks. A refused restart is not retried
    until the tree moves again."""
    from types import SimpleNamespace

    import metro.repl as repl_mod

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("x = 1\n")
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None, sources_dir=src)
    exits: list[object] = []
    repl.pt = SimpleNamespace(  # type: ignore[assignment]
        app=SimpleNamespace(is_running=True, exit=lambda **kw: exits.append(kw["result"])), default_buffer=SimpleNamespace(text="")
    )
    repl._restart_if_due()
    assert repl.restart_why is None and not exits  # nothing moved
    repl._turn_sources = repl_mod.source_fingerprint(src)  # a turn starts (`_turn`): its end is compared against this
    (src / "b.py").write_text("y = 2\n")  # …and writes the sources
    repl.pt.default_buffer.text = "half a prompt"
    repl._restart_if_due()
    assert repl.restart_why == "the sources changed" and exits == [repl_mod._RESTART]  # the draft does not wait
    assert "once the line is empty" not in out.getvalue()
    # something still running holds it
    exits.clear()
    repl.turn_task = SimpleNamespace(done=lambda: False)
    repl._restart_if_due()
    assert not exits
    repl.turn_task = None
    # refused: the flag cleared, the turn's baseline moved (`_restart`'s refused branch) — the same
    # tree does not ask again
    repl.restart_why = None
    repl._turn_sources = repl_mod.source_fingerprint(src)
    repl._restart_if_due()
    assert repl.restart_why is None
    # off by config: never looks
    repl.cfg = replace(repl.cfg, auto_restart=False)
    (src / "c.py").write_text("z = 3\n")
    repl._restart_if_due()
    assert repl.restart_why is None


async def test_a_cancelled_turn_never_auto_restarts_even_if_it_changed_the_sources(tmp_path: Path) -> None:
    """Ctrl-C on a turn that wrote metro's own sources: no restart — the user stopped it, and a
    restart is a continuation they did not ask for (the user: "metro is restarted on ctrl-c, when
    cancelling the turn", 2026-12-03). The baseline moves on, so the next turn that ends on its
    own compares against now and restarts if the tree moved again; a `/restart` queued behind the
    cancelled turn still goes — that one was asked for."""
    from types import SimpleNamespace

    import metro.repl as repl_mod

    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("x = 1\n")
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None, sources_dir=src)
    exits: list[object] = []
    repl.pt = SimpleNamespace(  # type: ignore[assignment]
        app=SimpleNamespace(is_running=True, exit=lambda **kw: exits.append(kw["result"])), default_buffer=SimpleNamespace(text="")
    )
    repl._restart_if_due()
    (src / "b.py").write_text("y = 2\n")  # the turn wrote the sources before the Ctrl-C
    repl.turn_cancelled = True
    repl._restart_if_due()
    assert repl.restart_why is None and exits == []
    assert "the sources changed during the cancelled turn" in out.getvalue()  # said, not silent: /restart loads them
    repl.turn_cancelled = False
    repl._turn_sources = repl_mod.source_fingerprint(src)  # the next turn's start, as `_turn` sets it
    repl._restart_if_due()  # its end, nothing new written: the cancelled turn's write comes in now
    assert repl.restart_why == "the sources changed" and exits == [repl_mod._RESTART]
    repl.restart_why, exits = None, []
    repl._turn_sources = repl_mod.source_fingerprint(src)
    repl._restart_if_due()
    assert (
        repl.restart_why is None and exits == []
    )  # a read-only turn after a parallel session's edits: no restart of this REPL (2026-12-04)
    (src / "other.py").write_text("q = 0\n")  # the other session writes again
    repl._turn_sources = repl_mod.source_fingerprint(src)  # …and this REPL's turn starts after it
    repl._restart_if_due()
    assert repl.restart_why is None and exits == []
    (src / "c.py").write_text("z = 3\n")  # this turn writes
    repl._restart_if_due()
    assert repl.restart_why == "the sources changed" and exits == [repl_mod._RESTART]


async def test_a_restarted_successor_keeps_the_screen_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`RESTART_ENV` in the environment marks the successor of a restart: no clear, no banner — the
    predecessor's page stays as the context — the note says `restarted metro <version> · session …`
    instead of `resumed session …`, the transcript is not drawn again (its rows are on screen), and
    the marker is consumed — nothing this process spawns sees it."""
    from metro.types import Role, TextBlock, Usage, user_message

    messages = [user_message("first"), Message(Role.ASSISTANT, [TextBlock("one")], usage=Usage(input_tokens=5, output_tokens=1))]
    rt = build_runtime(replace(Config(), no_hooks=True), tmp_path, provider=FakeProvider([]), messages=messages)
    monkeypatch.setenv("METRO_RESTART", "1")
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/exit"], runtime=rt, out=out, history=None)
    await repl.run()
    text = out.getvalue()
    assert repl.restarted and "METRO_RESTART" not in os.environ
    assert f"restarted metro {__version__} · session {rt.session.id} · 0 turns · 2 messages" in text
    assert "resumed session" not in text and " via " not in text  # no resume, no banner
    assert "> first" not in text and "api turn" not in text


async def test_a_restart_carries_the_live_effort_and_the_successor_starts_there(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user, 2026-12-05: "effort should be saved between restarts". A level picked live (Ctrl-T,
    `/effort`) lived on the provider in memory, and the auto-restart that follows a turn which changed
    the sources dropped it back to the file's default. It goes along through the environment, as the
    draft does — only when it differs from what the successor would start with — and is consumed there."""
    import metro.repl as repl_mod

    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(os, "execve", lambda p, a, e: calls.append((p, list(a), dict(e))))
    monkeypatch.setattr(sys, "argv", ["metro", "--no-mcp"])
    monkeypatch.setattr(repl_mod, "startable", lambda root: None)
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("one")]))
    rt.mcp = FakeMCP()
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    default = cfg.active_provider().effort
    assert default in EFFORT_LEVELS  # the fixture's own premise
    await repl._restart("test")
    assert calls[0][2] == {**os.environ, repl_mod.RESTART_ENV: "1"}  # untouched: the default needs no carry
    repl._set_effort("high" if default != "high" else "low")
    await repl._restart("test")
    assert calls[1][2][repl_mod.RESTART_EFFORT_ENV] == repl.model.effort != default
    # the successor: the carried level is applied at its start and the marker is consumed
    monkeypatch.setenv(repl_mod.RESTART_EFFORT_ENV, repl.model.effort)
    monkeypatch.setenv(repl_mod.RESTART_ENV, "1")
    rt2 = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    repl2 = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt2, out=io.StringIO(), history=None)
    assert repl2.model.effort == repl.model.effort and repl2.restart_effort == repl.model.effort
    assert repl_mod.RESTART_EFFORT_ENV not in os.environ
    assert repl2.cfg.active_provider().effort == default  # the file is not rewritten: the carry is per restart


async def test_a_restart_carries_the_live_permission_mode_and_the_successor_starts_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user, 2026-12-11: "yolo mode still asks". A mode picked live (Shift+Tab) lived on the policy in memory,
    and the auto-restart that follows a turn which changed the sources brought the session back in the startup
    mode — the record shows `permission: yolo` right before a resume and `auto` after it, and the classifier
    asked again. The live mode goes along through the environment, as the effort does; the successor starts
    in it, and a value that is not a mode is ignored."""
    import metro.repl as repl_mod

    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(os, "execve", lambda p, a, e: calls.append((p, list(a), dict(e))))
    monkeypatch.setattr(sys, "argv", ["metro", "--no-mcp"])
    monkeypatch.setattr(repl_mod, "startable", lambda root: None)
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("one")]))
    rt.mcp = FakeMCP()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    assert repl.model.mode == "auto"  # the fixture's premise: the startup mode is not yolo
    repl._cycle_permission_mode()  # auto → ask
    repl._cycle_permission_mode()  # ask → yolo
    assert repl.model.mode == "yolo" and rt.loop.permissions.mode == "yolo"
    await repl._restart("test")
    assert calls[0][2][repl_mod.RESTART_MODE_ENV] == "yolo"
    # the successor: the carried mode is applied at its start, and the marker is consumed
    monkeypatch.setenv(repl_mod.RESTART_MODE_ENV, "yolo")
    monkeypatch.setenv(repl_mod.RESTART_ENV, "1")
    repl2 = ScriptedRepl(
        cfg, tmp_path, script=[], runtime=build_runtime(cfg, tmp_path, provider=FakeProvider([])), out=io.StringIO(), history=None
    )
    assert repl2.model.mode == "yolo" and repl2.rt.loop.permissions.mode == "yolo" and repl2.cfg.permission_mode == "yolo"
    assert repl_mod.RESTART_MODE_ENV not in os.environ
    monkeypatch.setenv(repl_mod.RESTART_MODE_ENV, "yolo-ish")  # not a mode: the startup mode stands
    repl3 = ScriptedRepl(
        cfg, tmp_path, script=[], runtime=build_runtime(cfg, tmp_path, provider=FakeProvider([])), out=io.StringIO(), history=None
    )
    assert repl3.model.mode == "auto" and repl_mod.RESTART_MODE_ENV not in os.environ


async def test_a_folder_new_to_metro_is_offered_init_and_trust_at_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user, 2026-12-10: "add prompt to init & trust folder, if run from new project". A folder with no
    instructions file — metro's or another tool's, here or above it — is offered once: the menu is a task of
    its own over the first prompt, as `/exit`'s worktree menu (nothing waits on a future with no prompt up:
    the `/init` freeze's lesson). `Trust only` trusts and writes no file. No offer for a folder that has a
    `METRO.md`, a restart's successor, the switch off, or a terminal nobody can ask on; another tool's file
    alone is no instructions file to metro, so a folder with only that one is offered (pt-ngfw's case)."""
    from metro.config import cwd_trusted

    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    cfg = replace(Config(), no_hooks=True, no_mcp=True)

    def fresh(folder: Path, c: Config = cfg) -> ScriptedRepl:
        return ScriptedRepl(
            c, folder, script=[], runtime=build_runtime(c, folder, provider=FakeProvider([])), out=io.StringIO(), history=None
        )

    repo = tmp_path / "new"
    repo.mkdir()
    repl = fresh(repo)
    others: list[ScriptedRepl] = []
    try:
        repl._offer_startup()
        async with asyncio.timeout(5):
            while repl.question is None:  # noqa: ASYNC110 — the menu opens once the task has run
                await asyncio.sleep(0.01)
        labels = [o.label for o in repl.question.spec.options]
        assert labels == ["Init + trust", "Trust only", "Init only", "Not now"]
        assert repl.question.spec.default == "Init + trust" and "Trust lets" in repl.question.spec.context
        repl.question.future.set_result("Trust only")
        await asyncio.gather(*repl._tasks)
        assert cwd_trusted(repo) and repl.rt.trusted and not (repo / "METRO.md").exists()  # trusted, no file

        has, succ, off, pipe, theirs = (tmp_path / n for n in ("has", "succ", "off", "pipe", "theirs"))
        for d in (has, succ, off, pipe, theirs):
            d.mkdir()
        (has / "METRO.md").write_text("# metro's own\n")
        made = [fresh(has)]
        successor = fresh(succ)
        successor.restarted = True
        made.append(successor)
        made.append(fresh(off, replace(cfg, startup_offer=False)))
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        made.append(fresh(pipe))
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
        made.append(fresh(pipe))
        others += made
        for r in made[:3]:
            r._offer_startup()
        made[3]._offer_startup()  # built and asked while no terminal could answer
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        assert all(not r._tasks and r.question is None for r in made)
        # another tool's file alone: metro reads none of it, so the folder is new to metro (pt-ngfw's case)
        other = fresh(theirs)
        others.append(other)
        (theirs / "CLAUDE.md").write_text("# another tool's\n")
        other._offer_startup()
        async with asyncio.timeout(5):
            while other.question is None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        other.question.future.set_result("Not now")
        await asyncio.gather(*other._tasks)
        assert not (theirs / "METRO.md").exists() and not cwd_trusted(theirs)  # `Not now` changes nothing
    finally:
        await repl.rt.aclose("exit")
        for r in others:
            await r.rt.aclose("exit")


async def test_under_scroll_metro_a_finished_turn_folds_its_tool_rows_into_one_line(tmp_path: Path) -> None:
    """The user, 2026-12-11: "after the answer is complete, collapse all tool outputs in repl to single line
    with files read, tools used" (`[repl] collapse_tools`, the live default; a scripted test says
    `collapse=True`). A finished turn with an answer shows no call row in the window: its recap's count row
    says what they were. The viewer's renderer is never folded — Ctrl-O has every row."""
    from metro.recap import turn_recaps
    from metro.transcript import answered_turns, render_transcript_lines

    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")
    (tmp_path / "a.py").write_text("a = 1\n")
    provider = FakeProvider(
        [Call("Read", {"path": "a.py"}), Call("Read", {"path": "b.py"}), Call("Bash", {"command": "echo ok"}), Say("all fixed.")]
    )
    rt = build_runtime(cfg, tmp_path, provider=provider)
    repl = ScriptedRepl(
        cfg, tmp_path, script=["fix it", "/exit"], scroll="metro", collapse=True, runtime=rt, out=io.StringIO(), history=None
    )
    await repl.run()
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    text = "\n".join(rows)
    assert "> fix it" in rows and "all fixed." in rows
    assert "● Read (a.py)" not in text and "● Bash (echo ok)" not in text and "⎿" not in text  # folded
    assert "3 tool calls · 1 failed · Read 2 (a.py, b.py) · Bash 1" in text  # what they were: a missing file is the failure
    assert answered_turns(rt.loop.messages, turn_recaps(rt.loop.messages)) == frozenset(range(len(rt.loop.messages)))
    viewer = "\n".join(fragment_list_to_text(line) for line in render_transcript_lines(rt.loop.messages, thinking=False))
    assert "● Read (a.py)" in viewer and "● Bash (echo ok)" in viewer  # Ctrl-O: every row


async def test_under_scroll_metro_the_stream_stays_empty_and_the_window_holds_the_transcript(tmp_path: Path) -> None:
    """`scroll = metro`: the Printer is silent — the stream gets nothing, not the banner — and the
    conversation window's text is the transcript as the viewer renders it (the `> ` prompt, the call,
    the answer, the usage line) under the banner (`_convo_head`), following at its end; a resumed
    session replays nothing: the window has it from the list."""
    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")
    provider = FakeProvider([Call("Bash", {"command": "echo hi"}), Say("hello there")])
    rt = build_runtime(cfg, tmp_path, provider=provider)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["hi", "/exit"], scroll="metro", runtime=rt, out=out, history=None)
    await repl.run()
    assert out.getvalue() == ""
    rows = "\n".join(fragment_list_to_text(line) for line in repl._conversation_lines()).split("\n")
    assert rows[0].startswith(f"metro {__version__}") and rows[1].startswith(" yolo mode") and repl._convo_head == 2
    assert "> hi" in rows and "● Bash (echo hi)" in rows and "hello there" in rows and any(r.startswith("in ") for r in rows)
    assert repl.scroll.following and repl._cursor_line() == len(repl._convo_lines) - 1
    resumed = build_runtime(cfg, tmp_path, provider=FakeProvider([]), messages=rt.loop.messages)
    repl2 = ScriptedRepl(cfg, tmp_path, script=["/exit"], scroll="metro", runtime=resumed, out=out, history=None)
    repl2._replay()
    assert out.getvalue() == "" and "> hi" in "\n".join(fragment_list_to_text(line) for line in repl2._conversation_lines())


async def test_under_scroll_metro_the_window_shows_whole_answers_only(tmp_path: Path) -> None:
    """Under `metro` a streaming answer is not drawn as it arrives: the window holds none of its
    text while the stream is open (the block's row says what the turn is doing), and the whole
    answer once the message is done — rendered once, laid out once. Streamed, it was re-rendered on
    every delta and the eye read it twice (the user: "duplicate, before being erased"). The Ctrl-O
    viewer still has the live text; the printed REPL (`terminal`) streams as before."""
    streaming = asyncio.Event()
    answer = "The whole answer, " * 3

    class SlowSay(FakeProvider):
        async def stream(self, **kw: Any) -> AsyncIterator[ProviderEvent]:
            if not self.requests:
                self.requests.append(kw)
                yield MessageStart(Usage(input_tokens=10))
                yield TextDelta(answer[:12])
                await streaming.wait()
                yield MessageDone(
                    Message(
                        role=Role.ASSISTANT,
                        content=[TextBlock(answer)],
                        stop_reason=StopReason.END_TURN,
                        usage=Usage(input_tokens=10, output_tokens=5),
                    )
                )
                return
            async for ev in super().stream(**kw):
                yield ev

    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=SlowSay([]))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=out, history=None)
    repl._start_turn("go")
    async with asyncio.timeout(5):
        while not rt.loop.streamed_chars:  # noqa: ASYNC110 — the delta is in the printer's buffer
            await asyncio.sleep(0.01)
    window = fragment_list_to_text([f for line in repl._conversation_lines() for f in line])
    assert rt.loop.streamed_chars == 12 and "The whole" not in window  # streaming: nothing of the answer in the window
    streaming.set()
    await repl._wait_idle()
    window = fragment_list_to_text([f for line in repl._conversation_lines() for f in line])
    assert (
        window.count("The whole answer") == 3 and "in 10" in window and repl.scroll.following
    )  # done: the answer whole (its three phrases), once, at the end


async def test_a_telegram_message_at_an_idle_prompt_runs_as_the_next_turn_and_its_asks_go_to_the_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The REPL receives: a record the inbox takes at an idle prompt ends the prompt with
    `_InputSignal` and runs as the next turn (the `↘ from telegram` row above it); the turn's
    permission ask is posted to the chat with buttons *and* asked in the terminal (the user,
    2026-12-05: "duplicate permission requests to repl, even when sent to tg, user may answer in
    repl" — until then a Telegram-origin turn had no terminal question), a tap's callback resolves it,
    and the message is edited to the decision with its buttons cleared. `--no-telegram` starts no inbox."""
    import metro.repl as repl_mod

    class TelegramMCP(FakeMCP):
        """The REPL's MCPManager with a telegram server: every call recorded, the answers faked."""

        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            self.calls.append((name, args))
            return ToolOutput("4242" if name == "ask_permission" else "[]")

    class Prompt(ScriptedRepl):
        """The first prompt is ended by the inbox with the Telegram message, as `app.exit(_InputSignal)`
        would; the second returns nothing (the run ends)."""

        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:
                raise repl_mod._InputSignal("write hello.txt")
            raise repl_mod._ExitSignal

    tool = FakeTool("Write", output="Wrote")
    fake = FakeProvider([Call("Write", {"text": "hello.txt"}), Say("done")])
    cfg = replace(Config(), no_hooks=True, permission_mode="ask")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(tool)
    rt.mcp = TelegramMCP()  # type: ignore[assignment]
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)  # a terminal: its question is up too, beside the chat's
    out = io.StringIO()  # plain rows: the echo and the note are read as text
    repl = Prompt(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=TelegramMCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    # the ask has no tap in this test: it would wait forever — answer it as the inbox's callback would,
    # the moment it is posted (the handshake is the ask call itself)
    posted = asyncio.Event()
    real_call = rt.mcp.call  # type: ignore[union-attr]

    async def call(server: str, name: str, args: dict) -> Any:
        out_ = await real_call(server, name, args)
        if name == "ask_permission":
            posted.set()
        return out_

    rt.mcp.call = call  # type: ignore[union-attr]

    async def tap() -> None:
        await asyncio.wait_for(posted.wait(), 5)
        await asyncio.sleep(0)
        seen.append(repl.pending.call.name if repl.pending else None)  # the terminal's question was up beside the chat's
        repl._telegram_callback({"kind": "callback", "data": "always:toolu_1", "callback_id": "cb1"})

    seen: list[str | None] = []
    tapper = asyncio.ensure_future(tap())
    await repl.run()
    tapper.cancel()
    assert tool.calls == [{"text": "hello.txt"}] and "done" in out.getvalue()
    assert "↘ from telegram" in out.getvalue() and "> write hello.txt" in out.getvalue()
    # the model's copy carries the mark (the user, 2026-12-06: "mark messages received from tg by tg:
    # marks or something useful/comfortable for model context"); the terminal's echo does not
    assert fake.requests[0]["messages"][0].text == "[from telegram] write hello.txt"
    assert "[from telegram]" not in out.getvalue()
    assert seen == ["Write"]  # the terminal was asked too (2026-12-05): its question was up when the tap answered
    ask = next(a for n, a in rt.mcp.calls if n == "ask_permission")  # type: ignore[union-attr]
    assert [pair[0] for pair in ask["buttons"]] == ["Allow", "Deny", "Always (session)"] and "Write" in ask[
        "text"
    ]  # one row: the [label, data] pairs are its columns
    # resolved by the callback the inbox hands over: the message edited to the decision, buttons cleared
    edit = next(a for n, a in rt.mcp.calls if n == "edit_telegram")  # type: ignore[union-attr]
    assert edit["clear_keyboard"] is True and "→ ALLOW" in edit["text"]
    answered = next(a for n, a in rt.mcp.calls if n == "answer_callback")  # type: ignore[union-attr]
    assert answered["callback_id"] == "cb1" and answered["text"] == "Always"  # the toast
    assert "Write: always via Telegram" in out.getvalue()  # the terminal says what answered its question (2026-12-05)
    assert repl.turn_origin == "terminal"  # reset at the turn's end: the next typed turn asks in the terminal
    # the answer goes back to the chat the prompt came from (the user, 2026-12-05: "status was called from
    # tg - report should have also gone to tg"): the text the model showed, as the Telegram front-end delivers it
    sent = [a for n, a in rt.mcp.calls if n == "send_telegram"]  # type: ignore[union-attr]
    assert sent == [{"text": "done", "session": rt.session.id}]


async def test_a_telegram_message_under_a_running_turn_joins_it_and_a_command_waits(tmp_path: Path) -> None:
    """2026-12-06, a day's session lost: the idle poll in flight when a turn began came back under it with
    a message, the inbox ended the prompt with `_InputSignal` — and the branch started a second turn on
    the running loop. Its prompt landed between the first turn's tool_use message and its results; both
    turns failed the pairing check, and every later turn of that session failed it before its first
    request. Since 2026-12-09 a plain message taken under a turn *joins* it — the loop's `inject`, with
    the tool's results, marked — and never a second turn on the loop (the user: "tg messages from user are
    queued, instead of being injected mid-prompt like repl does"). A `/command` or `! shell` still waits
    in `_telegram_taken` for the turn's end: nothing of them can be injected. The pairing holds: one
    injection, one turn, the transcript valid throughout."""
    import metro.repl as repl_mod

    class PromptUp:
        """prompt_toolkit's app with the prompt up under the turn, as the REPL has it: `exit` keeps its
        result for the scripted prompt to raise — what the real prompt does with it. `_turn_over` ends
        the prompt from the turn task's done callback, as a queued `/restart` does."""

        def __init__(self) -> None:
            self.exited: asyncio.Queue[BaseException] = asyncio.Queue()
            self.future = SimpleNamespace(done=lambda: False)

        is_running = True

        def exit(self, result: BaseException | None = None, **_: Any) -> None:
            assert result is not None
            self.exited.put_nowait(result)

        def invalidate(self) -> None:
            pass

    gate = asyncio.Event()
    tool = FakeTool("Slow", block=gate, is_read_only=True)
    fake = FakeProvider([Call("Slow", {"text": "x"}), Say("first done"), Say("second done")])
    app = PromptUp()

    class Prompt(ScriptedRepl):
        """The first prompt is typed. The second is up while that turn runs: the inbox's message arrives
        under it (`_telegram_input`), and it returns when the turn's end ends it — with the signal the
        app was exited with. The last ends the run."""

        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:
                return "first"
            if self.prompts == 2:
                async with asyncio.timeout(5):
                    while not tool.calls:  # noqa: ASYNC110 — nothing to await but the tool's record
                        await asyncio.sleep(0.01)
                    self._telegram_input("second")  # the idle poll in flight came back under the turn
                    self._telegram_input("/usage")  # a command cannot be injected: it waits for the turn's end
                    asyncio.get_running_loop().call_later(0.05, gate.set)  # the turn goes on under the message
                    signal = await app.exited.get()
                raise signal
            raise repl_mod._ExitSignal

    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.loop.tools.add(tool)
    out = io.StringIO()
    repl = Prompt(Config(), tmp_path, script=[], runtime=rt, out=out, history=None)
    repl.serialize_prompts = False  # as the REPL runs: the prompt is live under a turn
    repl.pt.app = app  # type: ignore[method-assign]
    await repl.run()
    # the message joined the running turn — delivered with the tool's result, marked — and was not run
    # again: one turn for it. The command waited, and the prompt's end with it starts the next turn.
    users = [m for m in rt.loop.messages if m.role is Role.USER]
    assert any("The user sent this while you were working: [from telegram] second" in (m.text or "") for m in users)
    assert "first done" in [m.text for m in rt.loop.messages if m.text]
    assert rt.loop.turn == 1 and repl._telegram_taken == []  # the command ran inline: nothing left to run
    assert len(fake.requests) == 2 and "second" in fake.requests[1]["messages"][-1].text  # the step after the tool's result
    assert "transcript invariant" not in out.getvalue()  # the pairing held: one injection inside one turn


async def test_a_taken_telegram_message_keeps_the_inbox_on_the_heartbeat_until_the_loop_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until 2026-12-06 the inbox polled *idle* again the moment it had handed a message over: the turn
    that message starts is a task the prompt loop spawns after its next resume, so `busy` was still
    false — and for as long as that poll hangs (40 s) the daemon handed the session's next message to a
    REPL already in a turn. A taken message is the REPL's to run: until the loop has it the inbox
    heartbeats, and the daemon keeps the chat's messages queued."""
    import metro.repl as repl_mod

    class TelegramMCP(FakeMCP):
        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            return ToolOutput("4242" if name == "ask_permission" else "[]")

    class InboxMCP:
        """The inbox's own manager: the first idle poll takes a message, every later poll comes back empty."""

        def __init__(self) -> None:
            self.calls: list[dict] = []
            self.idle = 0

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            self.calls.append(args)
            if args.get("busy"):
                return ToolOutput("[]")
            self.idle += 1
            return ToolOutput('[{"kind": "message", "text": "hello"}]' if self.idle == 1 else "[]")

    inbox = InboxMCP()

    class Prompt(ScriptedRepl):
        """The first prompt returns once the inbox has polled again after taking the message — the
        window in which the loop has not run it yet; the second ends the run."""

        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:
                async with asyncio.timeout(5):
                    while len(inbox.calls) < 2:  # noqa: ASYNC110 — nothing to await but the fake's record
                        await asyncio.sleep(0.01)
                return None
            raise repl_mod._ExitSignal

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("done")]))
    rt.mcp = TelegramMCP()  # type: ignore[assignment]
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    repl = Prompt(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=inbox, start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    await repl.run()
    assert [c.get("busy") for c in inbox.calls[:2]] == [
        None,
        True,
    ]  # the poll that took it, then the heartbeat: no idle poll while the message waits
    assert [m.text for m in rt.loop.messages] == ["[from telegram] hello", "done"]


async def test_two_telegram_messages_taken_between_prompts_each_run_as_a_turn(tmp_path: Path) -> None:
    """Until 2026-12-06 one slot held the message taken between prompts: a second taken before the loop
    came round replaced it — and the daemon hands a poll everything queued for the session, so two
    messages sent while the REPL was away arrive in one answer. Each is the next turn, in order."""
    import metro.repl as repl_mod

    class Prompt(ScriptedRepl):
        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:  # between prompts: no prompt_toolkit app is up
                self._telegram_input("one")
                self._telegram_input("two")
                return None
            raise repl_mod._ExitSignal

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one done"), Say("two done")]))
    repl = Prompt(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    await repl.run()
    assert [m.text for m in rt.loop.messages] == ["[from telegram] one", "one done", "[from telegram] two", "two done"]


async def test_a_telegram_turn_s_ask_posted_to_the_chat_is_answered_in_the_repl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The other direction of the user's "duplicate permission requests to repl, even when sent to tg,
    user may answer in repl" (2026-12-05): the ask is in the chat with its buttons, the user answers
    at the terminal instead — the terminal's `y` resolves it, the chat's message is edited to the
    decision with its buttons cleared, and no tap ever came."""
    import metro.repl as repl_mod

    class TelegramMCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            self.calls.append((name, args))
            return ToolOutput("4242" if name == "ask_permission" else "[]")

    class Prompt(ScriptedRepl):
        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:
                raise repl_mod._InputSignal("write hello.txt")
            raise repl_mod._ExitSignal

    tool = FakeTool("Write", output="Wrote")
    cfg = replace(Config(), no_hooks=True, permission_mode="ask")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Call("Write", {"text": "hello.txt"}), Say("done")]))
    rt.loop.tools.add(tool)
    mcp = TelegramMCP()
    rt.mcp = mcp  # type: ignore[assignment]
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    repl = Prompt(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=TelegramMCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]

    async def at_the_terminal() -> None:
        # the question is a layout row, never a printed line: wait for it, then the `y` key
        async with asyncio.timeout(5):
            while repl.pending is None or not repl._telegram_ask_msg:  # noqa: ASYNC110 — both sides have the ask
                await asyncio.sleep(0.01)
        repl._answer("y")

    answering = asyncio.ensure_future(at_the_terminal())
    await repl.run()
    await answering
    assert tool.calls == [{"text": "hello.txt"}] and "done" in repl.rt.loop.messages[-1].text
    edit = next(a for n, a in mcp.calls if n == "edit_telegram")
    assert "→ ALLOW" in edit["text"] and edit["clear_keyboard"] is True  # the chat learned the terminal's answer
    assert not [n for n, _ in mcp.calls if n == "answer_callback"]  # no tap came: nothing to answer
    sent = [a for n, a in mcp.calls if n == "send_telegram"]
    assert sent == [{"text": "done", "session": rt.session.id}]  # and the turn's answer still goes back to the chat

    # --no-telegram: no inbox even with the daemon configured
    repl2 = ScriptedRepl(
        replace(cfg, no_telegram=True),
        tmp_path,
        script=[],
        runtime=build_runtime(replace(cfg, no_telegram=True), tmp_path, provider=FakeProvider([Say("x")])),
        out=io.StringIO(),
        history=None,
    )
    repl2.rt.mcp = TelegramMCP()  # type: ignore[assignment]
    assert repl2.telegram is None


async def test_an_api_error_is_printed_in_the_repl_whatever_the_turn_s_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_sleep: list
) -> None:
    """The user, 2026-12-05: "api error message was only sent to tg - should always be printed in repl,
    even if other reports are through tg". A Telegram-originated turn whose provider fails every
    attempt ends in a `LoopError`: the row is the terminal's (the REPL's own `✗` line, whatever scroll
    mode) *and* the chat's — the terminal is not told about it only when nothing else is."""
    import metro.repl as repl_mod

    class TelegramMCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.sent: list[str] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            if name == "send_telegram":
                self.sent.append(args.get("text", ""))
            return ToolOutput("[]")

    class Prompt(ScriptedRepl):
        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:
                raise repl_mod._InputSignal("status")
            raise repl_mod._ExitSignal

    from conftest import Fail, retryable

    err = retryable("APIError: 500 upstream broken")  # every attempt: the retries exhaust, the turn errors
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Fail(err)] * 8))
    mcp = TelegramMCP()
    rt.mcp = mcp  # type: ignore[assignment]
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    out = io.StringIO()
    repl = Prompt(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=mcp, start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    await repl.run()
    text = out.getvalue()
    assert "upstream broken" in text and "✗" in text  # the terminal's own row: a turn's death is news here, always
    assert any("upstream broken" in s for s in mcp.sent)  # and the chat's, as before
    assert fast_sleep, "the retries ran"


async def test_a_telegram_command_leaves_the_next_typed_turn_s_asks_in_the_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `/command` from the chat runs at once and starts no turn — and nothing reset `turn_origin` at a
    turn's end — so it stayed "telegram" while idle, and the next *typed* turn's ask went to the chat
    alone: the terminal was never asked (2026-12-05, found beside the answer's delivery). The origin is
    dropped where the command was dispatched: the typed turn asks in the terminal, and its answer stays
    there — only a Telegram turn's answer goes to the chat."""
    import metro.repl as repl_mod

    class TelegramMCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            self.calls.append((name, args))
            return ToolOutput("4242" if name == "ask_permission" else "[]")

    class Prompt(ScriptedRepl):
        """The first prompt is ended by the inbox with a Telegram `/command`; the second is typed."""

        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts == 1:
                raise repl_mod._InputSignal("/help")
            if self.prompts == 2:
                return "write x"
            raise repl_mod._ExitSignal  # as `ScriptedRepl` does when its script is empty

    tool = FakeTool("Write", output="Wrote")
    fake = FakeProvider([Call("Write", {"text": "x"}), Say("done")])
    cfg = replace(Config(), no_hooks=True, permission_mode="ask")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(tool)
    rt.mcp = TelegramMCP()  # type: ignore[assignment]
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    out = io.StringIO()
    repl = Prompt(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=TelegramMCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    asked_in_terminal = []

    async def answerer() -> None:
        async with asyncio.timeout(5):
            while repl.pending is None:  # noqa: ASYNC110 — the terminal's question is a layout row, not an event
                await asyncio.sleep(0.01)
        asked_in_terminal.append(repl.pending.call.name)
        repl._answer("y")

    answering = asyncio.ensure_future(answerer())
    await repl.run()
    await answering
    assert asked_in_terminal == ["Write"]  # the typed turn's ask was the terminal's
    assert tool.calls == [{"text": "x"}] and "done" in out.getvalue()
    assert len([1 for n, _ in rt.mcp.calls if n == "ask_permission"]) == 1  # type: ignore[union-attr]  # and a copy went to the chat, as any typed turn's does
    assert not [n for n, _ in rt.mcp.calls if n == "send_telegram"]  # type: ignore[union-attr]  # its answer is the terminal's alone


async def test_tg_mirrors_every_reply_to_the_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`/tg` (Ctrl-G), the session's Telegram mirror (the user, 2026-12-08: "toggle sending all replies to
    both tg & repl"). Off: a typed turn's answer is the terminal's alone. On: the row goes to the chat — the
    proof the way is open — and then a typed turn's answer, its first line saying it came from the terminal,
    and a `/btw` answer with its kind. Off again: a typed turn sends nothing. The footer names the switch
    and its state; a usage error flips nothing."""
    import metro.repl as repl_mod

    class TelegramMCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            self.calls.append((name, args))
            return ToolOutput("4242" if name == "ask_permission" else "[]")

    typed = ["/tg", "hello there", "/tg off", "and now", "/tg maybe", "/tg", "/btw two plus two"]

    class Prompt(ScriptedRepl):
        """The inputs typed in order, then the exit."""

        def __init__(self, *args, **kw) -> None:
            super().__init__(*args, **kw)
            self.prompts = 0

        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts <= len(typed):
                return typed[self.prompts - 1]
            raise repl_mod._ExitSignal  # as `ScriptedRepl` does when its script is empty

    fake = FakeProvider([Say("hi from the model"), Say("not mirrored"), Say("four")])
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.mcp = TelegramMCP()  # type: ignore[assignment]
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    out = io.StringIO()
    repl = Prompt(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=TelegramMCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    await repl.run()

    assert repl.tg_mirror and "usage: /tg [on|off]" in out.getvalue()
    said = out.getvalue()
    assert "tg: off · a reply goes where its prompt came from (Ctrl-G, /tg)" in said
    sent = [(n, a) for n, a in rt.mcp.calls if n == "send_telegram"]  # type: ignore[union-attr]
    assert [a["text"] for _, a in sent] == [
        "tg: on · every reply goes to the chat as well as here (Ctrl-G, /tg)",  # switched on: the chat hears it
        "*↖ from the terminal*\n\nhi from the model",  # the typed turn's answer, marked where it came from
        "tg: on · every reply goes to the chat as well as here (Ctrl-G, /tg)",  # on again
        "*btw · ↖ from the terminal*\n\nfour",  # a side question's answer, with its kind
    ]  # and the turn while it was off ("and now") sent nothing
    assert {a["session"] for _, a in sent} == {repl._tg_session()}  # each under the routing key a reply comes back by
    footer = " ".join(fragment[1] for fragment in repl._footer())
    assert footer.endswith("Ctrl-T effort · Ctrl-S sound · Ctrl-G tg on · /help")


async def test_tg_without_an_inbox_is_not_there_to_flip(tmp_path: Path) -> None:
    """No daemon configured: `/tg` says so and flips nothing, and the footer names no key for it."""
    cfg = replace(Config(), no_hooks=True)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=build_runtime(cfg, tmp_path, provider=FakeProvider([])), out=out, history=None)
    await driver(repl).run_input("/tg on")
    assert repl.tg_mirror is False and repl.telegram is None
    assert "tg: no Telegram inbox in this session" in out.getvalue() and "tg: on" not in out.getvalue()
    assert "Ctrl-G" not in " ".join(fragment[1] for fragment in repl._footer())


async def test_mcp_off_and_on_in_the_repl_are_the_session_s_and_go_along_through_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/mcp off <server>` at an idle prompt: the server's tools leave the list, `/mcp` says what is off,
    `/mcp on` lists them again from the live client; under a turn it waits, as a reload does; a restart's
    successor starts without them (`RESTART_MCP_ENV`, as the Telegram mirror does). The tool list is the
    largest part of a request (2026-12-10), and a server nobody calls in this directory need not ride
    every step."""
    import metro.repl as repl_mod

    class _Tool:
        name = "mcp__echo__echo"

    class _Manager(FakeMCP):
        """The manager as `/mcp off|on` reads it: one connected server with one listed tool."""

        def __init__(self) -> None:
            super().__init__()
            self.connected = True
            self.specs = [SimpleNamespace(name="echo")]
            self.status = {"echo": SimpleNamespace(name="echo", state="ok")}
            self.offered: list[Any] = []

        def report(self) -> list[str]:
            return ["echo: ok · 1 tool(s)"]

        async def tools_of(self, name: str) -> list[Any]:
            return list(self.offered)

    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(os, "execve", lambda p, a, e: calls.append((p, list(a), dict(e))))
    monkeypatch.setattr(sys, "argv", ["metro", "--no-mcp"])
    monkeypatch.setattr(repl_mod, "startable", lambda root: None)
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    mcp = rt.mcp = _Manager()  # type: ignore[assignment]
    tool = _Tool()
    mcp.offered = [tool]
    rt.loop.tools.add(tool)  # type: ignore[arg-type]
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    assert await repl._cmd_mcp("off echo") is False
    out = repl.out.getvalue()
    assert "echo is off for this session · 1 tool(s) off the list" in out
    assert rt.loop.tools.get("mcp__echo__echo") is None and rt.mcp_off == {"echo"}
    await repl._cmd_mcp("off nope")
    await repl._cmd_mcp("")
    out = repl.out.getvalue()
    assert "no such server: nope" in out and "off this session: echo" in out and "echo: ok · 1 tool(s)" in out
    repl.turn_task = asyncio.ensure_future(asyncio.sleep(30))  # type: ignore[attr-defined]
    try:
        await repl._cmd_mcp("on echo")  # under a turn: it waits, as a reload does
        assert "a turn is running — /mcp on waits for it" in repl.out.getvalue()
    finally:
        repl.turn_task.cancel()
    repl.turn_task = None  # type: ignore[assignment]
    await repl._cmd_mcp("on echo")
    assert rt.loop.tools.get("mcp__echo__echo") is tool and not rt.mcp_off
    assert "echo is on · 1 tool(s) on the list" in repl.out.getvalue()
    await repl._cmd_mcp("off echo")  # again, for the restart to carry
    await repl._restart("test")
    assert calls[0][2][repl_mod.RESTART_MCP_ENV] == "echo"
    monkeypatch.setenv(repl_mod.RESTART_MCP_ENV, "echo,wiki")
    rt2 = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    rt2.mcp = _Manager()  # type: ignore[assignment]
    repl2 = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt2, out=io.StringIO(), history=None)
    assert repl2.restart_mcp_off == ["echo", "wiki"] and repl_mod.RESTART_MCP_ENV not in os.environ


async def test_the_telegram_mirror_goes_along_through_a_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mirror is the session's, not the process's: a restart's successor starts as the predecessor
    stood (`RESTART_TG_ENV`), as the live effort does — off, nothing is carried."""
    import metro.repl as repl_mod

    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(os, "execve", lambda p, a, e: calls.append((p, list(a), dict(e))))
    monkeypatch.setattr(sys, "argv", ["metro", "--no-mcp"])
    monkeypatch.setattr(repl_mod, "startable", lambda root: None)
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    rt.mcp = FakeMCP()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl.tg_mirror = True  # flipped in the session: Ctrl-G needs the inbox, which a test fakes elsewhere
    repl._tg_run = {"4242": 447}  # a Telegram message it ran: its successor is handed the same take again
    await repl._restart("test")
    assert calls[0][2][repl_mod.RESTART_TG_ENV] == "1" and calls[0][2][repl_mod.RESTART_TG_RUN_ENV] == "4242:447"
    monkeypatch.setenv(repl_mod.RESTART_TG_ENV, "1")
    monkeypatch.setenv(repl_mod.RESTART_TG_RUN_ENV, "4242:447,99:3")
    rt2 = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    rt2.mcp = FakeMCP()
    repl2 = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt2, out=io.StringIO(), history=None)
    assert repl2.tg_mirror and repl_mod.RESTART_TG_ENV not in os.environ
    assert repl2._tg_run == {"4242": 447, "99": 3} and repl_mod.RESTART_TG_RUN_ENV not in os.environ
    repl2.tg_mirror = False
    repl2._tg_run = {}
    await repl2._restart("test")
    assert repl_mod.RESTART_TG_ENV not in calls[1][2] and repl_mod.RESTART_TG_RUN_ENV not in calls[1][2]


async def test_a_typed_turn_s_ask_is_duplicated_to_the_chat_and_either_side_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Report to tg": a *typed* turn's ask is prompted in the terminal AND posted to the chat —
    the user may be away. Whichever side answers first resolves it; here the terminal's `y` does,
    and the chat's message is still edited to ALLOW with its buttons cleared. A tap on it afterwards
    finds no pending ask and changes nothing."""
    import metro.repl as repl_mod

    class TelegramMCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            from metro.types import ToolOutput

            self.calls.append((name, args))
            return ToolOutput("4242" if name == "ask_permission" else "[]")

    tool = FakeTool("Write", output="Wrote")
    fake = FakeProvider([Call("Write", {"text": "x"}), Say("done")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    rt.loop.tools.add(tool)
    rt.mcp = TelegramMCP()  # type: ignore[assignment]
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    repl = ScriptedRepl(Config(), tmp_path, script=["go", ""], runtime=rt, out=io.StringIO(), history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=TelegramMCP(), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    repl.turn_origin = "terminal"  # typed

    async def answerer() -> None:
        async with asyncio.timeout(5):
            while repl.pending is None or not repl._telegram_ask_msg:  # noqa: ASYNC110 — both sides have it
                await asyncio.sleep(0.01)
        repl._answer("y")  # the terminal answers first
        await asyncio.sleep(0.02)
        repl._telegram_callback({"kind": "callback", "data": "deny:toolu_1", "callback_id": "cb1"})  # a late tap: ignored

    task = asyncio.ensure_future(answerer())
    await repl.run()
    task.cancel()
    assert tool.calls == [{"text": "x"}] and any(n == "ask_permission" for n, _ in rt.mcp.calls)  # type: ignore[union-attr]
    edit = next(a for n, a in rt.mcp.calls if n == "edit_telegram")  # type: ignore[union-attr]
    assert "→ ALLOW" in edit["text"] and edit["clear_keyboard"] is True and repl.pending is None and repl._telegram_ask is None


async def test_under_scroll_metro_a_new_transcript_anchors_the_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`scroll = metro`: `/clear` and `/resume` begin a transcript, and what they say — the MCP servers
    reconnect and say so again, `started a new session`, `resumed …` — is its head, above the new
    messages as the startup notes are (`_anchor_head`); left as tail notes they stood under every
    output for the rest of the session."""
    from conftest import collect

    import metro.repl as repl_mod

    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")

    # /clear: the head ends with its line; the new session's turn is under it, the old one's rows gone
    fake = FakeProvider([Call("Bash", {"command": "echo hi"}), Say("hello there"), Say("hello again")])
    monkeypatch.setattr(
        repl_mod, "build_runtime", lambda c, cwd, on_activity=None, **kw: build_runtime(c, cwd, provider=fake, on_activity=on_activity)
    )
    repl = ScriptedRepl(
        cfg,
        tmp_path,
        script=["hi", "/clear", "again", "/exit"],
        scroll="metro",
        runtime=build_runtime(cfg, tmp_path, provider=fake),
        out=io.StringIO(),
        history=None,
    )
    assert await repl.run() == 0
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    head = repl._convo_head
    # the banner, then the kept `> /clear` row (a slash command never becomes a message) and its line;
    # `/exit` is kept after the transcript, as the tail note it is
    assert head == 4 and len(repl.printer.lines) == 5 and rows[head - 1] == "started a new session" and rows[head - 2] == "> /clear"
    assert rows[0].startswith(f"metro {__version__}") and "> again" in rows[head:] and "hello again" in rows[head:]
    assert "> hi" not in rows and "hello there" not in rows

    # /resume <id>: the other session's transcript is under the `resumed` line, as the head's last row
    a = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("one")]))
    await collect(a.loop, "hi")
    await a.aclose()
    fake = FakeProvider([Say("two"), Say("back again")])
    monkeypatch.setattr(repl_mod, "resume_runtime", lambda c, meta, **kw: resume_runtime(c, meta, provider=fake, **kw))
    repl = ScriptedRepl(
        cfg,
        tmp_path,
        script=["two", f"/resume {a.session.id}", "back", "/exit"],
        scroll="metro",
        runtime=build_runtime(cfg, tmp_path, provider=fake),
        out=io.StringIO(),
        history=None,
    )
    assert await repl.run() == 0
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    head = repl._convo_head
    assert (
        head == len(repl.printer.lines) - 1 and rows[head - 1] == f"resumed {a.session.id} (2 messages)"
    )  # the kept `/resume` and `/exit` rows around it
    assert rows[head - 2].startswith("> /resume") and repl.printer.lines[-1][0] == "> /exit"
    assert "> hi" in rows[head:] and "back again" in rows[head:] and "> two" not in rows


async def test_under_scroll_metro_a_shell_output_stands_under_its_own_prompt(tmp_path: Path) -> None:
    """`scroll = metro`: a `! command`'s output is under its own prompt, a unit with it — the result
    under its call, as the printed REPL has it (the viewer's sweep, A7; the user's choice, 2026-12-07).
    Until then it stood above the prompt: kept before the prompt's message existed and filed at the index
    that message took. Not a tail note under everything said after it either — as one it stood under each
    reply for the rest of the session (2026-12-03). The next turn's answer is under its own prompt."""
    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")
    provider = FakeProvider([Say("the stats, read"), Say("the answer")])
    rt = build_runtime(cfg, tmp_path, provider=provider)
    repl = ScriptedRepl(
        cfg, tmp_path, script=["! echo stats", "next question", "/exit"], scroll="metro", runtime=rt, out=io.StringIO(), history=None
    )
    await repl.run()
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    head = repl._convo_head  # the banner and the startup notes
    out_at = rows.index("  ⎿ stats")
    assert rows[out_at + 1] == "    0.0s" and rows[out_at + 2] == ""  # the output's rows, whole
    prompt_at = rows.index("> ! echo stats")  # what the user typed — never the note's wording, which is for the model
    assert out_at == prompt_at + 1  # under its own prompt, directly: a unit, as a call with its result
    assert (
        not any("The user ran" in r or "shell-output" in r for r in rows) and rows[prompt_at - 1] == ""
    )  # once: pinned, the dim copy left out
    assert rows.index("the stats, read") > out_at and rows.index("> next question") > rows.index(
        "the stats, read"
    )  # each answer under its own prompt
    assert rows.count("  ⎿ stats") == 1  # the output once, never again under a later reply
    assert rows.index("the answer") < rows.index("> /exit") and rows[-1] == "> /exit"  # the kept /exit row is last
    assert repl._shell_at == {0} and [row[2] for row in repl.printer.lines[head : head + 2]] == [0, 0]  # the prompt of the turn it started


def test_a_kept_row_go_with_the_caches_on_a_new_list(tmp_path: Path) -> None:
    """A kept row's `at` names a message index of *this* list: a swapped or resumed runtime clears
    the caches and the `!` marks with them."""
    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(cfg, tmp_path, script=["/exit"], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    repl._shell_at.add(3)
    repl._reset_caches()
    assert repl._shell_at == set()


async def test_under_scroll_metro_a_denial_kept_mid_turn_stands_in_the_sequence(tmp_path: Path) -> None:
    """`scroll = metro`: a row kept while a turn ran — a `[denied]`, a hook notice, a retry — is placed
    before the message that followed it, not under everything said later: as tail notes they stood
    under each reply for the rest of the session (the user's report, 2026-12-03: two `[denied]`
    lines at the end of every output). The turn's own order: the call, its denial under the call's
    result, the next answer under its own prompt — and the denial never again."""
    cfg = replace(Config(), no_hooks=True, scroll="metro")
    # a static rule's denial — `git push --force` is in the default `deny_bash` — through the real policy
    fake = FakeProvider([Call("Bash", {"command": "git push --force"}), Say("could not push"), Say("the answer")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    repl = ScriptedRepl(
        cfg, tmp_path, script=["push it", "next question", "/exit"], scroll="metro", runtime=rt, out=io.StringIO(), history=None
    )
    await repl.run()
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    denied = [i for i, r in enumerate(rows) if "[denied]" in r]
    assert len(denied) == 1, rows
    call_at = next(i for i, r in enumerate(rows) if r.startswith("● Bash"))
    assert (
        rows.index("> push it")
        < call_at
        < denied[0]
        < rows.index("could not push")
        < rows.index("> next question")
        < rows.index("the answer")
    )
    kept = [row[2] for row in repl.printer.lines if "[denied]" in row[0]]
    assert kept == [2]  # filed before the results message, the one that followed it
    assert not any("[denied]" in r for r in rows[rows.index("> next question") :])  # never under a later reply


async def test_under_scroll_metro_a_scrolled_window_keeps_its_top_row_when_rows_land_above_it(tmp_path: Path) -> None:
    """Scrolled up, the reader's top row stays the top row: `scroll.first` is an index into a list
    whose earlier part grows (a finished message's usage line, a `[denied]` filed before the
    viewport, a `!` output) — the same index then showed a later row, and the transcript crept
    under the reader with every update (the user, 2026-12-03). The rebuild re-anchors to the top
    row's text; following, nothing is anchored."""
    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")
    fake = FakeProvider([Say("first answer, a long one\n\nsecond paragraph"), Say("second answer"), Say("third")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)

    async def turn(text: str) -> None:
        await repl._run_input(text, drain=False)
        await repl._wait_idle()

    await turn("one")
    await turn("two")
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    top = rows.index("> one")  # the reader scrolled until the first prompt is the top row
    repl.scroll.following, repl.scroll.first = False, top
    assert repl._top_text() == "> one"
    # a new turn above nothing, below everything: rows grow only at the end — the top must not move
    await turn("three")
    assert repl._top_text() == "> one" and repl.scroll.first == top
    # and when rows land BEFORE the viewport — a note filed at an earlier message: still the top
    repl.printer.lines.append(("  metro: a note", True, 0))  # kept before message 0: filed above the top row
    repl._convo_key = None
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    assert repl.scroll.first == top + 1 and rows[repl.scroll.first] == "> one"  # found again, one row down
    # following: no anchor — the window is at the end whatever lands
    repl.scroll.following = True
    await turn("four")
    assert repl.scroll.first == top + 1  # untouched while following; the cursor is the last line
    await repl.rt.aclose()


async def test_the_viewer_opens_on_warmed_rows(tmp_path: Path) -> None:
    """The viewer's lines are rendered per message in the background (`ViewerCache`): newest first,
    and only the last VIEWER_TAIL messages while the viewer is closed — a few screens, not the
    session; the rest renders while it is open and is dropped when it closes. What the viewer shows
    is exactly `render_transcript_lines` over the whole list with the thinking (the gaps render on
    demand, under a dim row saying how much is still coming), and the open poll (0.4 s) is a key
    compare, not a re-render."""
    from metro.recap import turn_recaps
    from metro.transcript import note_lines, render_transcript_lines, rich_color_system, tool_outcomes
    from metro.types import Role, TextBlock, Usage, user_message
    from metro.viewer import VIEWER_TAIL

    def expected(start: int = 0, stop: int | None = None) -> list:
        """What the viewer should show for `many[start:stop]`: the one renderer's lines, and under each
        answer the turn's closing rows — built by the window's builders over the *whole* list (as the
        viewer calls them: a slice has its own first turn), not by the viewer's helper, so a drift
        between the two surfaces still fails here (the closing rows in the viewer since 2026-12-07)."""
        usage = repl.printer.turn_usage_lines(
            many, rt.loop.prices_for(rt.loop.model)
        )  # as the viewer builds it: the table is not empty since 2026-12-20
        recaps = turn_recaps(many)
        out: list = []
        for i in range(start, len(many) if stop is None else stop):
            closing = [(usage[i], True)] if usage.get(i) else []
            closing += [(f"  ↳ {line}", True) for line in recaps.get(i) or []]
            out += render_transcript_lines([many[i]], color=color, code_theme=repl.printer.code_theme, theme=repl.printer.theme)
            out += note_lines(closing)
        return out

    # a resumed session past the tail: the warm-up renders the newest VIEWER_TAIL, nothing older
    many = [user_message(f"q{i}") for i in range(VIEWER_TAIL + 10)]
    many += [Message(Role.ASSISTANT, [TextBlock(f"a{i}")], usage=Usage(input_tokens=1, output_tokens=1)) for i in range(VIEWER_TAIL + 10)]
    many = [line for pair in zip(many[: VIEWER_TAIL + 10], many[VIEWER_TAIL + 10 :], strict=True) for line in pair]
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]), messages=many)
    repl = Repl(replace(cfg, scroll="terminal"), tmp_path, runtime=rt, out=io.StringIO(), history=None)
    repl.viewer.schedule_warm()
    await repl.viewer.task
    n = len(many)
    assert sorted(repl.viewer.done) == list(range(n - VIEWER_TAIL, n))  # the end, newest first; nothing older
    lines = repl.viewer.lines()
    color = rich_color_system()
    assert fragment_list_to_text(lines[0]).startswith(f"… {n - VIEWER_TAIL} earlier messages are still rendering")
    tail = expected(n - VIEWER_TAIL)
    assert lines[1:] == tail  # the warmed tail under the row, as the whole-list render would show it
    repl.viewer.open = True  # the viewer is up: the rest renders in the background
    repl.viewer.schedule_warm()
    await repl.viewer.task
    whole = expected()
    assert repl.viewer.lines() == whole  # the row is gone, everything is there
    repl.viewer.closed()
    assert sorted(repl.viewer.done) == list(range(n - VIEWER_TAIL, n)) and repl.viewer.memo == []  # back to the tail, the memo gone

    # a live turn: the warmed rows are what the viewer shows, thinking included
    rt = build_runtime(
        cfg, tmp_path, provider=FakeProvider([Call("Bash", {"command": "echo hi"}, think="let me think"), Say("hello there")])
    )
    live = ScriptedRepl(cfg, tmp_path, script=["hi", "/exit"], runtime=rt, out=io.StringIO(), history=None)
    await live.run()
    lines = live.viewer.lines()
    text = "\n".join(fragment_list_to_text(line) for line in lines)
    whole = render_transcript_lines(
        rt.loop.messages,
        color=rich_color_system(),
        code_theme=live.printer.code_theme,
        theme=live.printer.theme,
        outcomes=tool_outcomes(rt.loop.messages),  # the whole list decides each ●
    )
    # the turn's closing rows under its answer, in the viewer too (2026-12-07): built by the window's
    # builders over this list, the usage line's key the same as the window's
    usage = live.printer.turn_usage_lines(rt.loop.messages, rt.loop.prices_for(rt.loop.model))
    recaps = turn_recaps(rt.loop.messages)
    answer = next(i for i, m in enumerate(rt.loop.messages) if m.role is Role.ASSISTANT and not m.tool_uses())
    closing = [(usage[answer], True)] + [(f"  ↳ {line}", True) for line in recaps.get(answer) or []]
    at = whole.index(next(line for line in whole if fragment_list_to_text(line).rstrip() == "hello there"))
    whole = [*whole[: at + 1], *note_lines(closing), *whole[at + 1 :]]  # under the answer, as the window's
    # the rows the viewer has are the whole render's newest ones, in order — a message whose call is
    # not answered yet is shown as running and never cached as final (2026-12-05), so the cache can
    # have a hole above the end; what is shown is still the end of the whole, under its one note
    note = "earlier messages are still rendering" in fragment_list_to_text(lines[0])
    shown = lines[1:] if note else lines
    assert shown == whole[len(whole) - len(shown) :] and (not note or len(shown) < len(whole))
    assert "✻ let me think" in text and "hello there" in text
    assert any(("class:transcript.ok", "● ") in line for line in lines)  # the finished call's ●: green, as the window's
    assert live.viewer.lines() is lines  # memoised: the poll compares the key, not the rows


async def test_the_window_keeps_what_a_cancelled_turn_had_written(tmp_path: Path) -> None:
    """Ctrl-C mid-stream: the text stays in the window — a message whose stop reason is `interrupted`, its
    usage line marked `[cancelled]` (the user, 2026-12-06: "transcript from the cancelled turn is not
    shown" — a turn cut after two minutes showed its prompt and nothing under it). The thought is not kept."""
    cfg = replace(Config(), no_hooks=True)
    hold = Hold("I must stop", think="only thinking")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([hold]))
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    repl._start_turn("go")
    async with asyncio.timeout(5):
        while not hold.holding.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl._cancel()  # what the c-c binding does
    await repl._wait_idle()
    window = "\n".join(fragment_list_to_text(row) for row in repl._conversation_lines())
    assert "I must stop" in window and "only thinking" not in window
    assert window.count("[cancelled]") == 1 and window.index("I must stop") < window.index("[cancelled]")
    (cut,) = [m for m in rt.loop.messages if m.role is Role.ASSISTANT]
    assert cut.stop_reason is StopReason.INTERRUPTED and repl.turn_cancelled


async def test_a_turn_cut_before_any_message_landed_is_still_said_in_the_window(tmp_path: Path) -> None:
    """Only thought, or nothing, then Ctrl-C: no message can join the list, so the window gets the usage
    line as a kept row — `… [cancelled]` under the prompt, where the printed REPL prints it (2026-12-06).
    A turn cut during a tool step needs none: its results and its usage line are in the list."""
    cfg = replace(Config(), no_hooks=True)
    hold = Hold("", think="thinking alone")
    slow = FakeTool("slow", block=asyncio.Event())
    cfg = replace(cfg, permission_mode="yolo")  # the tool runs unasked, as in the binding's test
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([hold, Call("slow", {"text": "x"})]))
    rt.loop.tools.add(slow)
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)

    async def cut_turn(prompt: str, until) -> None:
        repl._start_turn(prompt)
        async with asyncio.timeout(5):
            while not until():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        repl._cancel()
        await repl._wait_idle()

    await cut_turn("go", hold.holding.is_set)
    window = "\n".join(fragment_list_to_text(row) for row in repl._conversation_lines())
    assert "[cancelled]" in window and "thinking alone" not in window
    assert [m.role for m in rt.loop.messages] == [Role.USER]  # nothing was appended: the row is the REPL's
    await cut_turn("again", lambda: bool(slow.calls))
    window = "\n".join(fragment_list_to_text(row) for row in repl._conversation_lines())
    assert window.count("[cancelled]") == 1 and "Interrupted: the turn was cancelled" in window


async def test_model_lists_the_endpoint_s_models_and_sets_one(tmp_path: Path) -> None:
    """`/model`: the current line, then the endpoint's models — newest released first, `●` on the current
    one, its roles, its price where `[prices]` has it. `/model <id>` sets it from the next request on
    and writes a `model` record: the audit log says when it changed, and a resume comes back on it
    (the user, 2026-12-06: "it should allow to choose the current used model, models should be
    available from api endpoint")."""
    fake = FakeProvider([Say("hi")])
    # the endpoint's order: shown as it comes (the real provider sorts newest released first)
    fake.models = [ModelInfo("glm-5.4", "GLM-5.4", "2026-06-01T00:00:00Z"), ModelInfo("glm-fast", "GLM Fast", "2026-01-01T00:00:00Z")]
    cfg = replace(Config(), no_hooks=True, prices={"glm-fast": Prices(input=1.0, output=2.0)})
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.fast_model = "glm-fast"
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    await driver(repl).run_input("/model")
    shown = out.getvalue()
    assert f"model: {rt.loop.model} (fast: glm-fast" in shown
    rows = [line for line in shown.splitlines() if line.strip().startswith(("●", "○"))]
    assert rows == [
        "  ● glm-5.4  GLM-5.4",
        "  ○ glm-fast  GLM Fast  fast  $1 in / $2 out per M",
    ]  # the endpoint's order; the fast model named as one, its price where `[prices]` has it
    await driver(repl).run_input("/model glm-fast")
    assert rt.loop.model == "glm-fast" and repl.model.model == "glm-fast" and "model set to glm-fast" in out.getvalue()
    assert [r["model"] for r in read_records(rt.session.path) if r["type"] == "model"] == ["glm-fast"]
    await collect(rt.loop, "go")
    assert fake.requests[0]["model"] == "glm-fast"  # the next request's model
    meta = scan_session(rt.session.path)
    assert meta is not None and meta.model == "glm-fast"
    again = resume_runtime(cfg, meta, provider=FakeProvider([]), cwd=tmp_path)
    assert again.loop.model == "glm-fast"  # `--resume` — a restart's successor too — comes back on it


async def test_model_refresh_asks_again_and_a_dead_endpoint_keeps_the_list(tmp_path: Path) -> None:
    """`/model ` offers `refresh`, then the configured names until the endpoint's list lands behind the
    popup, and the list after. `/model refresh` asks whatever the cache; when the endpoint fails the
    list stays and the reason is said; a provider that lists none says so."""
    fake = FakeProvider([])
    fake.models = [ModelInfo("glm-5.4", "GLM-5.4", "2026-06-01T00:00:00Z")]
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    offered = repl._model_choices()
    assert offered[0] == ("refresh", "ask the endpoint again") and ("glm-5.4", "configured") in offered  # nothing fetched yet
    await asyncio.sleep(0.05)
    assert repl._model_choices() == [("refresh", "ask the endpoint again"), ("glm-5.4", "GLM-5.4")]  # the list landed behind the popup
    fake.models = [ModelInfo("glm-new", "GLM New", "2026-07-01T00:00:00Z")]
    await driver(repl).run_input("/model refresh")
    assert "○ glm-new  GLM New" in out.getvalue() and "GLM-5.4" not in out.getvalue()  # the old row is gone
    fake.model_error = RuntimeError("endpoint down")
    await driver(repl).run_input("/model refresh")
    assert "model list unavailable: RuntimeError: endpoint down — the list as it was" in out.getvalue()
    assert out.getvalue().count("○ glm-new") == 2  # the list as it was, under the reason

    class NoList(FakeProvider):
        list_models = None  # type: ignore[assignment]

    plain = build_runtime(cfg, tmp_path, provider=NoList([]))
    assert plain.catalog is None
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=plain, out=out, history=None)
    await driver(repl).run_input("/model")
    assert "this provider lists no models" in out.getvalue()


async def test_a_model_from_telegram_is_the_chat_s_picker_and_a_tap_sets_the_model(tmp_path: Path) -> None:
    """`/model` sent from the chat: the endpoint's list comes back as a message with a button a model
    (`ask_permission`'s, the tap routed to this session), nothing in the terminal but the current line;
    the tap (`model:<id>`) sets the model from the next request on, writes its record, and edits the
    message to the new model with its buttons gone (the user, 2026-12-06: "1", buttons through the
    session). The daemon has no provider key: the list is this session's own fetch."""
    from metro.types import ToolOutput

    class TelegramMCP(FakeMCP):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[tuple[str, dict]] = []

        async def call(self, server: str, name: str, args: dict) -> Any:
            self.calls.append((name, args))
            return ToolOutput("4242" if name == "ask_permission" else "[]")

    fake = FakeProvider([Say("hi")])
    fake.models = [ModelInfo("glm-5.4", "GLM-5.4", "2026-06-01T00:00:00Z"), ModelInfo("glm-fast", "GLM Fast", "2026-01-01T00:00:00Z")]
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=fake)
    mcp = TelegramMCP()
    rt.mcp = mcp  # type: ignore[assignment]
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)
    repl.turn_origin = "telegram"
    await driver(repl).run_input("/model")
    (name, ask), *rest = mcp.calls
    assert name == "ask_permission" and rest == []  # one message, nothing printed as a list
    assert ask["text"] == "Model: `glm-5.4`" and ask["session"] == rt.session.id
    assert ask["buttons"] == [["● GLM-5.4", "model:glm-5.4"], ["GLM Fast", "model:glm-fast"]]  # a list of rows: one button each
    assert "○ glm-fast" not in out.getvalue() and repl._telegram_models_msg == "4242"
    repl._telegram_callback({"kind": "callback", "data": "model:glm-fast", "callback_id": "cb7", "message_id": 4242})
    async with asyncio.timeout(5):
        while repl._telegram_models_msg:  # noqa: ASYNC110 — the pick is a task: the edit is its last call
            await asyncio.sleep(0.01)
    assert rt.loop.model == "glm-fast" and repl.model.model == "glm-fast"
    assert [(n, a) for n, a in mcp.calls[1:]] == [
        ("answer_callback", {"callback_id": "cb7", "text": "glm-fast"}),  # the toast names the model
        (
            "edit_telegram",
            {"message_id": 4242, "text": "Model: `glm-fast`", "clear_keyboard": True, "session": rt.session.id},
        ),
    ]
    assert [r["model"] for r in read_records(rt.session.path) if r["type"] == "model"] == ["glm-fast"]
    await collect(rt.loop, "go")
    assert fake.requests[0]["model"] == "glm-fast"  # the next request's model


async def test_the_window_shows_a_degenerate_turn_as_its_kept_text_and_the_error(tmp_path: Path) -> None:
    """The guard, switched on, ends the turn: the window keeps the text up to the first copy and the
    error row under it — not the loop, not the salad after it."""
    cfg = replace(Config(), no_hooks=True, degenerate_guard=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("Looking at it.\n\n" + "I must stop\n" * 8 + "沙拉 salad")]))
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    repl._start_turn("go")
    await repl._wait_idle()
    window = "\n".join(fragment_list_to_text(row) for row in repl._conversation_lines())
    kept, _, error = window.partition("✗")  # the transcript, then the error row (which names the loop)
    assert kept.count("I must stop") == 1 and "Looking at it." in kept and "沙拉" not in window
    assert "degenerate output" in error and "'I must stop'" in error
    assert repl.exit_code == 1


async def test_a_telegram_prompt_is_marked_for_the_model_and_shown_unmarked(tmp_path: Path) -> None:
    """A prompt from the chat carries `prompts.TELEGRAM_MARK` on its first line on the wire and in the
    record — the model knows the user is at a phone — while the window shows the typed words alone
    under its `↘ from telegram` row. A `/command` or `! shell` from the chat is never marked: it is
    not sent to the model, and a marked `/model` would not parse (the user, 2026-12-06)."""
    cfg = replace(Config(), no_hooks=True)
    fake = FakeProvider([Say("ok"), Say("ok again")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=out, history=None)
    repl.printer.note("↘ from telegram")  # what the prompt loop prints before a Telegram input
    repl.turn_origin = "telegram"
    repl._start_turn(from_telegram("tg feels slow"))  # the mark is added where a Telegram input is handed over
    await repl._wait_idle()
    assert fake.requests[0]["messages"][0].text == "[from telegram] tg feels slow"
    assert rt.loop.messages[0].text == "[from telegram] tg feels slow"  # the list, and so the record: marked
    window = "\n".join(fragment_list_to_text(row) for row in repl._conversation_lines())
    assert "> tg feels slow" in window and "↘ from telegram" in window and "[from telegram]" not in window
    # a command: marked or not, it is dispatched as typed and nothing reaches the model
    await driver(repl).run_input("/effort low")
    assert len(fake.requests) == 1 and repl.rt.provider.effort == "low"
    # a prompt that joins a turn carries the mark the same way: `from_telegram` is idempotent
    assert from_telegram(from_telegram("x")) == "[from telegram] x" and telegram_echo("plain") is None


@pytest.fixture
def cues(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Each cue recorded by name, nothing on a speaker: `_play` is the recorder, metro's home the test's own."""
    from metro import sound as snd

    seen: list[str] = []

    async def record(name: str, *args: object, **kw: object) -> None:
        seen.append(name)

    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    monkeypatch.setattr(snd, "_play", record)
    return seen


async def test_a_turn_s_end_and_an_error_sound_unless_watched_or_muted(tmp_path: Path, cues: list[str]) -> None:
    """The cues ride metro's own events (the user, 2026-12-06: "rework sound capability from hook to
    harness natural feature"): a turn's end plays `turn_end`, a `LoopError` plays `error`, a cancelled
    turn plays nothing. A turn that ended within `ATTENDED_S` of the prompt's return is being watched —
    no cue; a muted session (`~/.metro/sound-muted`) plays nothing at all. Each case its own Repl and
    its own script: a spent fake is a retry to the loop (a dead fake, not a dead endpoint)."""
    from metro import sound as snd

    async def settled() -> None:
        for _ in range(6):
            await asyncio.sleep(0)

    async def run(script: list, *, key_age: float, prompt: str = "go") -> ScriptedRepl:
        cfg = replace(Config(), no_hooks=True)
        rt = build_runtime(cfg, tmp_path, provider=FakeProvider(script))
        repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
        repl.cfg.sound.last_key = time.monotonic() - key_age
        repl._start_turn(prompt)
        await repl._wait_idle()
        await settled()
        return repl

    # watched: the prompt returned this instant, and the turn ended at once
    await run([Say("hi")], key_age=0)
    assert cues == []  # the user is here

    # unwatched: the key was a minute ago
    await run([Say("hi")], key_age=60)
    assert cues == [snd.DEFAULT_SOUNDS["turn_end"]]

    # an error: the error's cue, watched or not — and it is not overwritten by the turn's own end
    await run([Fail(ProviderError("endpoint down"))], key_age=0)
    assert cues == [snd.DEFAULT_SOUNDS["turn_end"], snd.DEFAULT_SOUNDS["error"]]

    # muted: nothing
    snd.set_muted(True)
    await run([Say("hi"), Say("again")], key_age=60)
    await run([Fail(ProviderError("endpoint down"))], key_age=0)
    assert len(cues) == 2
    snd.set_muted(False)

    # a cancelled turn is the user's own doing: no cue (Ctrl-C's stand-in: `_cancel` under a held stream)
    cfg = replace(Config(), no_hooks=True)
    hold = Hold("partial")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([hold]))
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    repl.cfg.sound.last_key = time.monotonic() - 60
    repl._start_turn("hold")
    async with asyncio.timeout(5):
        while not hold.holding.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl._cancel()
    await repl._wait_idle()
    await settled()
    assert len(cues) == 2


async def test_an_ask_sounds_and_the_mute_survives_a_restart(tmp_path: Path, cues: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """`/sound` says the state; `off` writes the mute file, a fresh Repl (a restart) reads it; `Ctrl-S`
    toggles; an ask plays `ask` — unless muted."""
    from metro import sound as snd

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)  # a terminal: the question is asked here, and so the cue plays

    cfg = replace(Config(), no_hooks=True, permission_mode="ask")  # a write tool asks, in the terminal too
    ask = FakeTool("ask_me", is_read_only=False)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Call("ask_me", {"text": "x"})]))
    rt.loop.tools.add(ask)
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=out, history=None)  # `terminal`: its rows go to `out`
    await driver(repl).run_input("/sound")
    assert "sound: on" in out.getvalue() and "Glass.aiff" in out.getvalue() and "Ctrl-S" in out.getvalue()
    await driver(repl).run_input("/sound off")
    assert snd.muted() and (tmp_path / "sound-muted").exists() and "sound muted" in out.getvalue()
    assert snd.muted()  # the file, not a flag in this Repl: a restart's successor reads the same file
    await driver(repl).run_input("/sound on")
    assert not snd.muted()
    repl._toggle_sound()  # Ctrl-S: the other way, a row says so
    assert snd.muted() and out.getvalue().rstrip().endswith("sound muted")
    snd.set_muted(False)
    repl.cfg.sound.last_key = time.monotonic() - 60
    repl._start_turn("go")
    task = asyncio.ensure_future(repl._wait_idle())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if repl.pending is not None:
            break
    assert repl.pending is not None
    for _ in range(4):
        await asyncio.sleep(0)
    assert cues == [snd.DEFAULT_SOUNDS["ask"]]
    repl._answer("deny")  # sync: the future resolves, the turn goes on to its script's `Say`
    await asyncio.wait_for(task, 5)


async def test_the_recap_s_summary_is_asked_after_the_turn_and_kept_on_the_answer(tmp_path: Path) -> None:
    """The user's choice (2026-12-06, "2"): the fast model's one line at the turn's end. The prompt is
    never held for it — the turn is over and idle before the line lands — the request is the recap's
    prompt on the fast model, the line is kept on the answer (`Message.recap`), written as a `recap`
    record keyed by the answer's id, and the window shows it under the usage line."""
    from metro.prompts import RECAP_PROMPT

    fake = FakeProvider([Call("nope", {"text": "x"}), Say("Opening paragraph.\n\nMore.")])
    fake.complete_line = "**Git tool shipped**: reads free, push asks. Not pushed."
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("nope"))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=out, history=None)
    repl._start_turn("do the git tool")
    await repl._wait_idle()
    assert repl._recap_task is not None  # in flight after the turn: the prompt was not held for it
    await asyncio.wait_for(repl._recap_task, 5)
    repl._recap_task = None
    (asked,) = fake.complete_requests
    assert asked["model"] == rt.loop.fast_model and asked["system"] == RECAP_PROMPT.strip()
    (answer,) = [m for m in rt.loop.messages if m.role is Role.ASSISTANT and not m.tool_uses()]
    assert answer.recap == "Git tool shipped: reads free, push asks. Not pushed."
    recap_records = [r for r in read_records(rt.session.path) if r["type"] == "recap"]
    assert (
        recap_records == [{"ts": recap_records[0]["ts"], "type": "recap", "message_id": answer.id, "recap": answer.recap}]
        if recap_records
        else []
    )
    assert recap_records and recap_records[0]["message_id"] == answer.id and recap_records[0]["recap"] == answer.recap
    window = "\n".join(fragment_list_to_text(row) for row in repl._conversation_lines())
    assert "↳ asked: do the git tool" in window and "↳ 1 tool call" in window
    recap_rows = [row.strip() for row in window.split("\n") if row.strip().startswith("↳ ")]
    assert recap_rows[-1] == "↳ Git tool shipped: reads free, push asks. Not pushed."  # the model's line, not the opening
    assert not any(row == "↳ Opening paragraph." for row in recap_rows)


async def test_a_failed_summary_leaves_the_opening_and_no_record(tmp_path: Path) -> None:
    """A provider down at the recap's call: the row is the answer's own opening, no `recap` record, and
    the turn is not an error. The exit drains a summary in flight (bounded): nothing is lost to a
    `/exit` right after a turn (2026-12-06: the resumed session's recap had no third row)."""
    fake = FakeProvider([Call("nope", {"text": "x"}), Say("Opening paragraph.\n\nMore.")])
    fake.complete_line = None

    async def fail(**kw: object) -> Message:
        raise ProviderError("fast model down")

    fake.complete = fail  # type: ignore[method-assign]
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("nope"))
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    repl._start_turn("go")
    await repl._wait_idle()
    await asyncio.wait_for(repl._recap_task, 5)  # type: ignore[arg-type]
    repl._recap_task = None
    (answer,) = [m for m in rt.loop.messages if m.role is Role.ASSISTANT and not m.tool_uses()]
    assert answer.recap == "" and repl.exit_code == 0
    assert not [r for r in read_records(rt.session.path) if r["type"] == "recap"]
    window = "\n".join(fragment_list_to_text(row) for row in repl._conversation_lines())
    assert "Opening paragraph." in window

    # the drain: a summary still in flight is awaited, bounded, before the session closes
    class Slow(FakeProvider):
        async def complete(self, **kw: object) -> Message:
            await asyncio.sleep(0.05)
            return Message(role=Role.ASSISTANT, content=[TextBlock("A slow line.")], stop_reason=StopReason.END_TURN)

    slow = Slow([Call("nope", {"text": "x"}), Say("second turn")])
    rt2 = build_runtime(replace(cfg), tmp_path / "two", provider=slow)
    rt2.loop.tools.add(FakeTool("nope"))
    repl2 = ScriptedRepl(cfg, tmp_path / "two", script=[], scroll="metro", runtime=rt2, out=io.StringIO(), history=None)
    repl2._start_turn("again")
    await repl2._wait_idle()
    assert repl2._recap_task is not None and not repl2._recap_task.done()
    await repl2._drain_recap()
    assert repl2._recap_task is None
    (answer2,) = [m for m in rt2.loop.messages if m.role is Role.ASSISTANT and not m.tool_uses()]
    assert answer2.recap == "A slow line."


async def test_the_way_out_lets_a_cue_finish_playing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user, 2026-12-07: "no sound was played on turn end". Every turn that changed a source
    restarted the REPL at its end, and the `execve` came before `afplay` had played its second of
    Glass. A cue is created in the turn's `finally` and never awaited — so the way out awaits it,
    bounded: the exit's drain, and a restart's."""
    from metro import sound as snd

    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("hi"), Say("again")]))
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
    done: list[str] = []

    async def slow_glass(name: str, *args: object, **kw: object) -> None:
        await asyncio.sleep(0.15)  # afplay's second, shrunk
        done.append(name)

    monkeypatch.setattr(snd, "_play", slow_glass)
    repl.cfg.sound.last_key = time.monotonic() - 60  # unwatched: the cue is owed
    repl._start_turn("go")
    await repl._wait_idle()
    assert repl.sounds and not done  # in flight, not yet played
    await repl._drain_cues()
    assert done == [snd.DEFAULT_SOUNDS["turn_end"]]  # played before the process could leave

    # a restart's way out drains it too (the exec is the process's last act)
    repl.cfg.sound.last_key = time.monotonic() - 60
    repl._start_turn("again")
    await repl._wait_idle()
    assert len(done) == 1 and repl.sounds  # the second cue in flight
    await asyncio.wait_for(repl._drain_cues(), 3)
    assert len(done) == 2


async def test_the_exit_s_finally_drains_the_cue_before_closing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`run`'s way out: the recap's drain and the cue's, before `aclose` — a restart closed nothing yet
    and the session is still open, so both records and both sounds land. Pinned on the order: the
    drains run before `aclose`."""
    order: list[str] = []

    cfg = replace(Config(), no_hooks=True)
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)

    async def drain_recap() -> None:
        order.append("recap")

    async def drain_cues() -> None:
        order.append("cues")

    monkeypatch.setattr(repl, "_drain_recap", drain_recap)
    monkeypatch.setattr(repl, "_drain_cues", drain_cues)
    monkeypatch.setattr(repl.pt, "app", SimpleNamespace(is_running=False))  # the prompt loop ends at once
    try:
        await asyncio.wait_for(repl.run(), 5)
    except BaseException as e:
        order.append(type(e).__name__)
    assert order[:2] == ["recap", "cues"]  # and both before the session closed


# -- the Question tool's menu -------------------------------------------------------------------------

SPEC = {
    "question": "Which design?",
    "options": [
        {"label": "Unbounded", "description": "waits for the user"},
        {"label": "Bounded", "description": "300 s, then the default"},
    ],
    "default": "Unbounded",
}


def _asking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tty: bool = True) -> tuple[ScriptedRepl, Any]:
    """A REPL whose next turn asks `SPEC` (and the one after it too), on a terminal or not; its driver."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    rt = build_runtime(
        Config(), tmp_path, provider=FakeProvider([Call("Question", SPEC), Say("done"), Call("Question", SPEC), Say("again")])
    )
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    return repl, driver(repl)


async def _asked(repl: ScriptedRepl) -> QuestionRequest:
    async with asyncio.timeout(5):
        while repl.question is None:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    return repl.question  # type: ignore[return-value]


def _box(repl: ScriptedRepl) -> list[str]:
    """The menu's rows as plain text, its frame stripped: the sentence, the options, `Type something`,
    the hint — the turn's activity rows above it are not its."""
    lines = fragment_list_to_text(repl._prompt_message()).split("\n")
    top = next(i for i, r in enumerate(lines) if r.startswith("╭─ ? "))
    end = next(i for i, r in enumerate(lines) if r.startswith("╰"))
    return [r.strip(" │") for r in lines[top : end + 1]]


def _results(repl: ScriptedRepl) -> list[ToolResultBlock]:
    return [b for m in repl.rt.loop.messages for b in m.content if isinstance(b, ToolResultBlock)]


async def test_a_question_is_a_box_above_the_line_and_the_line_is_its_answer_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """While a question is open the block carries its box right above the input — the sentence, `●` on
    the default, the pick in reverse video starting there — and the line's own text waits: it is the
    answer field. Enter takes the pick; the result is its label; the line's text is back."""
    repl, d = _asking(tmp_path, monkeypatch)
    monkeypatch.setattr(repl, "_prompt_live", lambda: True)  # a prompt is up: the line is the user's
    repl.pt.default_buffer.text = "typed before it asked"  # a prompt on its way into the turn
    try:
        repl._start_turn("go")
        req = await _asked(repl)
        rows = _box(repl)
        assert rows[0].startswith("╭─ ? ") and rows[1] == "Which design?"
        assert rows[2] == "● 1 · Unbounded" and rows[3] == "waits for the user"  # a label, then its explanation under it
        assert rows[4] == "2 · Bounded" and rows[5] == "300 s, then the default"
        assert rows[6] == "0 · Type something" and "enter choose" in rows[7]
        assert repl._prompt_message()[-1] == ("", GLYPH)  # the box ends where the input begins
        assert [t for s, t in repl._prompt_message() if s == "reverse"] == ["● 1 · Unbounded", "      waits for the user"]
        assert repl.pt.default_buffer.text == "" and repl._question_draft == "typed before it asked"
        assert "Which design?" not in repl.out.getvalue()  # a box of the block, never a printed line
        d.choose_question()  # Enter
        assert req.future.result() == "Unbounded" and repl.question is None
        await d.wait_idle()
        assert repl.pt.default_buffer.text == "typed before it asked" and repl._prompt_message() == GLYPH
        assert [b.content for b in _results(repl)] == ["Unbounded"]
    finally:
        await repl.rt.aclose()


async def test_arrows_and_digits_move_the_pick_and_type_something_takes_the_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repl, d = _asking(tmp_path, monkeypatch)
    try:
        repl._start_turn("go")
        req = await _asked(repl)
        d.move_question(-1)
        assert repl.question_pick == 2  # off the top, onto the last row: `Type something`
        d.move_question(1)
        assert repl.question_pick == 0
        d.goto_question(1)  # the digit 2
        assert [t for s, t in repl._prompt_message() if s == "reverse"] == ["  2 · Bounded", "      300 s, then the default"]
        d.goto_question(5)  # no fifth option: nothing moves
        assert repl.question_pick == 1
        d.goto_question(2)  # the digit 0
        d.choose_question()  # Enter on `Type something`: the line is the answer field from now on
        assert repl.question_typing and not req.future.done() and "esc back" in _box(repl)[-1]
        assert not repl._question_picking()  # so a digit is text now, not a pick
        d.escape_question()  # Esc with the line still empty: back to the menu, the question kept
        assert not repl.question_typing and repl.question is not None
        d.choose_question()  # the pick is still on `Type something`
        repl.pt.default_buffer.text = "42"
        assert "enter send" in _box(repl)[-1]
        d.send_question()
        assert req.future.result() == "42"
        await d.wait_idle()
        assert [b.content for b in _results(repl)] == ["42"]
    finally:
        await repl.rt.aclose()


async def test_text_on_the_line_is_the_answer_and_a_command_on_it_is_still_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repl, d = _asking(tmp_path, monkeypatch)
    monkeypatch.setattr(repl, "_prompt_live", lambda: True)  # a prompt is up: the line is the user's
    repl.pt.default_buffer.text = "typed before it asked"
    try:
        repl._start_turn("go")
        req = await _asked(repl)
        repl.pt.default_buffer.text = "my own words"
        assert not repl._question_picking() and not repl._question_command() and "enter send" in _box(repl)[-1]
        repl.pt.default_buffer.text = "/btw what is a monad"
        assert repl._question_command()  # Enter is the prompt's own again: the command runs, the question stays open
        repl.pt.default_buffer.text = "  my own words  "
        d.send_question()
        assert req.future.result() == "my own words" and repl.pt.default_buffer.text == ""  # the answer left the line
        await d.wait_idle()
        assert repl.pt.default_buffer.text == "typed before it asked"  # and the prompt typed before the question is back on it
    finally:
        await repl.rt.aclose()


async def test_esc_with_nothing_typed_skips_the_question(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A skipped question is an error result in the model's words, never a guess: it decides and says so."""
    repl, d = _asking(tmp_path, monkeypatch)
    try:
        repl._start_turn("go")
        req = await _asked(repl)
        d.escape_question()
        assert req.future.result() is None and repl.question is None
        await d.wait_idle()
        assert [(b.content, b.is_error) for b in _results(repl)] == [("the user dismissed the question", True)]
    finally:
        await repl.rt.aclose()


async def test_nobody_is_asked_without_a_terminal_or_a_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No terminal and no chat: the menu has nowhere to open, and the loop takes the default, saying so. A
    prompt that came from the chat is asked in the terminal too, as its asks are ("report to tg", both
    ways): the menu opens, and Enter is an answer like any."""
    repl, d = _asking(tmp_path, monkeypatch, tty=False)
    try:
        repl._start_turn("go")
        await d.wait_idle()
        assert repl.question is None
        assert [b.content for b in _results(repl)] == ["Unbounded\n\n(the default: nobody could be asked)"]
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)
        repl.turn_origin = "telegram"
        repl._start_turn("again")
        await _asked(repl)
        d.choose_question()
        await d.wait_idle()
        assert [b.content for b in _results(repl)][1:] == ["Unbounded"]  # the default's label, chosen: an answer
    finally:
        await repl.rt.aclose()


async def test_the_line_s_text_is_a_draft_only_while_a_prompt_is_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After Enter the accepted prompt stays in the buffer an instant (`_submit_during_turn`); a question
    opening then, with no prompt up, must not take it for a draft and put it back later — the prompts of
    the pty scenario were concatenated into one that way (2026-12-07)."""
    from metro.types import QuestionSpec, ToolCall

    repl, d = _asking(tmp_path, monkeypatch)
    try:
        req = QuestionRequest(ToolCall("t1", "Question", SPEC), QuestionSpec.from_args(SPEC), asyncio.get_running_loop().create_future())
        repl.pt.default_buffer.text = "third"  # a prompt on its way into the turn, its Enter just pressed
        asking = asyncio.ensure_future(repl._ask_question(req))
        await asyncio.sleep(0)
        assert repl.question is req and repl._question_draft == "" and repl.pt.default_buffer.text == "third"
        d.choose_question()
        assert await asking == "Unbounded" and repl.pt.default_buffer.text == "third"  # never cleared, never put back
    finally:
        await repl.rt.aclose()


async def test_ctrl_c_under_a_question_ends_it_and_the_line_s_text_is_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repl, d = _asking(tmp_path, monkeypatch)
    monkeypatch.setattr(repl, "_prompt_live", lambda: True)  # a prompt is up: the line is the user's
    repl.pt.default_buffer.text = "a draft"
    try:
        repl._start_turn("go")
        await _asked(repl)
        d.cancel()
        await d.wait_idle()
        assert repl.question is None and repl.turn_cancelled and repl.pt.default_buffer.text == "a draft"
        closed = _results(repl)
        assert len(closed) == 1 and closed[0].is_error  # the loop's own answer to the call it closed
        assert closed[0].content.startswith("Interrupted")
    finally:
        await repl.rt.aclose()


async def test_under_scroll_metro_kept_rows_move_with_a_compaction_s_cut(tmp_path: Path) -> None:
    """A compaction cuts the message list (`[summary, *kept]`) under the kept rows and the `!` marks, which
    name message indices: both move with the messages. `> /compact` and `⚙ compacting context…`, filed at
    the end of the old list, stand after the last kept turn and before the next prompt — never at their
    old index, which was after the newest message while the list was shorter, and 31 messages late once it
    was longer (the user, 2026-12-07: "> /compact ⚙ compacting context… every turn"). The `!` output of a
    summarised turn goes with that turn; the one of a kept turn stays under its own prompt, its dim copy
    still left out."""
    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo")
    fake = FakeProvider([Say("first answer"), Say("second answer"), Say("third answer"), Say("fourth answer")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    repl = ScriptedRepl(
        cfg,
        tmp_path,
        script=["! echo gone", "two", "! echo kept", "/compact", "after", "/exit"],
        scroll="metro",
        runtime=rt,
        out=io.StringIO(),
        history=None,
    )
    await repl.run()
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    at = {row: i for i, row in enumerate(rows)}
    summary = at["⚙ compacted — the summary the context carries:"]
    compact = at["> /compact"]
    assert summary < at["second answer"] < at["third answer"] < compact < at["> after"] < at["fourth answer"]
    assert rows[compact + 1] == "⚙ compacting context…" and rows[compact + 2].startswith("⚙ compacted")
    assert not any("echo gone" in r for r in rows)  # the summarised turn's output and prompt went with it
    assert summary < at["> ! echo kept"] < at["  ⎿ kept"] < at["third answer"]  # the kept turn's, under its own prompt
    assert rows.count("  ⎿ kept") == 1 and rows.count("> ! echo kept") == 1  # once each: its dim copy still left out
    assert repl._shell_at == {3}  # the kept turn's prompt, where it is now


async def test_an_auto_compaction_moves_the_kept_rows_the_same_way(tmp_path: Path) -> None:
    """The loop's own compaction (the context over `compact_at`, cut at a step's end) reaches the window as
    the same `CompactionFinished`: the `!` output kept before the cut stands under its own prompt still,
    the `!` mark with it — the typed `/compact` is not the only way a list is cut."""
    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo", compact_at=0.0)
    fake = FakeProvider([Say("first answer"), Say("second answer"), Say("third answer")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    repl = ScriptedRepl(
        cfg,
        tmp_path,
        script=["one", "! echo kept", "three", "/exit"],
        scroll="metro",
        runtime=rt,
        out=io.StringIO(),
        history=None,
    )
    await repl.run()
    rows = [fragment_list_to_text(line) for line in repl._conversation_lines()]
    at = {row: i for i, row in enumerate(rows)}
    assert repl.rt.loop.messages[0].text.startswith("<summary>")  # it compacted by itself, in the third turn
    assert at["> ! echo kept"] < at["  ⎿ kept"] < at["second answer"]  # under its own prompt still, after the cut
    assert rows.count("  ⎿ kept") == 1 and rows.count("> ! echo kept") == 1
    assert repl._shell_at == {1}


async def test_a_turn_that_compacted_mid_flight_keeps_its_recap_and_its_rows(tmp_path: Path) -> None:
    """The turn's slice is `loop.turn_first`, moved by the compaction with the messages (2026-12-19, the
    architecture review's A3). A front-end's own index went stale at the cut: a compaction at a turn's
    *first* step (where they fire — the context is over the cliff when the turn starts) removes more
    messages than the turn holds, `messages[first:]` came back empty, and that turn got neither its recap
    nor its ⚠ row. Here the third, fourth and fifth turns compact at their first step."""
    cfg = replace(Config(), no_hooks=True, scroll="metro", permission_mode="yolo", compact_at=0.0)
    fake = FakeProvider([Say(f"answer {n}") for n in range(1, 6)])
    fake.complete_line = "did the thing"  # the recap's line: `complete()` answers it outside the script
    rt = build_runtime(cfg, tmp_path, provider=fake)
    repl = ScriptedRepl(
        cfg,
        tmp_path,
        script=["one", "two", "three", "four", "five", "/exit"],
        scroll="metro",
        runtime=rt,
        out=io.StringIO(),
        history=None,
    )
    await repl.run()
    loop = rt.loop
    assert (
        loop.messages[0].text.startswith("<summary>")
        and len([r for r in read_records(rt.session.path) if r["type"] == "compaction"])
        == 3  # the third turn on: three real turns already exceed keep_turns
    )
    assert [m.text for m in loop.messages[loop.turn_first :]] == ["five", "answer 5"]  # the last turn's own messages, after its cut
    recaps = [r for r in read_records(rt.session.path) if r["type"] == "recap"]
    assert [r["recap"] for r in recaps] == ["did the thing"] * 5  # every turn got its line, the two compacted ones too


# -- the Question tool in the chat: the REPL's inbox ----------------------------------------------------------------


class _ChatMCP(FakeMCP):
    """The REPL's client to the daemon, as a fake: an ask answers the next message id; everything is recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, dict]] = []
        self.ids = 100

    async def call(self, server: str, name: str, args: dict) -> Any:
        from metro.types import ToolOutput

        self.calls.append((name, args))
        if name == "ask_permission":
            self.ids += 1
            return ToolOutput(str(self.ids))
        return ToolOutput("[]")


class _InboxMCP:
    """The inbox's own manager, as a fake: every poll hands over what is queued for it, at once."""

    def __init__(self, *first: dict) -> None:
        self.records: list[dict] = list(first)

    async def call(self, server: str, name: str, args: dict) -> Any:
        import json

        from metro.types import ToolOutput

        out, self.records = self.records, []
        return ToolOutput(json.dumps(out))


def _phone_repl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mcp: _ChatMCP,
    inbox: _InboxMCP,
    *,
    script: list[Any] | None = None,
    typed: bool = False,
) -> tuple[ScriptedRepl, list[Any]]:
    """A REPL on a terminal with the inbox on, whose first prompt comes from the phone (`go`, through the
    inbox: the turn is Telegram's) and whose turn asks `SPEC`. The return's list is the actor's notes."""
    import metro.repl as repl_mod

    class Prompt(ScriptedRepl):
        async def _prompt(self) -> str | None:
            self.prompts += 1
            if self.prompts > 1:
                raise repl_mod._ExitSignal
            # the loop runs the phone's message when no turn runs — after this prompt returns (the inbox
            # took it meanwhile), or before the prompt was ever called (the inbox was quicker than the
            # run's first `to_thread`): the turn's result says the question was answered either way
            if typed:
                return "go"  # typed here, the mirror on: the chat gets this turn's answer too
            async with asyncio.timeout(5):
                while not self._telegram_taken and not _answered(self):  # noqa: ASYNC110 — nothing to await but the loop's record
                    await asyncio.sleep(0.01)
            return None  # the loop runs the taken message as the next turn, if one still waits

    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    repl = Prompt(
        cfg,
        tmp_path,
        script=[],
        runtime=build_runtime(
            cfg, tmp_path, provider=FakeProvider(script if script is not None else [Call("Question", SPEC), Say("done")])
        ),
        out=io.StringIO(),
        history=None,
    )
    repl.rt.mcp = mcp  # type: ignore[assignment]
    repl.tg_mirror = typed  # a typed turn's answer goes to the chat too (`/tg`)
    monkeypatch.setattr(repl_mod, "telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=inbox, start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    return repl, []


def _asks(mcp: _ChatMCP) -> list[dict]:
    return [a for n, a in mcp.calls if n == "ask_permission"]


def _answered(repl: ScriptedRepl) -> bool:
    """The turn's question has its result: the tool's answer is in the message list."""
    return any(isinstance(b, ToolResultBlock) for m in repl.rt.loop.messages for b in m.content)


def _edits(mcp: _ChatMCP) -> list[tuple[int, str, bool]]:
    return [(a["message_id"], a["text"], a["clear_keyboard"]) for n, a in mcp.calls if n == "edit_telegram"]


async def test_a_phone_turn_s_question_is_the_chat_s_keyboard_and_a_tap_there_answers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The inbox on: a Telegram-origin turn's question is the chat's keyboard and the terminal's box at once
    (the asks' "report to tg", both ways). The tap comes back on the inbox's busy heartbeat: it answers —
    the tool's result is the option — the terminal's box closes with a kept row saying what answered it,
    and the chat's message is edited to the choice, its buttons gone."""
    mcp, inbox = _ChatMCP(), _InboxMCP({"kind": "message", "text": "go"})
    repl, _ = _phone_repl(tmp_path, monkeypatch, mcp, inbox)

    async def tap() -> None:
        async with asyncio.timeout(5):
            while not _asks(mcp) or repl.question is None:  # noqa: ASYNC110 — the turn is waiting on the menu
                await asyncio.sleep(0.01)
        inbox.records.append({"kind": "callback", "data": _asks(mcp)[0]["buttons"][1][1], "callback_id": "cb7", "message_id": 101})

    tapping = asyncio.ensure_future(tap())
    await repl.run()
    await tapping
    messages = repl.rt.loop.messages
    assert [m.text for m in messages if m.text] == ["[from telegram] go", "done"]
    assert [b.content for m in messages for b in m.content if isinstance(b, ToolResultBlock)] == ["Bounded"]
    assert _edits(mcp) == [(101, "❓ Which design?\n→ Bounded", True)]
    assert [a["text"] for n, a in mcp.calls if n == "answer_callback"] == ["Bounded"]  # the toast: the button's own text
    assert "Bounded via Telegram" in repl.out.getvalue()  # the terminal says what answered its question, as a tap on an ask does
    assert repl.question is None and repl._telegram_question is None


@pytest.mark.parametrize("typed", [False, True])
async def test_the_lead_in_reaches_the_chat_before_the_question_it_leads_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: bool
) -> None:
    """The text the model showed before its question is sent to the chat before the question's menu: the
    turn's answer is one message at its end, and until 2026-12-10 the lead-in waited in it — "Reading go
    as…" landed after the compaction question it led into (the user). What is sent is taken: the answer
    holds what came after. A typed turn with the mirror on (`typed`): its note rides the first message. And at
    once: the inbox is parked after its empty poll when the typed turn starts, and the start kicks it
    (`Repl._spawn_turn`) — until 2026-12-11 this case slept out the park, 30 s, and passed."""
    mcp = _ChatMCP()
    inbox = _InboxMCP() if typed else _InboxMCP({"kind": "message", "text": "go"})
    script = [Call("Question", SPEC, text="Reading go as…"), Say("done")]
    repl, _ = _phone_repl(tmp_path, monkeypatch, mcp, inbox, script=script, typed=typed)

    async def tap() -> None:
        async with asyncio.timeout(5):
            while not _asks(mcp) or repl.question is None:  # noqa: ASYNC110 — the turn is waiting on the menu
                await asyncio.sleep(0.01)
        inbox.records.append({"kind": "callback", "data": _asks(mcp)[0]["buttons"][1][1], "callback_id": "cb7", "message_id": 101})

    tapping = asyncio.ensure_future(tap())
    async with asyncio.timeout(10):  # the park cost a pulse here, 30 s: a returning race is red, not slow
        await repl.run()
    await tapping
    order = [n for n, _ in mcp.calls if n in ("send_telegram", "ask_permission", "edit_telegram")]
    assert order == ["send_telegram", "ask_permission", "edit_telegram", "send_telegram"]  # the lead-in, the menu, its answer, the rest
    note = "*↖ from the terminal*\n\n" if typed else ""
    assert [a["text"] for n, a in mcp.calls if n == "send_telegram"] == [note + "Reading go as…", "done"]


async def test_type_something_in_the_chat_awaits_a_reply_and_the_inbox_brings_it_under_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`⌨ Type something`: a message that awaits a typed reply is posted; the phone's reply to it comes
    home on the inbox's busy heartbeat (the daemon hands a busy session the reply to a message that awaits
    one) and is the answer, verbatim — never the next prompt. Both menus stayed open meanwhile; both
    messages end as the record of the choice, their buttons gone."""
    mcp, inbox = _ChatMCP(), _InboxMCP({"kind": "message", "text": "go"})
    repl, notes = _phone_repl(tmp_path, monkeypatch, mcp, inbox)

    async def actor() -> None:
        async with asyncio.timeout(5):
            while not _asks(mcp) or repl.question is None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        cid = _asks(mcp)[0]["buttons"][0][1].split(":", 1)[1]
        inbox.records.append({"kind": "callback", "data": f"type:{cid}", "callback_id": "cb7", "message_id": 101})
        while len(_asks(mcp)) < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        notes.append(repl.question is not None)  # the terminal's box stayed open under it
        inbox.records.append({"kind": "message", "text": "my own words", "reply_to": 102})

    acting = asyncio.ensure_future(actor())
    await repl.run()
    await acting
    messages = repl.rt.loop.messages
    assert [m.text for m in messages if m.text] == ["[from telegram] go", "done"]  # the reply was the answer, not a prompt
    assert [b.content for m in messages for b in m.content if isinstance(b, ToolResultBlock)] == ["my own words"]
    second = _asks(mcp)[1]
    assert second["force_reply"] is True and second["buttons"] == [] and second["text"] == "❓ Which design?\n⌨ Type your answer:"
    done = "❓ Which design?\n→ `my own words`"
    assert _edits(mcp) == [(101, done, True), (102, done, True)]
    assert [a["text"] for n, a in mcp.calls if n == "answer_callback"] == ["⌨ Type something"]
    assert notes == [True] and repl.question is None and repl._telegram_question is None


async def test_the_terminal_s_answer_closes_the_chat_s_menu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A typed turn with the inbox on: the chat's keyboard is posted and the terminal's box is open. Enter
    in the terminal answers: the chat's message is edited to the choice with its buttons gone."""
    from metro.telegram_ui import TelegramInbox

    repl, d = _asking(tmp_path, monkeypatch)
    repl.rt.mcp = mcp = _ChatMCP()  # type: ignore[assignment]
    repl.telegram = TelegramInbox(object(), "S", on_input=lambda t: None, on_callback=lambda r: None, on_message=lambda r: False)  # type: ignore[assignment]  # not started: its presence is the chat's
    try:
        repl._start_turn("go")
        req = await _asked(repl)
        (ask,) = _asks(mcp)
        # the key the inbox polls under (`Repl._tg_session`) — a tap routes to it; `rt.session.id` is another id here
        assert ask["one_a_row"] is True and ask["session"] == "S" and "S" != repl.rt.session.id
        assert ask["buttons"][0] == ["● Unbounded", f"0:{req.call.id}"] and ask["buttons"][-1] == ["✕ Skip", f"skip:{req.call.id}"]
        d.choose_question()  # Enter on the default, in the terminal
        await d.wait_idle()
        assert [b.content for b in _results(repl)] == ["Unbounded"]
        assert _edits(mcp) == [(101, "❓ Which design?\n→ Unbounded", True)]
        assert repl._telegram_question is None and repl.question is None
    finally:
        await repl.rt.aclose()


# -- a restart and a Telegram message taken under the turn -------------------------------------------------------------


def _router() -> Any:
    """The daemon's `Router` (docker/telegram/server.py), loaded by path as its own tests load it."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("tg_server", Path(__file__).resolve().parents[1] / "docker" / "telegram" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod.Router()


class _DaemonMCP:
    """The inbox's client over the daemon's real `Router`: an idle poll is a `take` by the client — it
    acknowledges what that client took — and a busy heartbeat takes taps alone."""

    def __init__(self, router: Any, session: str) -> None:
        self.router, self.session, self.takes = router, session, 0

    async def call(self, server: str, name: str, args: dict) -> Any:
        import json

        from metro.types import ToolOutput

        out: list[dict] = []
        if name == "poll_telegram":
            if args.get("busy"):
                out = self.router.take_callbacks(self.session)
            else:
                self.takes += 1
                out = self.router.take(self.session, args.get("client", ""))
        return ToolOutput(json.dumps(out))


async def test_a_message_taken_under_a_turn_is_the_daemon_s_to_hand_a_restart_s_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The README item said a Telegram message taken under a turn waited for a keystroke after a restart
    (2026-12-05). It does not: what a client took is its pending until it polls *idle* again, and the inbox
    does not while a taken message waits — `busy` is true, so it keeps heartbeating (taps alone) until the
    exec; the successor, a new client, is handed the record. Measured through the daemon's real `Router`."""
    from metro.telegram_ui import TelegramInbox

    router = _router()
    router.set_default("4242", "S")
    router.push({"kind": "message", "chat_id": "4242", "message_id": 7, "text": "from the phone", "date": 0}, "4242")
    repl, _ = _asking(tmp_path, monkeypatch)
    mcp = _DaemonMCP(router, "S")
    repl.telegram = TelegramInbox(
        mcp,
        "S",
        on_input=repl._telegram_input,
        on_callback=repl._telegram_callback,
        busy=lambda: repl._running() or bool(repl._telegram_taken),
        pulse_seconds=0.01,
    )
    try:
        repl.telegram.start()
        await asyncio.sleep(0.05)  # the idle poll takes it, as the one in flight when a turn began would
        assert mcp.takes == 1 and repl._telegram_taken == ["from the phone"]
        repl.restart_why = "the sources changed"  # the turn under way ends here: its task's done callback
        repl._turn_over()
        await asyncio.sleep(0.3)  # the restart's exit: heartbeats until the exec
        assert mcp.takes == 1 and not repl.telegram._task.done()  # no idle poll: nothing acknowledged, the inbox still up
        (handed,) = router.take("S", "the-successor")  # a new client: the pending first
        assert handed["text"] == "from the phone"
    finally:
        repl.telegram.stop()
        await repl.rt.aclose()


def _message(mid: int, text: str) -> dict[str, Any]:
    return {"kind": "message", "chat_id": "4242", "message_id": mid, "text": text, "date": 0}


def _inbox(repl: ScriptedRepl, router: Any) -> _DaemonMCP:
    """A REPL's inbox over the daemon's real `Router`, wired as `_start_inbox` wires it (records whole)."""
    from metro.telegram_ui import TelegramInbox

    mcp = _DaemonMCP(router, "S")
    repl.telegram = TelegramInbox(
        mcp,
        "S",
        on_input=repl._telegram_input,
        on_callback=repl._telegram_callback,
        on_record=repl._telegram_record,
        busy=lambda: repl._running() or bool(repl._telegram_taken),
        pulse_seconds=0.01,
    )
    return mcp


async def test_the_inbox_is_wired_to_hand_the_repl_records_whole(tmp_path: Path) -> None:
    """`_start_inbox` gives the inbox `on_record`: a message's chat and id travel beside its words. A line
    that came another way has none — `_telegram_ids` stays beside `_telegram_taken`, entry for entry."""
    cfg = Config()
    cfg.telegram["url"] = "http://daemon.test"  # a daemon configured: the inbox starts
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    assert rt.mcp is not None
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=_DaemonMCP(_router(), "S"), start=_noop, stop=_noop, session="")  # type: ignore[assignment]
    repl._start_inbox()
    try:
        await asyncio.sleep(0.02)
        assert repl.telegram is not None and repl.telegram._task is not None
        assert repl.telegram.on_record == repl._telegram_record
        assert repl.telegram.commands == repl._tg_commands  # the chat's `/` menu: the session's prompts, said on every poll
    finally:
        if repl.telegram is not None:
            repl.telegram.stop()
        await rt.aclose()
    repl._telegram_input("typed")
    repl._telegram_record(_message(447, " first "))
    repl._telegram_record({"kind": "message", "text": "no id", "chat_id": "", "message_id": None})
    assert repl._telegram_taken == ["typed", "first", "no id"]
    assert repl._telegram_ids == [None, ("4242", 447), None]


async def test_the_chat_s_menu_lists_the_session_s_mcp_prompts_in_telegram_s_spelling(tmp_path: Path) -> None:
    """`Repl._tg_commands`: the MCP prompts as `server_prompt` (`McpPrompt.flat`) with the description the
    server declared, a made one where there is none; none with no MCP, and a `/mcp reload` kicks the
    inbox so the next beat carries the new list at once."""
    from conftest import PromptMCP

    from metro.mcp_client import McpPrompt

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    assert repl._tg_commands() == []  # no manager: no prompts to list
    mcp = rt.mcp = PromptMCP()
    mcp.prompts["echo"].append(McpPrompt("echo", "dialogue"))
    mcp.prompts["gitlab"] = [McpPrompt("gitlab", "review_merge_request", "Review a merge request.", [("project_id", True)])]
    assert repl._tg_commands() == [
        ("echo_greet", "Greet someone by name."),
        ("echo_dialogue", "the echo server's dialogue prompt"),
        ("gitlab_review_merge_request", "Review a merge request."),
    ]
    repl.telegram = SimpleNamespace(kicks=0, kick=lambda: setattr(repl.telegram, "kicks", repl.telegram.kicks + 1))  # type: ignore[assignment]

    async def reloaded() -> list[str]:  # `Runtime.reload_mcp`'s reconnects are `test_mcp`'s: here only what the REPL does after them
        return []

    monkey = pytest.MonkeyPatch()
    monkey.setattr(rt, "reload_mcp", reloaded)
    try:
        await repl._mcp_reload()
        assert repl.telegram.kicks == 1  # the reload's new prompts reach the menu on the next beat, not a pulse later
    finally:
        monkey.undo()
        await rt.aclose()


async def test_a_telegram_message_under_a_turn_is_injected_marked_and_not_queued_to_run_twice(tmp_path: Path) -> None:
    """2026-12-09, the user: "tg messages from user are queued, instead of being injected mid-prompt like
    repl does". A plain message under a turn is injected — the loop's `inject`, marked `INJECTED_NOTE`,
    delivered with the next tool results, as a typed prompt is — and does not wait in `_telegram_taken`
    to run again as the next turn (until today it did both: the user watched a 36-minute turn end before
    the clarification reached the model, then read it twice). A `/command` and `! shell` still wait:
    nothing of them can be injected. A photo waits with its caption: the loop's injection carries words."""
    gate = asyncio.Event()
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("done")])
    rt = build_runtime(replace(Config(), permission_mode="yolo"), tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("slow", block=gate))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl._start_turn("first")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    repl._telegram_input("a clarification", ("4242", 447))
    assert repl._telegram_taken == [] and repl._telegram_ids == []  # not queued: joined
    assert rt.loop.pending_injections == ["[from telegram] a clarification"]  # the mark rides the wire
    assert repl._tg_run == {"4242": 447}  # marked run: a restart's successor is not handed it again
    repl._telegram_input("/usage")
    repl._telegram_input("! echo shell")
    assert repl._telegram_taken == ["/usage", "! echo shell"]  # commands wait for the turn's end, as before
    gate.set()
    await repl._wait_idle()
    results = [b for m in rt.loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
    users = [m.text for m in rt.loop.messages if m.role is Role.USER and m.text]
    assert results and any("The user sent this while you were working: [from telegram] a clarification" in t for t in users)
    assert rt.loop.turn == 1 and fake.requests[-1]["messages"][-1].role.name == "USER"  # one turn: the message joined it
    assert repl._telegram_taken == ["/usage", "! echo shell"]  # and only the commands are left for after


async def test_a_status_from_the_chat_under_a_turn_goes_out_beside_it(tmp_path: Path) -> None:
    """2026-12-19, the user: "make /status be sent out-of-band". A `/status` the chat sends under a running
    turn is not queued for after it: it goes out beside the turn at once, as one typed at the terminal does —
    the harness's live facts of the running turn in its request — and its answer goes to the chat whatever
    the turn's origin: it was asked there. The turn goes on under it and ends on its own answer."""
    gate = asyncio.Event()
    fake = FakeProvider([Call("slow", {"text": "x"}), Say("a turn is running"), Say("done")])
    rt = build_runtime(replace(Config(), permission_mode="yolo"), tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("slow", block=gate))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    answered: list[tuple[str, str | None, str]] = []

    async def to_chat(text: str, failure: str | None, *, note: str = "") -> None:
        answered.append((text, failure, note))

    repl._answer_to_chat = to_chat  # type: ignore[method-assign]
    repl._start_turn("first")
    async with asyncio.timeout(5):
        while rt.loop._active_tools == 0:  # noqa: ASYNC110 — nothing to await but the tool's record
            await asyncio.sleep(0.01)
        repl._telegram_input("/status@mybot the slow call", ("4242", 448))
        while len(fake.requests) < 2 or not answered:  # noqa: ASYNC110 — the side question's request and its answer
            await asyncio.sleep(0.01)
    assert repl._telegram_taken == [] and repl._tg_run == {"4242": 448}  # not queued for after; marked run
    status = fake.requests[1]
    assert status["tools"] == [] and "- a turn is running: turn " in status["messages"][-1].text
    assert "The user adds: the slow call" in status["messages"][-1].text and status["messages"][-1].text.endswith(
        "Question: current status"
    )
    assert answered == [("a turn is running", None, "*status*")]  # the terminal's turn, the mirror off: the chat still gets it
    gate.set()
    await repl._wait_idle()
    assert "done" in [m.text for m in rt.loop.messages if m.text] and rt.loop.turn == 1  # the turn ended on its own answer
    assert answered == [("a turn is running", None, "*status*")] and repl._telegram_taken == []


async def test_a_failed_first_handshake_is_retried_until_the_daemon_is_up(tmp_path: Path, fast_sleep: list[float]) -> None:
    """2026-12-09, ten deaf minutes after a restart: the daemon was being rebuilt under the successor's
    first handshake, the handshake failed, and `_connect_inbox` said "the inbox retries in the background"
    and returned — starting no loop: zero polls for the life of the process, the chat's messages answered
    "no longer live" at the sweep. Now the handshake is retried with a backoff until it holds, said once
    and then said back. The backoff's seconds are not waited (`fast_sleep`): its shape is asserted, and the
    first poll is an event — a poll loop on an instant sleep never yields to the loop it waits for."""
    from metro.telegram_ui import MCPBus
    from metro.tools import ToolOutput

    class Daemon:
        def __init__(self, down: int) -> None:
            self.dead: list[str] = []  # as the real manager's: the servers whose transport died
            self.down = down  # handshakes still to fail
            self.handshakes = 0
            self.polls = 0
            self.first_poll = asyncio.Event()

        async def connect_all(self) -> list[Any]:
            self.handshakes += 1
            if self.handshakes <= self.down:
                raise ConnectionError("Connection closed")
            return [SimpleNamespace(name="mcp__telegram__poll_telegram")]  # `MCPBus.start` wants its poll tool

        async def call(self, server: str, tool: str, args: dict[str, Any]) -> ToolOutput:
            self.polls += 1
            self.first_poll.set()
            return ToolOutput("[]")

        def summary(self) -> list[str]:
            return []

    daemon = Daemon(down=2)
    cfg = Config()
    cfg.telegram["url"] = "http://daemon.test"
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    assert rt.mcp is not None
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)

    def bus_factory() -> MCPBus:
        bus = MCPBus(url="http://daemon.test")
        bus.manager = daemon  # type: ignore[assignment]
        return bus

    repl.inbox_bus_factory = bus_factory
    said: list[str] = []
    repl._say_now = said.append  # type: ignore[method-assign]
    repl._start_inbox()
    try:
        await asyncio.wait_for(daemon.first_poll.wait(), 6)  # the handshake held and the inbox's first poll went out
        assert daemon.handshakes == 3  # two failures, then the one that held
        assert fast_sleep[0] == 1.0 and 2.0 in fast_sleep  # the backoff's shape — a second, then two — not its seconds
        assert repl.telegram is not None and repl.telegram._task is not None
    finally:
        if repl.telegram is not None:
            repl.telegram.stop()
        await rt.aclose()
    rows = [s for s in said if s.startswith("telegram:")]
    assert len(rows) == 2 and "retrying every few seconds" in rows[0] and "the daemon is back" in rows[1]


async def test_a_restart_s_successor_runs_only_what_its_predecessor_did_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-09, one instruction run three times. The daemon acknowledges a take when the same client polls
    again (`Router.take`), and a process that restarts never does: its successor, a new client, is handed the
    last take again — run or not. The REPL keeps the last message it ran per chat, carries it through the
    exec (`RESTART_TG_RUN_ENV`), and a re-handed record at or below it is dropped with a row; one that had
    not run runs. Through the daemon's real `Router` and the REPL's real loop, predecessor and successor."""
    import metro.repl as repl_mod

    router = _router()
    router.set_default("4242", "S")
    router.push(_message(447, "first"), "4242")
    router.push(_message(448, "second"), "4242")  # sent while the first ran: the turn after it

    # the predecessor: takes both, runs the first as its turn — which changes the sources, so it restarts
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("ran first")]))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    monkeypatch.setattr(repl, "_sources_changed", lambda: True)
    carried: list[str] = []

    async def restart(why: str, *, carry_draft: bool = True) -> bool:
        carried.append(repl.tg_carry())  # what the exec would hand the successor
        return True

    monkeypatch.setattr(repl, "_restart", restart)
    mcp = _inbox(repl, router)
    repl.telegram.start()
    try:
        await asyncio.sleep(0.05)  # the idle poll takes both
        assert repl._telegram_taken == ["first", "second"]
        assert repl._telegram_ids == [("4242", 447), ("4242", 448)]
        await repl.run()
    finally:
        repl.telegram.stop()
    assert [m.text for m in rt.loop.messages if m.role is Role.USER] == ["[from telegram] first"]
    assert carried == ["4242:447"] and mcp.takes == 1  # one take: no idle poll said so before the "exec"

    # the successor: started with what the predecessor carried, it is handed the same take again
    monkeypatch.setenv(repl_mod.RESTART_TG_RUN_ENV, carried[0])
    rt2 = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("ran second")]))
    out = io.StringIO()

    class Successor(ScriptedRepl):
        async def _prompt(self) -> str | None:
            await asyncio.sleep(0.4)  # the turn is over: the inbox's own idle poll acknowledges the take
            raise repl_mod._ExitSignal

    successor = Successor(Config(), tmp_path, script=[], runtime=rt2, out=out, history=None)
    assert successor._tg_run == {"4242": 447} and repl_mod.RESTART_TG_RUN_ENV not in os.environ
    _inbox(successor, router)
    successor.telegram.start()
    try:
        await asyncio.sleep(0.05)
        assert successor._telegram_taken == ["first", "second"]  # the daemon's re-handoff, as it was live
        await successor.run()
    finally:
        successor.telegram.stop()
    assert [m.text for m in rt2.loop.messages if m.role is Role.USER] == ["[from telegram] second"]
    rows = out.getvalue() + "\n".join(str(line[0]) for line in successor.printer.lines)
    assert "↘ from telegram · message 447 already ran before the restart: not again" in rows
    assert successor._tg_run == {"4242": 448}
    assert router.take("S", "a-third-client") == []  # acknowledged: nothing is left for whoever comes next


# -- the window's memo key: rows that change in place (the viewer's sweep, A1) ------------------------------------


def _window(repl: Repl) -> str:
    return "\n".join(fragment_list_to_text(line) for line in repl._conversation_lines())


async def test_the_recap_reaches_a_window_that_already_drew_the_turn(tmp_path: Path) -> None:
    """The fast model's line lands ~1.4 s after the turn, on an answer the window has already drawn. The
    memo key did not say `recap` (2026-12-07, A1): the window kept the answer's opening — the fallback —
    until the next prompt changed the key. A real model loses the race the fake one wins, so the frame is
    drawn here before the line lands."""
    fake = FakeProvider([Call("nope", {"text": "x"}), Say("Opening paragraph.\n\nMore.")])
    fake.complete_line = "Git tool shipped: reads free, push asks. Not pushed."
    at_once = fake.complete

    async def slow(**kw: object) -> Message:
        await asyncio.sleep(0.3)
        return await at_once(**kw)

    fake.complete = slow  # type: ignore[method-assign]
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake)
    try:
        rt.loop.tools.add(FakeTool("nope"))
        repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
        repl._start_turn("do the git tool")
        await repl._wait_idle()
        await asyncio.sleep(0.05)  # the turn's last frame is drawn by now (the Stop hooks are off)
        assert "↳ Opening paragraph." in _window(repl)  # the fallback, before the line
        await asyncio.wait_for(repl._recap_task, 5)
        repl._recap_task = None
        repl._invalidate()  # all the landing does
        await asyncio.sleep(0.05)
        window = _window(repl)
        assert "↳ Git tool shipped: reads free, push asks. Not pushed." in window
        assert not any(row == "↳ Opening paragraph." for row in window.split("\n"))
    finally:
        await rt.aclose()


async def test_the_usage_line_reaches_a_window_drawn_while_a_stop_hook_ran(tmp_path: Path) -> None:
    """A Stop hook outruns the 0.25 s ticker — this machine's takes 0.28 s — and the window is redrawn
    while it runs, with the turn still `running` and its closing usage line withheld. That frame was the
    last: the memo key did not say `running` (A1), and the line never came. The hook is the test's own, in
    the isolated METRO_DIR; the fake provider is silent, so no cue reaches a speaker (conftest)."""
    (tmp_path / "metro").mkdir(exist_ok=True)
    (tmp_path / "metro" / "settings.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "sleep 0.4"}]}]}})
    )
    fake = FakeProvider([Say("The answer.")])
    cfg = replace(Config(), permission_mode="yolo")  # hooks on: the Stop hook is read from METRO_DIR
    rt = build_runtime(cfg, tmp_path, provider=fake)
    try:
        repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
        drawn_under_the_hook = 0

        async def frames() -> None:
            nonlocal drawn_under_the_hook
            while repl._running():
                _window(repl)  # the ticker's frame
                drawn_under_the_hook += bool(rt.loop.running and any(m.role is Role.ASSISTANT for m in rt.loop.messages))
                await asyncio.sleep(0.02)

        ticker = asyncio.create_task(frames())
        repl._start_turn("go")
        await repl._wait_idle()
        await ticker
        await asyncio.sleep(0.05)
        assert drawn_under_the_hook >= 1  # the frame that lost the line, drawn: the turn still running, the answer in
        window = _window(repl)
        assert any(row.startswith("in ") for row in window.split("\n"))  # the usage line, after the turn
    finally:
        await rt.aclose()


async def test_an_unchecked_edit_closes_the_turn_with_one_warning_row(tmp_path: Path) -> None:
    """N3 (2026-12-18): where the project names a check, a turn whose last edit went unchecked ends with
    `⚠ last edit unchecked` in the window, under the usage line; a turn whose check passed after its edit says
    nothing; and a turn cancelled on a tool step — no answer to carry a ledger — has it alone under its last
    message. The runtime carries the declared check to the loop (`loop.check`)."""
    from metro.recap import UNCHECKED

    (tmp_path / ".metro").mkdir(exist_ok=True)
    (tmp_path / ".metro" / "settings.json").write_text(json.dumps({"check": "true"}))
    gate, started = asyncio.Event(), asyncio.Event()

    class Writes(FakeTool):
        async def run(self, args, ctx):
            if args.get("text") == "d":
                started.set()
                await gate.wait()
            return await super().run(args, ctx)

    class Check(FakeTool):
        def __init__(self) -> None:
            super().__init__("Bash", output="ok")
            self.input_schema = {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}

    # three turns: an edit, unchecked; an edit, then a check that passes; an edit, then a call that blocks
    fake = FakeProvider(
        [
            Call("Write", {"text": "a"}),
            Say("edited"),
            Call("Write", {"text": "b"}),
            Call("Bash", {"command": "true"}),
            Say("checked"),
            Call("Write", {"text": "c"}),
            Call("Write", {"text": "d"}),
            Say("never"),
        ]
    )
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=fake, trusted=True)
    try:
        writes = Writes("Write", output="Wrote")
        rt.loop.tools.add(writes)
        rt.loop.tools.add(Check())
        repl = ScriptedRepl(cfg, tmp_path, script=[], scroll="metro", runtime=rt, out=io.StringIO(), history=None)
        d = driver(repl)
        assert rt.loop.check == "true"
        d.start_turn("edit")
        await d.wait_idle()
        d.start_turn("edit and check")
        await d.wait_idle()
        d.start_turn("cut")  # its first edit lands, its second blocks: cancelled there
        await asyncio.wait_for(started.wait(), 5)
        d.cancel()
        await d.wait_idle()
        gate.set()
        await asyncio.sleep(0.05)  # the turn's last frame is drawn by now
        window = _window(repl)
        assert window.count(UNCHECKED) == 2 and "↳ 2 tool calls" in window  # the first and the third; the checked turn says nothing
        rows = [row.strip() for row in window.split("\n") if row.strip()]
        last_usage = max(i for i, row in enumerate(rows) if row.startswith("in "))
        assert rows[last_usage + 1] == f"↳ {UNCHECKED}"  # alone under the cancelled turn's last message, after its usage line
    finally:
        await rt.aclose()


@pytest.mark.asyncio
async def test_a_repl_names_itself_to_the_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A REPL-born session is `<dir> · <session>` to the daemon: its inbox bus's name, and the header the model's
    own `send_telegram` gets when it carries none. Until 2026-12-18 only a Telegram-born session was named
    (`TelegramFrontend`); every REPL was "metro" in the chat's `/sessions` (the user: "i cant distinguish two
    current metro sessions, they are both named 'metro'")."""
    from metro.config import session_label

    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(Config(), tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)

    async def quiet() -> None:
        return None

    repl.inbox_bus_factory = lambda: SimpleNamespace(manager=FakeMCP(), start=quiet, stop=quiet, session="")  # type: ignore[assignment]
    monkeypatch.setattr("metro.repl.telegram_daemon_url", lambda c, d: "http://127.0.0.1:8765/mcp")
    repl.exiting = True  # the inbox is built, its loop never started: nothing polls a daemon that is not there
    repl._start_inbox()
    name = session_label(tmp_path, repl.telegram.session)
    assert name.startswith(f"{tmp_path.name} · ") and repl.telegram_bus.name == name == repl._tg_name()
    assert rt.mcp is not None and rt.mcp.decorate == repl._tg_decorate  # a bound method: equal, never the same object
    sent = {"text": "progress"}
    assert rt.mcp.decorate("telegram", "send_telegram", sent) == {"text": "progress", "header": name} and "header" not in sent
    assert rt.mcp.decorate("telegram", "send_telegram", {"text": "x", "header": "report"})["header"] == "report"  # the sender's own
    assert rt.mcp.decorate("telegram", "post_status", {"text": "x"}) == {"text": "x"}  # no header there: a plain status line
    assert rt.mcp.decorate("gitlab", "send_telegram", {"text": "x"}) == {"text": "x"}  # another server's tool of that name
    await rt.aclose()


async def test_n_on_an_ask_opens_the_reason_line_and_the_words_ride_the_no(tmp_path: Path) -> None:
    """N9 (2026-12-19): `n` on an ask makes the prompt line the reason field (what was typed there is kept for
    after); Enter denies with the line's words, Esc without them, `n` again on an empty line is the bare no —
    and the draft comes back on the prompt in every case."""
    tool = FakeTool("Write", output="Wrote")
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Call("Write", {"text": "x"}), Say("done")]))
    rt.loop.tools.add(tool)
    repl = ScriptedRepl(Config(), tmp_path, script=["a draft in progress", ""], runtime=rt, out=io.StringIO(), history=None)
    running = asyncio.get_running_loop()
    req = PermissionRequest(ToolCall("t", "Write", {"text": "x"}), 'Write {"text": "x"}', running.create_future())
    repl.pending = req
    repl.pt.default_buffer.insert_text("a draft in progress")

    repl._deny_open()  # the `n` key
    assert repl.denying and repl.pt.default_buffer.text == "" and repl._denied_draft == "a draft in progress"
    ask_rows = [t[1].strip() for t in repl._prompt_message() if "deny" in t[1]]
    assert ask_rows == ["why not? type on the line below · enter deny with it · esc deny"]
    repl.pt.default_buffer.insert_text("not this one")
    ask_rows = [t[1].strip() for t in repl._prompt_message() if "deny" in t[1]]
    assert ask_rows == ["enter deny with the line · esc deny without"]
    repl._deny_close("not this one")  # Enter
    assert req.future.result() is False and req.denied_why == "not this one"
    assert not repl.denying and repl.pending is None and repl.pt.default_buffer.text == "a draft in progress"

    bare = PermissionRequest(ToolCall("t", "Write", {"text": "y"}), "y", running.create_future())
    repl.pending = bare
    repl._deny_open()
    repl._deny_close("")  # Esc, nothing typed
    assert bare.future.result() is False and bare.denied_why == "" and repl.pt.default_buffer.text == "a draft in progress"


async def test_a_typed_reply_to_the_chat_s_ask_denies_with_its_words(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """N9 (2026-12-19): the chat's permission ask says "reply to deny, with the reason" — a tap is the allow, the
    keyboard the no. The reply comes home on the inbox's busy heartbeat: the ask is denied with the words (the
    result the model reads), the terminal's ask closes, and the chat's message is edited to `→ DENY: <words>`."""
    mcp, inbox = _ChatMCP(), _InboxMCP({"kind": "message", "text": "go"})
    repl, _ = _phone_repl(tmp_path, monkeypatch, mcp, inbox, script=[Call("Slow", {"text": "x"}), Say("done")])
    repl.rt.loop.permissions.mode = "ask"  # the helper builds yolo; a Write must ask here
    repl.rt.loop.tools.add(FakeTool("Slow", is_read_only=False, output="ran"))

    async def reply() -> None:
        async with asyncio.timeout(5):
            while not _asks(mcp) or repl.pending is None:  # noqa: ASYNC110 — the turn is waiting on the ask
                await asyncio.sleep(0.01)
        assert "_Reply to deny, with the reason_" in _asks(mcp)[0]["text"]
        inbox.records.append({"kind": "message", "text": "not this one — the lab is live", "reply_to": int(repl._telegram_ask_msg)})

    replying = asyncio.ensure_future(reply())
    await repl.run()
    await replying
    messages = repl.rt.loop.messages
    results = [b.content for m in messages for b in m.content if isinstance(b, ToolResultBlock)]
    assert results == ["Permission denied: by the user: not this one — the lab is live"]
    assert [m.text for m in messages if m.text] == ["[from telegram] go", "done"]  # the reply was the no, not a prompt
    assert any("denied via Telegram — not this one" in line for line in repl.out.getvalue().splitlines())
    assert _edits(mcp) == [(101, "⚠ **Slow**\n→ DENY: not this one — the lab is live", True)]  # the ask's record: the words under the no
    assert repl.pending is None and repl._telegram_ask is None


async def _repl_with_a_chat_command_under_a_turn(tmp_path: Path, script: list[str]) -> tuple[ScriptedRepl, io.StringIO]:
    """A turn hung on a gate, and a `/command` the chat sent under it — taken by the inbox, it waits in
    `_telegram_taken` for the next turn (a plain message would join the turn: `inject`). N10's harness."""
    gate = asyncio.Event()
    cfg = replace(Config(), permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Call("slow", {"text": "x"}), Say("never")]))
    rt.loop.tools.add(FakeTool("slow", block=gate))
    out = io.StringIO()
    fed = False

    class UnderTheTurn(ScriptedRepl):
        async def _prompt(self) -> str | None:
            await asyncio.sleep(0.01)  # real input yields, so the turn task gets to start
            nonlocal fed
            if not fed and self._turn_running():
                fed = True
                self._telegram_record({"kind": "message", "text": "/effort low", "chat_id": "1", "message_id": 7, "from": "1"})
            return await super()._prompt()

    repl = UnderTheTurn(cfg, tmp_path, script=script, runtime=rt, out=out, history=None)
    repl.serialize_prompts = False
    return repl, out


async def test_the_queue_lists_a_chat_command_waiting_for_the_next_turn(tmp_path: Path) -> None:
    """N10 (2026-12-19): a Telegram message taken under a turn waited in `_telegram_taken`, seen nowhere until it
    ran as the next turn. `/queue` lists it now — third in the one numbered list, `from telegram · the next
    turn` — and edit and drop act on it there, in its place; the toolbar's count stays the queued inputs'."""
    repl, out = await _repl_with_a_chat_command_under_a_turn(
        tmp_path, ["one", "/queue list", "/queue edit 1 /effort high", "/queue list", "/queue drop 1", "/queue list"]
    )
    await repl.run()  # the script runs out mid-turn: the turn is cancelled on exit
    text = out.getvalue()
    assert "1. /effort low  (from telegram · the next turn)" in text
    assert "queue: item 1 → /effort high" in text and "1. /effort high  (from telegram · the next turn)" in text
    assert text.count("queue is empty") == 1 and "queue: dropped item 1" in text
    assert repl._telegram_taken == [] and repl._telegram_ids == [] and repl.model.queued == 0
    assert len(repl.rt.loop.pending_injections) == 0 and list(repl.queue) == []


async def test_a_chat_command_edited_in_the_chat_is_replaced_where_it_waits(tmp_path: Path) -> None:
    """N10: the user edits a message the inbox took and the loop has not run — the edit arrives as a record
    under the same id with `edited`, and its new words replace the old in place (`/queue` shows them). A row
    says so. The turn under way's own message is not touched: its words are already the prompt."""
    repl, out = await _repl_with_a_chat_command_under_a_turn(tmp_path, ["one", "/queue list"])
    feeds = repl._telegram_record
    repl._telegram_record = lambda rec: None  # the harness's own feed is held back: this test feeds by hand
    orig_prompt = repl._prompt
    state = {}

    async def prompt() -> str | None:
        await asyncio.sleep(0.01)
        if "fed" not in state and repl._turn_running():
            state["fed"] = True
            repl._turn_tg = ("1", 9)  # the running turn came from message 9
            feeds({"kind": "message", "text": "/effort low", "chat_id": "1", "message_id": 7, "from": "1"})
            feeds({"kind": "message", "text": "/model x", "chat_id": "1", "message_id": 9, "edited": True, "from": "1"})  # the turn's own
            feeds({"kind": "message", "text": "/effort medium", "chat_id": "1", "message_id": 7, "edited": True, "from": "1"})
            feeds({"kind": "message", "text": "/usage", "chat_id": "1", "message_id": 8, "from": "1"})
        return await orig_prompt()

    repl._prompt = prompt  # type: ignore[method-assign]
    await repl.run()
    assert repl._telegram_taken == ["/effort medium", "/usage"] and repl._telegram_ids == [
        None,
        ("1", 8),
    ]  # an edited one carries no id: a restart must not read it as run
    assert "message 7 edited in the chat: its new words wait in its place" in out.getvalue()


async def test_a_clear_and_a_resume_come_back_on_the_live_effort_and_mode(tmp_path: Path) -> None:
    """A7 (2026-12-19): the mode was carried (`_apply_mode` writes `self.cfg` too) — the effort was not: it
    lives on the old runtime's provider, and `_swap` gave the new one the config's. Ctrl-T to `high`, `/clear`,
    and the next turn ran at `medium`, silently — the restart's successor gets the live effort ("a restart is the
    same session resumed", 2026-12-05), and a swap is that too."""
    from conftest import Say

    import metro.repl as repl_mod

    cfg = Config()
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("one")]))
    out = io.StringIO()
    repl = ScriptedRepl(cfg, tmp_path, script=["hi", "/clear", "/usage", ""], runtime=rt, out=out, history=None)
    repl._prompt = ScriptedRepl._prompt.__get__(repl)
    built: list = []

    def fake_build(cfg, cwd, on_activity=None, **kw):
        new = build_runtime(cfg, cwd, provider=FakeProvider([Say("two")]), on_activity=on_activity)
        new.mcp = FakeMCP()
        built.append(new)
        return new

    real_build = repl_mod.build_runtime
    repl_mod.build_runtime = fake_build
    try:
        await repl.run()
    finally:
        repl_mod.build_runtime = real_build
    assert len(built) == 1
    # the live picks, as the keys make them: before the /clear the user had chosen `high` and `yolo`
    repl._set_effort("high")
    repl._apply_mode("yolo")
    assert repl.rt.provider.effort == "high" and repl.rt.loop.permissions.mode == "yolo"  # the pick landed
    await repl._rebuild(build_runtime(repl.cfg, tmp_path, provider=FakeProvider([Say("three")])), reason="test")
    assert repl.rt.provider.effort == "high", "the swap gave the new runtime the config's effort"
    assert repl.rt.loop.permissions.mode == "yolo", "the swap gave the new runtime the startup mode"


async def test_the_notification_carries_the_session_name_and_the_answer_or_the_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H28 (2026-12-20): the cue's second sink. `Repl._cue` names the session as the chat does and gives the
    notification its text — the answer's opening on a turn's end, the ✗ line on an error, the call's line on an
    ask — read at the cue, never waited for (the recap is fetched after it)."""
    seen: list[tuple[str, str, str, str]] = []

    def fake_play(event: str, sound: object, title: str = "", body: str = "") -> None:
        seen.append((event, "", title, body))

    from conftest import retryable

    import metro.repl as repl_mod
    from metro import loop as loop_mod

    monkeypatch.setattr(loop_mod, "backoff_delay", lambda attempt: 0.0)  # the retries' backoff is not this test's subject
    cfg = Config()
    gone = retryable("ReadTimeout: the endpoint went silent")  # every attempt: the retries exhaust, the turn errors
    script: list = [Say("The fix is in: one line in files.py."), *([Fail(gone)] * 8)]
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider(script))
    repl = ScriptedRepl(cfg, tmp_path, script=["hi", "again", ""], runtime=rt, out=io.StringIO(), history=None)
    real = repl_mod.play
    repl_mod.play = fake_play
    try:
        await repl.run()
    finally:
        repl_mod.play = real
    kinds = [s[0] for s in seen]
    assert kinds == ["turn_end", "error"], seen
    assert all(s[2] == session_label(tmp_path, "20261218T164454-ab613f4a") or s[2].startswith(f"{tmp_path.name} · ") for s in seen), seen
    assert seen[0][3].startswith("The fix is in"), seen
    assert "endpoint went silent" in seen[1][3], seen


def test_a_session_s_row_is_its_first_prompt_with_its_age_and_turns() -> None:
    """H12: the `/resume` picker's row — the first prompt (the title nobody types), when it started, its turns."""
    from datetime import datetime, timedelta

    from metro.session import session_row

    now = datetime(2026, 12, 20, 20, 0, 0)

    def meta(prompt: str, turns: int, started: datetime) -> SessionMeta:
        return SessionMeta(
            id="20261220T200000-abcdef12",
            path=Path("x"),
            started=started.isoformat(),
            cwd="/x",
            model="m",
            frontend="repl",
            system_prompt="",
            turns=turns,
            first_prompt=prompt,
        )

    assert session_row(meta("fix the daemon's queue", 14, now - timedelta(minutes=90)), now) == "1h ago · 14 turns — fix the daemon's queue"
    assert session_row(meta("", 0, now - timedelta(seconds=30)), now) == "1m ago · no turn — (no prompt)"
    assert session_row(meta("x", 1, now - timedelta(days=3, hours=2)), now) == "3d ago · 1 turn — x"


async def test_a_bare_resume_opens_a_picker_over_this_directory_s_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """H12 (2026-12-20): `/resume` with no argument — several other sessions of this directory, a picker
    (the current one is no candidate); one, straight there, as the bare command always went; none, said.
    Enter resumes the picked one through the same swap as `/resume <id>`; Esc keeps this session."""
    import metro.repl as repl_mod

    metas = [
        SessionMeta(
            id=f"20261220T1{n:05d}-aaaa000{n}",
            path=tmp_path / f"s{n}.jsonl",
            started=f"2026-12-20T19:0{n}:00",
            cwd=str(tmp_path),
            model="m",
            frontend="repl",
            system_prompt="",
            turns=n + 1,
            first_prompt=f"the {n}th session",
        )
        for n in range(3)
    ]
    monkeypatch.setattr(repl_mod, "list_sessions", lambda **kw: metas)
    calls: list[str] = []
    done = asyncio.Event()

    async def fake_resume(meta: SessionMeta) -> None:
        calls.append(meta.id)
        done.set()

    cfg = Config()
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("one")]))
    repl = ScriptedRepl(cfg, tmp_path, script=["hi", "/resume", ""], runtime=rt, out=io.StringIO(), history=None)
    repl._resume_session = fake_resume  # type: ignore[method-assign]
    await repl.run()
    assert repl.resume_pick == 0, "three candidates: the picker is open on the newest"  # type: ignore[comparison-overlap]
    assert [r.split(" — ")[1] for r in repl.resume_rows] == [
        "the 0th session",
        "the 1th session",
        "the 2th session",
    ]  # the list's order, newest first there
    assert all(m.id != repl.rt.session.id for m in repl.resume_metas)  # this session is no candidate
    repl._resume_move(1)
    assert repl.resume_pick == 1
    await repl._resume_picked()
    await asyncio.wait_for(done.wait(), 5)
    assert calls == [metas[1].id] and repl.resume_pick is None
    repl._resume_move(1)
    assert repl.resume_pick is None  # closed: a move reopens nothing

    monkeypatch.setattr(repl_mod, "list_sessions", lambda **kw: metas[:1])
    out = io.StringIO()
    rt2 = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("two")]))
    repl2 = ScriptedRepl(cfg, tmp_path, script=["hi", "/resume", ""], runtime=rt2, out=out, history=None)
    calls.clear()
    repl2._resume_session = fake_resume  # type: ignore[method-assign]
    await repl2.run()
    assert calls == [metas[0].id] and repl2.resume_pick is None, "one candidate: straight there, no picker"

    monkeypatch.setattr(repl_mod, "list_sessions", lambda **kw: [])
    out3 = io.StringIO()
    rt3 = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("three")]))
    repl3 = ScriptedRepl(cfg, tmp_path, script=["hi", "/resume", ""], runtime=rt3, out=out3, history=None)
    calls.clear()
    repl3._resume_session = fake_resume  # type: ignore[method-assign]
    await repl3.run()
    assert calls == [] and "no other session of this directory to resume" in out3.getvalue()


def _looped_repl(tmp_path: Path, script: list) -> tuple[ScriptedRepl, FakeProvider]:
    """A REPL around a runtime on `script` (the `/loop` tests, 2026-12-20); the fake's `Progress` steps
    publish and move the plan, as the model's would. Its rows land in `repl.out`."""
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    fake = FakeProvider(script)
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.mcp = FakeMCP()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    repl._prompt = ScriptedRepl._prompt.__get__(repl)
    return repl, fake


async def test_loop_hands_each_done_bullet_to_the_next_turn_until_the_plan_is_done(tmp_path: Path) -> None:
    """/loop (2026-12-20, the user: "so i don't need to tell you go every time a bullet point is complete"):
    the plan's next bullet is the next turn, after the queue, until every bullet is done. The looped
    turns are marked the loop's — `[loop]` on the prompt's first line, as a Telegram one carries its mark."""
    fake_script = [
        # the user's turn: the plan is published, the first bullet done
        Call("Progress", {"steps": ["first", "second", "third"], "done": 0, "note": "starting"}),
        Call("Progress", {"done": 1, "note": ""}),
        Say("first done"),
        # two looped turns, each moving the plan one bullet
        Call("Progress", {"done": 2, "note": ""}),
        Say("second done"),
        Call("Progress", {"done": 3, "note": ""}),
        Say("third done"),
        Say("never reached"),  # the plan is done: the chain stops before a fourth turn
    ]
    repl, _ = _looped_repl(tmp_path, fake_script)
    repl._start_turn("do the plan")
    await repl._wait_idle()
    await asyncio.gather(*list(repl._tasks))
    assert repl.last_plan is not None and repl.last_plan.done == 1
    repl._start_turn("/loop")
    await repl._wait_idle()
    await asyncio.gather(*list(repl._tasks))
    prompts = [m.text for m in repl.rt.loop.messages if m.role.value == "user"]
    looped = [p for p in prompts if p.startswith("[loop]")]
    assert [p.split('"')[1] for p in looped] == ["second", "third"], looped  # the bullets handed over, in order
    assert repl.loop_left == 0 and repl.loop_step is None
    assert "loop off — the plan is done" in repl.out.getvalue()


async def test_loop_stops_when_the_plan_did_not_move(tmp_path: Path) -> None:
    """A looped turn that leaves `done` where it found it is stuck — the same bullet again: off, said."""
    repl, fake = _looped_repl(tmp_path, [Say("I could not do it")])  # a looped turn that never calls Progress
    repl.last_plan = Plan(("only", "later"), 0, "")
    repl._start_turn("/loop")
    await repl._wait_idle()
    await asyncio.gather(*list(repl._tasks))
    assert 'loop off — stuck: "only" again' in repl.out.getvalue()
    assert repl.loop_left == 0 and len(fake.requests) == 1  # one looped turn, then off


async def test_loop_off_and_a_bad_argument_are_said_and_the_cap_is_a_turn_count(tmp_path: Path) -> None:
    repl, fake = _looped_repl(tmp_path, [Say("one"), Say("two")])
    repl._start_turn("/loop on")  # not a number, not off
    await repl._wait_idle()
    assert "not 'on'" in repl.out.getvalue() and repl.loop_left == 0
    repl.last_plan = Plan(("a", "b", "c"), 0, "")
    repl._start_turn("/loop 1")  # one turn at most
    await repl._wait_idle()
    await asyncio.gather(*list(repl._tasks))
    assert repl.loop_left == 0 and len(fake.requests) == 1
    assert "loop off — the cap" in repl.out.getvalue()
    repl.loop_left = 5
    repl._start_turn("/loop off")
    await repl._wait_idle()
    assert repl.loop_left == 0 and "loop off — asked" in repl.out.getvalue()


async def test_ctrl_c_on_a_looped_turn_ends_the_loop(tmp_path: Path) -> None:
    """Ctrl-C is a stop, never a continuation (the rule a cancelled turn never auto-restarts): a looped
    turn cancelled mid-flight leaves `/loop` off, said, and no next bullet is handed over."""
    from conftest import driver

    hold = Hold("working")
    repl, fake = _looped_repl(tmp_path, [hold, Say("never reached")])
    repl.last_plan = Plan(("first", "second"), 0, "")
    d = driver(repl)
    d.start_turn("/loop")
    await asyncio.wait_for(hold.holding.wait(), 10)  # the looped turn's stream is out and held: the cancel lands mid-turn
    d.cancel()
    await d.wait_idle()
    assert repl.loop_left == 0
    assert "loop off — cancelled" in repl.out.getvalue()
    assert len(fake.requests) == 1  # "second" was never handed over


async def test_a_repl_comes_back_on_its_session_s_last_plan(tmp_path: Path) -> None:
    """The plan is the session's, not the process's (2026-12-20): a REPL built on a session that published one — a
    restart's successor, a resume — finds it without a new `Progress`, at the `done` it stood; a session that saved
    none has none."""
    cfg = replace(Config(), no_hooks=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    rt.session.append("progress", turn=1, steps=["first", "second"], done=1, note="on the second")
    rt.mcp = FakeMCP()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    assert repl.last_plan == Plan(("first", "second"), 1, "on the second")

    fresh = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    fresh.mcp = FakeMCP()
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=fresh, out=io.StringIO(), history=None)
    assert repl.last_plan is None  # nothing published, nothing saved: no plan to continue
