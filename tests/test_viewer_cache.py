"""`ViewerCache`: the memo must not outlive what it was made from (the architecture sweep's repro)."""

from __future__ import annotations

import asyncio

from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.theme import MONOKAI, Theme
from metro.transcript import ViewerCache
from metro.types import Message, Role, TextBlock, user_message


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


async def _warmed(messages: list, printer: _Printer) -> ViewerCache:
    cache = ViewerCache(messages=lambda: messages, printer=lambda: printer, stopping=lambda: False)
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
