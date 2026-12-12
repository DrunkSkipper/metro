"""`ViewerCache`: the memo must not outlive what it was made from (the architecture sweep's repro)."""

from __future__ import annotations

import asyncio
import time

from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.theme import MONOKAI, Theme
from metro.types import Message, Role, TextBlock, ToolResultBlock, ToolUseBlock, user_message
from metro.viewer import ViewerCache


class _Printer:
    def __init__(self) -> None:
        self.live_text = ""
        self.uncommitted_thinking = ""
        self.code_theme = "ansi_dark"
        self.theme = MONOKAI


def _text(rows: list) -> str:
    return "".join(fragment_list_to_text(line) for line in rows)


def _messages() -> list:
    return [user_message("one"), Message(Role.ASSISTANT, [TextBlock("answer one")]), user_message("two")]


async def _warmed(messages: list, printer: _Printer, closing: object = None) -> ViewerCache:
    cache = ViewerCache(messages=lambda: messages, printer=lambda: printer, stopping=lambda: False, closing=closing)  # type: ignore[arg-type]
    cache.open = True
    cache.schedule_warm()
    await asyncio.gather(cache.task)  # type: ignore[arg-type]
    return cache


async def test_a_message_replaced_in_place_re_renders() -> None:
    """The key counted; a message swapped for another of the same length left the memo as it was — the
    viewer's frame showed the old text (a probe, 2026-12-06). The identity pass runs on every call now,
    and a dropped row bumps a generation the key carries — not a tuple of every message's id, which lost
    the first frame's race with the warm-up."""
    messages = _messages()
    cache = await _warmed(messages, _Printer())
    assert "answer one" in _text(cache.lines())
    messages[1] = Message(Role.ASSISTANT, [TextBlock("the REPLACED answer")])
    rows = cache.lines()
    assert "the REPLACED answer" in _text(rows) and "answer one" not in _text(rows)


async def test_a_theme_change_renders_again_and_keeps_the_rows() -> None:
    """`/theme` is in the key (`id(theme)`): the memo goes and is built again — the rows stay (the viewer
    keeps its place, no "still rendering" note), the cache is refilled, and the next ask finds the memo.
    The rows carry class names, not baked colours — the theme's hexes are applied at paint time."""
    printer = _Printer()
    cache = await _warmed(_messages(), printer)
    assert cache.lines() is cache.lines()  # memoised
    printer.theme = Theme("other", fg="#ff0000", accent="#ff0000", tool="#ff0000")
    rows = cache.lines()
    assert "answer one" in _text(rows) and "still rendering" not in _text(rows)
    assert sorted(cache.done) == [0, 1, 2] and cache.lines() is cache.lines()  # refilled, and memoised again


async def test_the_first_call_keeps_the_warmed_tail() -> None:
    """What the wheel scenario guards (2026-12-06): the viewer opens at the end — the warmed tail stays
    on the first call, and the first frame is not the "still rendering" note."""
    cache = await _warmed(_messages(), _Printer())
    rows = cache.lines()
    assert sorted(cache.done) == [0, 1, 2] and "answer one" in _text(rows) and "still rendering" not in _text(rows)


async def test_a_running_call_is_passed_over_and_the_earlier_messages_render() -> None:
    """A message whose call has no result yet is not final — never cached — and the warm-up goes on below
    it. Until 2026-12-06 it was skipped one index at a time, so the newest final message rendered again
    and again (170 renders a second) and nothing earlier did while a tool ran: Ctrl-O under a long
    shell command sat at "… 90 earlier messages are still rendering" (the user: "very long
    rendering"). The result landing is the next TurnStep's warm-up, which takes the message then."""
    messages: list = [user_message("one"), Message(Role.ASSISTANT, [TextBlock("answer one")])]
    messages.append(Message(Role.ASSISTANT, [ToolUseBlock("c1", "Bash", {"command": "sleep 9"})]))
    cache = ViewerCache(messages=lambda: messages, printer=lambda: _Printer(), stopping=lambda: False)
    cache.open = True
    cache.schedule_warm()
    await asyncio.wait_for(asyncio.gather(cache.task), 5)  # type: ignore[arg-type]
    assert sorted(cache.done) == [0, 1]
    assert "still rendering" not in _text(cache.lines())  # the end is shown whole: the running call is drawn on demand
    messages.append(Message(Role.USER, [ToolResultBlock("c1", "ok")]))
    cache.schedule_warm()
    await asyncio.wait_for(asyncio.gather(cache.task), 5)  # type: ignore[arg-type]
    assert sorted(cache.done) == [0, 1, 2, 3]


