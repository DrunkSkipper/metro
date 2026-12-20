"""AgentLoop invariants with the scripted FakeProvider: pairing, denial, cancellation, retries."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from conftest import (
    Call,
    Calls,
    FailAfter,
    FakeProvider,
    FakeTool,
    Hold,
    Policy,
    Say,
    Stop,
    collect,
    make_loop,
    retryable,
)

from metro.loop import DegenerateOutput, PairingError, assert_pairing, before_loop, repeating_unit
from metro.provider import ProviderError
from metro.prune import INPUT_OMITTED, OMITTED
from metro.session import read_records
from metro.types import (
    Allow,
    Ask,
    Deny,
    LoopError,
    Message,
    MessageDone,
    PermissionDecided,
    PermissionRequest,
    RawBlock,
    RetryScheduled,
    Role,
    StopReason,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ToolCallFinished,
    ToolCallStarted,
    ToolResultBlock,
    ToolUseBlock,
    TurnFinished,
    TurnStep,
    Usage,
    UserInjected,
    block_to_dict,
    user_message,
)


def text_of(events: list) -> str:
    return "".join(e.text for e in events if isinstance(e, TextDelta))


def finished(events: list) -> TurnFinished:
    return [e for e in events if isinstance(e, TurnFinished)][-1]


async def test_text_only_turn(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Say("Hello")]), tmp_path)
    events = await collect(loop, "hi")
    assert text_of(events) == "Hello"
    f = finished(events)
    assert f.stop_reason is StopReason.END_TURN and f.api_turns == 1 and not f.cancelled
    assert [m.role for m in loop.messages] == [Role.USER, Role.ASSISTANT]
    assert loop.messages[0].text == "hi"
    types = [r["type"] for r in read_records(loop.session.path)]
    assert types == ["session_start", "turn_start", "message", "message", "turn_end"]
    assert loop.usage.total_input == 150  # message_start + final usage of one response


async def test_tool_round_trip_keeps_pairing(tmp_path: Path) -> None:
    tool = FakeTool("echo", output="pong")
    loop = make_loop(FakeProvider([Call("echo", {"text": "ping"}), Say("pong!")]), tmp_path, tools=[tool])
    events = await collect(loop, "hi")
    assert tool.calls == [{"text": "ping"}]
    assert [m.role for m in loop.messages] == [Role.USER, Role.ASSISTANT, Role.USER, Role.ASSISTANT]
    results = loop.messages[2].tool_results()
    assert len(results) == 1 and results[0].content == "pong" and not results[0].is_error
    assert_pairing(loop.messages)
    started = [e for e in events if isinstance(e, ToolCallStarted)]
    done = [e for e in events if isinstance(e, ToolCallFinished)]
    assert len(started) == 1 and started[0].preview == '{"text": "ping"}'
    assert len(done) == 1 and done[0].is_error is False
    # the provider saw the tool spec
    assert [t.name for t in loop.provider.requests[0]["tools"]] == ["echo"]
    rec = [r for r in read_records(loop.session.path) if r["type"] == "tool_result"]
    assert rec[0]["permission"] == "yolo" and rec[0]["is_error"] is False


async def test_multiple_tool_uses_in_one_user_message(tmp_path: Path) -> None:
    a, b = FakeTool("a", output="A"), FakeTool("b", output="B")
    loop = make_loop(
        FakeProvider([Calls(("a", {"text": "1"}), ("b", {"text": "2"})), Say("done")]),
        tmp_path,
        tools=[a, b],
    )
    await collect(loop, "hi")
    results = loop.messages[2].tool_results()
    assert [r.content for r in results] == ["A", "B"]
    assert [r.tool_use_id for r in results] == [u.id for u in loop.messages[1].tool_uses()]
    assert a.calls == [{"text": "1"}] and b.calls == [{"text": "2"}]


async def test_unknown_tool_and_invalid_args_are_errors_not_crashes(tmp_path: Path) -> None:
    good = FakeTool("good")
    loop = make_loop(
        FakeProvider([Calls(("nope", {}), ("good", {"wrong": 1})), Say("ok")]),
        tmp_path,
        tools=[good],
    )
    events = await collect(loop, "hi")
    results = loop.messages[2].tool_results()
    assert results[0].is_error and "unknown tool: nope" in results[0].content
    assert results[1].is_error and "missing required argument" in results[1].content
    assert good.calls == []
    assert finished(events).stop_reason is StopReason.END_TURN


async def test_tool_exception_becomes_error_result(tmp_path: Path) -> None:
    boom = FakeTool("boom", error=RuntimeError("exploded"))
    loop = make_loop(FakeProvider([Call("boom", {"text": "x"}), Say("ok")]), tmp_path, tools=[boom])
    events = await collect(loop, "hi")
    r = loop.messages[2].tool_results()[0]
    assert r.is_error and "RuntimeError: exploded" in r.content
    assert next(e for e in events if isinstance(e, ToolCallFinished)).is_error


class DenyAll(Policy):
    def decide(self, call, tool, ctx):
        return Deny("policy says no")


async def test_denied_tool_never_runs(tmp_path: Path) -> None:
    tool = FakeTool("Write")
    loop = make_loop(
        FakeProvider([Call("Write", {"text": "x"}), Say("ok")]),
        tmp_path,
        tools=[tool],
        permissions=DenyAll(),
    )
    events = await collect(loop, "hi")
    assert tool.calls == []
    r = loop.messages[2].tool_results()[0]
    assert r.is_error and "Permission denied: policy says no" in r.content
    decided = [e for e in events if isinstance(e, PermissionDecided)]
    assert decided and decided[0].allowed is False and decided[0].reason == "policy says no"


class AskAlways(Policy):
    def decide(self, call, tool, ctx):
        return Ask(f"{tool.name} preview")


async def test_permission_ask_resolved_by_frontend(tmp_path: Path) -> None:
    tool = FakeTool("Bash")
    loop = make_loop(
        FakeProvider([Call("Bash", {"text": "ls"}), Say("ok")]),
        tmp_path,
        tools=[tool],
        permissions=AskAlways(),
    )
    events = await collect(loop, "hi", answer=True)
    reqs = [e for e in events if isinstance(e, PermissionRequest)]
    assert len(reqs) == 1 and reqs[0].preview == "Bash preview" and reqs[0].future.done()
    assert tool.calls == [{"text": "ls"}]
    rec = next(r for r in read_records(loop.session.path) if r["type"] == "tool_result")
    assert rec["permission"] == "asked"


async def test_permission_ask_answered_no(tmp_path: Path) -> None:
    tool = FakeTool("Bash")
    loop = make_loop(
        FakeProvider([Call("Bash", {"text": "ls"}), Say("ok")]),
        tmp_path,
        tools=[tool],
        permissions=AskAlways(),
    )
    await collect(loop, "hi", answer=False)
    assert tool.calls == []
    assert "Permission denied" in loop.messages[2].tool_results()[0].content


async def test_max_tokens_tool_use_is_never_run(tmp_path: Path) -> None:
    tool = FakeTool("echo")
    loop = make_loop(
        FakeProvider([Stop(StopReason.MAX_TOKENS, tool=("echo", {"text": "partial"})), Say("retried")]),
        tmp_path,
        tools=[tool],
    )
    events = await collect(loop, "hi")
    assert tool.calls == []
    r = loop.messages[2].tool_results()[0]
    assert r.is_error and "truncated at max_tokens" in r.content
    assert finished(events).stop_reason is StopReason.END_TURN


async def test_two_consecutive_max_tokens_stop_the_turn(tmp_path: Path) -> None:
    tool = FakeTool("echo")
    loop = make_loop(
        FakeProvider(
            [
                Stop(StopReason.MAX_TOKENS, tool=("echo", {"text": "a"})),
                Stop(StopReason.MAX_TOKENS, tool=("echo", {"text": "b"})),
            ]
        ),
        tmp_path,
        tools=[tool],
    )
    events = await collect(loop, "hi")
    errs = [e for e in events if isinstance(e, LoopError)]
    assert errs and "max_tokens" in errs[0].message
    assert_pairing(loop.messages)


async def test_max_turns(tmp_path: Path) -> None:
    tool = FakeTool("echo")
    loop = make_loop(
        FakeProvider([Call("echo", {"text": "x"}) for _ in range(10)]),
        tmp_path,
        tools=[tool],
        max_turns=3,
    )
    events = await collect(loop, "hi")
    errs = [e for e in events if isinstance(e, LoopError)]
    assert errs and "max turns" in errs[0].message
    # the last assistant tool_use got interrupted results, so the transcript stays resumable
    assert_pairing(loop.messages)
    assert loop.messages[-1].role is Role.USER  # every tool_use was answered before stopping
    assert not loop.messages[-1].tool_results()[0].is_error


async def test_cancel_during_tool_closes_tool_uses(tmp_path: Path) -> None:
    gate = asyncio.Event()  # never set: the tool blocks until the cancel
    slow = FakeTool("slow", block=gate)
    loop = make_loop(FakeProvider([Call("slow", {"text": "x"}), Say("never")]), tmp_path, tools=[slow])

    async def run() -> list:
        return await collect(loop, "hi")

    task = asyncio.create_task(run())
    await asyncio.sleep(0.05)
    task.cancel()
    events = await task
    f = finished(events)
    assert f.cancelled and f.stop_reason is StopReason.UNKNOWN
    assert_pairing(loop.messages)
    r = loop.messages[-1].tool_results()[0]
    assert r.is_error and "cancelled" in r.content
    assert len(loop.messages) == 3  # no partial assistant message appended


async def test_retry_before_any_delta(tmp_path: Path, fast_sleep: list) -> None:
    from conftest import Fail

    loop = make_loop(FakeProvider([Fail(retryable("429")), Say("ok")]), tmp_path)
    events = await collect(loop, "hi")
    assert text_of(events) == "ok"
    sched = [e for e in events if isinstance(e, RetryScheduled)]
    assert len(sched) == 1 and sched[0].attempt == 1
    assert len(loop.provider.requests) == 2


async def test_a_retry_leaves_a_record(tmp_path: Path, fast_sleep: list) -> None:
    """Provider flakiness on the record (2026-12-12: `RetryScheduled` was a UI event alone — invisible to `metro
    stats` and to a dump): a `retry` record an attempt — which, after how long, why — beside the frontends' event."""
    from conftest import Fail

    from metro.session import dump, read_records

    loop = make_loop(FakeProvider([Fail(retryable("429")), Say("ok")]), tmp_path)
    events = await collect(loop, "hi")
    assert [e for e in events if isinstance(e, RetryScheduled)]  # the row, as before
    records = read_records(loop.session.path)
    retry = [r for r in records if r["type"] == "retry"]
    assert len(retry) == 1 and retry[0]["turn"] == 1 and retry[0]["attempt"] == 1 and retry[0]["delay_s"] > 0
    assert "429" in retry[0]["reason"]
    assert any(line.startswith("--- turn 1 · retry 1 in ") and "429" in line for line in dump(records).splitlines())


