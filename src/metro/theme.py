"""Named colour themes, vim's colorschemes: the terminal UI's palette in one table.

A `Theme` is hex colours by role plus the Pygments style for code blocks. The REPL's `Printer`
takes SGR codes from it — each hex becomes the nearest xterm-256 entry, "" leaves the terminal's
own colour — and the transcript viewer its prompt_toolkit style strings. `[ui] theme = "name"`
selects one (`monokai` is the default, `terminal` the basic ANSI look); `[themes.<name>]` defines
another or overrides one through `extends`. `/theme` lists them and switches for the session.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields, replace
from functools import lru_cache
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
    *(
        (r, g, b)
        for r in (0, 95, 135, 175, 215, 255)
        for g in (0, 95, 135, 175, 215, 255)
        for b in (0, 95, 135, 175, 215, 255)
    ),
    *((8 + 10 * i,) * 3 for i in range(24)),
]


@lru_cache(maxsize=256)
def xterm256(hex: str) -> int:
    """The nearest xterm-256 palette entry for `#rrggbb` (squared RGB distance)."""
    rgb = tuple(int(hex[i : i + 2], 16) for i in (1, 3, 5))
    return min(
        range(256), key=lambda i: sum((c - d) ** 2 for c, d in zip(_PALETTE[i], rgb, strict=True))
    )


def fg(hex: str) -> str:
    """SGR for a theme colour as foreground; "" for the terminal's own."""
    return f"\x1b[38;5;{xterm256(hex)}m" if hex else ""


def bg(hex: str) -> str:
    """SGR for a theme colour as background; "" for the terminal's own."""
    return f"\x1b[48;5;{xterm256(hex)}m" if hex else ""


@dataclass(frozen=True)
class Theme:
    """One palette: every colour `#rrggbb`, "" = the terminal's own (no code, no rule)."""

    name: str
    dim: str = ""  # notes, usage lines, frames — always with the dim attribute
    accent: str = ""  # tool names and the thinking marker (bold)
    ok: str = ""  # a finished call's ●
    error: str = ""  # errors, a failed call, the yolo banner
    warn: str = ""  # warnings, the permission question (bold)
    user: str = ""  # the prompt's `> ` line (bold)
    prompt_bg: str = ""  # the running prompt's ground, the bar
    diff_frame: str = ""
    diff_ctx_bg: str = ""
    diff_remove_bg: str = ""
    diff_add_bg: str = ""
    diff_remove: str = ""  # a `-` row's marker
    diff_add: str = ""  # a `+` row's marker
    code_theme: str = "monokai"  # markdown code blocks: a Pygments style, or ansi_dark / ansi_light

    # -- SGR codes for the Printer ----------------------------------------------------------

    @property
    def dim_code(self) -> str:
        return "\x1b[2m" + fg(self.dim)

    @property
    def accent_code(self) -> str:
        return "\x1b[1m" + fg(self.accent)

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


MONOKAI = Theme(
    "monokai",
    dim="#75715e",
    accent="#66d9ef",
    ok="#a6e22e",
    error="#f92672",
    warn="#fd971f",
    prompt_bg="#3e3d32",  # the scheme's selection colour
    diff_frame="#75715e",
    diff_ctx_bg="#272822",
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
    diff_ctx_bg="#262626",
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


def theme_from_toml(name: str, data: Any, known: dict[str, Theme]) -> Theme:
    """`[themes.<name>]`: `extends = "name"` takes that theme as the base (a built-in or one
    defined before it; the theme of the same name if it overrides one), every other key is a
    role. ValueError on anything else, on a colour that is not `#rrggbb` or "", on an unknown
    Pygments style — surfaced as ConfigError by the loader."""
    if not isinstance(data, dict):
        raise ValueError(f"[themes.{name}] must be a table")
    extends = data.get("extends", name if name in known else None)
    if extends is not None and (not isinstance(extends, str) or extends not in known):
        raise ValueError(f"[themes.{name}] extends unknown theme {extends!r}")
    base = known[extends] if extends is not None else MONOKAI
    unknown = set(data) - {"extends", *_roles()}
    if unknown:
        raise ValueError(f"[themes.{name}] unknown keys: {', '.join(sorted(unknown))}")
    values: dict[str, str] = {}
    for key, value in data.items():
        if key == "extends":
            continue
        if not isinstance(value, str):
            raise ValueError(f"[themes.{name}] {key} must be a string")
        if key == "code_theme":
            if value not in ("ansi_dark", "ansi_light"):
                from pygments.styles import get_style_by_name
                from pygments.util import ClassNotFound

                try:
                    get_style_by_name(value)
                except ClassNotFound as e:  # a ValueError pygments raises for an unknown style
                    raise ValueError(f"[themes.{name}] code_theme {value!r}: {e}") from e
            values[key] = value
        else:
            value = value.lower()
            if value and not _HEX.match(value):
                raise ValueError(f'[themes.{name}] {key}: expected #rrggbb or ""')
            values[key] = value
    return replace(base, name=name, **values)


def resolve_theme(
    name: str, user: dict[str, Any], known: dict[str, Theme] | None = None
) -> tuple[Theme, dict[str, Theme]]:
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
