"""Named colour themes, vim's colorschemes: the terminal UI's palette in one table.

A `Theme` is hex colours by role plus the Pygments style for code blocks. The REPL's `Printer`
takes SGR codes from it — each hex becomes 24-bit when `COLORTERM` says the terminal has it, else
the nearest xterm-256 entry; "" leaves the terminal's own colour — and the transcript viewer its
prompt_toolkit style strings. `fg` and `bg` are the text colour and the ground under everything
metro prints; `markdown_styles()` dresses rich's markdown (the model's text, in both the REPL and
the viewer) in the same roles. `[ui] theme = "name"` selects one (`monokai` is the default,
`terminal` the basic ANSI look); `[themes.<name>]` defines another or overrides one through
`extends` — or a file of its own does, `<name>.toml` in the `themes/` directory next to the config
file (`themes_from_dir`: the same table, its stem the name). `/theme` lists them, switches for the
session and reads a theme file again.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

_HEX = re.compile(r"^#[0-9a-fA-F]{6}\Z")  # fullmatch: `$` would take a trailing newline

# xterm's 256 entries as RGB: the 16 the terminal names (its defaults here), the 6-level cube
# (levels 0, 95 … 255), the 24 greys — the nearest is what a theme's hex becomes in an SGR code
_PALETTE: list[tuple[int, int, int]] = [
    (0, 0, 0),
    (128, 0, 0),
    (0, 128, 0),
    (128, 128, 0),
    (0, 0, 128),
    (128, 0, 128),
    (0, 128, 128),
    (192, 192, 192),
    (128, 128, 128),
    (255, 0, 0),
    (0, 255, 0),
    (255, 255, 0),
    (0, 0, 255),
    (255, 0, 255),
    (0, 255, 255),
    (255, 255, 255),
    *((r, g, b) for r in (0, 95, 135, 175, 215, 255) for g in (0, 95, 135, 175, 215, 255) for b in (0, 95, 135, 175, 215, 255)),
    *((8 + 10 * i,) * 3 for i in range(24)),
]


@lru_cache(maxsize=256)
def xterm256(hex: str) -> int:
    """The nearest xterm-256 palette entry for `#rrggbb` (squared RGB distance)."""
    rgb = tuple(int(hex[i : i + 2], 16) for i in (1, 3, 5))
    return min(range(256), key=lambda i: sum((c - d) ** 2 for c, d in zip(_PALETTE[i], rgb, strict=True)))


# `COLORTERM` promises 24-bit — the signal rich goes by too, so a code block's ground and the frame
# around it round the same way. Read once, at import: the terminal under a running metro does not
# change (the pty tests set it for their child, a unit test patches it).
_TRUECOLOR = os.environ.get("COLORTERM", "").strip().lower() in ("truecolor", "24bit")


def truecolor() -> bool:
    """Whether the terminal was promised 24-bit colour at start; prompt_toolkit's apps are set to
    the matching depth (`transcript.ui_color_depth`), rich detects the same variable itself."""
    return _TRUECOLOR


def _rgb(hex: str) -> tuple[int, int, int]:
    return int(hex[1:3], 16), int(hex[3:5], 16), int(hex[5:7], 16)


def fg(hex: str) -> str:
    """SGR for a theme colour as foreground; "" for the terminal's own."""
    if not hex:
        return ""
    if _TRUECOLOR:
        return "\x1b[38;2;{};{};{}m".format(*_rgb(hex))
    return f"\x1b[38;5;{xterm256(hex)}m"


def bg(hex: str) -> str:
    """SGR for a theme colour as background; "" for the terminal's own."""
    if not hex:
        return ""
    if _TRUECOLOR:
        return "\x1b[48;2;{};{};{}m".format(*_rgb(hex))
    return f"\x1b[48;5;{xterm256(hex)}m"


# the kinds of a row the Printer keeps for the conversation window (`Printer.lines`, its fourth element):
# the colour the row was printed in, named — the SGR codes are stripped when it is kept, and the
# window paints these from the theme (`transcript.note_lines`). Theme vocabulary: both renderers read it.
WARN, ERROR = "warn", "error"


