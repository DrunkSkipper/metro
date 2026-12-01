"""StatusModel rendering (terminal line, toolbar, title, Telegram) and the StatusBar cursor
protocol."""

from __future__ import annotations

import io
import re
from pathlib import Path

from conftest import FakeProvider, Say, collect, make_loop
from prompt_toolkit.styles import default_ui_style, merge_styles

from metro.status import (
    Seg,
    StatusBar,
    StatusModel,
    StatusTheme,
    human_tokens,
    render_line,
    render_telegram,
    render_title,
    render_toolbar,
    segments,
)

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")


def strip(s: str) -> str:
    return ANSI.sub("", s)


def sample(tmp_path: Path) -> StatusModel:
    return StatusModel(
        cwd=tmp_path / "harness",
        session_id="20261129T101500-abcdef12",
        model="glm-5.4",
        mode="ask",
        git_branch="main",
        git_dirty=True,
        ctx_used=123_000,
        ctx_limit=1_000_000,
        tokens_in=1200,
        tokens_out=567,
        cache_read=9900,
        cost_usd=0.0123,
        turn=3,
        api_turn=2,
        mcp_ok=2,
        mcp_total=3,
    )


def test_human_tokens() -> None:
    assert [human_tokens(n) for n in (5, 999, 1200, 1_500_000)] == ["5", "999", "1.2k", "1.5M"]


def test_render_line_plain_has_every_segment(tmp_path: Path) -> None:
    m = sample(tmp_path)
    m.set_activity("⏵ bash ls")
    line = strip(render_line(m, color=False))
    assert line.startswith("✻ harness git:(main)✗ glm-5.4 ⏵ bash ls")
    assert "turn 3 · 2" in line and " 12% ↓ 1.2k" in line
    assert "↑ 567 · cache 9.9k" in line
    assert "$0.0123" in line and " ask " in line and "mcp 2/3" in line and "#20261129" in line
    assert "⏵ bash ls" in render_title(m) and "turn 3" in render_title(m)
    tg = render_telegram(m)
    assert tg.startswith("glm-5.4 · turn 3 · ⏵ bash ls") and "ctx 12%" in tg and "$0.0123" in tg


def test_render_line_truncates_and_colors(tmp_path: Path) -> None:
    m = sample(tmp_path)
    short = strip(render_line(m, width=30, color=False))
    assert len(short) == 30 and short.endswith("…")
    colored = render_line(m, width=None, color=True)
    assert "\x1b[1;32m" in colored and "\x1b[0m" in colored
    assert len(strip(colored)) == len(strip(render_line(m, color=False)))
    frags = render_toolbar(m)
    assert isinstance(frags, list) and all(isinstance(t, str) for _, t in frags)
    assert "".join(t for _, t in frags).startswith("✻ harness")


def test_segments_follow_claude_code_palette(tmp_path: Path) -> None:
    """The terminal line wears Claude Code's status line colours (`statusline-command.sh`): bold
    green ✻, plain cyan cwd, bold blue `git:(` around an uncoloured branch and a red `)`, bold
    yellow ✗, bold cyan model, bold magenta effort at every level, bold yellow context %.
    Both renderers emit the same SGR codes; a theme override's own bold/nobold wins."""
    m = sample(tmp_path)
    m.effort = "high"
    found = {(s.text, s.style, s.bold) for s in segments(m)}
    assert {
        ("✻ ", "green", True),
        ("harness", "cyan", False),
        ("git:(", "blue", True),
        ("main", "plain", False),
        (")", "red", False),
        ("✗", "yellow", True),
        ("glm-5.4", "cyan", True),
        ("effort high", "magenta", True),
        ("12%", "yellow", True),
    } <= found
    m.effort = "max"
    assert ("effort max", "magenta", True) in {(s.text, s.style, s.bold) for s in segments(m)}
    line = render_line(m)
    assert "\x1b[1;32m✻ \x1b[0m" in line and "\x1b[1;36mglm-5.4\x1b[0m" in line
    assert "\x1b[1;35meffort max\x1b[0m" in line and "\x1b[1;33m12%\x1b[0m" in line
    assert "\x1b[1;34mgit:(\x1b[0mmain\x1b[31m)\x1b[0m\x1b[1;33m✗\x1b[0m" in line
    frags = render_toolbar(m)
    assert ("ansicyan bold", "glm-5.4") in frags and ("ansimagenta bold", "effort max") in frags
    assert ("ansiyellow bold", "12%") in frags and ("", "main") in frags
    themed = render_toolbar(m, theme=StatusTheme(styles={"cyan": "#0ff", "magenta": "#f0f nobold"}))
    assert ("#0ff bold", "glm-5.4") in themed and ("#0ff", "harness") in themed
    assert ("#f0f nobold", "effort max") in themed


