"""The conversation window's kept rows keep their colour: a warn row is warn, an error row error
(the user, 2026-12-06: "Fix 4" — `⟳ retry`, `⚠ hook` and `✗` rows were plain in the window)."""

from __future__ import annotations

from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.theme import MONOKAI
from metro.transcript import note_lines, viewer_style


def _styles(rows: list) -> dict[str, str]:
    return {fragment_list_to_text([f]): f[0] for line in rows for f in line if f[1].strip()}


def test_a_warn_row_is_painted_warn_and_an_error_row_error() -> None:
    """A kept row's fourth element is its kind (`Printer._keep`, from `theme.WARN` / `ERROR`): the window
    paints it with the theme's class — yellow and red in Monokai — where it drew the row plain before.
    A 3-tuple (an older row, a test's hand-built one) still reads: no kind, as it was."""
    rows = note_lines(
        [
            ("⟳ retry 2 in 4.0s — 500 upstream", False, -1, "warn"),
            ("✗ ProviderError: down", False, -1, "error"),
            ("  metro: a note", True, -1),
            ("> /btw what", False, -1, ""),
        ]
    )
    styles = _styles(rows)
    assert styles["⟳ retry 2 in 4.0s — 500 upstream"] == "class:transcript.warn"
    assert styles["✗ ProviderError: down"] == "class:transcript.error"
    assert styles["  metro: a note"] == "class:transcript.note"  # a plain 3-tuple: dim, no kind
    assert styles["> /btw what"] == "class:transcript.user"  # a command: the prompt's style, whatever its kind
    painted = viewer_style(MONOKAI)
    assert painted["transcript.warn"] == MONOKAI.warn and painted["transcript.error"] == MONOKAI.error
