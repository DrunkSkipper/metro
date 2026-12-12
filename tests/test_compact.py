"""Compaction: threshold, boundary-safe split, fast-model summary, record + replay, failures."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import Call, Fail, FakeProvider, FakeTool, Hold, Say, collect, make_loop, retryable

from metro.compact import Compactor, estimate_tokens, expected_summary_chars, render_transcript
from metro.loop import assert_pairing
from metro.provider import ProviderError
from metro.session import read_records, replay
from metro.types import (
    CompactionFinished,
    CompactionProgress,
    CompactionStarted,
    LoopError,
    Message,
    Prices,
    Role,
    StopReason,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    TurnFinished,
    Usage,
    user_message,
)


def history(n_turns: int = 4) -> list[Message]:
    """n user turns; the last ends in a tool pair — the boundary a split must never cut."""
    msgs: list[Message] = []
    for i in range(n_turns):
        msgs.append(user_message(f"question {i}"))
        if i == n_turns - 1:
            msgs.append(
                Message(
                    role=Role.ASSISTANT,
                    content=[
                        TextBlock("let me check"),
                        ToolUseBlock(f"t{i}", "echo", {"text": str(i)}),
                    ],
                    stop_reason=StopReason.TOOL_USE,
                )
            )
            msgs.append(user_message(blocks=[ToolResultBlock(f"t{i}", "result")]))
            msgs.append(
                Message(
                    role=Role.ASSISTANT,
                    content=[TextBlock(f"final answer {i}")],
                    stop_reason=StopReason.END_TURN,
                )
            )
        else:
            msgs.append(
                Message(
                    role=Role.ASSISTANT,
                    content=[TextBlock(f"answer {i}")],
                    stop_reason=StopReason.END_TURN,
                )
            )
    return msgs


def test_split_never_cuts_a_tool_pair() -> None:
    msgs = history(4)
    c = Compactor(limit=1000, keep_turns=2)
    split = c.split_index(msgs)
    assert split is not None and msgs[split].text == "question 2"
    assert msgs[split - 1].role is Role.ASSISTANT and not msgs[split - 1].tool_uses()
    kept = msgs[split:]
    assert kept[-3].tool_uses() and kept[-2].tool_results()  # the pair stays together
    assert Compactor(limit=1000, keep_turns=2).split_index(msgs[:2]) is None
    assert Compactor(limit=1000, keep_turns=5).split_index(msgs) is None


def test_render_and_estimate() -> None:
    msgs = history(2)
    text = render_transcript(msgs)
    assert "[user] question 0" in text and "[assistant] answer 0" in text
    assert '[assistant] → echo({"text": "1"})' in text and "[tool] result" in text
    long = user_message(blocks=[ToolResultBlock("t", "x" * 1000)])
    assert "…" in render_transcript([long])
    assert estimate_tokens(msgs) > 0


async def test_compaction_replaces_history_and_records(tmp_path: Path) -> None:
    tool = FakeTool("echo")
    fake = FakeProvider([Call("echo", {"text": "1"}), Say("done"), Say("again")])
    loop = make_loop(fake, tmp_path, tools=[tool], prices={"fast": Prices(input=1.0)})
    hist = history(4)
    loop.messages[:] = hist
    loop.turn = 4
    compactor = Compactor(limit=130, compact_at=0.8, keep_turns=2, fast_model="fast")
    loop.compactor = compactor
    events = await collect(loop, "question 4")
    kinds = [type(e).__name__ for e in events]
    assert "CompactionStarted" in kinds and "CompactionFinished" in kinds
    assert len(fake.complete_requests) == 1
    req = fake.complete_requests[0]
    assert req["model"] == "fast" and "question 0" in req["messages"][0].text and "answer 2" in req["messages"][0].text
    assert "question 3" not in req["messages"][0].text  # kept turns are not summarized
    msgs = loop.messages
    assert msgs[0].text == "<summary>\nsummary\n</summary>"
    assert [m.text for m in msgs if m.role is Role.USER and not m.tool_results()] == [
        "<summary>\nsummary\n</summary>",
        "question 3",
        "question 4",
    ]
    assert_pairing(msgs)
    rec = next(r for r in read_records(loop.session.path) if r["type"] == "compaction")
    assert rec["summarized_ids"] == [m.id for m in hist[:6]]  # q0..q2 with their answers
    # compaction fired after the first response pushed the context over the threshold, so the
    # kept tail also carries this turn's user message and its tool pair
    assert rec["kept_ids"][:4] == [m.id for m in hist[6:]] and len(rec["kept_ids"]) == 7
    assert rec["before"] == 155 and rec["after"] > 0
    assert rec["usage"]["input_tokens"] == 50
    finished = [e for e in events if isinstance(e, TurnFinished)][-1]
    assert finished.usage.total_input == 150 * 2 + 50  # two responses + the summary request
    assert finished.cost_usd == pytest.approx(50 * 1.0 / 1e6)
    # replay applies the record
    replayed = replay(read_records(loop.session.path))
    assert replayed[0].id == rec["summary_id"] and replayed[0].text.startswith("<summary>")


async def test_forced_compaction_with_focus(tmp_path: Path) -> None:
    fake = FakeProvider([Say("x")])
    loop = make_loop(fake, tmp_path)
    loop.messages[:] = history(3)
    compactor = Compactor(limit=10**9, keep_turns=1)
    loop.compactor = compactor
    assert compactor.should_compact(loop) is False  # below the threshold
    events = []
    async for ev in compactor.compact(loop, focus="keep the ticket ids"):
        events.append(ev)
    assert isinstance(events[0], CompactionStarted) and isinstance(events[1], CompactionFinished)
    assert "keep the ticket ids" in fake.complete_requests[0]["messages"][0].text
    assert [m.text for m in loop.messages if m.role is Role.USER and not m.tool_results()] == [
        "<summary>\nsummary\n</summary>",
        "question 2",
    ]
    events = []
    async for ev in compactor.compact(loop):
        events.append(ev)
    assert events == []  # nothing left to compact


async def test_a_cut_step_is_weighed_as_the_wire_sends_it(tmp_path: Path) -> None:
    """A call cut at max_tokens keeps its partial input in the transcript, under `_raw`; the wire sends an
    empty input for it, and the compaction's `after` weighs that: 2026-12-11, one degenerate `Update`
    streamed 64k output tokens of whitespace (32.5M chars) and `/compact` read "compacted 441.4k → 8.3M
    tokens"."""
    raw = ToolUseBlock("c0", "Update", {"_raw": " " * 400_000})
    answered = user_message(blocks=[ToolResultBlock("c0", "tool input truncated at max_tokens; re-issue with smaller args", True)])
    hist = [
        user_message("question 0"),
        Message(role=Role.ASSISTANT, content=[TextBlock("answer 0")], stop_reason=StopReason.END_TURN),
        user_message("question 1"),
        Message(role=Role.ASSISTANT, content=[raw], stop_reason=StopReason.MAX_TOKENS),
        answered,
    ]
    assert estimate_tokens(hist) < 100
    whole = Message(role=Role.ASSISTANT, content=[ToolUseBlock("c1", "Update", {"text": "x" * 4000})], stop_reason=StopReason.TOOL_USE)
    assert estimate_tokens([whole]) > 1000  # a call that ran whole is weighed by its input: the cut step is the exception
    loop = make_loop(FakeProvider([Say("x")]), tmp_path)
    loop.messages[:] = hist
    loop.context_used = 500_000
    events = [ev async for ev in Compactor(limit=10**9, keep_turns=1).compact(loop)]
    finished = events[-1]
    assert isinstance(finished, CompactionFinished)
    assert finished.before == 500_000 and finished.after < 100 and loop.context_used == finished.after
    rec = next(r for r in read_records(loop.session.path) if r["type"] == "compaction")
    assert rec["after"] == finished.after
    runaway = [
        user_message("q"),
        Message(role=Role.ASSISTANT, content=[ToolUseBlock("c2", "Update", {"_raw": " " * 400_000})], stop_reason=StopReason.DEGENERATE),
        user_message(blocks=[ToolResultBlock("c2", "cut", True)]),
    ]
    assert estimate_tokens(runaway) < 100  # the guard's cut of a runaway input weighs as the endpoint's