async def test_no_retry_after_deltas(tmp_path: Path, fast_sleep: list) -> None:
    from conftest import FailAfter

    loop = make_loop(FakeProvider([FailAfter("partial", retryable("stream died"))]), tmp_path)
    events = await collect(loop, "hi")
    assert text_of(events) == "partial"
    errs = [e for e in events if isinstance(e, LoopError)]
    assert errs and "stream died" in errs[0].message
    assert not [e for e in events if isinstance(e, RetryScheduled)]
    assert len(loop.provider.requests) == 1


async def test_a_failure_after_thinking_alone_is_retried(tmp_path: Path, fast_sleep: list) -> None:
    """Only text is on screen: thinking is buffered (the viewer's, a Ctrl-O away) and a call's input is
    not drawn until it is whole. So a retryable failure after thinking alone restarts the stream — nothing
    shown would be duplicated (the user, 2026-12-05: a turn stalled by the machine's sleep ended as
    `StreamInterrupted` with nothing on screen). After text, as before, it is not retried."""
    from conftest import FailAfter

    loop = make_loop(FakeProvider([FailAfter("", retryable("ReadTimeout: "), think="let me see…"), Say("ok")]), tmp_path)
    events = await collect(loop, "hi")
    assert text_of(events) == "ok"
    sched = [e for e in events if isinstance(e, RetryScheduled)]
    assert len(sched) == 1 and sched[0].attempt == 1 and len(loop.provider.requests) == 2
    assert not [e for e in events if isinstance(e, LoopError)]


async def test_non_retryable_error_surfaces(tmp_path: Path) -> None:
    from conftest import Fail

    loop = make_loop(FakeProvider([Fail(ProviderError("400 bad"))]), tmp_path)
    events = await collect(loop, "hi")
    assert next(e for e in events if isinstance(e, LoopError)).message == "400 bad"
    assert len(loop.provider.requests) == 1
    recorded = [r for r in read_records(loop.session.path) if r["type"] == "turn_error"]
    assert [(r["turn"], r["message"]) for r in recorded] == [(1, "400 bad")]  # the audit log says why


async def test_read_only_tools_run_concurrently(tmp_path: Path) -> None:
    a, b = FakeTool("a", is_read_only=True), FakeTool("b", is_read_only=True)
    started = {"a": asyncio.Event(), "b": asyncio.Event()}
    both: list[str] = []

    def handshake(name: str):  # each waits for the other to have started: run one after the other, one times out
        async def run() -> None:
            started[name].set()
            await asyncio.wait_for(started["b" if name == "a" else "a"].wait(), 2)
            both.append(name)

        return run()

    a.on_run, b.on_run = lambda: handshake("a"), lambda: handshake("b")
    loop = make_loop(
        FakeProvider([Calls(("a", {"text": "1"}), ("b", {"text": "2"})), Say("done")]),
        tmp_path,
        tools=[a, b],
    )
    await collect(loop, "hi")
    assert sorted(both) == ["a", "b"]


async def test_write_tools_run_sequentially(tmp_path: Path) -> None:
    order: list[str] = []

    async def mark(name: str) -> None:
        order.append(f"{name}:start")
        await asyncio.sleep(0.02)
        order.append(f"{name}:end")

    a, b = FakeTool("a", on_run=lambda: mark("a")), FakeTool("b", on_run=lambda: mark("b"))

    loop = make_loop(
        FakeProvider([Calls(("a", {"text": "1"}), ("b", {"text": "2"})), Say("done")]),
        tmp_path,
        tools=[a, b],
    )
    await collect(loop, "hi")
    assert order == ["a:start", "a:end", "b:start", "b:end"]


def test_assert_pairing_detects_violations() -> None:
    msgs = [
        user_message("hi"),
        Message(role=Role.ASSISTANT, content=[ToolUseBlock("t", "x", {})]),
    ]
    with pytest.raises(PairingError):
        assert_pairing(msgs)
    msgs.append(user_message(blocks=[ToolResultBlock("other", "x")]))
    with pytest.raises(PairingError):
        assert_pairing(msgs)
    msgs[-1] = user_message(blocks=[ToolResultBlock("t", "x")])
    assert_pairing(msgs)


async def test_a_second_turn_on_a_running_loop_is_refused_and_appends_nothing(tmp_path: Path) -> None:
    """One turn at a time. Until 2026-12-06 `run_turn` took a second caller on a running loop: the
    REPL's inbox ended the prompt with a Telegram message under a turn, and the prompt of the turn the
    branch started landed between the first turn's tool_use message and its results — both turns failed
    the pairing check, and so did every later turn of that session. The second call is a failed turn to
    its caller (a `LoopError`, a `TurnFinished`); nothing of it reaches the transcript."""
    block = asyncio.Event()
    tool = FakeTool("Slow", block=block, is_read_only=True)
    fake = FakeProvider([Call("Slow", {"text": "x"}), Say("done")])
    loop = make_loop(fake, tmp_path, tools=[tool])
    first = asyncio.ensure_future(collect(loop, "first"))
    async with asyncio.timeout(5):
        while not tool.calls:  # noqa: ASYNC110 — nothing to await but the tool's record
            await asyncio.sleep(0.01)
    events = [ev async for ev in loop.run_turn("second")]
    assert [type(e) for e in events] == [LoopError, TurnFinished] and "already running" in events[0].message
    assert loop.turn == 1 and loop.running and len(loop.messages) == 2  # the first turn's: nothing appended
    block.set()
    assert finished(await first).stop_reason is StopReason.END_TURN
    assert_pairing(loop.messages)
    assert [m.text for m in loop.messages if m.role is Role.USER and not m.tool_results()] == ["first"]
    assert len(fake.requests) == 2
    records = read_records(loop.session.path)
    types = [r["type"] for r in records]
    assert types.count("turn_start") == types.count("turn_end") == 1  # the record says one turn —
    assert [r["message"] for r in records if r["type"] == "turn_error"] == [events[0].message]  # — and why the second never was one


def test_allow_defaults() -> None:
    assert Allow().source == "rule"


async def test_pause_turn_with_tool_calls_runs_the_tools(tmp_path: Path) -> None:
    tool = FakeTool("echo")
    loop = make_loop(
        FakeProvider([Stop(StopReason.PAUSE_TURN, tool=("echo", {"text": "x"})), Say("done")]),
        tmp_path,
        tools=[tool],
    )
    events = await collect(loop, "hi")
    assert tool.calls == [{"text": "x"}]
    assert_pairing(loop.messages)
    assert finished(events).stop_reason is StopReason.END_TURN


def test_validate_args_accepts_type_arrays_and_null() -> None:
    """Regression: codegraph schemas declare `"type": ["string", "null"]` — a list is unhashable."""
    from metro.tools import validate_args

    tool = FakeTool("cg")
    tool.input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "focus": {"type": ["string", "null"], "enum": ["a", "b"]},
        },
        "required": ["query"],
    }
    assert validate_args(tool, {"query": "x", "focus": "a"}) is None
    assert validate_args(tool, {"query": "x", "focus": None}) is None
    assert "must be string/null" in (validate_args(tool, {"query": "x", "focus": 3}) or "")
    assert "must be one of" in (validate_args(tool, {"query": "x", "focus": "zz"}) or "")
    assert "must not be null" in (validate_args(tool, {"query": None}) or "")
    assert validate_args(tool, {"query": "x", "focus": None}) is None  # optional null = default


def test_validate_args_takes_a_number_written_as_text() -> None:
    """Regression, 2026-12-18: an MCP server's integer `offset`/`limit` came as `"10"` and was refused ("must be
    integer, got str") every call of a session. The check sees the number the schema declares; the coercion is a
    copy — a call's dict is its transcript block's too."""
    from metro.tools import coerce_args, validate_args

    tool = FakeTool("yt")
    tool.input_schema = {
        "type": "object",
        "properties": {
            "issueId": {"type": "string"},
            "offset": {"type": "integer"},
            "ratio": {"type": "number"},
            "busy": {"type": "boolean"},
        },
    }
    sent = {"issueId": "A-1", "offset": "10", "ratio": "2.5", "busy": "true"}
    assert validate_args(tool, sent) is None
    fixed = coerce_args(tool, sent)
    assert fixed == {"issueId": "A-1", "offset": 10, "ratio": 2.5, "busy": True} and fixed is not sent
    assert sent["offset"] == "10" and coerce_args(tool, fixed) is fixed  # nothing to change: the same object
    assert coerce_args(tool, {"issueId": "A-1"}) == {"issueId": "A-1"}  # a string as declared: no copy either
    assert "must be integer" in (validate_args(tool, {"issueId": "A-1", "offset": "ten"}) or "")
    assert "must be boolean" in (validate_args(tool, {"issueId": "A-1", "busy": "yes"}) or "")  # only true/false


