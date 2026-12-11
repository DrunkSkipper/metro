"""Slash completion: what the completer offers where, and the popup's rows."""

from __future__ import annotations

import io
from collections.abc import Sequence
from pathlib import Path

from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from metro.commands import COMMAND_HELP, COMMANDS
from metro.completion import (
    CompletionMenuControl,
    SlashCompleter,
    Sources,
    menu_rows,
    visible_window,
)
from metro.config import Config
from metro.repl import COMPLETION_ROWS
from metro.status import StatusTheme

EVENT = CompleteEvent(completion_requested=True)


def sources(**over: object) -> Sources:
    base: dict[str, object] = {
        "commands": {
            "help": "list the commands",
            "effort": "set the effort level",
            "exit": "leave",
        },
        "arg_hints": {"effort": " [level]"},
        "skills": lambda: [("review-full", "full review")],
        "sessions": lambda: [("abc123", "3 turns · fix the bug")],
        "models": lambda: [("glm-5.4", "GLM-5.4"), ("glm-5.3-flash", "the fast one")],
        "levels": ("low", "medium", "high"),
    }
    return Sources(**{**base, **over})  # type: ignore[arg-type]


def complete(text: str, s: Sources | None = None) -> list[tuple[str, int, str, str]]:
    """(text, start_position, display, meta) of every completion for a buffer holding `text`
    with the cursor at its end."""
    completer = SlashCompleter(s or sources())
    got = completer.get_completions(Document(text, len(text)), EVENT)
    return [(c.text, c.start_position, c.display_text, c.display_meta_text) for c in got]


def test_the_mcp_prompts_complete_after_the_skills() -> None:
    """`/server:prompt` completes with the commands and the skills, in that order; the `:` stays inside the
    word, so `/echo:` lists that server's prompts alone."""
    s = sources(prompts=lambda: [("echo:greet", "Greet someone by name."), ("echo:dialogue", "Two messages.")])
    assert [g[0] for g in complete("/", s)][-3:] == ["/review-full", "/echo:greet", "/echo:dialogue"]
    got = complete("/echo:", s)
    assert [g[0] for g in got] == ["/echo:greet", "/echo:dialogue"] and got[0][1] == -6
    assert [g[3] for g in got] == ["Greet someone by name.", "Two messages."]
    assert complete("/x", s) == []


def test_every_command_has_a_menu_description() -> None:
    assert set(COMMAND_HELP) == set(COMMANDS)


def test_first_word_completes_commands_then_skills() -> None:
    got = complete("/e")
    assert [g[0] for g in got] == ["/effort", "/exit"]  # commands in their given order
    assert got[0][1] == -2  # replaces the typed word, slash included
    assert got[0][2] == "/effort [level]"  # the arg hint is shown, never inserted
    assert got[0][3] == "set the effort level"
    assert [g[0] for g in complete("/")] == ["/help", "/effort", "/exit", "/review-full"]
    assert [g[0] for g in complete("/r")] == ["/review-full"]  # skills complete like commands
    assert complete("/review-full")[0][1] == -12
    assert complete("/he")[0][1] == -3


def test_second_word_completes_argument_values() -> None:
    assert [g[0] for g in complete("/effort ")] == ["low", "medium", "high"]
    assert complete("/effort ")[0][1] == 0  # nothing to replace: inserted at the cursor
    got = complete("/effort h")
    assert [g[0] for g in got] == ["high"] and got[0][1] == -1
    assert [g[0] for g in complete("/keys ")] == ["vi", "emacs"]
    got = complete("/queue c")
    assert [g[0] for g in got] == ["clear"] and got[0][3] == "drop the queued inputs"
    assert [g[0] for g in complete("/resume ")] == ["latest", "abc123"]
    got = complete("/model g")
    assert [(g[0], g[3]) for g in got] == [
        ("glm-5.4", "GLM-5.4"),
        ("glm-5.3-flash", "the fast one"),
    ]  # the sources' order, the name as its meta
    assert complete("/effort x") == []  # no value matches


def test_nothing_outside_a_slash_input() -> None:
    assert complete("hello") == [] and complete("") == []
    assert complete("run /usr/bin") == []  # a slash inside a prompt
    assert complete("/help extra") == []  # the command takes no values
    assert complete("/effort low ") == []  # a third word
    assert complete("/e\nmore") == []  # multi-line inputs are not completed


def test_sources_are_read_per_call() -> None:
    """Skills, sessions and models come through callables: `/reload` and new sessions show
    without rebuilding the completer."""
    calls: list[int] = []

    def skills() -> Sequence[tuple[str, str]]:
        calls.append(1)
        return [(f"skill{len(calls)}", "")]

    s = sources(skills=skills)
    assert [g[0] for g in complete("/", s)] == ["/help", "/effort", "/exit", "/skill1"]
    assert [g[0] for g in complete("/", s)] == ["/help", "/effort", "/exit", "/skill2"]