def test_expected_summary_chars_follows_the_measured_curve() -> None:
    """The three real compactions (2.5k → 1.3k, 310k → 4.8k, 1.17M → 7.0k chars) fall within a
    tenth of the power law, and the summary's own `max_tokens` caps it."""
    assert expected_summary_chars(2_460, 4096) == pytest.approx(1_309, rel=0.12)
    assert expected_summary_chars(310_537, 4096) == 4770
    assert expected_summary_chars(1_175_409, 4096) == pytest.approx(7_037, rel=0.05)
    assert expected_summary_chars(10**9, 1000) == 4000


async def test_progress_reports_the_summarys_chars(tmp_path: Path) -> None:
    """While the summary streams, `CompactionProgress` carries its chars so far against the
    expected length; the report stops the moment the request is done. The fake holds its second
    chunk until the test has seen two reports: a handshake, not a timed sleep."""
    seen = asyncio.Event()

    class Streaming(FakeProvider):
        async def complete(self, *, on_text: Callable[[str], None] | None = None, **kw: object) -> Message:
            assert on_text is not None
            on_text("## Goal\n")
            await seen.wait()
            on_text("- one\n")
            return await super().complete(**kw)  # type: ignore[arg-type]

    loop = make_loop(Streaming([Say("x")]), tmp_path)
    hist = history(3)
    loop.messages[:] = hist
    compactor = Compactor(limit=10**9, keep_turns=1)
    split = compactor.split_index(hist)
    assert split is not None
    expected = expected_summary_chars(len(render_transcript(hist[:split])), 4096)
    events = []
    async for ev in compactor.compact(loop):
        events.append(ev)
        if len([e for e in events if isinstance(e, CompactionProgress)]) >= 2:
            seen.set()
    progress = [e for e in events if isinstance(e, CompactionProgress)]
    assert len(progress) == 2 and all(e.chars == len("## Goal\n") and e.expected == expected for e in progress)
    assert isinstance(events[-1], CompactionFinished) and loop.messages[0].text == "<summary>\nsummary\n</summary>"


