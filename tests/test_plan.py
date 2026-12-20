"""Plan mode (2026-12-08): a fifth permission mode, read-only with a way out — the model presents a plan with
`ExitPlanMode`, and the user's `Go ahead` ends the mode and returns to the one it was entered from."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import Call, FakeProvider, FakeTool, Say, collect, make_loop
from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.app import build_runtime
from metro.config import Config
from metro.permissions import PLAN_NOTE, PermissionPolicy
from metro.theme import MONOKAI
from metro.tools import ToolContext
from metro.tools.files import ReadFile
from metro.tools.plan import APPROVE, SENTENCE, ExitPlanMode
from metro.types import ModeChanged, QuestionSpec, ToolCall
from metro.widgets import question_box


def test_plan_mode_refuses_every_change_and_says_the_way_out(tmp_path: Path) -> None:
    """Read-only with a way out: a read runs, a change is refused — and the refusal names the way out, as a
    refusal in read-only mode does not."""
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    p = PermissionPolicy(mode="plan")
    assert p.decide(ToolCall("c", "Read", {"path": "x"}), ReadFile(), ctx).source == "plan"  # type: ignore[union-attr]
    denied = p.decide(ToolCall("c", "Bash", {"command": "make test"}), FakeTool("Bash"), ctx)
    assert type(denied).__name__ == "Deny" and denied.reason == PLAN_NOTE  # type: ignore[attr-defined]


def test_entering_plan_remembers_where_it_came_from() -> None:
    """The mode is set like an attribute everywhere (the cycle, `/mode`, a config): entering plan remembers the
    mode, an approval returns to it, leaving any other way forgets it."""
    p = PermissionPolicy(mode="auto")
    p.mode = "plan"
    assert p.mode == "plan" and p.plan_from == "auto"
    p.mode = "plan"  # entered again while in it: nothing forgotten
    assert p.plan_from == "auto"
    p.mode = p.plan_from  # what the loop does on an approval
    assert p.mode == "auto" and p.plan_from == ""


def test_the_tool_asks_with_the_plan_as_the_context() -> None:
    """`Go ahead` is the recommended option: the loop reads an approval off that, never off a name. The plan is the
    `context` — the one field every front-end renders as markdown — and the sentence a sentence (2026-12-20)."""
    tool = ExitPlanMode()
    spec = tool.question({"plan": "1. do x\n2. check y"})
    assert isinstance(spec, QuestionSpec) and spec.context == "1. do x\n2. check y" and spec.question == SENTENCE
    assert [o.label for o in spec.options] == [APPROVE, "Revise"] and spec.default == APPROVE
    assert tool.question({"plan": "  "}) is None and tool.question({}) is None


def test_the_plan_s_markdown_is_drawn_by_the_question_s_own_box() -> None:
    """Through the box every question uses: `**bold**` a style and the backticks gone, the sentence whole above the
    two options (the user, 2026-12-20: "plan's markdown is not rendered - should use one class for all such tasks -
    questions, plan, etc." — in the sentence it was plain text by contract)."""
    spec = ExitPlanMode().question({"plan": "1. **Change** `repl.py`\n2. Check: `make check`"})
    box = question_box(spec, 0, 0, "dim-style", width=64, fg="fg-style", color="truecolor", theme=MONOKAI)
    text = fragment_list_to_text(box)
    assert "**" not in text and "`" not in text and "Change repl.py" in " ".join(text.split())
    assert ("bold", "Change") in box  # the markdown's bold is a style, not asterisks on show
    assert (f"{MONOKAI.code} bg:{MONOKAI.prompt_bg}", "repl.py") in box  # inline code on its ground, as the transcript draws it
    assert "Go ahead with this plan?" in text and "1 · Go ahead" in text and "2 · Revise" in text


@pytest.mark.parametrize(("reply", "approved"), [(APPROVE, True), ("Revise", False)])
async def test_an_approved_plan_ends_plan_mode_and_the_next_step_s_work_runs(tmp_path: Path, reply: str, approved: bool) -> None:
    """Through the loop — a step that asks carries nothing else, as every question's step: `Go ahead` ends plan
    mode (a `ModeChanged` to the frontends, back in the mode it was entered from) and the next step's change runs;
    `Revise` keeps plan mode, and the change is refused with the way out."""
    edit = FakeTool("edit")
    policy = PermissionPolicy(mode="ask")
    policy.mode = "plan"
    loop = make_loop(
        FakeProvider([Call("ExitPlanMode", {"plan": "1. change a\n2. check"}), Call("edit", {"text": "x"}), Say("done")]),
        tmp_path,
        tools=[ExitPlanMode(), edit],
        permissions=policy,
    )
    events = await collect(loop, "make it so", reply=reply)
    (asked,) = loop.messages[2].tool_results()
    (work,) = loop.messages[4].tool_results()
    assert asked.content == reply and asked.summary == f"→ {reply}"
    if approved:
        assert [e.mode for e in events if isinstance(e, ModeChanged)] == ["ask"] and policy.mode == "ask" and policy.plan_from == ""
        assert edit.calls == [{"text": "x"}] and not work.is_error
    else:
        assert not any(isinstance(e, ModeChanged) for e in events) and policy.mode == "plan"
        assert edit.calls == [] and work.is_error and PLAN_NOTE in work.content


async def test_plan_command_enters_and_leaves_and_shift_tab_returns(tmp_path: Path) -> None:
    """`/plan` enters (the policy's, the config's, the status line's mode), says so in the footer; `/plan` again
    or Shift+Tab goes back to the mode it was entered from."""
    from conftest import ScriptedRepl

    cfg = replace(Config(), no_hooks=True, no_mcp=True, permission_mode="yolo")
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
    repl = ScriptedRepl(cfg, tmp_path, script=[], runtime=rt, out=io.StringIO(), history=None)
    try:
        assert await repl._cmd_plan("") is False
        assert repl.model.mode == "plan" and repl.cfg.permission_mode == "plan"
        assert rt.loop.permissions.mode == "plan" and rt.loop.permissions.plan_from == "yolo"
        assert "plan mode" in fragment_list_to_text(repl._footer()) and "plan mode" in repl.out.getvalue()
        repl._cycle_permission_mode()  # Shift+Tab: back to where it was entered from
        assert repl.model.mode == "yolo" and rt.loop.permissions.plan_from == ""
        await repl._cmd_plan("")
        assert await repl._cmd_plan("") is False and repl.model.mode == "yolo" and "plan mode off" in repl.out.getvalue()
    finally:
        await rt.aclose("exit")
