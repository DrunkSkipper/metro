"""The Progress tool: the plan replaces, `done` and `note` move, the model's text is made plain here once, and a
published plan is the loop's record and event — the block's row and the chat's status line read it (`test_repl`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import Call, FakeProvider, Say, collect, make_loop

from metro.session import read_records
from metro.status import StatusModel
from metro.tools import ToolContext
from metro.tools.progress import Progress
from metro.types import Plan, ProgressUpdate


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(root=tmp_path, write_roots=[tmp_path])


async def test_the_plan_replaces_and_done_and_note_move(ctx: ToolContext) -> None:
    """`steps` replaces the plan (and starts it at 0), `done` and `note` move on the one there; a note alone keeps
    the plan. What the model wrote is made plain — one line, no control characters — before any front-end or
    the record sees it."""
    tool = Progress()
    out = await tool.run({"steps": ["Read the router", "  Fix  the\u001b[31m bug "], "done": 1, "note": "reading"}, ctx)
    assert out.plan == Plan(("Read the router", "Fix the[31m bug"), 1, "reading") and not out.is_error
    assert out.content == "shown: 1/2 reading" and out.summary == "shown"  # the model is told what the user sees
    out = await tool.run({"note": "tracing\u001b the call"}, ctx)  # a note alone: the plan stays
    assert out.plan == Plan(("Read the router", "Fix the[31m bug"), 1, "tracing the call")
    out = await tool.run({"done": 9}, ctx)  # clamped to the plan's length: the last step, the note still said
    assert out.plan.done == 2 and out.plan.line() == "2/2 tracing the call"
    out = await tool.run({"steps": ["One"], "note": "x"}, ctx)  # a new plan starts at its beginning
    assert out.plan == Plan(("One",), 0, "x")
    assert Plan(("a", "b"), 1).line() == "1/2 b" and Plan(note="only a note").line() == "only a note" and Plan().line() == ""


async def test_what_makes_no_plan_is_an_error_and_nothing_changes(ctx: ToolContext) -> None:
    tool = Progress()
    await tool.run({"steps": ["a", "b"], "done": 1}, ctx)
    for bad in ({"steps": []}, {"steps": "a"}, {"steps": ["ok", 7]}, {"done": -1}, {"done": True}, {"note": 3}, {}):
        out = await tool.run(bad, ctx)
        assert out.is_error and out.plan is None, bad
    assert tool.current == Plan(("a", "b"), 1)  # nothing of the calls above moved it


async def test_a_published_plan_is_a_record_and_an_event(tmp_path: Path) -> None:
    """Through the loop: a `ProgressUpdate` to the frontends, a `progress` record with the plan — a new record type,
    nothing existing reshaped."""
    loop = make_loop(FakeProvider([Call("Progress", {"steps": ["a", "b"], "note": "on a"}), Say("done")]), tmp_path, tools=[Progress()])
    events = await collect(loop, "go")
    (update,) = [e for e in events if isinstance(e, ProgressUpdate)]
    assert update.plan == Plan(("a", "b"), 0, "on a")
    (record,) = [r for r in read_records(loop.session.path) if r["type"] == "progress"]
    assert (record["turn"], record["steps"], record["done"], record["note"]) == (1, ["a", "b"], 0, "on a")


def test_the_plan_is_one_row_of_the_status_and_goes_with_the_turn(tmp_path: Path) -> None:
    """Every front-end's model keeps the row while the turn runs; the turn's end takes it, as it takes the step's counts."""
    model = StatusModel(cwd=tmp_path)
    model.set_activity("thinking…")
    model.observe(ProgressUpdate(Plan(("a", "b"), 1, "on b")))
    assert model.plan == "1/2 on b"
    model.end_turn()
    assert model.plan == ""