async def test_cancel_takes_the_summary_request_down(tmp_path: Path) -> None:
    """A Ctrl-C while the summary streams cancels the request with the generator: no request
    outlives the compaction it belonged to."""
    started, cancelled = asyncio.Event(), asyncio.Event()

    class Stuck(FakeProvider):
        async def complete(self, *, on_text: Callable[[str], None] | None = None, **kw: object) -> Message:
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return await super().complete(**kw)  # type: ignore[arg-type]

    loop = make_loop(Stuck([Say("x")]), tmp_path)
    loop.messages[:] = history(3)
    compactor = Compactor(limit=10**9, keep_turns=1)

    async def run() -> None:
        async for _ in compactor.compact(loop):
            pass

    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), 5)
    assert all(m.role is not Role.USER or "<summary>" not in m.text for m in loop.messages)  # untouched


async def test_summary_failure_leaves_history_untouched(tmp_path: Path, fast_sleep: list) -> None:
    fake = FakeProvider([Fail(retryable("fast model down")) for _ in range(6)])
    loop = make_loop(fake, tmp_path)
    loop.messages[:] = history(4)
    loop.compactor = Compactor(limit=130, keep_turns=2)
    loop.context_used = 130
    loop.fast_model = "fast"
    events = await collect(loop, "question 4")
    errs = [e for e in events if isinstance(e, LoopError)]
    assert errs and "fast model down" in errs[0].message
    assert next(m.text for m in loop.messages if m.role is Role.USER) == "question 0"
    assert not [r for r in read_records(loop.session.path) if r["type"] == "compaction"]


def test_threshold() -> None:
    assert Compactor(limit=1000, compact_at=0.8).threshold() == 800