async def test_a_number_written_as_text_runs_as_the_number(tmp_path: Path) -> None:
    """The call that runs carries the number; the transcript's block keeps what was sent."""
    from conftest import Call, FakeTool, Say, collect, make_loop

    tool = FakeTool("page")
    tool.input_schema = {"type": "object", "properties": {"offset": {"type": "integer"}}, "required": ["offset"]}
    loop = make_loop(FakeProvider([Call("page", {"offset": "10"}), Say("done")]), tmp_path, tools=[tool])
    events = await collect(loop, "hi")
    assert tool.calls == [{"offset": 10}]
    assert [b.input for m in loop.messages for b in m.tool_uses()] == [{"offset": "10"}]
    assert finished(events).stop_reason is StopReason.END_TURN


async def test_no_turn_cap_by_default(tmp_path: Path) -> None:
    """Ctrl-C is the brake: 60 single-call steps complete; --max-turns opts into a cap."""
    from conftest import Call, FakeTool, Say, make_loop

    steps: list = [Call("fake", {"text": "x"}) for _ in range(60)] + [Say("done")]
    loop = make_loop(FakeProvider(steps), tmp_path, tools=[FakeTool("fake")], max_turns=None)
    events = await collect(loop, "go")
    assert not [e for e in events if type(e).__name__ == "LoopError"]
    assert events[-1].api_turns == 61  # 60 tool calls + the answer


def test_result_preview_is_the_tools_summary_or_its_first_lines() -> None:
    """The loop never parses a result by tool name: a tool declares its summary (`summary` — bash
    without its timing line, the write tools' one line) and that is the preview; without one the
    content's first two non-blank lines are (`tools.summary_of`), kept as two lines."""
    from metro.loop import _result_preview
    from metro.tools import summary_of

    assert summary_of("ok\n[0.3s]") == "ok\n[0.3s]"  # nothing declared: the content as it is
    assert summary_of("[2.0s]") == "[2.0s]"
    assert summary_of("a\nb\nc") == "a\nb" and summary_of("") == "(empty)"
    assert summary_of("x" * 200) == "x" * 159 + "…"
    assert summary_of("     1\tcode\n     2\tmore\n     3\tz") == "1  code\n2  more"  # dedented, no tabs
    assert _result_preview("ok\n[0.3s]", "ok") == "ok"  # declared
    assert _result_preview("a\nb\n[2.0s]") == "a\nb"  # not declared: the content's lines


async def test_a_tools_summary_and_diff_reach_the_frontends_apart(tmp_path: Path) -> None:
    """`ToolOutput.summary` is the REPL line and `ToolCallFinished.preview`; `diff` is
    `ToolCallFinished.diff` and the result block's, kept in the session record (`for_wire=False`)
    and never in the API's copy."""
    diff = "@@ -2 +2 @@\n-two\n+TWO"
    summary = "Updated a.py (1 replacement, +1 -1)"
    tool = FakeTool("Update", output=f"{summary}\n{diff}", summary=summary, diff=diff)
    loop = make_loop(FakeProvider([Call("Update", {"text": "x"}), Say("done")]), tmp_path, tools=[tool])
    events = await collect(loop, "hi")
    done = next(e for e in events if isinstance(e, ToolCallFinished))
    assert done.preview == summary and done.diff == diff
    block = loop.messages[2].tool_results()[0]
    assert block.content.endswith(diff)  # the model's copy is whole…
    assert block.summary == summary and block.diff == diff  # …and the frontends' is apart
    wire = block_to_dict(block)
    assert "summary" not in wire and "diff" not in wire  # the API never sees them
    record = block_to_dict(block, for_wire=False)
    assert record["summary"] == summary and record["diff"] == diff
    assert Message.from_dict(loop.messages[2].to_dict()).tool_results()[0] == block  # replayed
    plain = FakeTool("Read", output="x\ny")
    loop = make_loop(FakeProvider([Call("Read", {"text": "x"}), Say("done")]), tmp_path, tools=[plain])
    events = await collect(loop, "hi")
    done = next(e for e in events if isinstance(e, ToolCallFinished))
    assert done.preview == "x\ny" and done.diff == ""  # a tool that declares nothing


async def test_a_tool_s_markdown_reaches_the_result_block_and_the_record_apart_from_the_wire(tmp_path: Path) -> None:
    """`ToolOutput.markdown` — the tool's word that its content is prose for the reader — is the result
    block's and the record's (`for_wire=False`), never the API's; a tool that says nothing leaves no key
    behind (an older record's shape), and a replayed record reads the same."""
    tool = FakeTool("Agent", output="## Findings\n\n**three**", is_read_only=True, markdown=True)
    loop = make_loop(FakeProvider([Call("Agent", {"text": "x"}), Say("done")]), tmp_path, tools=[tool])
    await collect(loop, "hi")
    block = loop.messages[2].tool_results()[0]
    assert block.markdown is True
    assert "markdown" not in block_to_dict(block)  # the API never sees it
    assert block_to_dict(block, for_wire=False)["markdown"] is True
    assert Message.from_dict(loop.messages[2].to_dict()).tool_results()[0] == block  # replayed
    plain = FakeTool("Read", output="## not prose, its lines")
    loop = make_loop(FakeProvider([Call("Read", {"text": "x"}), Say("done")]), tmp_path, tools=[plain])
    await collect(loop, "hi")
    block = loop.messages[2].tool_results()[0]
    assert block.markdown is False and "markdown" not in block_to_dict(block, for_wire=False)


async def test_a_request_sends_the_wire_and_the_transcript_keeps_everything(tmp_path: Path) -> None:
    """`loop.wire()` is what the provider gets: the thinking of earlier turns and the big results of
    the turn before the previous one are left out or stubbed (`prune.py`); `loop.messages` and the
    session record keep the lot, and 0/0 turns sends everything."""
    tool = FakeTool("Read", output="x" * 2000)
    fake = FakeProvider(
        [
            Call("Read", {"text": "a"}, think="long thought"),
            Say("done"),
            Call("Read", {"text": "b"}, think="more"),
            Say("done"),
            Say("third"),
        ]
    )
    loop = make_loop(fake, tmp_path, tools=[tool])
    await collect(loop, "q1")
    await collect(loop, "q2")
    await collect(loop, "q3")
    assert len(fake.requests[1]["messages"][1].content) == 2  # turn 1's second request: its thinking and the call, as sent
    third = fake.requests[4]["messages"]  # turn 3's first request (two per turn)
    assert third[1].content == [loop.messages[1].content[1]]  # turn 1's thinking gone from the wire
    stub = third[2].tool_results()[0].content
    assert stub.startswith("x" * 200) and stub.endswith(OMITTED.format(n=1799))
    assert third[5].content == [loop.messages[5].content[1]]  # turn 2's thinking gone too, its call stays
    assert third[6].tool_results()[0].content == "x" * 2000  # the previous turn's results are whole
    assert isinstance(loop.messages[1].content[0], ThinkingBlock) and loop.messages[2].tool_results()[0].content == "x" * 2000
    saved = [r for r in read_records(loop.session.path) if r.get("type") == "message"]
    assert saved[2]["content"][0]["content"] == "x" * 2000  # the record is the audit log
    loop.keep_thinking_turns = loop.keep_results_turns = 0
    await collect(loop, "q4")
    fourth = fake.requests[5]["messages"]
    assert isinstance(fourth[1].content[0], ThinkingBlock) and fourth[2].tool_results()[0].content == "x" * 2000


async def test_an_old_call_s_big_input_keeps_its_head_on_the_wire(tmp_path: Path) -> None:
    """The inputs of past calls are what a session re-sends most (2026-12-12: 28 %): `loop.wire()` keeps the
    head of a big one from before the previous turn, `keep_input_turns` is the loop's (0 sends all), and the
    transcript keeps the whole input."""
    tool = FakeTool("Write", output="wrote")
    body = "w" * 5000
    fake = FakeProvider([Call("Write", {"text": body}), Say("one"), Say("two"), Say("three")])
    loop = make_loop(fake, tmp_path, tools=[tool])
    await collect(loop, "q1")
    await collect(loop, "q2")
    await collect(loop, "q3")
    second, third = fake.requests[2]["messages"], fake.requests[3]["messages"]  # one request in each of turns 2 and 3
    assert second[1].tool_uses()[0].input == {"text": body}  # turn 2: turn 1 is the previous turn — whole
    assert third[1].tool_uses()[0].input == {"text": "w" * 200 + INPUT_OMITTED.format(n=4800)}
    assert loop.messages[1].tool_uses()[0].input == {"text": body}
    loop.keep_input_turns = 0
    await collect(loop, "q4")
    assert fake.requests[4]["messages"][1].tool_uses()[0].input == {"text": body}


