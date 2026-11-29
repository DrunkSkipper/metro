"""Ctrl-O: the full transcript of this session, scrollable, on the alternate screen.

The REPL's scrollback shows answers and tool lines only — thinking is a one-line pane, results
are previews. This view renders the live message list (`AgentLoop.messages`) as text: every
prompt as a `>` line, the full thinking as `✻` lines, each call with its result, then the turn in
progress. The text stays plain; styles come from the line markers (`_MarkerLexer`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.styles import Style

from metro.render import plain_markdown
from metro.types import (
    Message,
    Role,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    preview_of,
)

MAX_RESULT_LINES = 12
HELP = " ↑ ↓ PgUp PgDn Home End · q / Ctrl-O closes "
USER, THINK, TOOL, RESULT, ERROR = "user", "thinking", "tool", "result", "error"
_MARKERS = {"> ": USER, "✻ ": THINK, "● ": TOOL, "⎿ ": RESULT, "✗ ": ERROR}


def _marked(lines: list[str], first: str, rest: str) -> list[str]:
    """The first line gets the marker (`✻ `), the following ones are indented under it."""
    return [first + lines[0], *(rest + line for line in lines[1:])] if lines else []


def render_transcript(
    messages: Sequence[Message], *, live_thinking: str = "", live_text: str = ""
) -> str:
    """Plain text with one marker per block; `live_*` is the turn in progress."""
    out: list[str] = []
    for m in messages:
        if m.role is Role.USER:
            for r in (b for b in m.content if isinstance(b, ToolResultBlock)):
                lines = r.content.strip("\n").split("\n") if r.content.strip() else ["(no output)"]
                out += _marked(lines[:MAX_RESULT_LINES], "✗ " if r.is_error else "⎿ ", "  ")
                if len(lines) > MAX_RESULT_LINES:
                    out.append(f"  … ({len(lines) - MAX_RESULT_LINES} more lines)")
            text = "\n".join(b.text for b in m.content if isinstance(b, TextBlock))
            if text.strip():
                out += ["", *_marked(text.strip().split("\n"), "> ", "  "), ""]
            continue
        for b in m.content:
            if isinstance(b, ThinkingBlock) and b.thinking.strip():
                out += _marked(plain_markdown(b.thinking), "✻ ", "  ")  # grey, but rendered
            elif isinstance(b, TextBlock) and b.text.strip():
                out += plain_markdown(b.text)
            elif isinstance(b, ToolUseBlock):
                out.append(f"● {b.name} {preview_of(b.name, b.input)}")
    if live_thinking.strip():
        out += _marked(plain_markdown(live_thinking), "✻ ", "  ")
    if live_text.strip():
        out += plain_markdown(live_text)
    return "\n".join(out)


class _MarkerLexer(Lexer):
    """Styles by marker: a marker line sets the class, indented lines inherit it."""

    def get_tokens(self, line: str) -> list[tuple[str, str]]:
        cls = _MARKERS.get(line[:2], "")
        return [(f"class:transcript.{cls}", line)] if cls else [("", line)]

    def lex_document(self, document: Document) -> Any:
        lines = document.lines
        styles: list[str] = []
        state = ""
        for line in lines:
            cls = _MARKERS.get(line[:2])
            if cls:
                state = cls
            elif not line.startswith("  "):
                state = ""  # a blank or unmarked line ends the block
            styles.append(state)

        def get(lineno: int) -> list[tuple[str, str]]:
            if lineno >= len(lines):
                return []
            return (
                [(f"class:transcript.{styles[lineno]}", lines[lineno])]
                if styles[lineno]
                else [("", lines[lineno])]
            )

        return get


async def show_transcript(text: str, *, title: str = "transcript") -> None:
    """Full-screen, alternate buffer; closes on q / Esc / Ctrl-O / Ctrl-C. Opens at the end."""
    buffer = Buffer(document=Document(text, cursor_position=len(text)), read_only=True)
    kb = KeyBindings()

    def page(app: object) -> int:
        return max(1, app.output.get_size().rows - 3)  # type: ignore[attr-defined]

    @kb.add("q")
    @kb.add("escape")
    @kb.add("c-o")
    @kb.add("c-c")
    def _exit(event: Any) -> None:
        event.app.exit()

    @kb.add("up")
    @kb.add("k")
    def _up(event: Any) -> None:
        event.app.current_buffer.cursor_up()

    @kb.add("down")
    @kb.add("j")
    def _down(event: Any) -> None:
        event.app.current_buffer.cursor_down()

    @kb.add("pageup")
    def _pageup(event: Any) -> None:
        event.app.current_buffer.cursor_up(count=page(event.app))

    @kb.add("pagedown")
    def _pagedown(event: Any) -> None:
        event.app.current_buffer.cursor_down(count=page(event.app))

    @kb.add("home")
    @kb.add("g")
    def _home(event: Any) -> None:
        event.app.current_buffer.cursor_position = 0

    @kb.add("end")
    @kb.add("G")
    def _end(event: Any) -> None:
        buf = event.app.current_buffer
        buf.cursor_position = len(buf.text)

    control = BufferControl(buffer=buffer, lexer=_MarkerLexer(), focusable=True)
    layout = Layout(
        HSplit(
            [
                Window(control, wrap_lines=True),
                Window(
                    FormattedTextControl(
                        [(f"class:transcript.{USER}", title), ("class:transcript.help", HELP)]
                    ),
                    height=1,
                ),
            ]
        )
    )
    app: Application[None] = Application(
        layout=layout,
        key_bindings=kb,
        full_screen=True,
        mouse_support=True,
        style=Style.from_dict(
            {
                f"transcript.{USER}": "bold",
                f"transcript.{THINK}": "dim",
                f"transcript.{TOOL}": "cyan",
                f"transcript.{RESULT}": "",  # like the call line: not grey
                f"transcript.{ERROR}": "red",
                "transcript.help": "reverse",
            }
        ),
    )
    await app.run_async()
