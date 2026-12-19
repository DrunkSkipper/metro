"""The recorded sessions as data (`metro.records`) and the reading over them (`metro stats`): a transcript's records
into its turns — the prompt, where it came from, each call with its outcome, the usage, the end — and the report as
one text (2026-12-08: until then every scan re-implemented the join)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from pathlib import Path
from typing import Any, ClassVar

import pytest
from conftest import Calls, FakeProvider, FakeTool, Say, collect, make_loop

from metro.cli import main
from metro.records import Call, Step, Turn, read_turns, sessions, timeline, turns, writer_zone
from metro.session import read_records
from metro.stats import cmd_category, norm, step_kind, summary
from metro.tools import ToolContext, ToolOutput


@pytest.fixture
def recorded(tmp_path: Path) -> Path:
    """A session of two turns, recorded: the first from the chat, two calls in one step — a read and the project's
    check — then an answer; the second a bare answer."""

    class Check:
        name, description = "bash", "the project's check"  # a name from before the renames: `norm` puts it right
        is_read_only = False
        input_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}

        async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
            return ToolOutput("ok", kind="check")  # the tool's word, as `Bash` gives it

    fake = FakeProvider([Calls(("Read", {"path": "a.py"}), ("bash", {"command": "make fast"})), Say("done"), Say("again")])
    loop = make_loop(fake, tmp_path, tools=[FakeTool("Read"), Check()])
    asyncio.run(_record(loop))
    return loop.session.path


async def _record(loop) -> None:
    await collect(loop, "[from telegram] do it")
    await collect(loop, "again")


def test_a_transcript_reads_into_its_turns(recorded: Path) -> None:
    (path,) = sessions()
    assert path == recorded and sessions("99990101") == []  # from a date on: a session's id starts with its date
    t1, t2 = turns(read_records(recorded))
    assert (t1.number, t1.origin, t1.prompt) == (1, "telegram", "do it") and (t2.number, t2.origin, t2.prompt) == (2, "terminal", "again")
    assert len(t1.steps) == 2 and t1.steps[0].text == 0 and t1.steps[1].text == 4 and isinstance(t1.steps[0], Step)
    assert [c.tool for c in t1.calls] == ["Read", "bash"] and t1.calls[1].is_check and not t1.calls[0].is_check  # the `check` record's word
    assert isinstance(t1.calls[1], Call) and t1.calls[1].result == "ok" and t1.calls[1].chars == 2 and t1.calls[1].duration_ms >= 0
    assert t1.stop == "end_turn" and t1.seconds >= 0 and t1.tokens_out == 10 and t1.kind == ""  # no `turn_kind` record: the recap said none
    assert len(t2.steps) == 1 and t2.calls == [] and read_turns(recorded) == [t1, t2]
    assert (
        turns(
            [
                {"type": "turn_start", "turn": 3, "ts": "2026-12-08T10:00:00"},
                {"type": "turn_kind", "kind": "fix", "size": "small", "origin": "terminal"},
            ]
        )[0].kind
        == "fix"
    )


def test_the_reading_over_those_turns(recorded: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = summary()
    assert text.startswith("sessions 1 · user turns 2 · api steps 3 · tool calls 2\n")
    assert "  Read                                " in text and "  Bash                               " in text  # names across the renames
    assert "checks: 1 runs" in text and "turns kinded" not in text and "again" in summary(verbose=True)
    assert main(["stats", "--since", "99990101"]) == 0 and capsys.readouterr().out.startswith("sessions 0 · user turns 0")
    assert (
        norm("read_file") == "Read" and cmd_category("git status --short") == "git-status" and cmd_category("uv run pytest -q") == "check"
    )
    # a compound command is its own: its seconds belong to the whole chain, never to one word of it (2026-12-19:
    # an ngfw day's 2-minute sbx syncs were booked under `git-status` — 221 "calls", 1 of them plain)
    assert (
        cmd_category("cd x && git status")
        == cmd_category("ssh sbx 'git status'")
        == cmd_category("rsync -a . sbx:x && git status")
        == "compound"
    )
    assert (
        step_kind(Step([Call("Bash", {"command": "make test"})])) == "check"
        and step_kind(Step([], text=300)) == "answer"
        and step_kind(Step([], text=10)) == "think-only"
    )


async def test_a_refused_call_is_an_error_in_the_reading(tmp_path: Path) -> None:
    """A call the loop refuses — invalid arguments, a denial — gets its error block and no `tool_result` record
    (`loop.py`: the calls that ran are recorded as one). The reading took `is_error` from that record alone, so a
    refused check read as a passed one to the fold that says an edit went unchecked (2026-12-18, a probe:
    `edits unchecked: 0 of 1`). The block says it."""
    loop = make_loop(
        FakeProvider([Calls(("echo", {"wrong": "x"})), Say("done")]), tmp_path, tools=[FakeTool("echo")]
    )  # `Call` here is the reading's, not the script's
    await collect(loop, "go")
    loop.session.close()
    (call,) = read_turns(loop.session.path)[0].calls
    assert call.is_error and "invalid arguments" in call.result


# -- a turn's timeline, and the transcript's two clocks (N7, 2026-12-19)


def _stamp(epoch: float, zone: float | None = None) -> str:
    """An ISO `ts` as the writer makes it: local time, naive (`session.append`) — this machine's zone unless one is
    given, so a hand-made record reads true beside the ones a test's own session wrote here."""
    z = -time.timezone if zone is None else zone
    return dt.datetime.fromtimestamp(epoch + z, dt.UTC).replace(tzinfo=None).isoformat(timespec="milliseconds")


