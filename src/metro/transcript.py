"""The transcript's rows: a message list as styled fragment lines (the window, the viewer, the
printed replay).

`render_transcript_lines` is the one renderer: every prompt as a `>` line, the thinking as a `✻`
block (`thinking=True` — Ctrl-O's; the window leaves it out), each call with its own result
directly under it — a write tool's result is its diff, whole, numbered and coloured like the
REPL's. Model text and thinking are markdown, rendered by rich in the theme's markdown rules;
prompts, calls and results are plain lines with a marker, in the theme's classes (`viewer_style`).
`note_lines` / `echo_lines` are the REPL's own rows (kept notes, pending echoes) as the same
fragments. Everything is built once as prompt_toolkit fragment lines, and `render_transcript` is
their plain text.

The Ctrl-O viewer — the cache, the pager, the screen — is `viewer.py` (split out 2026-12-06).
"""

from __future__ import annotations

import io
import re
import shutil
from collections.abc import Iterable, Sequence
from functools import lru_cache

from prompt_toolkit.formatted_text import (
    ANSI,
    StyleAndTextTuples,
    fragment_list_to_text,
    split_lines,
    to_formatted_text,
)
from prompt_toolkit.output.color_depth import ColorDepth
from rich.console import Console

from metro.commands import injected_echo, shell_echo, telegram_echo
from metro.text import diff_box, display_tool_name, highlight_diff, model_markdown, rich_theme, safe_text, split_hook_note
from metro.theme import Theme, default_theme, truecolor
from metro.types import (
    SUMMARY_OPEN,
    ImageBlock,
    Message,
    RawBlock,
    Role,
    StopReason,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    is_prompt,
    is_summary,
    preview_of,
)

MAX_RESULT_LINES = 12
CUT_ROWS = 16  # a step cut at max_tokens with more calls than this is one row; the record keeps every one
QUIT = " q / Ctrl-O closes · / search "  # the footer's one row: the title, then this; the keys are not listed
USER, THINK, TOOL, RESULT, ERROR, NOTE, HOOK = "user", "thinking", "tool", "result", "error", "note", "hook"
WARN = "warn"  # a kept row the Printer coloured as a warning (⟳ retry, ⚠ hook, ⚡ auto-denied): yellow in Monokai
OK = "ok"  # a finished call's ● that succeeded — green, as a failed one is red (the user, 2026-12-05)
CALL, CALL_ERROR = "call", "call-error"  # a kept call row (`Printer.side_call`): its ● by the outcome, its name in the tool colour
# an OSC sequence (BEL- or ST-terminated): rich's hyperlinks, dropped before prompt_toolkit's lexer
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# a write tool's diff (`diff_box`): the frame, the code block's ground, a `-` and a `+` row, and
# their markers on the same ground
DIFF_FRAME, DIFF_CTX, DIFF_REMOVE, DIFF_ADD = "diff.frame", "diff.ctx", "diff.remove", "diff.add"
DIFF_REMOVE_MARK, DIFF_ADD_MARK = "diff.remove-mark", "diff.add-mark"
_RICH_COLORS = {
    ColorDepth.DEPTH_24_BIT: "truecolor",
    ColorDepth.DEPTH_8_BIT: "256",
    ColorDepth.DEPTH_4_BIT: "standard",
}


def ui_color_depth() -> ColorDepth:
    """The depth prompt_toolkit's apps render at — the REPL's prompt and the viewer: 24-bit when the
    terminal was promised it (`theme.truecolor`), else prompt_toolkit's own 256, so a theme's hex
    comes out whole wherever metro draws, the Printer's SGR included."""
    return ColorDepth.DEPTH_24_BIT if truecolor() else ColorDepth.DEFAULT


def rich_color_system() -> str | None:
    """rich's name for the colour depth the viewer's app renders with (`ui_color_depth`)."""
    return _RICH_COLORS.get(ui_color_depth())


def _class(cls: str) -> str:
    return f"class:transcript.{cls}"