def test_toolbar_theme(tmp_path: Path) -> None:
    """prompt_toolkit's default bar is `reverse`; the theme replaces it: by default plain
    coloured text (no bg, no reverse), an optional bg on the whole row, segment overrides on
    top of that bg."""
    m = sample(tmp_path)
    frags = render_toolbar(m, theme=StatusTheme(bg="#111111", styles={"green": "#0f0 bold"}))
    assert frags[0] == ("#0f0 bold", "✻ ") and frags[1] == ("ansicyan", "harness")
    assert render_toolbar(m) == render_toolbar(m, theme=StatusTheme())  # the default theme
    merged = merge_styles([default_ui_style(), StatusTheme(bg="#111111").toolbar_style()])
    row = merged.get_attrs_for_style_str("class:bottom-toolbar")
    assert row.bgcolor == "111111" and row.reverse is False
    text = merged.get_attrs_for_style_str("class:bottom-toolbar class:bottom-toolbar.text ansicyan")
    assert text.bgcolor == "111111" and text.color == "ansicyan"
    default = merge_styles([default_ui_style(), StatusTheme().toolbar_style()])
    attrs = default.get_attrs_for_style_str("class:bottom-toolbar")
    assert attrs.bgcolor == "" and attrs.reverse is False  # the terminal's own background
    # the colour theme's text colour and ground: the base rule under everything prompt_toolkit
    # draws, the toolbar row included unless [status] bg says otherwise
    grounded = merge_styles([default_ui_style(), StatusTheme().toolbar_style(fg="#f8f8f2", bg="#272822")])
    base = grounded.get_attrs_for_style_str("")
    assert base.color == "f8f8f2" and base.bgcolor == "272822"
    assert grounded.get_attrs_for_style_str("class:bottom-toolbar").bgcolor == "272822"
    assert grounded.get_attrs_for_style_str("").reverse is False
    over = merge_styles([default_ui_style(), StatusTheme(bg="#123456").toolbar_style(fg="#f8f8f2", bg="#272822")])
    assert over.get_attrs_for_style_str("class:bottom-toolbar").bgcolor == "123456"  # [status] bg wins


def test_segments_hide_empty_parts(tmp_path: Path) -> None:
    m = StatusModel(cwd=tmp_path / "x")
    assert strip(render_line(m, color=False)).startswith("✻ x")
    assert "%" not in strip(render_line(m, color=False)) and "in " not in strip(render_line(m, color=False))
    assert render_title(m) == "metro — x"


def test_activity_elapsed_and_ctx_pct(tmp_path: Path) -> None:
    m = sample(tmp_path)
    m.set_activity("streaming…")
    t0 = m.activity_started or 0.0
    assert m.activity_text(t0 + 0.5) == "streaming…" and m.activity_text(t0 + 12.0) == "streaming… 12s"
    assert m.ctx_pct == 12.3
    m.set_activity(None)
    assert m.activity_text() == "" and m.activity_started is None


class Writer(io.StringIO):
    def write(self, s: str) -> int:  # count flushes? no — just capture
        return super().write(s)