@dataclass(frozen=True)
class Theme:
    """One palette: every colour `#rrggbb`, "" = the terminal's own (no code, no rule)."""

    name: str
    fg: str = ""  # the text colour
    bg: str = ""  # the ground under everything metro prints; the REPL pads every row with it
    dim: str = ""  # notes, usage lines, frames — always with the dim attribute
    result: str = ""  # a tool call's result rows; "" = the theme's text colour
    accent: str = ""  # the thinking marker, headings and links in the model's text (bold)
    tool: str = ""  # tool names (bold); "" = accent
    ok: str = ""  # a finished call's ●
    code: str = ""  # inline code in the model's markdown — a function, a variable, a path named in prose; "" = ok
    error: str = ""  # errors, a failed call, the yolo banner
    warn: str = ""  # warnings, the permission question (bold)
    user: str = ""  # the prompt's `> ` line (bold)
    shell: str = ""  # the prompt's input line while what is typed is a `!` shell command
    prompt_bg: str = ""  # the running prompt's ground, the bar, inline code's ground
    diff_frame: str = ""
    diff_ctx_bg: str = ""  # a code block's ground
    diff_remove_bg: str = ""
    diff_add_bg: str = ""
    diff_remove: str = ""  # a `-` row's marker
    diff_add: str = ""  # a `+` row's marker
    code_theme: str = "monokai"  # markdown code blocks: a Pygments style, or ansi_dark / ansi_light

    # -- SGR codes for the Printer ----------------------------------------------------------

    @property
    def base_code(self) -> str:
        """The text colour and the ground as one SGR prefix; "" when the theme has neither."""
        return fg(self.fg) + bg(self.bg)

    @property
    def base_style(self) -> str:
        """The same as a prompt_toolkit / rich style string (`#f8f8f2 bg:#272822`), "" when neither."""
        return " ".join(p for p in (self.fg, f"bg:{self.bg}" if self.bg else "") if p)

    @property
    def dim_code(self) -> str:
        return "\x1b[2m" + fg(self.dim)

    @property
    def result_code(self) -> str:
        return fg(self.result or self.fg)

    @property
    def accent_code(self) -> str:
        return "\x1b[1m" + fg(self.accent)

    @property
    def tool_code(self) -> str:
        return "\x1b[1m" + fg(self.tool or self.accent)

    @property
    def ok_code(self) -> str:
        return fg(self.ok)

    @property
    def error_code(self) -> str:
        return fg(self.error)

    @property
    def warn_code(self) -> str:
        return fg(self.warn)

    @property
    def error_bg_code(self) -> str:
        return bg(self.error)

    @property
    def prompt_code(self) -> str:
        return "\x1b[1m" + fg(self.user) + bg(self.prompt_bg)

    @property
    def diff_ctx_bg_code(self) -> str:
        return bg(self.diff_ctx_bg)

    @property
    def diff_remove_bg_code(self) -> str:
        return bg(self.diff_remove_bg)

    @property
    def diff_add_bg_code(self) -> str:
        return bg(self.diff_add_bg)

    @property
    def diff_remove_mark_code(self) -> str:
        return "\x1b[1m" + fg(self.diff_remove) + bg(self.diff_remove_bg)

    @property
    def diff_add_mark_code(self) -> str:
        return "\x1b[1m" + fg(self.diff_add) + bg(self.diff_add_bg)

    # -- prompt_toolkit style strings ---------------------------------------------------------

    @property
    def warn_style(self) -> str:
        """The permission question row."""
        return f"bold {self.warn}".rstrip()

    # -- rich's markdown ---------------------------------------------------------------------

    def markdown_styles(self) -> dict[str, str]:
        """The theme as rich's `markdown.*` rules, so the model's text wears the palette wherever
        rich draws it (the REPL's output and the transcript viewer) — rich's own are the ANSI
        palette: magenta headings, cyan code and lists. Headings, links and bullets take `accent`,
        rich's weight per level kept (h1 bold underlined, h2 underlined, h3 bold, h4 italic);
        inline code is `code` (the scheme's blue: a function or a variable named in prose — the
        user's call, 2026-12-03; `ok` before) on the prompt's ground; a quote is `dim`, a
        comment; an ordered list's numbers `warn`; a table's frame and rules `dim`. Rich's syntax: a ground is
        `on <colour>`, where prompt_toolkit says `bg:<colour>`."""
        code = f"{self.code or self.ok} on {self.prompt_bg}".rstrip()
        return {
            "markdown.h1": f"bold underline {self.accent}".rstrip(),
            "markdown.h2": f"underline {self.accent}".rstrip(),
            "markdown.h3": f"bold {self.accent}".rstrip(),
            "markdown.h4": f"italic {self.accent}".rstrip(),
            "markdown.h6": self.dim,
            "markdown.code": code if self.prompt_bg else (self.code or self.ok),
            "markdown.tool": f"bold {self.tool or self.accent}",  # a tool named in prose (text.model_markdown): as the call line
            "markdown.code_block": f"on {self.diff_ctx_bg}" if self.diff_ctx_bg else "",
            "markdown.block_quote": self.dim,
            "markdown.list": "",
            "markdown.item.bullet": f"bold {self.dim}".rstrip(),
            "markdown.item.number": self.warn,
            "markdown.link": f"{self.accent} underline".strip(),
            "markdown.link_url": f"{self.accent} underline".strip(),
            "markdown.table.border": self.dim,
            "markdown.table.header": "bold",
            "markdown.kbd": f"bold {self.warn}".rstrip(),
        }