def test_the_writer_s_zone_is_measured_from_the_transcript_itself() -> None:
    """A `message` record's `ts` is `time.time()` (UTC); every other record's is `datetime.now()`, local and naive.
    Read as written, a span over the two is off by the writer's zone off the writer's machine — every `metro stats`
    model-second in the sandbox and in CI was. `writer_zone` reads it off the file: the median of (ISO as UTC, less
    the float beside it) over adjacent pairs, to the quarter hour; 0.0 where no pair exists."""
    base = 1_797_600_000.0
    records = [{"type": "turn_start", "ts": _stamp(base, 10800.0), "turn": 1}]  # written in Moscow
    for n in range(5):  # an assistant message (float, UTC) then its result (ISO, local): the two clocks, adjacent
        records += [
            {
                "type": "message",
                "role": "assistant",
                "ts": base + 10 + n,
                "content": [{"type": "tool_use", "id": f"c{n}", "name": "Read", "input": {}}],
            },
            {"type": "tool_result", "tool_use_id": f"c{n}", "ts": _stamp(base + 11 + n, 10800.0), "duration_ms": 1000},
        ]
    assert writer_zone(records) == 10800.0  # read off the file, whatever machine reads it  # read off the file, on any machine
    assert writer_zone([{"type": "x", "ts": _stamp(base, 10800.0)}]) == 0.0  # nothing to measure
    assert writer_zone([]) == 0.0
    # and the reading is right in any zone: the span from the turn's start (ISO) to its first message (float)
    (t,) = turns(records, writer_zone(records))
    assert t.steps[0].seconds == pytest.approx(10.0)  # with the zone: from the start (ISO) to the first message (float)
    (t,) = turns(records)  # without: the ISO read as UTC, three hours ahead of the float — clamped to zero
    assert t.steps[0].seconds == 0.0


def test_the_timeline_buckets_a_turn_s_seconds_model_tools_union_and_the_rest() -> None:
    """`timeline`: the model's seconds from its steps; the tools' as the *union* of the calls' spans (four reads in
    parallel are their longest, not their sum); the rest is wait. A call over ten minutes is named: the machine
    slept under it — its `duration_ms` holds the sleep, and a reader should say so, not hide it in "wait"."""
    mk = lambda at, ms: Call("Read", {}, duration_ms=ms, at=at)  # noqa: E731
    t = Turn(
        1,
        steps=[
            Step([mk(0.0, 60_000), mk(0.0, 50_000), mk(0.0, 40_000)], seconds=30.0),  # three in parallel: 60 s, not 150
            Step([mk(60.0, 700_000)], seconds=20.0),  # one call, eleven minutes: asleep under it
            Step([], seconds=10.0),
        ],
        seconds=1000.0,
    )
    t.model = 60.0
    sp = timeline(t)
    assert sp.model == 60.0 and sp.tools == 760.0 and sp.wait == pytest.approx(180.0)
    assert sp.asleep == ["Read"][:0]  # a Read: not a call a sleep hides under — the mark is for Bash/Task only
    t.steps[1].calls[0].tool = "Bash"
    assert timeline(t).asleep == ["Bash"]


def test_the_timeline_flag_prints_the_last_turns_buckets_and_slowest_calls(recorded: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`metro sessions <id> --timeline`: a row a turn — its minutes, the bar of the three buckets — and under it
    the calls that took the longest, where they sat in the turn. The text is printed with no markup: a command's
    `[` is text, never a rich tag. A scripted turn runs in well under a second: its row is the short one; a third
    turn is appended by hand — the two clocks as the writer makes them, real durations — for the full row."""
    base = 1_797_600_000.0
    with recorded.open("a") as fh:
        fh.write(json.dumps({"type": "turn_start", "turn": 3, "ts": _stamp(base)}) + "\n")
        fh.write(
            json.dumps({"type": "message", "role": "user", "ts": base, "content": [{"type": "text", "text": "a [bracketed] prompt"}]})
            + "\n"
        )
        fh.write(
            json.dumps(
                {
                    "type": "message",
                    "role": "assistant",
                    "ts": base + 120,
                    "content": [{"type": "tool_use", "id": "c9", "name": "Bash", "input": {"command": "make check [all]"}}],
                }
            )
            + "\n"
        )
        fh.write(
            json.dumps({"type": "tool_result", "tool_use_id": "c9", "ts": _stamp(base + 1020), "duration_ms": 900_000, "content": "ok"})
            + "\n"
        )
        fh.write(json.dumps({"type": "turn_end", "turn": 3, "ts": _stamp(base + 1100), "stop_reason": "end_turn"}) + "\n")
    assert main(["sessions", recorded.stem[:15], "--timeline", "1"]) == 0
    out = capsys.readouterr().out
    assert "turn 3 · a [bracketed] prompt" in out and "turn 2" not in out  # the last one alone, the prompt's `[` as text
    row = out.split("\n")[1]
    assert "min · " in row and "model 2.0" in row and "tools 15.0" in row and "wait 1.3" in row and "[cyan]" not in out
    assert "900s @  2.0min  Bash  'make check [all]' [10+ min: asleep?]" in out  # a shell call that long: asleep under it
    assert main(["sessions", recorded.stem[:15], "--timeline", "99"]) == 0
    out = capsys.readouterr().out
    assert "turn 1 · do it\n     0 s\n" in out  # the scripted turns: too short for a bar, said in seconds
