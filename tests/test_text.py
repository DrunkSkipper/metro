"""text: sanitising, the thinking pane's lines, the diff rows and box."""

from __future__ import annotations

from metro.text import diff_box, diff_rows, safe_text, thinking_lines


def test_safe_text_strips_sequences_and_controls() -> None:
    assert safe_text("\x1b[31mred\x1b[0m") == "red"
    assert safe_text("\x1b]0;title\x07ok") == "ok"
    assert safe_text("\x1b]0;title\x1b\\ok") == "ok"
    assert safe_text("a\x07b\rc\x1bd\u009be\x7ff") == "abcdef"
    assert safe_text("a\tb\nc") == "a   b\nc"  # spaces for tabs: the width count and prompt_toolkit's
    assert safe_text("\x1b[") == "["  # an unterminated sequence loses only the ESC
    assert safe_text("a\tb", tabs=False) == "a\tb"  # model text is rich's: tabs line-relative, its own


def test_thinking_lines_render_markdown_markers_as_structure() -> None:
    text = "### Heading\n\n- item one with `code` and *emphasis*\n- item two\n\n```python\nx = 1\n```\n\ntail\n"
    assert thinking_lines(text, 40, 10) == [
        "Heading",
        "",
        "• item one with code and emphasis",
        "• item two",
        "",
        "    x = 1",
        "",
        "tail",
    ]
    tail = thinking_lines(text, 40, 3)
    assert tail[0].startswith("…") and tail[-1] == "tail"  # the last rows, marked as cut above
    # 4 wide chars per 9-column row; 30 make 8 rows, the last 5 shown, the first marked as cut
    assert thinking_lines("考" * 30, 9, 5) == [
        "…考考考考",
        "考考考考",
        "考考考考",
        "考考考考",
        "考考",
    ]
    assert thinking_lines("", 40, 5) == [] and thinking_lines("x", 40, 0) == []


def test_diff_rows_number_the_lines_and_separate_the_hunks() -> None:
    diff = "@@ -1,3 +1,3 @@\n a\n-old\n+new\n@@ -9 +10,2 @@\n-x\n+y\n+z\n… (4 more lines)"
    assert diff_rows(diff) == [
        (" ", " 1", "a"),  # the text after the marker
        ("-", " 2", "old"),
        ("+", " 2", "new"),
        ("@", "", ""),
        ("-", " 9", "x"),
        ("+", "10", "y"),
        ("+", "11", "z"),
        ("…", "", "… (4 more lines)"),
    ]
    assert diff_rows("") == []


def test_diff_box_cuts_long_rows_to_the_width() -> None:
    """A row longer than the box is cut with `…`, never wrapped: every row is exactly `width`
    columns, so the REPL counts one terminal line per row."""
    rows = diff_box("@@ -1 +1 @@\n-" + "x" * 80 + "\n+" + "y" * 80, 30)
    assert rows[0][0] == rows[-1][0] == "border" and len(rows[0][1]) == len(rows[-1][1]) == 30
    assert [len(b) + len(m) + len(a) + pad + 4 for _, b, m, a, pad in rows[1:-1]] == [30, 30]
    assert rows[1] == ("-", "1 ", "-", " " + "x" * 21 + "…", 0)
    assert diff_box("", 30) == []
    # a tab-indented file: spaces for tabs (`wcswidth` is -1 for a tab, which read as no width —
    # the row ran past its box and wrapped), every row still exactly the width
    rows = diff_box("@@ -1 +1 @@\n-\told\n+\tnew", 30)
    assert rows[1] == ("-", "1 ", "-", "     old", 15) and rows[2] == ("+", "1 ", "+", "     new", 15)
    assert [len(b) + len(m) + len(a) + pad + 4 for _, b, m, a, pad in rows[1:-1]] == [30, 30]
