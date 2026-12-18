"""Terminal text geometry: sanitising, display width, wrapping and cutting, the diff box's rows,
markdown reduced to plain lines, rich's markdown dressed in the theme, and a user message split
into the typed words and the hooks' context.

Pure functions over strings, shared by the `Printer` (`render.py`), the transcript's rows
(`transcript.py`) and Telegram's converter: nothing here writes to a terminal.
"""

from __future__ import annotations

import re
import shutil
from functools import lru_cache
from typing import Any, ClassVar

from markdown_it.token import Token
from rich import box
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markdown import Markdown as _RichMarkdown
from rich.markdown import TableElement as _RichTableElement
from rich.table import Table
from rich.theme import Theme as RichTheme

from metro.theme import Theme

__all__ = [
    "ANSI",
    "CONTROL",
    "DiffBoxRow",
    "DiffRow",
    "cwidth",
    "diff_box",
    "diff_rows",
    "display_tool_name",
    "is_question",
    "model_markdown",
    "paragraph_end",
    "plain_markdown",
    "rich_theme",
    "safe_text",
    "split_hook_note",
    "terminal_size",
    "thinking_lines",
]

# then every remaining C0/C1 control character except newline and tab
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def safe_text(text: str, *, tabs: bool = True) -> str:
    """Strip terminal control sequences from untrusted text (model output, tool results) and,
    for a row (`tabs`), put spaces for tabs: the terminal jumps a tab to its stop while `_cwidth`
    says nothing (wcswidth is -1 for a row holding one), so the padding, the row ledger and the
    viewer's repaints all go wrong on it — Read's `N<TAB>line` results, a tab-indented diff.
    Model text is rich's, which spaces tabs line-relative: a streamed delta expanded on its own
    would count from column 0.

    The REPL writes through `patch_stdout(raw=True)`: an ESC that reaches the stream is executed
    by the terminal, not displayed.
    """
    s = CONTROL.sub("", ANSI.sub("", text))
    return s.expandtabs(4) if tabs else s


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

DiffRow = tuple[str, str, str]  # (kind, line number, text): kind is " ", "+", "-", "@" or "…"


def diff_rows(diff: str) -> list[DiffRow]:
    """A unified diff of hunks (as the write tools return it) as rows for the REPL and the
    transcript viewer: `-` and `+` lines with their file's line number, context with the new
    file's, a `@` between hunks and `…` for the cut marker — Claude Code's layout, without the
    `@@` headers. The number column is padded to the widest; the viewer styles by kind."""
    rows: list[DiffRow] = []
    old = new = 0
    gap = False
    for ln in diff.split("\n"):
        m = _HUNK.match(ln)
        if m:
            old, new = int(m[1]), int(m[2])
            gap = bool(rows)  # a row between hunks, never before the first
            continue
        if ln.startswith("…"):
            rows.append(("…", "", ln))
            continue
        if not ln or ln[0] not in " +-":  # nothing else is a row (no `\ No newline` on 3.12)
            continue
        if gap:
            rows.append(("@", "", ""))
            gap = False
        kind, text = ln[:1], ln[1:].expandtabs(4)  # a tab would measure as nothing in `diff_box`
        if kind == "-":
            rows.append(("-", str(old), text))
            old += 1
        elif kind == "+":
            rows.append(("+", str(new), text))
            new += 1
        else:
            rows.append((" ", str(new), text))
            old, new = old + 1, new + 1
    width = max((len(n) for _, n, _ in rows if n), default=0)
    return [(k, n.rjust(width) if n else "", t) for k, n, t in rows]


# a row of `diff_box`: kind (diff_rows', or "border"), then the body in three parts so a caller
# can paint the marker on its own — `before` is the number column, `after` the text; `pad` is the
# blank cells to the box's inner edge
DiffBoxRow = tuple[str, str, str, str, int]
DiffPiece = tuple[str, str]  # (style, text): one token of a diff line, its Pygments style as prompt_toolkit reads it