def viewer_style(theme: Theme) -> dict[str, str]:
    """The viewer's prompt_toolkit rules from the theme: the base rule ("" — the theme's text colour
    and ground under the whole screen, when it has either), the block classes (the markers — the
    blocks' own text carries rich's styles, in the theme's markdown rules) and the diff rows, whose
    ground carries the colour."""
    style = {
        f"transcript.{USER}": f"bold {theme.user}".rstrip(),
        f"transcript.{THINK}": theme.accent,
        f"transcript.{TOOL}": theme.tool or theme.accent,
        f"transcript.{RESULT}": theme.result,
        f"transcript.{ERROR}": theme.error,
        f"transcript.{WARN}": theme.warn,
        f"transcript.{OK}": theme.ok,
        f"transcript.{NOTE}": theme.dim or "",
        f"transcript.{HOOK}": theme.dim or "",
        f"transcript.{DIFF_FRAME}": theme.diff_frame,
        f"transcript.{DIFF_CTX}": f"bg:{theme.diff_ctx_bg}",
        f"transcript.{DIFF_REMOVE}": f"bg:{theme.diff_remove_bg}",
        f"transcript.{DIFF_ADD}": f"bg:{theme.diff_add_bg}",
        f"transcript.{DIFF_REMOVE_MARK}": f"bold {theme.diff_remove} bg:{theme.diff_remove_bg}",
        f"transcript.{DIFF_ADD_MARK}": f"bold {theme.diff_add} bg:{theme.diff_add_bg}",
        "transcript.help": "reverse",
    }
    # `/` in the viewer (prompt_toolkit's `search` / `incsearch` classes): a match is the accent's
    # ground with the theme's ground colour as its ink (on `#66d9ef` it is 9:1; the text's white 1.55:1,
    # measured 2026-12-19); the one under the cursor the same, bold and underlined — never `reverse`,
    # which turned it into cyan text on a dark row: "highlight is not present, only text is colored"
    # (the user, 2026-12-18: every match `n` lands on was the un-highlighted one)
    if theme.accent:
        painted = " ".join(filter(None, ("noinherit", theme.bg or theme.fg, f"bg:{theme.accent}")))
        on_cursor = painted.replace("noinherit", "noinherit bold underline", 1)
        for name in ("search", "incsearch"):
            style[name] = painted
            style[f"{name}.current"] = on_cursor
    style["transcript.search"] = theme.dim or ""
    if theme.base_style:
        style[""] = theme.base_style
    return style


def _rstrip_plain(line: StyleAndTextTuples) -> StyleAndTextTuples:
    """Drop trailing plain spaces: rich pads code blocks to its width and the viewer wraps
    itself; padding that carries a background (other code themes) stays."""
    out = list(line)
    while out and not out[-1][0] and not out[-1][1].strip():
        out.pop()
    if out and not out[-1][0]:
        out[-1] = (out[-1][0], out[-1][1].rstrip())
    return out or [("", "")]


@lru_cache(maxsize=128)
def _markdown_lines(
    text: str,
    color: str | None,
    code_theme: str,
    width: int,
    questions: bool,
    theme: Theme,
    thinking: bool,
    tool_names: frozenset[str],
) -> tuple[StyleAndTextTuples, ...]:
    """rich's rendering of `text` as fragment lines, cached per block (the theme is part of the key,
    a frozen dataclass): a long session reopens its transcript instantly. rich wraps to the width
    itself — a list item is drawn by its line renderer, which under soft wrap cropped it at the
    width instead of letting the window wrap it (a bullet longer than the screen lost its tail,
    2026-12-01) — so the window's own wrapping only covers a resize, until the next refresh
    re-renders at the new width; no trailing blank line (blocks are stacked directly), the theme's
    markdown rules on rich's Console. `questions`: model text, whose questions to the user are
    bold; `thinking`: its plain text in the theme's dim, as the REPL's thinking pane is.
    rich's hyperlinks (OSC 8) are dropped first: prompt_toolkit's ANSI lexer does not know them and
    would print their text (`8;id=…;https://…`) around the link."""
    buf = io.StringIO()
    # three columns short of the width: rich pads code-block lines to the console width, a marked
    # block indents every row but its first by two, and the viewer's window wraps a line that
    # reaches its own edge (a styled pad is kept, see below)
    Console(file=buf, width=max(width - 3, 20), color_system=color, theme=rich_theme(theme, thinking=thinking)).print(
        model_markdown(text, code_theme=code_theme, questions=questions, tool_names=tool_names),
        markup=False,
        highlight=False,
    )
    # rich emits a fragment per token under its own SGR run — one per character in a highlighted
    # code block: 12k fragments, 0.8 MB for a 12k-char thought. Neighbours with one style are one
    # fragment (a tenth of them, a fifth of the memory), and the Window styles a row in fewer steps.
    lines = [_rstrip_plain(_merge(list(line))) for line in split_lines(to_formatted_text(ANSI(_OSC.sub("", buf.getvalue()))))]
    # trailing rows that are blank or only padding (a styled code block keeps its spaces) go
    while lines and not fragment_list_to_text(lines[-1]).strip():
        lines.pop()
    return tuple(tuple(line) for line in lines)