async def test_the_last_step_s_thinking_alone_reaches_the_wire_only_when_set(tmp_path: Path) -> None:
    """`thinking_last_step` is the loop's, off by default (the user, 2026-12-12): the turn's whole thinking stays
    until it is set — then, from the third step on, the first step's message goes without its thinking and the last
    step's with its own; the transcript keeps the lot."""
    tool = FakeTool("Read", output="x")
    fake = FakeProvider(
        [
            Call("Read", {"text": "a"}, think="first"),
            Call("Read", {"text": "b"}, think="second"),
            Say("done"),
            Call("Read", {"text": "c"}, think="third"),
            Call("Read", {"text": "d"}, think="fourth"),
            Say("done"),
        ]
    )
    loop = make_loop(fake, tmp_path, tools=[tool])
    await collect(loop, "q")
    assert len(fake.requests[2]["messages"][1].content) == 2  # the default: the turn's whole thinking stays
    loop.thinking_last_step = True
    await collect(loop, "q2")
    third = fake.requests[5]["messages"]  # turn 2's third request
    assert third[7].content == [loop.messages[7].content[1]]  # the turn's first step: its thinking is gone
    assert isinstance(third[9].content[0], ThinkingBlock)  # …and the last step's stays
    assert loop.messages[7].content[0].thinking == "third"  # the transcript keeps the lot


# -- mid-turn prompts -----------------------------------------------------------------------


async def test_an_injected_prompt_rides_with_the_next_tool_results(tmp_path: Path) -> None:
    """`inject` during a tool run: the results message carries the prompt after the tool_result
    blocks (the pairing comes first), the next request shows it, a `UserInjected` event tells the
    frontend, and nothing stays pending."""
    gate = asyncio.Event()
    tool = FakeTool("slow", block=gate)
    loop = make_loop(FakeProvider([Call("slow", {"text": "x"}), Say("done")]), tmp_path, tools=[tool])
    run = asyncio.ensure_future(collect(loop, "first"))
    async with asyncio.timeout(5):
        while loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    loop.inject("also check the tests")
    loop.inject("and the docs")
    assert loop.pending_injections == ["also check the tests", "and the docs"]
    gate.set()
    events = await run
    injected = [e.text for e in events if isinstance(e, UserInjected)]
    assert injected == ["also check the tests", "and the docs"]
    result_msg = loop.messages[2]
    kinds = [type(b).__name__ for b in result_msg.content]
    assert kinds == ["ToolResultBlock", "TextBlock", "TextBlock"]  # results first
    assert [b.text for b in result_msg.content if isinstance(b, TextBlock)] == [
        "The user sent this while you were working: also check the tests",
        "The user sent this while you were working: and the docs",
    ]
    assert loop.messages[2] in loop.provider.requests[1]["messages"]  # the model saw it
    assert loop.pending_injections == []


async def test_an_injection_the_turn_never_delivered_stays_pending(tmp_path: Path) -> None:
    """A turn that ends without tool calls has no injection point: the prompt stays pending for
    the frontend, which runs it as the next turn (`take_pending_injections`)."""
    loop = make_loop(FakeProvider([Say("done")]), tmp_path)
    run = asyncio.ensure_future(collect(loop, "first"))
    loop.inject("and one more thing")
    await run
    assert loop.pending_injections == ["and one more thing"]
    assert loop.messages[-1].text == "done" and len(loop.messages) == 2
    assert loop.take_pending_injections() == ["and one more thing"]
    assert loop.pending_injections == [] and loop.take_pending_injections() == []


async def test_cancelling_clears_the_injections_with_the_turn(tmp_path: Path) -> None:
    gate = asyncio.Event()
    tool = FakeTool("slow", block=gate)
    loop = make_loop(FakeProvider([Call("slow", {"text": "x"})]), tmp_path, tools=[tool])
    run = asyncio.ensure_future(collect(loop, "first"))
    async with asyncio.timeout(5):
        while loop._active_tools == 0:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    loop.inject("late")
    loop.clear_injections()  # what the REPL's Ctrl-C does with the queue
    gate.set()
    await run
    assert loop.pending_injections == []
    assert all(not isinstance(b, TextBlock) for b in loop.messages[2].content)


async def test_save_and_resume_a_context(tmp_path: Path) -> None:
    """`save_context` keeps the list as it is and writes a `checkpoint` record; `resume_context`
    puts it back with a `restore` record — the conversation only, the tree untouched."""
    loop = make_loop(FakeProvider([Say("first"), Say("second")]), tmp_path)
    await collect(loop, "one")
    assert loop.save_context("a") == 2 and [m.text for m in loop.checkpoints["a"]] == ["one", "first"]
    await collect(loop, "two")
    assert [m.text for m in loop.messages] == ["one", "first", "two", "second"]
    assert loop.resume_context("a") and loop.resume_context("nope") is False
    assert [m.text for m in loop.messages] == ["one", "first"]  # the second exchange is behind it
    kinds = [r["type"] for r in read_records(loop.session.path)]
    assert kinds.count("checkpoint") == 1 and kinds[-1] == "restore"


async def test_a_cancelled_stream_leaves_its_text_in_the_transcript(tmp_path: Path) -> None:
    """Ctrl-C mid-stream keeps what the model had written: a message with the text alone, its stop reason
    `interrupted` — not the thought (an unfinished block has no signature to be resent with), not a call
    cut in its input. The next request carries it (the user, 2026-12-06: "transcript from the cancelled
    turn is not shown")."""
    hold = Hold("I must stop", think="weighing it")
    fake = FakeProvider([hold, Say("fresh")])
    loop = make_loop(fake, tmp_path)
    run = asyncio.ensure_future(collect(loop, "go"))
    async with asyncio.timeout(5):
        while not hold.holding.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    run.cancel()
    (events,) = await asyncio.gather(run, return_exceptions=True)
    assert events[-1].cancelled
    prompt, cut = loop.messages
    assert prompt.role is Role.USER and cut.role is Role.ASSISTANT and cut.text == "I must stop"
    assert cut.stop_reason is StopReason.INTERRUPTED and cut.usage == Usage() and cut.api_turn == 1
    assert [type(b) for b in cut.content] == [TextBlock]
    assert_pairing(loop.messages)
    (record,) = [r for r in read_records(loop.session.path) if r["type"] == "message" and r["role"] == "assistant"]
    assert record["stop_reason"] == "interrupted"  # the audit log says what happened, by name
    await collect(loop, "again")
    assert any(m.text == "I must stop" for m in fake.requests[1]["messages"])  # on the wire as it was kept


async def test_a_cancelled_stream_that_wrote_nothing_appends_nothing(tmp_path: Path) -> None:
    """Thought alone, then Ctrl-C: no message — an assistant message may not be empty, and the thought
    is not kept. The front-end says such a turn another way (the REPL keeps its usage line)."""
    hold = Hold("", think="thinking alone")
    loop = make_loop(FakeProvider([hold]), tmp_path)
    run = asyncio.ensure_future(collect(loop, "go"))
    async with asyncio.timeout(5):
        while not hold.holding.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    assert [m.role for m in loop.messages] == [Role.USER]


async def test_collect_ask_is_the_one_collector_of_a_side_question(tmp_path: Path) -> None:
    """`AgentLoop.collect_ask` drains `ask` and returns the outcome every frontend shares (`AskResult`):
    the text as streamed, the error line, the `TurnFinished`, the seconds — each event to its callback
    on the way. A cancel is caught inside `ask`, so the outcome says `cancelled` and keeps the partial
    answer. The spend is the side questions' own: counted on the loop, apart from every turn's, and
    nothing reaches the transcript (the `/btw` sweep, A2 and A4; 2026-12-09 — three collectors had
    drifted, and the spend was in no total)."""
    hold = Hold("cut short", think="weighing it")
    fake = FakeProvider([Say("the **answer**", think="hm"), FailAfter("partial", ProviderError("endpoint down")), hold])
    loop = make_loop(fake, tmp_path)
    seen: list[str] = []
    first = await loop.collect_ask("what is a monad", lambda ev: seen.append(type(ev).__name__))
    assert (first.text, first.error, first.failure, first.cancelled) == ("the **answer**", None, None, False)
    assert first.finished is not None and first.finished.api_turns == 1 and first.seconds >= 0
    assert {"TurnStarted", "TextDelta", "TurnFinished"} <= set(seen) and "ToolCallStarted" not in seen
    broken = await loop.collect_ask("and now")
    assert broken.text == "partial" and broken.error is not None and "endpoint down" in broken.error
    assert broken.failure == broken.error and not broken.cancelled
    run = asyncio.ensure_future(loop.collect_ask("slow one"))
    async with asyncio.timeout(5):
        while not hold.holding.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    run.cancel()
    cut = await run  # the cancel is caught inside `ask`: the outcome comes back, not a CancelledError
    assert cut.cancelled and cut.text == "cut short" and cut.failure == "cancelled"
    assert cut.finished is not None and cut.finished.cancelled and cut.finished.api_turns == 1
    assert loop.side_questions == 3 and loop.side_usage.total_input == 150 and loop.side_usage.output_tokens == 5
    assert loop.turn == 0 and loop.usage.total_input == 0 and loop.cost_usd == 0.0 and loop.messages == []
    assert loop.session.path is None or not loop.session.path.exists()  # nothing recorded: a session that ran no turn is never saved


async def test_a_cancel_during_a_tool_step_does_not_repeat_the_message_that_landed(tmp_path: Path) -> None:
    """The step's message is in the list by the time its calls run: a Ctrl-C then answers the calls
    with the interrupted result and adds no second copy of the step's text."""
    slow = FakeTool("slow", block=asyncio.Event())
    loop = make_loop(FakeProvider([Call("slow", {"text": "x"}, text="calling")]), tmp_path, tools=[slow])
    run = asyncio.ensure_future(collect(loop, "go"))
    async with asyncio.timeout(5):
        while not slow.calls:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    assert [m.role for m in loop.messages] == [Role.USER, Role.ASSISTANT, Role.USER]
    assert loop.messages[1].text == "calling" and loop.messages[1].stop_reason is StopReason.TOOL_USE
    (result,) = loop.messages[2].tool_results()
    assert result.is_error and result.content.startswith("Interrupted")