def highlight_diff(text: str, path: str, *, code_theme: str = "monokai") -> list[DiffPiece]:
    """One line of a diff, tokenised in its file's language (Pygments, by the path's suffix; none
    known, or a theme that is the terminal's own palette — `ansi_*` — : one plain piece). The styles
    are Pygments' for `code_theme` — the code blocks' theme, so a diff reads like the code around it
    — as prompt_toolkit style strings: the colour, `bold`/`italic` when the token carries them. The
    diff's own ground and marker ride on the fragment's class beside these (`transcript._diff_block`).
    The user's call, 2026-12-03: "code inside diff blocks should have markdown for the language"."""
    from functools import lru_cache

    from pygments import token
    from pygments.lexers import get_lexer_for_filename
    from pygments.styles import get_style_by_name

    @lru_cache(maxsize=16)
    def _styles(theme: str) -> list[tuple[Any, str]] | None:
        """The style's token colours, most specific first — Pygments' `in` is the subtoken relation
        (`Name.Function in Name`), so the first token the lexer's token is *under* wins."""
        try:
            style = get_style_by_name(theme)
        except Exception:
            return None
        out: list[tuple[Any, str]] = []
        for tok in (
            token.Token.Name.Function,
            token.Token.Name.Class,
            token.Token.Name.Builtin,
            token.Token.Name.Attribute,
            token.Token.Keyword,
            token.Token.String,
            token.Token.Comment,
            token.Token.Number,
            token.Token.Operator,
            token.Token.Name,
        ):
            s = style.style_for_token(tok)
            parts = [f"#{s['color']}" if s.get("color") else "", *("bold" if s.get("bold") else []), *("italic" if s.get("italic") else [])]
            out.append((tok, " ".join(p for p in parts if p)))
        return out

    styles = _styles(code_theme) if not code_theme.startswith("ansi") else None
    if styles is None:
        return [("", text)]
    try:
        lexer = get_lexer_for_filename(path, stripnl=False, ensurenl=False)
    except Exception:
        return [("", text)]
    out: list[DiffPiece] = []
    for ttype, value in lexer.get_tokens(text):
        style = next((s for tok, s in styles if ttype in tok), "")
        if out and out[-1][0] == style:
            out[-1] = (style, out[-1][1] + value)
        else:
            out.append((style, value))
    return out or [("", text)]


def cut(text: str, width: int) -> str:
    """The first `width` display columns, `…` standing for what fell off; unchanged if it fits."""
    return text if cwidth(text) <= width else _head(text, width - 1) + "…"


def diff_box(diff: str, width: int) -> list[DiffBoxRow]:
    """A write tool's diff as a rounded box `width` columns wide — the REPL's and the viewer's
    one layout, Claude Code's: every row painted to the full width on its ground, the text never
    dimmed (the ground and the marker carry the colour). Rows never wrap: a long line is cut."""
    rows = diff_rows(diff)
    if not rows:
        return []
    width = max(width, 24)
    inner = width - 4  # the frame, and a blank cell inside each side
    top = "╭" + "─" * (width - 2) + "╮"
    bottom = "╰" + "─" * (width - 2) + "╯"
    out: list[DiffBoxRow] = [("border", top, "", "", 0)]
    for kind, num, text in rows:
        if kind in "@":
            before, marker, after = "", "⋯", ""
        elif kind == "…":
            before, marker, after = "", "", text
        else:
            before, marker, after = num + " ", kind, " " + text
        after = cut(after, inner - cwidth(before) - cwidth(marker))
        pad = inner - cwidth(before) - cwidth(marker) - cwidth(after)
        out.append((kind, before, marker, after, pad))
    out.append(("border", bottom, "", "", 0))
    return out


def paragraph_end(text: str) -> int:
    """End of the last complete block — a blank line outside a code fence, or a fence that just
    closed; -1 if none. Fences follow CommonMark: 3+ backticks or tildes indented at most three
    spaces, closed by the same character and at least the same length. A single trailing newline
    is a line break inside a paragraph, not a blank line."""
    if not text:
        return -1
    cut, pos, fence = -1, 0, ""
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    for line in lines:
        end = pos + len(line)
        m = _FENCE.match(line)
        info = m.group(2) if m else ""
        if not fence:
            if m and not (m.group(1)[0] == "`" and "`" in info):
                fence = m.group(1)  # an info string with a backtick is inline code, not a fence
            elif not line.strip():
                cut = end + 1
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not info.strip():
            fence = ""
            cut = end + 1
        pos = end + 1
    return cut


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


try:
    from wcwidth import wcswidth  # a prompt_toolkit dependency; imported once, it is a hot path
except ImportError:  # pragma: no cover - width falls back to character count
    wcswidth = None


def cwidth(text: str) -> int:
    return max(0, wcswidth(text)) if wcswidth is not None else len(text)


def terminal_size() -> tuple[int, int]:
    s = shutil.get_terminal_size()
    return s.columns, s.lines


def _tail(text: str, width: int) -> str:
    """The last `width` display columns of `text` (CJK and emoji count as two)."""
    out: list[str] = []
    used = 0
    for ch in reversed(text):
        w = cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(reversed(out))