MONOKAI = Theme(
    "monokai",
    fg="#f8f8f2",
    bg="#272822",
    dim="#75715e",
    result="#c2c0b7",  # the model's text a few shades darker: #f8f8f2 blended 25 % toward the page's #272822
    accent="#66d9ef",
    tool="#66d9ef",  # blue — the scheme's class names (the user, 2026-12-05; it was the function names'
    # green, the same as `ok`: a succeeded call's ● could not be told from its own name)
    ok="#a6e22e",
    code="#66d9ef",  # the scheme's blue (its class names): a function or a variable named in prose
    error="#f92672",
    warn="#fd971f",
    prompt_bg="#3e3d32",  # the scheme's selection colour
    shell="#f92672",  # the scheme's pink, as `error`: a theme may move one without the other
    diff_frame="#75715e",
    diff_ctx_bg="#1c1d19",  # the diff box's own ground: darker than the page's (the user, 2026-12-03 — the
    # ± rows keep their hue; the box reads as a sunk panel, the coloured rows as the changes in it)
    diff_remove_bg="#5f0000",
    diff_add_bg="#005f00",
    diff_remove="#f92672",
    diff_add="#a6e22e",
    code_theme="monokai",
)

# the look before themes: the terminal's own palette, nothing but attributes and the 16 colours
TERMINAL = Theme(
    "terminal",
    accent="#00ffff",
    ok="#00ff00",
    error="#ff0000",
    warn="#ffff00",
    prompt_bg="#3a3a3a",
    shell="#ff00ff",  # the palette's pink is its magenta
    diff_ctx_bg="#1a1a1a",
    diff_remove_bg="#5f0000",
    diff_add_bg="#005f00",
    diff_remove="#ff0000",
    diff_add="#00ff00",
    code_theme="ansi_dark",
)

BUILT_INS: dict[str, Theme] = {"monokai": MONOKAI, "terminal": TERMINAL}


def default_theme() -> Theme:
    return MONOKAI


def _roles() -> tuple[str, ...]:
    return tuple(f.name for f in fields(Theme) if f.name != "name")