def test_the_guard_tells_a_loop_from_layout() -> None:
    """ "I must stop" line after line, a phrase over and over, a short word six times, a run with no
    spaces to split by (CJK), a phrase in three scripts: a loop. Closing braces, rules, table cells,
    dates, `end`: layout, never a loop — and of 3010 real assistant texts none repeated a line even
    twice (a scan of ~/.metro/sessions, 2026-12-06)."""
    assert repeating_unit("Notes.\nI must stop\nI must stop\nI must stop") == "I must stop"
    assert repeating_unit("I must stop I must stop I must stop") == "I must stop"
    assert repeating_unit("the the the the the the") == "the"
    assert repeating_unit("我必须停止。我必须停止。我必须停止。") == "我必须停止。"
    assert repeating_unit("停止 stop стоп 停止 stop стоп 停止 stop стоп") == "停止 stop стоп"
    assert repeating_unit("Notes.\nI must stop\nI must stop\nI must stop\nI mu") == "I must stop"  # the look landed mid-word
    assert repeating_unit("x I must stop I must stop I must stop I m") == "I must stop"  # a phrase, mid-word: the copy the loop began on
    for layout in (
        "| none | none | none | none |",
        "    }\n  }\n}",
        "A\n\n\nB\n\n\nC",
        "---\n---\n---",
        "x = 1\nx = 1\nx = 1",
        "end\n  end\nend",
        "I must stop\nI must stop\nI must stop\nThen the fix:",  # it moved on: `Then` is not a copy
        "total 1000000000000000",  # a glued ASCII run is a number, not a loop
        "stopstopstop",
    ):
        assert repeating_unit(layout) == ""
    assert repeating_unit("so I must stop I must stop I must stop and on") == ""  # it moved on: the end is not the loop


def test_before_loop_keeps_the_first_copy_and_nothing_after() -> None:
    """What the transcript keeps of a degenerate stream: up to the first copy of the last run — the
    separator before it intact; the loop, a copy cut mid-way and the salad after it gone."""
    assert before_loop("Intro.\n\nI must stop\nI must stop\nI must stop\nI must", "I must stop") == "Intro.\n\nI must stop"
    assert before_loop("x I must stop I must stop I must stop 沙拉 salad", "I must stop") == "x I must stop"
    assert before_loop("我必须停止我必须停止我必须停止我", "我必须停止") == "我必须停止"
    assert before_loop("nothing here", "I must stop") == "nothing here"
    assert (
        before_loop("x I must stop I must stop I must stop I m", "I must stop") == "x I must stop"
    )  # the phrase as the tail showed it was `must stop I`


async def test_a_stream_that_repeats_itself_ends_the_turn_with_what_came_before_kept(tmp_path: Path) -> None:
    """The model comes off the rails (the user, 2026-12-06: garbled notes, "I must stop" a few times,
    then word salad — two minutes before Ctrl-C, none of it in the record). The guard looks every 40
    characters; a stream still looping when it does is ended: a `LoopError` of the `DegenerateOutput`
    kind and a `turn_error` record, the text up to the first copy kept with the stop reason
    `degenerate`, the loop never sent back, nothing more asked of the endpoint."""
    fake = FakeProvider([Say("Looking at it.\n\n" + "I must stop\n" * 8 + "沙拉 salad салат salad")])
    loop = make_loop(fake, tmp_path)
    events = await collect(loop, "go")
    (err,) = [e for e in events if isinstance(e, LoopError)]
    assert err.kind is DegenerateOutput and "'I must stop'" in err.message and "in its text" in err.message
    kept = loop.messages[-1]
    assert kept.role is Role.ASSISTANT and kept.text == "Looking at it.\n\nI must stop"
    assert kept.stop_reason is StopReason.DEGENERATE and [type(b) for b in kept.content] == [TextBlock]
    errors = [r for r in read_records(loop.session.path) if r["type"] == "turn_error"]
    assert len(errors) == 1 and "I must stop" in errors[0]["message"]
    assert len(fake.requests) == 1  # the turn is over: no step runs on a degenerate message
    await collect(loop, "go on")
    assert [m.text for m in fake.requests[1]["messages"] if m.role is Role.ASSISTANT] == ["Looking at it.\n\nI must stop"]  # as kept


async def test_a_loop_in_the_thinking_ends_the_turn_and_keeps_no_thinking(tmp_path: Path) -> None:
    """The thought loops before any text: the turn ends the same way, and nothing joins the list — the
    thinking is never kept, as a cancelled stream's is not."""
    fake = FakeProvider([Say("", think="hm\n" + "I must check this\n" * 8 + "and more")])
    loop = make_loop(fake, tmp_path)
    events = await collect(loop, "go")
    (err,) = [e for e in events if isinstance(e, LoopError)]
    assert err.kind is DegenerateOutput and "in its thinking" in err.message
    assert [m.role for m in loop.messages] == [Role.USER]
    text_only = make_loop(FakeProvider([Say("", think="hm\n" + "I must check this\n" * 8 + "and more")]), tmp_path)
    text_only.degenerate_guard = "text"  # the thinking is not looked at: the stream ends as it began
    events = await collect(text_only, "go")
    assert not any(isinstance(e, LoopError) for e in events) and text_only.messages[-1].stop_reason is StopReason.END_TURN


async def test_the_guard_is_on_unless_switched_off(tmp_path: Path) -> None:
    """On by default (the user's choice, 2026-12-08, on the record: the rules fire on the two runaways, on
    one real text loop and on seven thoughts of the one session that quoted fixtures) — a looping stream
    ends the turn; switched off, it is an ordinary answer, loop and all."""
    text = "Looking at it.\n\n" + "I must stop\n" * 8
    loop = make_loop(FakeProvider([Say(text)]), tmp_path)
    events = await collect(loop, "go")
    assert [e.kind for e in events if isinstance(e, LoopError)] == [DegenerateOutput]
    off = make_loop(FakeProvider([Say(text)]), tmp_path)
    off.degenerate_guard = "off"
    events = await collect(off, "go")
    assert not any(isinstance(e, LoopError) for e in events)
    assert off.messages[-1].text == text and off.messages[-1].stop_reason is StopReason.END_TURN


def test_a_thin_vocabulary_is_a_loop_and_its_start_is_walked_back() -> None:
    """The runaway of 2026-12-07: 240k chars of the answer rotating a dozen short lines, none twice in a
    row — the phrase rules see nothing. The last 200 non-blank lines drawing on fewer than 40 distinct ones
    is a loop: found at the first line of the window and walked back over the loop's own lines before it,
    never over the sound text (the window's head may still be that). A text that keeps saying new things,
    or is too short to judge, is not."""
    from metro.loop import VOCAB_DISTINCT, VOCAB_LINES, thin_vocabulary

    fresh = [(i * 8, f"line {i} of the design") for i in range(400)]
    assert thin_vocabulary(fresh) == -1 and thin_vocabulary(fresh[: VOCAB_LINES - 1]) == -1
    loop = [(9000 + 4 * i, ("Go.", "Final.", "End.")[i % 3]) for i in range(VOCAB_LINES)]
    assert thin_vocabulary(fresh + loop) == 9000  # walked back to where the loop began
    assert thin_vocabulary([(i, "same") for i in range(VOCAB_LINES)]) == 0
    assert thin_vocabulary([(i, f"l{i % VOCAB_DISTINCT}") for i in range(VOCAB_LINES)]) == -1  # the limit is not a loop
    assert thin_vocabulary([(i, f"l{i % (VOCAB_DISTINCT - 1)}") for i in range(VOCAB_LINES)]) == 0


async def test_a_text_that_thins_out_ends_the_turn_with_the_sound_part_kept(tmp_path: Path) -> None:
    """The same through the stream: a `LoopError` of the `DegenerateOutput` kind naming the count, the text
    up to where the loop began kept with the stop reason `degenerate`, the turn over. Off, it is an
    ordinary answer, loop and all."""
    import random

    from metro.loop import VOCAB_LINES, repeating_unit

    sound = "The design is sound.\n\n" + "".join(f"Point {i} stands on its own.\n" for i in range(30))
    vocabulary = [f"Line {i} of the loop it is." for i in range(30)]
    rng, previous, cycle = random.Random(7), None, ""
    for _ in range(VOCAB_LINES + 40):
        previous = rng.choice([line for line in vocabulary if line != previous])  # never the same line twice in a row
        cycle += previous + "\n"
    assert repeating_unit(cycle) == ""  # and so no phrase three times over: the phrase rules see nothing of it
    loop_text = sound + cycle
    fake = FakeProvider(
        [Say(loop_text)],
    )
    loop = make_loop(fake, tmp_path)  # the guard on, both channels: the default
    events = await collect(loop, "go")
    (err,) = [e for e in events if isinstance(e, LoopError)]
    assert err.kind is DegenerateOutput and f"last {VOCAB_LINES} lines of its text draw on 30 distinct ones" in err.message
    kept = loop.messages[-1]
    assert kept.text.startswith(sound) and len(kept.text) < len(loop_text) - 1000 and kept.stop_reason is StopReason.DEGENERATE
    assert kept.text.count(vocabulary[0]) < cycle.count(vocabulary[0])  # the loop is what was cut
    assert len(fake.requests) == 1  # the turn is over: nothing more asked of the endpoint
    # the stream as the loop saw it, as an artifact (the user, 2026-12-18: "write degenerate output to some file
    # in metro dir as an artifact"): beside the transcript, the loop whole in it — the transcript cut it out —
    # and the error line naming it. What the guard saw before it fired: the deltas after its last look never
    # reached the loop (the raise is inside the delta loop), and the header says how many chars there are
    artifact = loop.session.path.with_suffix(".degenerate")
    (file,) = artifact.glob("001-loop-*.txt")
    written = file.read_text()
    assert (
        written.startswith("# degenerate output — degenerate output: the last") and f"session {loop.session.id} · turn 1 · model" in written
    )
    shown = written.split("\n\n## text (", 1)[1].split(" chars)\n\n", 1)[1].split("\n\n## tool calls", 1)[0]
    assert shown.startswith(sound) and len(shown) > len(kept.text) + 1000  # the loop it cut out is here
    assert cycle[: len(shown) - len(sound)] == shown[len(sound) :]  # and it is what the stream sent, in order
    assert "## tool calls (0)" in written and "the whole stream:" in err.message and str(file) in err.message
    off = make_loop(FakeProvider([Say(loop_text)]), tmp_path)
    off.degenerate_guard = "off"
    events = await collect(off, "go")
    assert not any(isinstance(e, LoopError) for e in events) and off.messages[-1].text == loop_text