async def test_a_stalled_main_thread_does_not_stall_the_warm_up() -> None:
    """The warm-up renders in one worker thread: nothing goes through the event loop between messages.
    Until 2026-12-06 each was a hop, so a main thread stalled between hops — a terminal slow to take
    the viewer's frames blocks it in `write` — advanced the warm-up one message per stall (41 s for 163
    messages, 3 s behind a continuous reader). The loop is blocked here until the worker thread is done, for
    at most five seconds (a fixed half second was the machine's load, not the oracle: 2026-12-11): every
    message is rendered by the time it comes back, where the hops had rendered none."""
    messages = [user_message(f"prompt {i}") for i in range(12)]
    cache = ViewerCache(messages=lambda: messages, printer=lambda: _Printer(), stopping=lambda: False)
    cache.open = True
    cache.schedule_warm()
    await asyncio.sleep(0.01)  # the task takes its first step: the thread is dispatched before the loop stands still
    deadline = time.monotonic() + 5
    while len(cache.done) < len(messages) and time.monotonic() < deadline:
        time.sleep(0.01)  # noqa: ASYNC251 — the point of the test: the loop, and every task on it, stands still
    assert len(cache.done) == len(messages)
    await asyncio.gather(cache.task)  # type: ignore[arg-type]
    assert sorted(cache.done) == list(range(12)) and "still rendering" not in _text(cache.lines())


async def test_a_turn_s_usage_line_and_recap_stand_under_its_answer_and_the_recap_lands_late() -> None:
    """The viewer draws a turn's closing rows under its answer — the usage line, then the `↳` recap — as
    the window does (the user's choice, 2026-12-07; until then the viewer had none of metro's own rows:
    the sweep's A8). The recap lands on the answer *after* the viewer has drawn it: the key says the
    recap lines as they stand, or the viewer keeps the answer's opening — the window's own defect (A1)."""
    messages = [user_message("do it"), Message(Role.ASSISTANT, [TextBlock("Opening paragraph.")])]
    printer = _Printer()
    recaps: dict[int, list[str]] = {1: ["asked: do it", "1 tool call", "Opening paragraph."]}  # the fallback, before the line lands
    closing = ({1: "in 300  · out 10  · 1 api turn  · 0.0s"}, recaps)

    def lines_now() -> tuple[dict, dict]:
        return closing[0], recaps

    cache = await _warmed(messages, printer, closing=lines_now)
    rows = [fragment_list_to_text(line) for line in cache.lines()]
    assert rows[-5:] == [
        "Opening paragraph.",
        "in 300  · out 10  · 1 api turn  · 0.0s",
        "  ↳ asked: do it",
        "  ↳ 1 tool call",
        "  ↳ Opening paragraph.",
    ]
    assert cache.lines() is cache.lines()  # memoised, closing rows and all
    recaps[1] = ["asked: do it", "1 tool call", "Git tool shipped: reads free, push asks."]  # the fast model's line, after the frame
    rows = [fragment_list_to_text(line) for line in cache.lines()]
    assert rows[-1] == "  ↳ Git tool shipped: reads free, push asks." and "  ↳ Opening paragraph." not in rows
    assert cache.lines() is cache.lines()  # and memoised again