def theme_from_toml(name: str, data: Any, known: dict[str, Theme], where: str | None = None) -> Theme:
    """`[themes.<name>]`: `extends = "name"` takes that theme as the base (a built-in or one
    defined before it; the theme of the same name if it overrides one), every other key is a
    role. ValueError on anything else, on a colour that is not `#rrggbb` or "", on an unknown
    Pygments style — surfaced as ConfigError by the loader. `where` leads those messages (the
    table by default; a theme file passes its path)."""
    where = where or f"[themes.{name}]"
    if not isinstance(data, dict):
        raise ValueError(f"{where} must be a table")
    extends = data.get("extends", name if name in known else None)
    if extends is not None and (not isinstance(extends, str) or extends not in known):
        raise ValueError(f"{where} extends unknown theme {extends!r}")
    base = known[extends] if extends is not None else MONOKAI
    unknown = set(data) - {"extends", *_roles()}
    if unknown:
        raise ValueError(f"{where} unknown keys: {', '.join(map(repr, sorted(unknown)))}")  # repr: a key is file text
    values: dict[str, str] = {}
    for key, value in data.items():
        if key == "extends":
            continue
        if not isinstance(value, str):
            raise ValueError(f"{where} {key!r} must be a string")
        if key == "code_theme":
            if value not in ("ansi_dark", "ansi_light"):
                from pygments.styles import get_style_by_name
                from pygments.util import ClassNotFound

                try:
                    get_style_by_name(value)
                except ClassNotFound as e:  # a ValueError pygments raises for an unknown style
                    raise ValueError(f"{where} code_theme {value!r}: {e}") from e
            values[key] = value
        else:
            value = value.lower()
            if value and not _HEX.match(value):
                raise ValueError(f'{where} {key}: expected #rrggbb or ""')
            values[key] = value
    return replace(base, name=name, **values)


def resolve_theme(name: str, user: dict[str, Any], known: dict[str, Theme] | None = None) -> tuple[Theme, dict[str, Theme]]:
    """The theme `name` names and the user-defined themes: an earlier layer's (`known`, which may
    override a built-in), then `[themes.*]` in file order — each extending a built-in or an
    earlier one — then `[ui] theme`. ValueError on anything unknown."""
    themes = {**BUILT_INS, **(known or {})}
    defined = dict(known or {})
    for tname, table in user.items():
        themes[tname] = theme_from_toml(tname, table, themes)
        defined[tname] = themes[tname]
    if name not in themes:
        raise ValueError(f"unknown theme {name!r}: {', '.join(themes)}")
    return themes[name], defined


# -- theme files -------------------------------------------------------------------


def _read(path: Path) -> Any:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, ValueError) as e:  # TOMLDecodeError and UnicodeDecodeError are ValueErrors
        raise ValueError(f"{path}: {e}") from e


def theme_from_file(path: Path, known: dict[str, Theme]) -> Theme:
    """A theme file: the whole document is the theme's table — `extends` and the roles, as in
    `[themes.<name>]` — and its stem its name (`nord.toml` is `nord`). `known` are the other user
    themes (the built-ins are always there). ValueError on a file that is not TOML or not a theme,
    its path leading the message."""
    return theme_from_toml(path.stem, _read(path), {**BUILT_INS, **known}, where=f"{path}:")


def themes_from_dir(d: Path, known: dict[str, Theme]) -> dict[str, Theme]:
    """Every `*.toml` in `d` as a theme (`theme_from_file`); a missing directory is none, an
    unreadable one a ValueError. `extends` may name a built-in, an earlier layer's theme (`known`,
    which a file of the same name overrides) or another file's, whatever the file order — a cycle
    is a ValueError, as is a bad file; a file may extend the theme of its own name (the built-in
    or an earlier layer's). The names map to `d / <name>.toml`, which is how the loader tells a
    file's theme from a table's."""
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return {}
    except OSError as e:  # pathlib's glob swallows this; a theme silently not there is worse
        raise ValueError(f"{d}: {e.strerror or e}") from e
    files = [d / n for n in names if n.endswith(".toml") and not n.startswith(".") and (d / n).is_file()]
    tables = {p.stem: (p, _read(p)) for p in files}
    themes: dict[str, Theme] = {}
    loading: list[str] = []  # the files being resolved, outermost first: a cycle names them

    def load(name: str) -> Theme:
        if name in themes:
            return themes[name]
        path, data = tables[name]
        extends = data.get("extends") if isinstance(data, dict) else None
        if isinstance(extends, str) and extends != name and extends in tables and extends not in themes:
            if extends in loading:
                raise ValueError(f"{path}: extends cycle {' -> '.join([*loading, name, extends])}")
            loading.append(name)
            load(extends)
            loading.pop()
        themes[name] = theme_from_toml(name, data, {**BUILT_INS, **known, **themes}, where=f"{path}:")
        return themes[name]

    for name in tables:
        load(name)
    return themes