async def test_a_burst_of_tool_calls_ends_the_turn_with_none_run(tmp_path: Path) -> None:
    """One response with more tool calls than `max_tool_calls` (2026-12-05: 4,648 in one response; the
    largest of 10,162 recorded responses otherwise holds 12): the turn ends as a degenerate stream's does —
    cut as the (cap + 1)-th call starts (until 2026-12-10 the count was compared on the finished response,
    and a 1,134-call one streamed for 8 minutes first), the response's text kept with the stop reason
    `degenerate`, none of its calls run, no results, a `turn_error` record and a `tool_burst` one beside it:
    the count, and how many different calls it held. A cut response brings no usage — the endpoint reports
    it with the response's end. The cap off: the calls run."""
    from conftest import Calls

    from metro.config import DEFAULT_MAX_TOOL_CALLS as CAP
    from metro.loop import BURST_SAMPLE, ToolBurst

    calls = [("echo", {"text": str(i)}) for i in range(CAP + 1)]
    tool = FakeTool("echo")
    fake = FakeProvider([Calls(*calls, text="Bursting.")])
    loop = make_loop(fake, tmp_path, tools=[tool])
    events = await collect(loop, "hi")
    (err,) = [e for e in events if isinstance(e, LoopError)]
    assert err.kind is ToolBurst and f"more than {CAP} tool calls in one response — the stream was cut at call {CAP + 1}" in err.message
    assert tool.calls == [] and len(fake.requests) == 1
    kept = loop.messages[-1]
    assert (
        kept.text == "Bursting." and kept.stop_reason is StopReason.DEGENERATE and kept.usage.output_tokens == 0
    )  # a cut response reports none
    assert [m.role for m in loop.messages] == [Role.USER, Role.ASSISTANT] and assert_pairing(loop.messages) is None
    assert finished(events).usage.output_tokens == 0
    records = read_records(loop.session.path)
    errors = [r for r in records if r["type"] == "turn_error"]
    assert len(errors) == 1 and "none run" in errors[0]["message"]
    (burst,) = [r for r in records if r["type"] == "tool_burst"]
    assert (burst["count"], burst["cap"], burst["cut"], burst["distinct"]) == (CAP + 1, CAP, True, CAP)
    assert burst["sample"] == [["echo", f'{{"text": "{i}"}}'] for i in range(BURST_SAMPLE)]  # the first few, as they came
    loose = FakeTool("echo")
    uncapped = make_loop(FakeProvider([Calls(*calls, text="Bursting."), Say("done")]), tmp_path, tools=[loose])
    uncapped.max_tool_calls = 0
    events = await collect(uncapped, "hi")
    assert not any(isinstance(e, LoopError) for e in events) and len(loose.calls) == CAP + 1 and assert_pairing(uncapped.messages) is None
    assert not [r for r in read_records(uncapped.session.path) if r["type"] == "tool_burst"]


async def test_a_burst_is_cut_while_it_streams_and_the_stream_is_closed(tmp_path: Path) -> None:
    """The regression of 2026-12-10: a response that started 1,134 tool calls streamed for 8 minutes, because
    the cap was compared on the finished response. A stream that starts more calls than the cap and never
    ends is cut at the (cap + 1)-th: the turn ends by itself, and the provider's stream is closed — its
    connection is what keeps the endpoint generating. The record says what the burst was: the same call
    over and over (`distinct: 1`)."""
    from conftest import Burst

    from metro.config import DEFAULT_MAX_TOOL_CALLS as CAP
    from metro.loop import BURST_SAMPLE, ToolBurst

    step = Burst(CAP + 1_101, text="Reading…")  # what the day's response held: 1,134 calls
    tool = FakeTool("Read")
    fake = FakeProvider([step])
    loop = make_loop(fake, tmp_path, tools=[tool])
    events = await asyncio.wait_for(collect(loop, "hi"), 5)  # nothing waits for the stream's end
    (err,) = [e for e in events if isinstance(e, LoopError)]
    assert err.kind is ToolBurst and f"more than {CAP} tool calls in one response — the stream was cut at call {CAP + 1}" in err.message
    assert step.closed and tool.calls == [] and len(fake.requests) == 1
    (burst,) = [r for r in read_records(loop.session.path) if r["type"] == "tool_burst"]
    assert (burst["count"], burst["cap"], burst["cut"], burst["distinct"]) == (CAP + 1, CAP, True, 1)
    assert burst["sample"] == [["Read", '{"offset": 397}']] * BURST_SAMPLE and burst["turn"] == 1
    kept = loop.messages[-1]
    assert kept.text == "Reading…" and kept.stop_reason is StopReason.DEGENERATE
    assert [m.role for m in loop.messages] == [Role.USER, Role.ASSISTANT] and assert_pairing(loop.messages) is None


async def test_a_burst_that_arrives_whole_is_still_caught_after_the_fact(tmp_path: Path) -> None:
    """A provider that announces no call as it starts — the message arrives in one piece at its end — is caught
    where it always was: the finished response is counted. The count is then the whole burst's, and the usage
    is the endpoint's own."""
    from metro.config import DEFAULT_MAX_TOOL_CALLS as CAP
    from metro.loop import ToolBurst
    from metro.types import ToolInputDelta, ToolUseStart

    class Whole(FakeProvider):
        async def stream(self, **kw):
            events = [ev async for ev in super().stream(**kw)]
            for ev in events:
                if not isinstance(ev, (ToolUseStart, ToolInputDelta)):
                    yield ev

    calls = [("echo", {"text": str(i)}) for i in range(CAP + 8)]
    tool = FakeTool("echo")
    loop = make_loop(Whole([Calls(*calls, text="Bursting.")]), tmp_path, tools=[tool])
    events = await collect(loop, "hi")
    (err,) = [e for e in events if isinstance(e, LoopError)]
    assert err.kind is ToolBurst and f"{CAP + 8} tool calls in one response (more than {CAP}) — stopped, none run" in err.message
    assert tool.calls == []
    kept = loop.messages[-1]
    assert kept.text == "Bursting." and kept.usage.output_tokens == 5 and finished(events).usage.output_tokens == 5
    (burst,) = [r for r in read_records(loop.session.path) if r["type"] == "tool_burst"]
    assert (burst["count"], burst["cut"], burst["distinct"]) == (CAP + 8, False, CAP + 8)
    # every call of the burst whole, in the artifact: the record keeps five samples of 200 chars
    (file,) = loop.session.path.with_suffix(".degenerate").glob("001-burst-*.txt")
    written = file.read_text()
    assert written.count("● echo [") == CAP + 8 and f'{{"text": "{CAP + 7}"}}' in written and "the whole stream:" in err.message


async def test_a_status_question_reads_the_transcript_and_keeps_nothing(tmp_path: Path) -> None:
    """`/status` (the user, 2026-12-19: "sent out-of-band, like btw, but has access to current transcript - it
    answers the question 'current status'"): the side request carries the conversation as a turn would next
    send it, the question as its last message and the system prompt untouched — the endpoint's cache of the
    session holds — and nothing is appended or recorded. `/btw` still sends the question alone."""
    from metro.prompts import SIDE_QUESTION_PROMPT, status_question

    tool = FakeTool("echo", output="ok")
    fake = FakeProvider([Call("echo", {"text": "one"}), Say("all done"), Say("**Done**: one call."), Say("a monad is a monoid")])
    loop = make_loop(fake, tmp_path, tools=[tool])
    await collect(loop, "do it")
    before, records = list(loop.messages), len(read_records(loop.session.path))
    result = await loop.collect_ask(status_question(["no turn is running"]), transcript=True)
    assert (result.text, result.error) == ("**Done**: one call.", None)
    request = fake.requests[2]
    wire = loop.wire()
    assert request["system"] == loop.system and request["tools"] == []  # the turn's own prompt: its cache still holds
    assert [m.role for m in request["messages"]] == [m.role for m in wire] + [Role.USER]
    assert request["messages"][0].text == wire[0].text == "do it"
    assert request["messages"][1].tool_uses()[0].name == "echo" and request["messages"][-2].text == "all done"
    question = request["messages"][-1].text
    assert question.startswith("# Status question") and "- no turn is running" in question
    assert question.endswith("Question: current status")
    assert loop.messages == before and len(read_records(loop.session.path)) == records  # nothing appended, nothing recorded
    assert loop.side_questions == 1 and loop.turn == 1 and not loop.running
    await loop.collect_ask("what is a monad")  # /btw: the question alone, under the side prompt, as before
    plain = fake.requests[3]
    assert [m.text for m in plain["messages"]] == ["what is a monad"] and plain["system"] == loop.system + SIDE_QUESTION_PROMPT