def _merge(line: StyleAndTextTuples) -> StyleAndTextTuples:
    merged: StyleAndTextTuples = []
    for frag in line:
        if merged and merged[-1][0] == frag[0]:
            merged[-1] = (frag[0], merged[-1][1] + frag[1], *frag[2:])
        else:
            merged.append(frag)
    return merged


def markdown_lines(
    text: str,
    *,
    color: str | None,
    code_theme: str = "ansi_dark",
    width: int | None = None,
    questions: bool = False,
    theme: Theme | None = None,
    thinking: bool = False,
    tool_names: frozenset[str] = frozenset(),
) -> list[StyleAndTextTuples]:
    """Markdown as fragment lines — headings, emphasis, code blocks and colours as rich renders
    them in the theme's markdown rules; `color=None` is structure without colour, `thinking` the
    block's text in the theme's dim; `tool_names`: the registry's, so a tool named in prose (`` `Bash` ``)
    wears `markdown.tool` (`text.model_markdown`)."""
    width = width or shutil.get_terminal_size().columns
    # the cached lines themselves, not copies: the window's and the viewer's per-message caches hold
    # these for a long session, and a fresh list per line per call doubled them (53 MB for one)
    return list(_markdown_lines(text, color, code_theme, width, questions, theme or default_theme(), thinking, tool_names))


def _marked(lines: Sequence[StyleAndTextTuples], marker: str, cls: str) -> list[StyleAndTextTuples]:
    """The first line gets the marker in its block's class; the others are indented under it
    (blank ones stay empty: no trailing spaces)."""
    if not lines:
        return []
    head = _class(cls)
    rest = [[(head, "  "), *line] if fragment_list_to_text(line) else line for line in lines[1:]]
    return [[(head, marker), *lines[0]], *rest]


def _plain(lines: Sequence[str], cls: str) -> list[StyleAndTextTuples]:
    # spaces for tabs: prompt_toolkit counts a tab as nothing and the terminal jumps it to its
    # stop, so every repaint of the row lands at the wrong column (Read's `N<TAB>line`)
    return [[(_class(cls), line.expandtabs(4))] for line in lines]