def _head(text: str, width: int) -> str:
    """The first `width` display columns of `text`."""
    out: list[str] = []
    used = 0
    for ch in text:
        w = cwidth(ch)
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def _wrap(line: str, width: int) -> list[str]:
    """Word-wrap to `width` display columns; a word longer than a row is cut by columns."""
    out: list[str] = []
    cur = ""
    for word in line.split(" "):
        candidate = word if not cur else f"{cur} {word}"
        if cwidth(candidate) <= width:
            cur = candidate
            continue
        if cur:
            out.append(cur)
        while cwidth(word) > width:
            head = _head(word, width)
            out.append(head)
            word = word[len(head) :].lstrip()
        cur = word
    if cur:
        out.append(cur)
    return out or [""]


_MD_HEADING = re.compile(r"^ {0,3}#{1,6}\s+")
_MD_BULLET = re.compile(r"^(\s*)[-*+]\s+")
_MD_CODE = re.compile(r"`([^`]*)`")
_MD_EMPH = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")


def plain_markdown(text: str, width: int | None = None) -> list[str]:
    """Markdown reduced to plain lines: headings unmarked, `-` bullets become `• `, `code` and
    *emphasis* lose their markers, fenced code keeps its lines indented; paragraphs wrapped to
    `width` display columns (None = no wrap) and separated by a blank line."""
    if not text.strip():
        return []
    lines: list[str] = []
    fence = ""
    for para in re.split(r"\n\s*\n", text):
        out: list[str] = []
        for line in para.split("\n"):
            m = _FENCE.match(line)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                fence = "" if fence else m.group(1)
                continue
            if fence:
                out.append("    " + line.rstrip())
                continue
            line = _MD_CODE.sub(r"\1", _MD_BULLET.sub(r"\1• ", _MD_HEADING.sub("", line)))
            line = _MD_EMPH.sub(r"\2", line)
            if line.strip():
                out.extend(_wrap(line, width) if width else [line])
        if out:
            lines.extend(out)
            lines.append("")
    while lines and not lines[-1]:
        lines.pop()
    return lines


# A prose line ending in a question mark (a closing quote or bracket may follow) is the model
# asking the user something; such a line is set bold, so the question stands out in the answer.
_QUESTION = re.compile(r"\?[\"'”’)\]]*$")  # noqa: RUF001 — the curly quotes are matched on purpose


def display_tool_name(name: str) -> str:
    """The name the rows show for a tool call — the wire name with an MCP tool's server as its namespace:
    `mcp__telegram__send_telegram` reads `Telegram::send` (`SERVER_NAMES`: `telegram` → `Telegram`, its
    verb dropped when the rest still names the act). The model sends the wire name and every rule
    matches on it (the `mcp__` prefix: permissions, recaps, `/mcp`); this is the name the user reads —
    the call line, the permission question, the recap (the user, 2026-12-05: "haven't we renamed
    mcp__telegram__send_telegram?")."""
    m = re.fullmatch(r"mcp__([a-z0-9_-]+?)__(.+)", name)
    if m is None:
        return name
    server, tool = m.group(1), m.group(2)
    pretty = SERVER_NAMES.get(server, server[:1].upper() + server[1:])
    return f"{pretty}::{tool}"


SERVER_NAMES = {"telegram": "Telegram"}


def is_question(line: str) -> bool:
    """A line of model text that asks the user something (see `_QUESTION`)."""
    return bool(_QUESTION.search(line.rstrip()))


