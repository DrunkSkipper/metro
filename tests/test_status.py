"""StatusModel rendering (terminal line, toolbar, title, Telegram) and the StatusBar cursor
protocol."""

from __future__ import annotations

import io
import re
from pathlib import Path

from metro.status import (
    Seg,
    StatusBar,
    StatusModel,
    human_tokens,
    render_line,
    render_telegram,
    render_title,
    render_toolbar,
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
    assert "turn 3 · 2" in line and "ctx 12%" in line and "in 1.2k · out 567 · cache 9.9k" in line
    assert "$0.0123" in line and " ask " in line and "mcp 2/3" in line and "#20261129" in line
    assert "⏵ bash ls" in render_title(m) and "turn 3" in render_title(m)
    tg = render_telegram(m)
    assert tg.startswith("glm-5.4 · turn 3 · ⏵ bash ls") and "ctx 12%" in tg and "$0.0123" in tg


def test_render_line_truncates_and_colors(tmp_path: Path) -> None:
    m = sample(tmp_path)
    short = strip(render_line(m, width=30, color=False))
    assert len(short) == 30 and short.endswith("…")
    colored = render_line(m, width=None, color=True)
    assert "\x1b[32m" in colored and "\x1b[0m" in colored
    assert len(strip(colored)) == len(strip(render_line(m, color=False)))
    frags = render_toolbar(m)
    assert isinstance(frags, list) and all(isinstance(t, str) for _, t in frags)
    assert "".join(t for _, t in frags).startswith("✻ harness")


def test_segments_hide_empty_parts(tmp_path: Path) -> None:
    m = StatusModel(cwd=tmp_path / "x")
    assert strip(render_line(m, color=False)).startswith("✻ x")
    assert "ctx" not in strip(render_line(m, color=False)) and "in " not in strip(
        render_line(m, color=False)
    )
    assert render_title(m) == "metro — x"


def test_activity_elapsed_and_ctx_pct(tmp_path: Path) -> None:
    m = sample(tmp_path)
    m.set_activity("streaming…")
    t0 = m.activity_started or 0.0
    assert (
        m.activity_text(t0 + 0.5) == "streaming…" and m.activity_text(t0 + 12.0) == "streaming… 12s"
    )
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
    assert (
        "\x1b[s" not in out.getvalue()
        and "\x1b[u" not in out.getvalue()
        and "\x1b[1A" not in out.getvalue()
    )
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