def _diff_block(
    r: ToolResultBlock, width: int | None = None, *, path: str = "", code_theme: str = "ansi_dark", call: str | None = None
) -> list[StyleAndTextTuples]:
    """A write tool's result whole (`ToolResultBlock.diff` — never cut at MAX_RESULT_LINES, the
    change is the point): the summary as the `⎿` line, then the box of `diff_box` like the
    REPL's, two cells in — every row painted to the width on its ground (a class per kind), the
    frame muted, nothing else dimmed. `call`: the calling tool's name, on a step of several calls.
    The code itself is tokenised in its file's language (`path`, Pygments' lexer for the suffix;
    `text.highlight_diff`), each token a fragment on the row's ground with the code theme's colour
    on top — as the code blocks read."""
    head = _class(RESULT)
    summary = r.summary or r.content.split("\n", 1)[0].expandtabs(4)  # a record from before the field existed
    out: list[StyleAndTextTuples] = [[(head, "⎿ "), (head, f"{call}: " if call else ""), (head, summary)]]
    # one column short of the width with its two-cell indent: the viewer's window wraps a row
    # that reaches its own edge, which put a blank row under every line of the box
    box = diff_box(r.diff, (width or shutil.get_terminal_size().columns) - 3)
    for kind, before, marker, after, pad in box:
        if kind == "border":
            out.append([(head, "  "), (_class(DIFF_FRAME), before)])
            continue
        ground = DIFF_REMOVE if kind == "-" else DIFF_ADD if kind == "+" else DIFF_CTX
        mark = DIFF_REMOVE_MARK if kind == "-" else DIFF_ADD_MARK if kind == "+" else ground
        frame = _class(DIFF_FRAME)  # the side cells are the outline too: the ground stays inside
        pieces = highlight_diff(after, path, code_theme=code_theme) if kind in " +-" and path else [("", after)]
        if len(pieces) == 1 and not pieces[0][0]:  # nothing to colour: the text and its pad are one fragment on the ground
            row = [
                (head, "  "),
                (frame, "│"),
                (_class(ground), " " + before),
                (_class(mark), marker),
                (_class(ground), after + " " * pad + " "),
                (frame, "│"),
            ]
        else:
            row = [
                (head, "  "),
                (frame, "│"),
                (_class(ground), " " + before),
                (_class(mark), marker),
                *((_class(ground) + (" " + style if style else ""), piece) for style, piece in pieces),
                (_class(ground), " " * pad + " "),
                (frame, "│"),
            ]
        out.append(row)
    return out


def tool_paths(messages: Sequence[Message]) -> dict[str, str]:
    """A tool call's id → the file it edited: a diff's code is tokenised in its language. Over the
    whole list — the conversation window renders one message at a time, and a result rendered alone
    would never find its call (`render_transcript_lines(paths=…)`)."""
    out: dict[str, str] = {}
    for m in messages:
        if m.role is Role.ASSISTANT:
            for b in m.content:
                if isinstance(b, ToolUseBlock):
                    arg = b.input.get("path") or b.input.get("file_path")
                    if isinstance(arg, str):
                        out[b.id] = arg
    return out


def tool_outcomes(messages: Sequence[Message]) -> dict[str, bool]:
    """A tool call's id → its result's `is_error`: a finished call's ● is green or red. Over the whole
    list, as `tool_paths` — a result is in the message after its call (`render_transcript_lines(outcomes=…)`)."""
    return {b.tool_use_id: b.is_error for m in messages if m.role is Role.USER for b in m.content if isinstance(b, ToolResultBlock)}


def tool_results(messages: Sequence[Message]) -> dict[str, ToolResultBlock]:
    """A tool call's id → its result block: a result is drawn directly under its own call (the user,
    2026-12-05), so the call's rendering needs it — from the whole list, as `tool_paths` (a result is in
    the message after its call)."""
    return {b.tool_use_id: b for m in messages if m.role is Role.USER for b in m.content if isinstance(b, ToolResultBlock)}


def _question_rows(b: ToolUseBlock) -> list[StyleAndTextTuples]:
    """A `Question` call's options, an indented row each under its call line — `n · label — description`,
    `●` on the default: the result under them then says what it chose between, as the menu did."""
    options = b.input.get("options")
    if b.name != "Question" or not isinstance(options, list):
        return []
    default = b.input.get("default")
    rows: list[StyleAndTextTuples] = []
    for n, o in enumerate(options, 1):
        if isinstance(o, dict) and isinstance(o.get("label"), str):
            line = f"{n} · {o['label']}" + (f" — {o['description']}" if o.get("description") else "")
            rows.append([("", f"    {'● ' if o['label'] == default else '  '}{line}")])
    return rows


def image_line(i: ImageBlock) -> str:
    """A picture's one line, on every surface — never its bytes: the type, the size; said when its file is gone."""
    size = i.bytes or len(i.data) * 3 // 4
    gone = " — file missing" if not i.data and i.path is not None and not i.load() else ""
    return f"[image {i.media_type.removeprefix('image/')}, {size / 1024:.1f} kB{gone}]"