def test_the_soft_ceiling_is_a_floor_and_off_at_zero() -> None:
    """`should_compact_turn_end`: a token count, lower than the cliff (`limit * compact_at`); 0 switches it off."""
    off = Compactor(limit=1000, compact_at=0.8)
    on = Compactor(limit=1000, compact_at=0.8, turn_end_floor=250)
    loop = SimpleNamespace(context_used=300, messages=history(4))
    assert not off.should_compact_turn_end(loop) and on.should_compact_turn_end(loop)
    loop.context_used = 249
    assert not on.should_compact_turn_end(loop)  # under the floor: the next prompt starts as it is
    loop.context_used = 999_999
    loop.messages = history(2)  # too little to split: the last `keep_turns` stay whole, whatever the count
    assert not on.should_compact_turn_end(loop)


async def test_a_turn_ending_over_the_floor_is_compacted_before_the_next_prompt(tmp_path: Path) -> None:
    """The soft ceiling (2026-12-12): a turn that ends well above `compact_turn_end` is compacted after its
    `TurnFinished` — the answer is on screen, the turn's record is written — and the next prompt starts on
    the summary. The frontends' context count is the compacted one: `CompactionFinished` follows the turn's
    own event, and the status model reads the last one."""
    tool = FakeTool("echo")
    fake = FakeProvider([Say("first answer"), Say("second answer")])
    loop = make_loop(fake, tmp_path, tools=[tool])
    hist = history(4)
    loop.messages[:] = hist
    loop.turn = 4
    loop.compactor = Compactor(limit=10**9, compact_at=0.8, turn_end_floor=100, keep_turns=2)
    events = await collect(loop, "question 4")
    kinds = [type(e).__name__ for e in events]
    turn_end = max(i for i, k in enumerate(kinds) if k == "TurnFinished")  # one a turn: its own end, before the compaction's
    assert kinds[turn_end + 1 :] == ["CompactionStarted", "CompactionFinished"]  # the turn is closed, then the summary
    assert [m.text for m in loop.messages if m.role is Role.USER and not m.tool_results()][:1] == ["<summary>\nsummary\n</summary>"]
    assert loop.context_used < 100 and assert_pairing(loop.messages) is None
    finished = events[turn_end]
    assert finished.context_used >= 100  # the turn's own event carries the turn's own count
    recs = [r["type"] for r in read_records(loop.session.path)]
    assert recs.index("compaction") > recs.index("turn_end")  # the turn is closed first: its record, then the compaction's


async def test_a_turn_ending_under_the_floor_or_badly_is_left_alone(tmp_path: Path) -> None:
    """Under the floor nothing fires; a cancelled turn or a failed one is never summarised away — its
    context is what the user needs to see what went wrong, and a Ctrl-C is a stop, not a continuation."""
    for script, floor in (([Say("ok")], 10**9), ([Fail(ProviderError("400 bad"))], 100)):
        loop = make_loop(FakeProvider(list(script)), tmp_path)
        loop.messages[:] = history(4)
        loop.turn = 4
        loop.compactor = Compactor(limit=10**9, compact_at=0.8, turn_end_floor=floor, keep_turns=2)
        events = await collect(loop, "question 4")
        assert not any(isinstance(e, CompactionStarted) for e in events)
        assert len(loop.messages) > 4 and loop.messages[0].text != "<summary>\nsummary\n</summary>"

    hold = Hold("half an answer")
    loop = make_loop(FakeProvider([hold]), tmp_path)
    loop.messages[:] = history(4)
    loop.turn = 4
    loop.compactor = Compactor(limit=10**9, compact_at=0.8, turn_end_floor=100, keep_turns=2)
    run = asyncio.ensure_future(collect(loop, "question 4"))
    async with asyncio.timeout(5):
        while not hold.holding.is_set():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    run.cancel()
    (events,) = await asyncio.gather(run, return_exceptions=True)
    assert not any(isinstance(e, CompactionStarted) for e in events) and events[-1].cancelled


_ = Usage


def test_keep_turns_is_clamped_to_one() -> None:
    msgs = history(3)
    assert Compactor(limit=10, keep_turns=0).split_index(msgs) == Compactor(limit=10, keep_turns=1).split_index(msgs)
