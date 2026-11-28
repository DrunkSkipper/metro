"""REPL: slash parsing, banner, a scripted session with an injected runtime, Ctrl-C-free flows."""

from __future__ import annotations

import asyncio
import io
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import Call, FakeProvider, FakeTool, Say
from prompt_toolkit import PromptSession

from metro.app import build_runtime
from metro.config import Config
from metro.repl import Repl, parse_slash
from metro.types import Message, Role, TextBlock, Usage, user_message


def test_parse_slash() -> None:
    assert parse_slash("hello") is None
    assert parse_slash("/unknown x") is None
    c = parse_slash("/model glm-5.3-flash")
    assert c is not None and c.name == "model" and c.args == "glm-5.3-flash"
    c = parse_slash("/retry\nmore")
    assert c is not None and c.args == "more"
    assert parse_slash("/compact") is not None


class ScriptedRepl(Repl):
    def __init__(self, *args, script: list[str], **kw) -> None:
        super().__init__(*args, **kw)
        self._script = list(script)
        self.serialize_prompts = True
        self.prompts = 0

    async def _prompt(self) -> str | None:
        self.prompts += 1
        if not self._script:
            import metro.repl as repl_mod

            raise repl_mod._ExitSignal
        return self._script.pop(0)


async def test_repl_session(tmp_path: Path) -> None:
    tool = FakeTool("write_file", output="Wrote x")
    fake = FakeProvider(
        [
            Call("write_file", {"path": "x.txt", "content": "x"}),
            Say("done"),
            Call("write_file", {"path": "x.txt", "content": "x"}),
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
    assert "metro 0.1.0" in text and "/help" in text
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
        def load(self, name: str, args: str) -> str | None:
            return f"SKILL BODY {name} {args}" if name == "x" else None

        def __len__(self) -> int:
            return 1

    rt.skills = Reg()  # type: ignore[assignment]
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["/x 42"], runtime=rt, out=out, history=None)
    await repl.run()
    assert "skill ran" in out.getvalue()
    assert fake.requests[0]["messages"][0].text.startswith("SKILL BODY x 42")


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


_ = pytest


class FakeMCP:
    """Stands in for MCPManager: counts connects, registers one tool, records closes."""

    def __init__(self) -> None:
        self.connected = False
        self.connects = 0
        self.closes = 0
        self.status: dict = {}

    async def connect_all(self):
        self.connected = True
        self.connects += 1
        return []

    async def aclose(self) -> None:
        self.closes += 1
        self.connected = False

    def summary(self) -> list[str]:
        return ["fake: ok · 0 tool(s)"]


def test_help_lists_every_command() -> None:
    from metro.repl import COMMANDS, help_text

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
    from conftest import Say

    first = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one")]))
    out = io.StringIO()
    repl = ScriptedRepl(Config(), tmp_path, script=["hi", ""], runtime=first, out=out, history=None)
    await repl.run()
    old_mcp = FakeMCP()
    repl.rt.mcp = old_mcp
    repl.model.tokens_out = 999
    repl.model.cost_usd = 5.0
    repl.model.ctx_used = 12345
    repl.last_prompt = "hi"
    second = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("two")]))
    second.mcp = FakeMCP()
    second.loop.messages = list(first.loop.messages)
    await repl._rebuild(second)
    assert old_mcp.closes == 1 and second.mcp.connects == 1
    assert repl.model.tokens_out == 0 and repl.model.cost_usd == 0.0 and repl.last_prompt is None


async def test_compact_is_cancel_safe_and_refreshes_ctx(tmp_path: Path) -> None:
    from conftest import Say

    fake = FakeProvider([Say("x")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    out = io.StringIO()
    repl = ScriptedRepl(
        Config(), tmp_path, script=["/compact", ""], runtime=rt, out=out, history=None
    )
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


async def test_permission_ask_is_answered_at_the_live_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt stays up during the turn; a pending ask is resolved by the y/n/a keys."""
    from conftest import Call

    tool = FakeTool("write_file", output="Wrote")
    fake = FakeProvider([Call("write_file", {"text": "x"}), Say("done")])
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
        repl._answer("y")

    async def run() -> int:
        task = asyncio.create_task(answerer())
        try:
            return await repl.run()
        finally:
            task.cancel()

    assert await run() == 0
    assert seen == ["write_file"] and tool.calls == [{"text": "x"}]
    text = out.getvalue()
    assert "Allow? [y]es [n]o [a]lways" in text and "no terminal to ask" not in text
    assert "done" in text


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
    repl.queue.put_nowait("two")  # Enter while the turn runs
    gate.set()
    await repl._wait_idle()
    assert "first" in out.getvalue() and "second" in out.getvalue() and rt.loop.turn == 2


async def test_closed_terminal_at_the_prompt_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EOF/Ctrl-D on the main prompt exits the REPL instead of a traceback."""
    from metro.repl import _ExitSignal

    async def boom(self: object) -> str:
        raise EOFError

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(PromptSession, "prompt_async", boom)
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("x")]))
    repl = ScriptedRepl(
        Config(), tmp_path, script=["unused"], runtime=rt, out=io.StringIO(), history=None
    )
    with pytest.raises(_ExitSignal):
        await Repl._prompt(repl)  # the scripted subclass overrides _prompt