def _image_rows(m: Message) -> list[StyleAndTextTuples]:
    lines = [image_line(b) for b in m.content if isinstance(b, ImageBlock)]
    return _marked(_plain(lines, USER), "  ", USER) if lines else []


def _result_rows(
    r: ToolResultBlock,
    *,
    paths: dict[str, str],
    code_theme: str = "ansi_dark",
    color: str | None = None,
    theme: Theme | None = None,
    tool_names: frozenset[str] = frozenset(),
) -> list[StyleAndTextTuples]:
    """A result's rows under its call: a write tool's diff whole in its box, a tool's markdown report
    whole as the model's own text, else the summary and its lines (cut at MAX_RESULT_LINES); an error's
    under its `✗`. A picture it carries is a line first."""
    cls = ERROR if r.is_error else RESULT
    head = _marked(_plain([image_line(i) for i in r.images], RESULT), "⎿ ", RESULT)
    if not r.is_error and r.diff:  # the tool said so; no sniffing of its output
        return [*head, *_diff_block(r, path=paths.get(r.tool_use_id, ""), code_theme=code_theme)]
    if r.markdown and not r.is_error:
        # the tool said so, as with the diff: prose for the reader, drawn as the model's text and never
        # cut — the report is the point (the user, 2026-12-12: "agent output is not rendered as markdown")
        rows = markdown_lines(
            r.content, color=color, code_theme=code_theme, theme=theme, tool_names=tool_names, width=shutil.get_terminal_size().columns - 3
        )
        while rows and not fragment_list_to_text(rows[0]).strip():
            rows.pop(0)
        while rows and not fragment_list_to_text(rows[-1]).strip():
            rows.pop()
        return [*head, *_marked(rows, "⎿ ", RESULT)]
    lines = r.content.strip("\n").split("\n") if r.content.strip() else ["(no output)"]
    out = _marked(_plain(lines[:MAX_RESULT_LINES], cls), "✗ " if r.is_error else "⎿ ", cls)
    if len(lines) > MAX_RESULT_LINES:
        out.append([(_class(cls), f"  … ({len(lines) - MAX_RESULT_LINES} more lines)")])
    return [*head, *out]


def answered_turns(messages: Sequence[Message], ends: Iterable[int]) -> frozenset[int]:
    """The indices of the turns that end at one of `ends` (a recap's key: its answer's message) — from the
    prompt that opened the turn to that answer. What the conversation window folds (`collapse_tools`): a
    finished turn with an answer; one that ended without one (cancelled, a failure) keeps its rows."""
    start, out = 0, set()
    for i, m in enumerate(messages):
        if is_prompt(m):
            start = i
        if i in ends:
            out.update(range(start, i + 1))
    return frozenset(out)


def server_tool_rows(b: RawBlock, result: ToolResultBlock | None) -> list[StyleAndTextTuples]:
    """The endpoint's own tool call — `web_search`, `web_fetch`, `web_reader`, run server-side by the
    provider, their blocks in the answer as `mcp_tool_use` / `mcp_tool_result` — as the rows metro's own
    calls wear: a `● name (args)` line (its `●` green or red by the result, the tool colour while it has
    none) and the result's first lines under it. Drawn by nothing until 2026-12-07: the recorded session
    20261206T030005 holds a `webReader` call and its 500 error, invisible on every surface (the viewer's
    sweep, A4; the user's choice: call and result rows)."""
    data = b.data
    name = str(data.get("name") or b.type)
    args = data.get("input") if isinstance(data.get("input"), dict) else {}
    bullet_cls = TOOL if result is None else ERROR if result.is_error else OK
    out = [
        [
            (_class(bullet_cls), "● "),
            (f"{_class(TOOL)} bold", display_tool_name(name)),
            ("", " (" + preview_of(name, args) + ")"),
        ]
    ]
    if result is not None:
        out += _result_rows(result, paths={})  # its text under the call, an error's under `✗`
        out.append([("", "")])  # the pair stands alone, as metro's own does
    return out