class _GridTable(_RichTableElement):
    """rich's table element, its table a grid: the frame, a rule between rows and a divider between
    columns — rich's own is `box.SIMPLE`, a rule under the header and nothing else (the user's call,
    2026-12-12: "it needs borders & row/column separators"). rich still reads the cells into a `Table`,
    which takes its look from its attributes as it renders, so the one it built is restyled here: frame
    and rules in the theme's `markdown.table.border`, the header bold, the cells as they were."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        for renderable in super().__rich_console__(console, options):
            if isinstance(renderable, Table):
                renderable.box, renderable.show_lines, renderable.pad_edge = box.ROUNDED, True, True
                renderable.collapse_padding = False  # a cell flush against its divider (`│Saved`) reads as one word with it
            yield renderable


class Markdown(_RichMarkdown):
    """rich's `Markdown` with one more inline tag: `tool`, for a tool named in prose (`model_markdown`
    sets a `code_inline` token's tag to it; rich builds its style name, `markdown.<tag>`, from the tag,
    and only renders a tag that is in `inlines` — outside the set the text is dropped, which is what
    a bare `tag = "tool"` did), and its tables as grids (`_GridTable`). The rules are the theme's
    (`Theme.markdown_styles`)."""

    inlines = _RichMarkdown.inlines | {"tool"}
    elements: ClassVar[dict[str, type]] = {**_RichMarkdown.elements, "table_open": _GridTable}


def model_markdown(
    text: str, *, code_theme: str = "ansi_dark", questions: bool = True, tool_names: frozenset[str] = frozenset()
) -> Markdown:
    """rich's `Markdown` for a block of model text; with `questions`, every source line ending in
    `?` is bold: strong tokens are added around that line's parsed inline tokens (`Markdown.parsed`
    is markdown-it's list; a soft line break is rich's space), so no `**` in the text can clash
    with it and an already bold one is not doubled; fenced code has no inline tokens. A backticked
    name in `tool_names` (the registry's: `` `Bash` ``, `` `get_issue` ``) has its `code_inline` token's
    `tag` set to `tool`, so rich asks for `markdown.tool` — the theme's tool colour, bold, as the
    call line — instead of `markdown.code` (the user's call, 2026-12-03: a tool named in prose is a
    tool, not a variable). Thinking is rendered with `questions=False`."""
    md = Markdown(text, code_theme=code_theme)
    if tool_names:
        for tok in md.parsed:
            for child in tok.children or ():
                if child.type == "code_inline" and child.content in tool_names:
                    child.tag = "tool"  # what rich builds its style name from: markdown.<tag>
    if questions:
        for tok in md.parsed:
            if tok.type != "inline" or not tok.children:
                continue
            if not is_question(tok.content[tok.content.rfind("\n") + 1 :]):  # its last line
                continue
            start = 0
            for i, child in enumerate(tok.children):
                if child.type in ("softbreak", "hardbreak"):
                    start = i + 1  # the last line's first token; what precedes it stays as it was
            tok.children = [
                Token("strong_open", "strong", 1),
                *tok.children[start:],
                Token("strong_close", "strong", -1),
            ]
    return md


@lru_cache(maxsize=8)
def rich_theme(theme: Theme, *, thinking: bool = False) -> RichTheme:
    """The theme as rich's `Theme` — its `markdown.*` rules (`Theme.markdown_styles`) over rich's
    defaults — for the Console that draws the model's text, in the REPL and the viewer alike. Cached
    per theme, a frozen dataclass: `/theme` swaps the Printer's and the next block takes the new one.
    `thinking`: the plain text in the theme's dim, the grey of the REPL's thinking pane."""
    styles = theme.markdown_styles()
    if thinking:
        styles["markdown.paragraph"] = theme.dim  # inline code, links and headings keep their colours
    return RichTheme(styles=styles)


def thinking_lines(text: str, width: int, max_rows: int) -> list[str]:
    """The last `max_rows` lines of `text` as plain prose (`plain_markdown`), at most `width`
    columns; a line cut above is marked with a leading `…`. The pane is the frontend's."""
    if max_rows <= 0 or width <= 0 or not text.strip():
        return []
    lines = plain_markdown(text[-max_rows * (width + 1) * 4 :], width)
    if len(lines) > max_rows:  # cut above: say so at the start of the first shown line
        lines = lines[-max_rows:]
        first = lines[0]
        lines[0] = "…" + (first if cwidth(first) + 1 <= width else _tail(first, width - 1))
    return lines


_NOTE_HEAD = re.compile(
    r"\n\n(?:Context from a (?P<event>\w+) hook|Note from the harness), not typed by the user:\n"
)  # `HOOK_CONTEXT_NOTE`, then `prompts.DATE_NOTE`


def split_hook_note(text: str) -> tuple[str, list[str]]:
    """A user message with the harness's notes under it — the hooks' context (`HOOK_CONTEXT_NOTE`; a SessionStart
    note follows the UserPromptSubmit one in the first message after a restart), the date's (`DATE_NOTE`): the
    typed words, and each note as its own row — `<event> hook: <text>`, a harness note's text alone — so no
    renderer shows the plumbing as the user's prompt."""
    parts = _NOTE_HEAD.split(text)  # the typed words, then event, context, event, context…
    notes = []
    for i in range(1, len(parts), 2):
        context = " ".join(part.strip() for part in parts[i + 1].split("\n") if part.strip())
        notes.append(f"{parts[i]} hook: {context}" if parts[i] else context)
    return parts[0], notes
