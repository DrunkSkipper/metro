"""REPL: slash parsing, banner, a scripted session with an injected runtime, Ctrl-C-free flows."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from conftest import Call, FakeProvider, FakeTool, Say

from metro.app import build_runtime
from metro.config import Config
from metro.repl import Repl, parse_slash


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