def render_transcript_lines(
    messages: Sequence[Message],
    *,
    live_thinking: str = "",
    live_text: str = "",
    color: str | None = None,
    code_theme: str = "ansi_dark",
    theme: Theme | None = None,
    thinking: bool = True,
    shell_output: bool = True,
    tool_names: frozenset[str] = frozenset(),
    paths: dict[str, str] | None = None,
    outcomes: dict[str, bool] | None = None,
    blocks: dict[str, ToolResultBlock] | None = None,
    fold: bool = False,  # the conversation window's finished turn (`collapse_tools`): no call row, no result, no endpoint tool
) -> list[StyleAndTextTuples]:
    """The transcript as fragment lines; `live_*` is the turn in progress, `color` rich's colour
    system for the markdown (None = structure without colour), `theme` the one its rules wear;
    `thinking=False` leaves the thought entries and the hooks' context rows out (the REPL's
    conversation window: its block has the live tail, Ctrl-O the rest — and the plumbing the model
    reads; the iTerm status hook answers every prompt, and its row stood under each one).
    A `! command`'s prompt is shown as what the user typed, `> ! command`, never the note's
    wording (`commands.shell_echo`); `shell_output=False` leaves its output out too — the
    conversation window has it as metro's own rows, where it ran (`Repl._convo_pins`). `paths`:
    `tool_paths(messages)` — the calls' files, when the list is a slice of a longer one.
    `outcomes`: `tool_outcomes(messages)` — each call's `is_error` by id, so a finished call's ● is
    green or red though the list is a slice (the window renders per message; a result is in the
    next one). A result is drawn directly under its own call — `tool_results(messages)`, the same
    way — and a result whose call is not in the list (a slice's) is drawn on its own."""
    md = markdown_lines
    out: list[StyleAndTextTuples] = []
    names = tool_names  # every block's rendering knows the registry: `Bash` in prose is a tool
    results = outcomes if outcomes is not None else tool_outcomes(messages)  # a slice's caller passes the whole list's
    paired = blocks is not None  # the caller passed the whole list's results: its calls were paired elsewhere
    blocks = blocks if blocks is not None else tool_results(messages)  # id → the result block, drawn under its own call
    # a result already drawn under its call is not drawn again from the results message: with the
    # caller's blocks, their keys are the paired ids; with the list's own, the calls in this list are
    call_ids = (
        set(blocks) if paired else {b.id for m in messages if m.role is Role.ASSISTANT for b in m.content if isinstance(b, ToolUseBlock)}
    )
    paths = dict(paths or {})
    paths.update(tool_paths(messages))  # a call in this list wins over a stale given one
    for m in messages:
        if m.role is Role.USER:
            for r in (b for b in m.content if isinstance(b, ToolResultBlock)):
                if r.tool_use_id in call_ids:
                    continue  # drawn under its own call, where the call was rendered
                out += _result_rows(r, paths=paths, code_theme=code_theme)
            if any(isinstance(b, ToolResultBlock) and b.tool_use_id not in call_ids for b in m.content):
                out.append([("", "")])  # an orphaned result's execution stands alone
            text = "\n".join(b.text for b in m.content if isinstance(b, TextBlock))
            if is_summary(m):  # a compaction's summary, as the printed REPL shows it: a dim note, then the text
                body = text.strip().removeprefix(SUMMARY_OPEN).removesuffix("</summary>").strip()
                out += _plain(["⚙ compacted — the summary the context carries:", *body.split("\n")], NOTE)
                out.append([("", "")])
            elif text.strip() and (run := shell_echo(text)) is not None:  # a `! command`'s run: the typed line, never the note's wording
                out.append([("", "")])
                out += _marked(_plain([f"! {run[0]}"], USER), "> ", USER)
                if shell_output and run[1].strip():
                    out += _marked(_plain(run[1].split("\n"), NOTE), "⎿ ", NOTE)  # as a tool's result, dim
                out.append([("", "")])
            elif (
                text.strip() and (typed := telegram_echo(text.strip())) is not None
            ):  # from the chat: the typed words only — the `↘ from telegram` row says where
                out.append([("", "")])
                out += _marked(_plain(typed.strip().split("\n"), USER), "> ", USER)  # never the mark: that is the API call's
                out.append([("", "")])
            elif text.strip() and (typed := injected_echo(text.strip())) is not None:  # injected mid-turn: the typed words only
                out.append([("", "")])
                out += _marked(_plain(typed.strip().split("\n"), USER), "> ", USER)  # never the note's wording: that is the API call's
                out.append([("", "")])
            elif text.strip():
                typed, hooks = split_hook_note(text)
                out += [
                    [("", "")],
                    *_marked(_plain(typed.strip().split("\n"), USER), "> ", USER),
                ]
                if thinking:  # each hook's context rides on the message: the viewer's dim row, as the thinking is
                    for note in hooks:
                        out += _marked(_plain([note], HOOK), "⚙ ", HOOK)
                out.append([("", "")])
            out += _image_rows(m)  # a picture the prompt carries (a photo from the chat): its line under the words
            continue
        cut = m.tool_uses() if m.stop_reason is StopReason.MAX_TOKENS else []
        burst = cut[0] if len(cut) > CUT_ROWS else None  # a response that burst into calls and was cut: one row for the lot
        for b in m.content:
            if thinking and isinstance(b, ThinkingBlock) and b.thinking.strip():
                out += _marked(
                    md(b.thinking, color=color, code_theme=code_theme, theme=theme, thinking=True, tool_names=names), "✻ ", THINK
                )
                out.append([("", "")])  # the thought entry stands alone
            elif isinstance(b, TextBlock) and b.text.strip():
                out += md(b.text, color=color, code_theme=code_theme, questions=True, theme=theme, tool_names=names)
                if not fold and any(isinstance(x, ToolUseBlock) for x in m.content[m.content.index(b) + 1 :]):
                    out.append([("", "")])  # the answer stands apart from the call it leads into
            elif isinstance(b, ToolUseBlock) and burst is not None:
                # drawn one by one, the burst of 2026-12-05 (4,648 calls in one step) is 9,296 rows; the
                # record keeps every one
                if b is burst:
                    out.append([(_class(ERROR), f"✂ {len(cut)} tool calls cut at max_tokens — none ran")])
                    out.append([("", "")])
            elif isinstance(b, ToolUseBlock) and not fold:
                # the bullet carries the outcome — green when the call succeeded, red when it failed, the
                # tool colour while it runs — as the printed REPL recolours it in place (`Printer._recolor`);
                # the window draws a finished call finished (the user, 2026-12-05). The name stays `TOOL`.
                r = results.get(b.id)
                bullet_cls = TOOL if r is None else ERROR if r else OK
                head = _class(bullet_cls)
                out.append(
                    [
                        (head, "● "),
                        (f"{_class(TOOL)} bold", display_tool_name(b.name)),
                        ("", " (" + preview_of(b.name, b.input) + ")"),  # a space, then the arguments plain, as the printed call line
                    ]
                )
                out += _question_rows(b)  # what was offered, under the line that asked
                # its result directly under it (the user, 2026-12-05: "the result should be rendered
                # directly below its tool"): the pairing is the position, no label needed — a diff's box
                # reads under its own Update, never under the Bash call that followed it
                res = blocks.get(b.id)
                if res is not None:
                    out += _result_rows(res, paths=paths, code_theme=code_theme, color=color, theme=theme, tool_names=names)
                    out.append([("", "")])  # the pair stands alone; the next call starts clean
            elif isinstance(b, RawBlock) and not fold and b.type in ("mcp_tool_use", "server_tool_use"):
                # the endpoint's own call, its result beside it in the same message: the rows of a call
                use_id = str(b.data.get("id") or "")
                res = next(
                    (
                        other
                        for other in m.content
                        if isinstance(other, RawBlock)
                        and other.type in ("mcp_tool_result", "server_tool_result")
                        and other.data.get("tool_use_id") == use_id
                    ),
                    None,
                )
                out += server_tool_rows(
                    b,
                    ToolResultBlock(
                        tool_use_id=use_id,
                        content="".join(str(c.get("text", "")) for c in (res.data.get("content") or []) if isinstance(c, dict)),
                        is_error=bool(res.data.get("is_error")),
                    )
                    if res is not None
                    else None,
                )
    if thinking and live_thinking.strip():
        out += _marked(md(live_thinking, color=color, code_theme=code_theme, theme=theme, thinking=True, tool_names=names), "✻ ", THINK)
    if live_text.strip():
        out += md(live_text, color=color, code_theme=code_theme, questions=True, theme=theme, tool_names=names)
    return _safe(out)