async def test_live_facts_read_the_running_turn_s_step(tmp_path: Path) -> None:
    """Mid-turn the transcript holds only finished steps: `live_facts` says what the current one has written
    and called — a read of the running state, never a wait — and says so only while the turn runs."""
    hold = Hold("weighing it", think="first, the echo")
    loop = make_loop(FakeProvider([hold, Say("done")]), tmp_path)
    assert loop.live_facts() == ["no turn is running"]
    run = asyncio.ensure_future(collect(loop, "do it"))
    while not hold.holding.is_set():  # noqa: ASYNC110
        await asyncio.sleep(0)
    assert loop.live_facts() == [
        "a turn is running: turn 1",
        "the model's text in this step ends: weighing it",
        "its thinking ends: first, the echo",
    ]
    run.cancel()
    while not run.done():  # noqa: ASYNC110
        await asyncio.sleep(0)
    assert loop.live_facts() == ["no turn is running"]

    async def started() -> None:
        opened.set()

    gate, opened = asyncio.Event(), asyncio.Event()
    tool = FakeTool("echo", output="ok", block=gate)
    tool.on_run = started
    other = make_loop(FakeProvider([Call("echo", {"text": "one"}), Say("done")]), tmp_path, tools=[tool])
    run2 = asyncio.ensure_future(collect(other, "do it"))
    while not opened.is_set():  # noqa: ASYNC110
        await asyncio.sleep(0)
    assert other.live_facts() == ["a turn is running: turn 1", "the current step's calls: echo (one)"]
    gate.set()
    await run2
    assert other.live_facts() == ["no turn is running"]


def test_whitespace_run_counts_what_the_input_ends_on() -> None:
    from metro.loop import whitespace_run

    run = 0
    for piece, expected in [('{"a":', 0), ('"x  ', 2), (" \t", 4), ('"', 0), ("  ", 2)]:
        run = whitespace_run(run, piece)
        assert run == expected


async def test_a_sub_agent_s_degenerate_stream_writes_no_artifact(tmp_path: Path) -> None:
    """A sub-agent's loop has no session file (`NullSession`): the artifact is the session's alone, and nothing is
    written anywhere for it."""
    from metro.loop import _TurnState
    from metro.session import NullSession

    loop = make_loop(FakeProvider([Say("hi")]), tmp_path)
    loop.session = NullSession()
    st = _TurnState(text=["a" * 10], thought_tail="t", calls=[["c1", "echo", "{}"]])
    assert loop._degenerate_artifact(st, "loop", "test") == ""


async def test_a_runaway_tool_input_is_cut_and_the_turn_goes_on(tmp_path: Path) -> None:
    """The regression of 2026-12-11: one `Update` turned into spaces at char 168 of its JSON and streamed 64k
    output tokens — 16.8 minutes — before `max_tokens` cut it; the guard read the text and the thinking
    alone. A run of whitespace in a call's input closes the stream where it is, and the step is answered as
    a `max_tokens` cut is: nothing runs, the model re-issues, the turn goes on. The transcript keeps the
    partial input under `_raw`, the wire sends the stand-in pair, and the context count stays where the last
    response left it — a cut stream brings no usage."""
    from conftest import Runaway

    from metro.loop import INPUT_WHITESPACE_RUN, RUNAWAY_INPUT_NOTE
    from metro.prune import RUNAWAY_NOTE

    step = Runaway(spaces=4 * INPUT_WHITESPACE_RUN, text="Editing.")  # never ends: the guard is what cuts it
    tool = FakeTool("Update")
    fake = FakeProvider([Call("Update", {"text": "first"}), step, Call("Update", {"text": "again"}), Say("done")])
    loop = make_loop(fake, tmp_path, tools=[tool])
    events = await asyncio.wait_for(collect(loop, "hi"), 5)
    assert not any(isinstance(e, LoopError) for e in events) and finished(events).stop_reason is StopReason.END_TURN
    assert step.closed and step.streamed == 2 and len(fake.requests) == 4  # the head, the first piece: the second trips it
    assert tool.calls == [{"text": "first"}, {"text": "again"}] and assert_pairing(loop.messages) is None
    cut = loop.messages[3]
    (call,) = cut.tool_uses()
    assert cut.text == "Editing." and cut.stop_reason is StopReason.DEGENERATE and cut.usage is None
    assert call.input == {"_raw": step.head + " " * INPUT_WHITESPACE_RUN}
    (result,) = loop.messages[4].tool_results()
    assert result.tool_use_id == call.id and result.is_error and result.content == RUNAWAY_INPUT_NOTE
    wire = fake.requests[2]["messages"]  # the next request: the step is one stand-in pair
    assert wire[3].tool_uses()[0].input == {} and wire[4].tool_results()[0].content == RUNAWAY_NOTE.format(n=1, s="")
    assert [(e.api_turn, e.context_used) for e in events if isinstance(e, TurnStep)] == [(1, 0), (2, 155), (3, 155), (4, 155)]
    assert not [r for r in read_records(loop.session.path) if r["type"] == "turn_error"]


async def test_a_server_tool_step_s_usage_does_not_move_the_context_count(tmp_path: Path) -> None:
    """Recorded 2026-12-19 (ngfw session, 19:44 local): one `web_search` — the endpoint's own tool — came back
    as `server_tool_use` + `web_search_tool_result`, 19k chars, and its step's usage reported 1.76M
    cache-read tokens under a 346k prompt: five times the context, the search's own reads billed on the
    step. The compaction it triggered cut a transcript that did not need it (1,786k → 416k). A step that ran
    the endpoint's tools has no count of the prompt (`Message.context_count` is None): the last clean
    step's stands, the toolbar and the compaction read that, and the next clean step re-measures."""

    class Searched(FakeProvider):
        """The second step's message as the wire sent it: a call beside the endpoint's own search and its result,
        the usage reporting the search's reads (the recorded numbers)."""

        async def stream(self, *a: Any, **kw: Any) -> Any:
            async for ev in super().stream(*a, **kw):
                if isinstance(ev, MessageDone) and any(c.input == {"text": "second"} for c in ev.message.tool_uses()):
                    m = ev.message
                    m.content = [
                        RawBlock("server_tool_use", {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {}}),
                        *m.content,
                        RawBlock(
                            "web_search_tool_result", {"type": "web_search_tool_result", "tool_use_id": "s1", "content": "x" * 19_000}
                        ),
                    ]
                    m.usage = Usage(input_tokens=21_330, output_tokens=5_986, cache_read_input_tokens=1_758_208)
                yield ev

    fake = Searched([Call("slow", {"text": "first"}), Call("slow", {"text": "second"}), Say("done")])
    loop = make_loop(fake, tmp_path, tools=[FakeTool("slow")])
    events = await asyncio.wait_for(collect(loop, "hi"), 5)
    assert finished(events).stop_reason is StopReason.END_TURN
    assert [e.context_used for e in events if isinstance(e, TurnStep)] == [0, 155, 155]  # the 1.78M never lands: 3 steps
    assert loop.context_used == 155 and loop.messages[3].ran_server_tools and loop.messages[3].context_count is None
    assert loop.messages[1].context_count == 155  # the clean steps still count
    """As two `max_tokens` cuts in a row do: the model could not get a call out twice, and the turn ends with
    the reason — no third request."""
    from conftest import Runaway

    fake = FakeProvider([Runaway(), Runaway()])
    loop = make_loop(fake, tmp_path, tools=[FakeTool("Update")])
    events = await asyncio.wait_for(collect(loop, "hi"), 5)
    (err,) = [e for e in events if isinstance(e, LoopError)]
    assert "two consecutive responses were cut on a runaway tool input" in err.message
    assert len(fake.requests) == 2 and finished(events).stop_reason is StopReason.UNKNOWN
    assert [m.stop_reason for m in loop.messages if m.role is Role.ASSISTANT] == [StopReason.DEGENERATE] * 2
    assert assert_pairing(loop.messages) is None


async def test_only_a_long_run_is_a_runaway_and_off_leaves_it_alone(tmp_path: Path) -> None:
    """The rule sits far above what sane inputs do — 68 chars is the longest run in 25,941 recorded whole
    calls — and it is the guard's: under "off" the same stream runs to its end, as before."""
    from conftest import Runaway

    from metro.loop import INPUT_WHITESPACE_RUN

    sane = Runaway(spaces=68, end=True)
    tool = FakeTool("Update")
    loop = make_loop(FakeProvider([sane, Say("done")]), tmp_path, tools=[tool])
    await collect(loop, "hi")
    assert tool.calls == [{"text": "a" + " " * 68 + "b"}] and sane.streamed == 2  # the head, then the run in one piece
    assert not [m for m in loop.messages if m.stop_reason is StopReason.DEGENERATE]

    runaway = Runaway(spaces=4 * INPUT_WHITESPACE_RUN, end=True)
    loose_tool = FakeTool("Update")
    loose = make_loop(FakeProvider([runaway, Say("done")]), tmp_path, tools=[loose_tool])
    loose.degenerate_guard = "off"
    await collect(loose, "hi")
    assert runaway.streamed == 1 + 8 and loose_tool.calls == [{"text": "a" + " " * (4 * INPUT_WHITESPACE_RUN) + "b"}]

    text_level = Runaway()  # never ends: cut under "text" too — no level but "off" leaves an input unguarded
    cut_loop = make_loop(FakeProvider([text_level, Say("done")]), tmp_path, tools=[FakeTool("Update")])
    cut_loop.degenerate_guard = "text"
    events = await asyncio.wait_for(collect(cut_loop, "hi"), 5)
    assert text_level.closed and not any(isinstance(e, LoopError) for e in events)


