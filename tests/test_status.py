"""StatusModel rendering: the prompt toolbar's fragments and the Telegram status text."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import FakeProvider, Say, collect, make_loop
from prompt_toolkit.styles import default_ui_style, merge_styles

from metro.status import (
    StatusModel,
    StatusTheme,
    human_tokens,
    render_telegram,
    render_toolbar,
    segments,
    split_activity,
)
from metro.theme import MONOKAI
from metro.types import CompactionFinished, CompactionProgress, Usage


def text(m: StatusModel, *, theme: StatusTheme | None = None) -> str:
    """The toolbar as plain text: what the fragments say (under `theme`, when a test configures one)."""
    return "".join(t for _, t in render_toolbar(m, theme=theme))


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


def test_toolbar_has_every_segment(tmp_path: Path) -> None:
    """The bar: cwd, git, model, the turn's progress while something runs, context %, MCP,
    the session — not the cost (2026-12-21, the user: "drop the billing cost from status bar" — a flat plan
    has no bill; `/usage` and the turn's receipts keep it), not what the turn is doing (`… thinking…`, `⏵ executing
    bash`), not the session's token totals (the first is the prompt block's row above the thinking line with the
    turn's own count, `Repl._prompt_message`, the second `/usage`'s), and not the permission mode (the footer's first
    words). Telegram's text has the activity and the step's count."""
    m = sample(tmp_path)
    m.set_activity("⏵ bash ls")
    line = text(m)
    assert line.startswith("✻ harness git:(main)✗ glm-5.4 turn 3 · 2 12%") and "$" not in line
    assert "bash ls" not in line and "↓" not in line and "cache" not in line
    assert "mcp 2/3" in line and "#20261129" in line and not any(s.text == "ask" for s in segments(m))  # the mode: the footer's
    assert all(isinstance(t, str) for _, t in render_toolbar(m))
    m.set_activity(None)
    assert "turn" not in text(m)  # the progress shows while something runs only
    m.set_activity("⏵ bash ls")
    m.step_started(expected_input=1234)
    tg = render_telegram(m, chars=400)
    assert tg.startswith("glm-5.4 · turn 3 · ⏵ bash ls") and "ctx 12%" in tg and "$0.0123" in tg
    assert "in 1.2k out 100" in tg and "out 567" not in tg  # the step's count (400 chars at 4 a token), not the totals


def test_step_counts_are_the_current_steps_never_a_sum(tmp_path: Path) -> None:
    """`step_started` (the request on its way) stands the context it carries less the cached
    prefix — what the previous request found in the cache — in for its uncached input until the API
    reports one: Anthropic's message_start does, Z.ai's carries zeros and the stand-in stays;
    `step_usage` takes the uncached `input_tokens` alone (a cached re-read is not this request's)
    and remembers the cache for the next stand-in; a finished step's count shows through its tool
    calls, and its chars per output token measure the next step's live estimate (a short sample is
    noise). The counts are the current step's, the API turn the toolbar numbers: the next step
    starts from its own numbers, nothing of the earlier steps is added in; `end_turn` clears them
    and keeps the measures."""
    m = StatusModel(cwd=tmp_path / "x")
    assert m.step_counts(0) == (0, 0)
    m.step_started(expected_input=200)  # nothing known cached: the whole context stands in
    assert m.step_counts(400) == (200, 100)  # four chars a token until measured
    m.step_usage(Usage(), done=False)
    assert m.step_counts(0) == (200, 0)  # zeros reported: nothing learned
    m.step_usage(Usage(input_tokens=10, cache_read_input_tokens=150), done=False)
    assert m.step_counts(0) == (10, 0) and m.cached == 150  # the uncached part alone; the cache remembered
    m.step_usage(Usage(input_tokens=100, output_tokens=40, cache_read_input_tokens=50), done=True, chars=120)
    assert m.step_counts(0) == (100, 40) and m.chars_per_token == 3.0 and m.cached == 50  # final, through the tool calls
    m.step_started(expected_input=190)
    assert m.step_counts(90) == (140, 30)  # 190 less the 50 cached: the new step's own, plus 90 chars at 3
    m.step_usage(Usage(input_tokens=160), done=False)
    assert m.step_counts(90) == (160, 30)  # the report replaces the stand-in
    m.step_usage(Usage(input_tokens=160, output_tokens=5, cache_read_input_tokens=70), done=True, chars=2)
    assert m.step_counts(0) == (160, 5) and m.chars_per_token == 3.0  # two chars for five tokens: noise
    m.end_turn()
    assert m.step_counts(500) == (0, 0) and m.chars_per_token == 3.0 and m.cached == 70  # the measures stay
    m.step_started(expected_input=300)
    assert m.step_counts(0) == (230, 0)  # the next request builds on them


def test_split_activity() -> None:
    assert split_activity("") == ("", "")
    assert split_activity("⏵ executing slow 3s") == ("⏵", "executing slow 3s")
    assert split_activity("thinking… 12s") == ("…", "thinking… 12s")
    assert split_activity("compacting") == ("…", "compacting")


def test_segments_follow_claude_code_palette(tmp_path: Path) -> None:
    """The toolbar wears Claude Code's status line colours (`statusline-command.sh`): bold
    green ✻, plain cyan cwd, bold blue `git:(` around an uncoloured branch and a red `)`, bold
    yellow ✗, bold cyan model, bold magenta effort at every level, bold yellow context %.
    A theme override's own bold/nobold wins."""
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
    frags = render_toolbar(m)
    assert ("ansigreen bold", "✻ ") in frags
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
    grounded = merge_styles([default_ui_style(), StatusTheme().toolbar_style(fg=MONOKAI.fg, bg=MONOKAI.bg)])
    base = grounded.get_attrs_for_style_str("")
    assert base.color == MONOKAI.fg[1:] and base.bgcolor == MONOKAI.bg[1:]  # prompt_toolkit's attrs: the hex without its #
    assert grounded.get_attrs_for_style_str("class:bottom-toolbar").bgcolor == MONOKAI.bg[1:]
    assert grounded.get_attrs_for_style_str("").reverse is False
    over = merge_styles([default_ui_style(), StatusTheme(bg="#123456").toolbar_style(fg="#f8f8f2", bg="#272822")])
    assert over.get_attrs_for_style_str("class:bottom-toolbar").bgcolor == "123456"  # [status] bg wins


def test_segments_hide_empty_parts(tmp_path: Path) -> None:
    m = StatusModel(cwd=tmp_path / "x")
    line = text(m)
    assert line.startswith("✻ x") and "%" not in line and "in " not in line
    assert render_telegram(m) == ""  # nothing to say about an idle, empty model


def test_activity_elapsed_and_ctx_pct(tmp_path: Path) -> None:
    m = sample(tmp_path)
    m.set_activity("thinking…")
    t0 = m.activity_started or 0.0
    assert m.activity_text(t0 + 0.5) == "thinking…" and m.activity_text(t0 + 12.0) == "thinking… 12s"
    assert m.ctx_pct == 12.3
    m.set_activity(None)
    assert m.activity_text() == "" and m.activity_started is None


def test_compaction_progress_on_the_activity_row(tmp_path: Path) -> None:
    """A compaction's `% complete` sits beside the timer (`compacting 37% · 12s`), never goes
    back, stays at 99 until the summary is done, and leaves with the activity."""
    m = sample(tmp_path)
    m.set_activity("compacting")
    t0 = m.activity_started or 0.0
    m.observe(CompactionProgress(chars=370, expected=1000))
    assert m.activity_text(t0 + 0.5) == "compacting 37%" and m.activity_text(t0 + 12.0) == "compacting 37% · 12s"
    m.observe(CompactionProgress(chars=100, expected=1000))  # a retry's fresh stream does not rewind it
    m.observe(CompactionProgress(chars=5000, expected=1000))
    assert m.progress == 99
    m.observe(CompactionFinished(before=10, after=5))
    assert m.progress is None and m.activity_text() == "compacting" and m.cached == 0
    m.set_activity("thinking…")
    m.observe(CompactionProgress(chars=1, expected=2))
    m.set_activity(None)
    assert m.progress is None


def test_segments_show_queued_inputs(tmp_path: Path) -> None:
    m = StatusModel(cwd=tmp_path / "p", queued=2)  # a cwd name without "queued" in it
    assert any(s.text == "2 queued" for s in segments(m))
    m.queued = 0
    assert not any("queued" in s.text for s in segments(m))


async def test_status_model_resumes_from_loop(tmp_path: Path) -> None:
    """A resumed session's bar is complete before its first turn ends: the model takes over the
    loop's context, totals, turn count and cached prefix (a fresh loop: all zeros)."""
    loop = make_loop(FakeProvider([Say("hi")]), tmp_path)
    m = StatusModel(cwd=tmp_path)
    m.resume_from(loop)
    assert (m.ctx_used, m.tokens_in, m.tokens_out, m.cache_read, m.turn, m.cached) == (0, 0, 0, 0, 0, 0)
    assert m.cost_usd == 0.0
    await collect(loop, "hello")
    m.resume_from(loop)
    assert m.ctx_used == 155 and m.turn == 1  # (100 + 50 cache) + 5 output, one user turn
    assert (m.tokens_in, m.tokens_out, m.cache_read) == (150, 5, 50)
    assert m.cached == 50  # what the last request found in the cache: the next ↓ stand-in's
    m.step_started(expected_input=160)
    assert m.step_counts(0) == (110, 0)  # the context less the cached prefix
    assert m.cost_usd == loop.cost_usd


def test_observe_is_the_frontends_intake(tmp_path: Path) -> None:
    """`observe` does what the REPL and the chat each did on the same events — the step's counts, the
    session's totals; a front-end adds only what is its own (an exit code, an error line)."""
    from metro.types import CompactionFinished, StepUsage, StopReason, TurnFinished, TurnStep, Usage

    m = StatusModel(cwd=tmp_path)
    m.observe(TurnStep(3, 160))
    assert m.api_turn == 3 and m.step_counts(0) == (160, 0)
    m.observe(StepUsage(Usage(input_tokens=10, cache_read_input_tokens=50), done=False))
    m.observe(StepUsage(Usage(input_tokens=100, output_tokens=5, cache_read_input_tokens=50), done=True), chars=20)
    assert (m.step_in, m.step_out, m.streaming) == (100, 5, False)
    m.observe(TurnFinished(StopReason.END_TURN, Usage(100, 5, 50), 0.5, 2, False, 155))
    assert (m.ctx_used, m.tokens_in, m.tokens_out, m.cache_read, m.cost_usd) == (155, 150, 5, 50, 0.5)
    m.observe(CompactionFinished(155, 40))  # a new prefix: the next ↓ stand-in is the whole context, not less the old cache
    m.observe(TurnStep(4, 40))
    assert m.step_counts(0) == (40, 0)


def test_a_configured_list_in_the_default_order_is_the_default_bar(tmp_path: Path) -> None:
    """H27 (2026-12-20): `segments` is a named table and `[status] segments` picks from it and orders it. The
    default list is the table without `cost` (2026-12-21); a list in the default order renders the same bar — every
    fragment, style and text — so no list (`segments=None`) is that bar by construction. A list that names `cost`
    keeps it, by its own word."""
    from metro.status import DEFAULT_SEGMENTS, DEFAULT_THEME, SEGMENTS

    m = sample(tmp_path)
    m.set_activity("⏵ bash ls")
    m.queued = 2
    m.muted = True
    same = StatusTheme(segments=list(DEFAULT_SEGMENTS))
    assert list(SEGMENTS) == ["cwd", "git", "model", "effort", "turn", "queued", "context", "muted", "mcp", "session", "cost"]
    assert list(DEFAULT_SEGMENTS) == list(SEGMENTS)[:-1] and "cost" not in DEFAULT_SEGMENTS
    assert render_toolbar(m, theme=same) == render_toolbar(m) == render_toolbar(m, theme=DEFAULT_THEME)
    assert text(m) == "✻ harness git:(main)✗ glm-5.4 turn 3 · 2 2 queued 12% 🔇 mcp 2/3 #20261129"
    assert text(m, theme=StatusTheme(segments=["context", "cost"])) == "12% $0.0123"  # the name still there to pick


def test_a_configured_list_picks_and_orders_and_a_dropped_part_leaves_no_gap(tmp_path: Path) -> None:
    """The user's own bar: the named segments in the list's order, the others gone; a separator goes between
    two parts that are shown, never where a part was dropped (the bar's, not a segment's)."""
    theme = StatusTheme(segments=["context", "cwd", "cost"])
    m = sample(tmp_path)
    m.set_activity("⏵ bash ls")
    assert text(m, theme=theme) == "12% ✻ harness $0.0123"  # context, cwd, cost — the list's order
    m.cost_usd = 0.0  # a part with nothing yields no rows — and no gap where it stood
    assert text(m, theme=theme) == "12% ✻ harness"
    m.ctx_used = 0
    assert text(m, theme=theme) == "✻ harness"  # the bar's own mark stays with cwd, alone
    assert text(m, theme=StatusTheme(segments=["session", "mcp"])) == "#20261129 mcp 2/3"  # the list's order
    assert text(m, theme=StatusTheme(segments=["mcp", "session"])) == "mcp 2/3 #20261129"
    for theme in (StatusTheme(segments=["cwd"]), StatusTheme(segments=[])):
        assert text(m, theme=theme) == ("✻ harness" if theme.segments else "")


def test_a_segment_not_in_the_table_is_refused_with_the_names(tmp_path: Path) -> None:
    """A typo never reaches the REPL: `[status] segments` refuses a name not in `SEGMENTS`, and a non-list —
    as `[status]` refuses an unknown key."""
    theme = StatusTheme.from_toml({"segments": ["cwd", "git"]})
    assert theme.segments == ("cwd", "git")
    for bad, words in (
        (["cwd", "branh"], "branh"),
        (["mode"], "mode"),
        ("cwd", "must be a list"),
        ([1, 2], "must be a list"),
        ("all", "must be a list"),
        ([], "at least one segment"),  # an empty bar is a wish wrongly spelled, not a bar
    ):
        with pytest.raises(ValueError, match=words):
            StatusTheme.from_toml({"segments": bad})
    with pytest.raises(ValueError, match="the names: cwd, git, model"):
        StatusTheme.from_toml({"segments": ["cwd", "nope"]})