def _safe(lines: list[StyleAndTextTuples]) -> list[StyleAndTextTuples]:
    """Every fragment's text through `safe_text`: these rows are the terminal's now (the conversation
    window under `scroll = metro`, the viewer), and prompt_toolkit gives a control character no width
    and writes it raw — an ESC in a tool's output or an edited file would be executed. The printed
    path sanitises the same data in `Printer.handle`; the styles are class names, untouched."""
    return [[(style, safe_text(text), *rest) for style, text, *rest in line] for line in lines]


def _typed_prompt(text: str) -> list[StyleAndTextTuples]:
    """A typed prompt as the window's rows: `> ` on its first line, the rest indented under it, every
    row in the prompt's style — as `Printer.prompt` draws it under `terminal`, and as the message list
    does. One row per line: a newline inside a row is a control character to prompt_toolkit, drawn
    `^J` (the user, 2026-12-05: "^J is rendered raw instead of newline in repl" — a two-line prompt
    sent during a turn was echoed as one pending row)."""
    first, *rest = text.split("\n")
    return [[("class:transcript.user", row)] for row in [f"> {first}", *(f"  {line}" for line in rest)]]


def note_lines(notes: Sequence[tuple[str, ...]]) -> list[StyleAndTextTuples]:
    """The REPL's own rows under `scroll = metro` (`Printer.lines`: the banner, notes, a usage line,
    a `! command`'s output) as fragment lines after the transcript — a note dim, a `> ` row (a
    dispatched command: `/btw …`) in the prompt's style, the rest plain. A row's fourth element is its
    kind: `warn` or `error` — the colour the Printer gave it in print, kept for the window too (the user,
    2026-12-06: "Fix 4" — `⟳ retry`, `⚠ hook` and `✗` rows were plain here). A 3-tuple is an older row."""
    rows: list[StyleAndTextTuples] = []
    for row in notes:
        text, dim = row[0], row[1]
        kind = row[3] if len(row) > 3 else ""
        if kind in (WARN, ERROR):
            rows.append([(_class(kind), text)])
        elif kind in (CALL, CALL_ERROR) and text.startswith("● "):
            # a kept call row (`Printer.side_call`): its ● by the outcome, its name in the tool colour — a turn's
            name, _, rest = text[2:].partition(" (")
            rows.append([(_class(OK if kind == CALL else ERROR), "● "), (_class(TOOL), name), ("", f" ({rest}")])
        elif dim:
            rows.append([(_class(NOTE), text)])
        elif text.startswith("> "):
            rows += _typed_prompt(text[2:])  # several rows when the typed command had a newline
        else:
            rows.append([("", text)])
    return _safe(rows)


def echo_lines(echoes: Sequence[str]) -> list[StyleAndTextTuples]:
    """Pending echoes under `scroll = metro` — a prompt that joined a running turn, a command the
    drain is dispatching — as `> ` rows in the prompt's style until the message itself is in the
    list (the printed REPL echoed them at once; the window renders the list, where they land later)."""
    return _safe([row for text in echoes for row in _typed_prompt(text)])


def render_transcript(
    messages: Sequence[Message],
    *,
    live_thinking: str = "",
    live_text: str = "",
    color: str | None = None,
    code_theme: str = "ansi_dark",
    theme: Theme | None = None,
    shell_output: bool = True,
    tool_names: frozenset[str] = frozenset(),
) -> str:
    """The transcript as plain text: what the fragment lines say, one line each."""
    lines = render_transcript_lines(
        messages,
        live_thinking=live_thinking,
        live_text=live_text,
        color=color,
        code_theme=code_theme,
        theme=theme,
        shell_output=shell_output,
        tool_names=tool_names,
    )
    return "\n".join(fragment_list_to_text(line) for line in lines)