async def test_the_project_s_check_is_recorded_as_one(tmp_path: Path) -> None:
    """A tool that says its call was the project's check (`ToolOutput.kind` — the tool's word; the loop never
    reads a name): a `check` record beside the `tool_result`'s — passed or failed, how long — a new record
    type, nothing existing reshaped. A tool that says nothing leaves none."""
    from dataclasses import replace

    from conftest import Call, FakeTool

    from metro.types import ToolOutput

    class Lint(FakeTool):
        def __init__(self) -> None:
            super().__init__("Lint")
            self.runs = 0

        async def run(self, args: dict[str, object], ctx: object) -> ToolOutput:
            self.runs += 1
            out = replace(await super().run(args, ctx), content="ok" if self.runs == 1 else "boom", is_error=self.runs > 1)  # type: ignore[arg-type]
            return replace(out, kind="check")

    loop = make_loop(FakeProvider([Call("Lint", {"text": "a"}), Call("Lint", {"text": "b"}), Say("done")]), tmp_path, tools=[Lint()])
    await collect(loop, "go")
    records = read_records(loop.session.path)
    checks = [r for r in records if r["type"] == "check"]
    assert [(c["turn"], c["ok"]) for c in checks] == [(1, True), (1, False)] and all(c["duration_ms"] >= 0 for c in checks)
    assert checks[0]["tool_use_id"] != checks[1]["tool_use_id"] and len([r for r in records if r["type"] == "tool_result"]) == 2
    plain = make_loop(FakeProvider([Call("echo", {"text": "a"}), Say("done")]), tmp_path, tools=[FakeTool("echo")])
    await collect(plain, "go")
    assert not [r for r in read_records(plain.session.path) if r["type"] == "check"]


async def test_a_repeat_that_stops_on_its_own_is_an_answer(tmp_path: Path) -> None:
    """The guard's boundary: it is for a stream that does not stop. Three copies and the message ends,
    or moves on — an answer, however odd; nothing is cut and no turn ends (the guard looks every 40
    characters, and never at a finished message)."""
    for text in ("I must stop\nI must stop\nI must stop", "I must stop\nI must stop\nI must stop\n" + "Then the fix: " + "x" * 50):
        loop = make_loop(FakeProvider([Say(text)]), tmp_path)
        events = await collect(loop, "go")
        assert not any(isinstance(e, LoopError) for e in events) and loop.messages[-1].text == text


async def test_a_session_on_a_later_day_is_told_today_under_its_prompt(tmp_path: Path) -> None:
    """N2 of the gap list (2026-12-18): the system prompt is frozen with its `Date:`, so a session that runs on
    into a later day dated everything by the day it began — 107 of 431 recorded turns. `prompts.date_note` goes
    under each prompt, where a hook's context goes: on the wire and in the record, never in the echo."""
    import datetime as dt

    from metro.prompts import DATE_NOTE, date_note, environment_block, prompt_check
    from metro.recap import question_line
    from metro.text import split_hook_note

    composed = environment_block(tmp_path, now=dt.datetime(2000, 1, 2))
    assert (
        prompt_check(composed) is None and prompt_check(environment_block(tmp_path, check="make fast")) == "make fast"
    )  # the transcript's witness of a declared check
    assert date_note(composed, dt.date(2000, 1, 2)) == "" and date_note("sys", dt.date.today()) == ""  # its own day; no `Date:`
    note = DATE_NOTE.format(today=dt.date.today().isoformat(), dated="2000-01-02")
    assert date_note(composed, dt.date(2000, 1, 3)) == DATE_NOTE.format(today="2000-01-03", dated="2000-01-02")

    loop = make_loop(FakeProvider([Say("dated")]), tmp_path)
    loop.system = composed
    await collect(loop, "what day is it?")
    assert loop.messages[0].text == f"what day is it?\n\n{note}"
    assert split_hook_note(loop.messages[0].text) == ("what day is it?", [note.split("\n", 1)[1]])  # the typed words, the note as a row
    assert question_line(f"\n\n{note}") is None  # a prompt that was a picture alone: the note is not what was asked
    first_day = make_loop(FakeProvider([Say("first day")]), tmp_path)
    first_day.system = environment_block(tmp_path, now=dt.datetime.now())
    await collect(first_day, "and now?")
    assert first_day.messages[0].text == "and now?"


async def test_a_no_with_words_rides_the_result(tmp_path: Path) -> None:
    """N9 (2026-12-19): a front-end sets `denied_why` before it resolves the future False, and the result the model
    reads is "Permission denied by user: <the words>" — the bare text when none were given, as ever."""
    from conftest import AskAll

    tool = FakeTool("Write")
    loop = make_loop(FakeProvider([Call("Write", {"text": "x"}), Say("ok")]), tmp_path, tools=[tool], permissions=AskAll())
    seen: list[str] = []

    async def run() -> None:
        async for ev in loop.run_turn("hi"):
            if isinstance(ev, PermissionRequest):
                seen.append(ev.denied_why)
                ev.denied_why = "not the right file — fix src/ instead"
                ev.future.set_result(False)

    await run()
    r = loop.messages[2].tool_results()[0]
    assert tool.calls == [] and r.is_error
    assert r.content == "Permission denied: by the user: not the right file — fix src/ instead"
    assert seen == [""]  # the field is the front-end's to fill: empty until it does
    bare = make_loop(FakeProvider([Call("Write", {"text": "x"}), Say("ok")]), tmp_path, tools=[FakeTool("Write")], permissions=AskAll())

    async def run_bare() -> None:
        async for ev in bare.run_turn("hi"):
            if isinstance(ev, PermissionRequest):
                ev.future.set_result(False)  # a no with no words: the text as ever

    await run_bare()
    assert bare.messages[2].tool_results()[0].content == "Permission denied: Permission denied by user"  # the old text, doubled as ever


async def test_a_model_s_prices_come_from_its_family_and_a_priced_none_is_said_once(tmp_path: Path) -> None:
    """`prices_for` finds a model by its family stem (`glm-5.4[1m]`, `zai/glm-5.4`, upper-case) and a model
    nobody priced is a row on the turn's `TurnFinished` — once a session per id — where it was a silent
    $0.0000 (2026-12-20: every cost in the record was zero)."""
    provider = FakeProvider([Say("done"), Say("again"), Say("thrice")])
    loop = make_loop(provider, tmp_path)
    assert loop.prices_for("glm-5.4[1m]") == loop.prices_for("glm-5.4")
    assert loop.prices_for("zai/GLM-5.4") == loop.prices_for("glm-5.4")
    loop.model = "mystery-7b"
    notes = []
    for _ in range(3):
        async for ev in loop.run_turn("hi"):
            if isinstance(ev, TurnFinished):
                notes.append(ev.note)
    assert "no prices for `mystery-7b`" in notes[0] and notes[1] == notes[2] == "", notes


async def test_a_spend_notice_is_off_by_default_and_then_one_a_crossing_each_doubling(tmp_path: Path) -> None:
    """H31 (2026-12-20), the user's shape: "I only have rate limits, no pricing can be applied. Make this
    optional." The unit is context re-sent — input and cache reads, a rate limit's — and a row, never an
    end: off by default; on, one at the threshold and one at each doubling, with the steps so far. The
    fake's step reports 100 fresh + 50 cached: 150 of context a step."""
    from metro.types import SpendNotice

    tool = FakeTool("probe")  # a step a `Call`: a `Say` ends the turn
    script = [Call("probe", {"text": str(i)}) for i in range(4)] + [Say("done")]  # 5 steps, 150 of context each
    loop = make_loop(FakeProvider([*script]), tmp_path, tools=[tool])
    off = [ev for ev in await collect(loop, "hi") if isinstance(ev, SpendNotice)]
    assert off == []

    script = [Call("probe", {"text": str(i)}) for i in range(4)] + [Say("done")]
    loop = make_loop(FakeProvider([*script]), tmp_path, tools=[tool], spend_warn_tokens=300)
    notes = [ev async for ev in loop.run_turn("hi") if isinstance(ev, SpendNotice)]
    assert [(n.tokens, n.steps, n.next_at) for n in notes] == [(300, 2, 600), (600, 4, 1200)], notes


def test_the_spend_row_is_one_wording_for_every_front_end() -> None:
    from metro.status import spend_row
    from metro.types import SpendNotice

    assert spend_row(SpendNotice(16_000_000, 140, 32_000_000)) == "⚠ this turn: 16.0M of context re-sent · 140 steps · next at 32.0M"


def test_spend_warn_tokens_is_a_top_level_scalar_off_by_default(tmp_path: Path) -> None:
    from metro.config import Config, ConfigError, load_config

    assert Config().spend_warn_tokens == 0
    f = tmp_path / "c.toml"
    f.write_text("spend_warn_tokens = 20000000\n")
    assert load_config([f]).spend_warn_tokens == 20_000_000
    f.write_text("spend_warn_tokens = -1\n")
    with pytest.raises(ConfigError, match="must be an integer >= 0"):
        load_config([f])