def test_visible_window_scrolls_at_the_edges() -> None:
    assert visible_window(10, None, 3, 7) == 0  # no selection: the top, whatever was shown
    assert visible_window(3, 2, 3, 0) == 0  # everything fits
    assert visible_window(10, 4, 3, 0) == 2  # the selection comes into view from below
    assert visible_window(10, 2, 3, 4) == 2  # ... and from above
    assert visible_window(10, 3, 3, 2) == 2  # visible already: the window does not move
    assert visible_window(10, 5, 3, 2) == 3  # one row at a time, like any menu
    assert visible_window(10, 9, 3, 0) == 7  # never past the end
    assert visible_window(10, 0, 3, 99) == 0  # a stale offset is ignored


def test_menu_rows_mark_the_selection_and_truncate() -> None:
    theme = StatusTheme()
    hot = theme.pt_style("cyan", bold=True)
    dim = theme.pt_style("dim")
    items = [("/help", "list the commands"), ("/exit", "leave the REPL")]
    rows = menu_rows(items, 1, 60, theme)
    assert ["".join(t for _, t in r) for r in rows] == [
        "  /help  list the commands",
        "▸ /exit  leave the REPL",
    ]
    assert [s for s, _ in rows[0]] == [dim, "", dim, dim]  # plain label, dim description
    assert [s for s, _ in rows[1]] == [hot, hot, "", dim]  # bold cyan label, plain description
    # a long description is cut with an ellipsis to the row's width: 2 + 5 + 2 + 11 = 20
    (row,) = menu_rows([("/exit", "x" * 50)], None, 20, theme)
    assert "".join(t for _, t in row) == "  /exit  " + "x" * 10 + "…"
    assert menu_rows([("/exit", "x" * 50)], None, 8, theme) == [[(dim, "  "), ("", "/exit  "), (dim, ""), (dim, "")]]


def test_menu_rows_mark_a_list_that_continues() -> None:
    theme = StatusTheme()
    items = [("/a", ""), ("/b", ""), ("/c", ""), ("/d", ""), ("/e", "")]
    two = menu_rows(items[2:4], 3, 40, theme, start=2, total=5)  # rows 2-3 of 5, /d selected
    assert [r[-1] for r in two] == [(theme.pt_style("dim"), " ↑"), (theme.pt_style("dim"), " ↓")]
    one = menu_rows(items[3:4], None, 40, theme, start=3, total=5)  # one row, both sides hidden
    assert one[0][-1] == (theme.pt_style("dim"), " ↕")


async def test_repl_wires_the_completer_and_the_popup(tmp_path: Path) -> None:
    from conftest import FakeProvider

    from metro.app import build_runtime
    from metro.repl import Repl

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        repl = Repl(Config(), tmp_path, runtime=rt, out=io.StringIO(), history=None)
        assert repl.pt.completer is repl.completer
        assert list(repl.completer.sources.commands) == sorted(COMMANDS)  # alphabetical
        buf = repl.pt.default_buffer
        assert not repl._slash_input()()  # an empty buffer never completes
        buf.insert_text("/e", fire_event=False)  # fire_event would need a running app
        assert repl._slash_input()() and buf.text == "/e"
        menu = repl.pt.menu  # ConditionalContainer → Window → control
        control = menu.content.content
        assert isinstance(control, CompletionMenuControl) and control.max_rows == COMPLETION_ROWS == 6
        from prompt_toolkit.layout import ConditionalContainer

        main = next(c for c in repl.pt.app.layout.container.children[1].content.content.children if isinstance(c, ConditionalContainer))
        rows = main.alternative_content.content.children  # prompt rows, popup, rule, input, search
        assert rows[1] is menu and rows[2].char == "─"  # right above the input's upper rule
    finally:
        await rt.aclose()


async def test_popup_rows_do_not_depend_on_the_status_line(tmp_path: Path) -> None:
    """Above the input, the list has its six rows with or without a toolbar."""
    from dataclasses import replace

    from conftest import FakeProvider

    from metro.app import build_runtime
    from metro.repl import Repl

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    try:
        cfg = replace(Config(), no_status=True)
        repl = Repl(cfg, tmp_path, runtime=rt, out=io.StringIO(), history=None)
        assert repl.pt.menu.content.content.max_rows == COMPLETION_ROWS
    finally:
        await rt.aclose()


def test_rows_are_measured_in_cells_not_characters() -> None:
    """A wide label or description takes two cells a character: the label column and the cut
    follow the display width, so a row never runs past the terminal's."""
    from prompt_toolkit.utils import get_cwidth

    from metro.completion import _fit

    theme = StatusTheme()
    items = [("/考", "x" * 50), ("/exit", "説明" * 30)]
    rows = menu_rows(items, None, 20, theme)
    assert [get_cwidth("".join(t for _, t in r)) for r in rows] == [20, 20]
    assert _fit("考" * 10, 9) == "考" * 4 + "…"  # four wide characters and the ellipsis: nine cells
    assert _fit("abc", 3) == "abc" and _fit("abc", 0) == ""