def test_status_bar_scratch_row_protocol(tmp_path: Path) -> None:
    """No cursor motion: the line sits on the empty row after a completed output line and is
    wiped with CR + erase-line before output continues there; never drawn mid-line."""
    out = Writer()
    title = re.compile(r"\x1b\][^\x07]*\x07")
    body = lambda: title.sub("", out.getvalue())  # noqa: E731
    m = StatusModel(cwd=tmp_path / "p", model="m")
    bar = StatusBar(m, out.write, enabled=True, color=False, min_interval=0)
    assert bar.enabled and not bar.active
    bar.update(force=True)
    line = render_line(m, color=False)
    wipe = "\r\x1b[2K"
    assert body() == line and bar.active
    assert "\x1b[s" not in out.getvalue() and "\x1b[u" not in out.getvalue() and "\x1b[1A" not in out.getvalue()
    bar.print("hel")  # wipes the row, writes onto it
    assert body() == line + wipe + "hel" and not bar.active and not bar.at_line_start
    bar.update(force=True)  # mid-line: nothing is drawn
    assert body() == line + wipe + "hel"
    bar.print("lo\n")
    assert body() == line + wipe + "hello\n" and bar.at_line_start
    bar.update(force=True)
    assert body() == line + wipe + "hello\n" + line
    bar.print("next\n")  # wipe, then output continues on the row
    assert body() == line + wipe + "hello\n" + line + wipe + "next\n"
    bar.update(force=True)
    bar.clear()
    assert body().endswith("next\n" + line + wipe) and not bar.active
    bar.end_turn()
    assert "metro — p" in out.getvalue()  # OSC title


def test_status_bar_suspend_hides_and_freezes(tmp_path: Path) -> None:
    out = Writer()
    title = re.compile(r"\x1b\][^\x07]*\x07")
    m = StatusModel(cwd=tmp_path / "p")
    bar = StatusBar(m, out.write, enabled=True, color=False, min_interval=0)
    bar.update(force=True)
    bar.suspend()
    assert not bar.active and title.sub("", out.getvalue()).endswith("\r\x1b[2K")
    before = out.getvalue()
    bar.update(force=True)
    assert out.getvalue() == before  # frozen while a prompt owns the terminal
    bar.resume()
    assert bar.active


def test_status_bar_disabled_passes_through(tmp_path: Path) -> None:
    out = Writer()
    m = StatusModel(cwd=tmp_path / "p")
    bar = StatusBar(m, out.write, enabled=False)
    bar.print("x")
    bar.update(force=True)
    assert out.getvalue() == "x"


_ = Seg


def test_status_bar_hidden_while_text_streams(tmp_path: Path) -> None:
    out = Writer()
    title = re.compile(r"\x1b\][^\x07]*\x07")
    body = lambda: title.sub("", out.getvalue())  # noqa: E731
    m = StatusModel(cwd=tmp_path / "p", model="m")
    bar = StatusBar(m, out.write, enabled=True, color=False, min_interval=0)
    bar.update(force=True)
    line = render_line(m, color=False)
    bar.begin_text()
    assert not bar.active and body().endswith("\r\x1b[2K")
    bar.print("line one\n")
    bar.update(force=True)  # line boundary during streaming: still nothing
    assert body().endswith("\r\x1b[2Kline one\n") and not bar.active
    bar.print("line two\n")
    bar.end_text()  # a tool call starts: the bar is allowed back
    bar.update(force=True)
    assert bar.active and body().endswith("line two\n" + line)


def test_segments_show_queued_inputs(tmp_path: Path) -> None:
    m = StatusModel(cwd=tmp_path / "p", queued=2)  # a cwd name without "queued" in it
    assert any(s.text == "2 queued" for s in segments(m))
    m.queued = 0
    assert not any("queued" in s.text for s in segments(m))


async def test_status_model_resumes_from_loop(tmp_path: Path) -> None:
    """A resumed session's bar is complete before its first turn ends: the model takes over the
    loop's context, totals and turn count (a fresh loop: all zeros)."""
    loop = make_loop(FakeProvider([Say("hi")]), tmp_path)
    m = StatusModel(cwd=tmp_path)
    m.resume_from(loop)
    assert (m.ctx_used, m.tokens_in, m.tokens_out, m.cache_read, m.turn) == (0, 0, 0, 0, 0)
    assert m.cost_usd == 0.0
    await collect(loop, "hello")
    m.resume_from(loop)
    assert m.ctx_used == 155 and m.turn == 1  # (100 + 50 cache) + 5 output, one user turn
    assert (m.tokens_in, m.tokens_out, m.cache_read) == (150, 5, 50)
    assert m.cost_usd == loop.cost_usd
