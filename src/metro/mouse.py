"""The mouse wheel, read by metro before prompt_toolkit's own mouse handling.

The Ctrl-O viewer (`transcript.py`) asks the terminal for mouse reporting while it runs, and so does
the REPL's prompt under `scroll = metro` (the default: the conversation window above the block takes
the notches). Under `--scroll terminal` the prompt does not ask: there the wheel is the terminal's own
and scrolls its scrollback (tmux with `mouse on` scrolls the pane's history), and selecting text
needs no bypass modifier. The packets arrive as `Keys.Vt100MouseEvent` key presses, read here first:
`wheel` says which way a notch went, `dispatch` hands everything else (clicks, drags) to
prompt_toolkit's binding — the one parser of the three encodings and the dispatch to the window under
the pointer.
"""

from __future__ import annotations

from typing import Any

from prompt_toolkit.key_binding.bindings.mouse import load_mouse_bindings
from prompt_toolkit.keys import Keys

WHEEL_ROWS = 3  # screen rows a notch moves the viewer: vim's 'mousescroll' default

_PT_MOUSE = next(b.handler for b in load_mouse_bindings().bindings if b.keys == (Keys.Vt100MouseEvent,))


def wheel(data: str) -> int:
    """+1 for a notch up, -1 for a notch down, 0 for any other mouse packet or one that does not
    parse — prompt_toolkit's parser stays the authority on those. The encodings a terminal picks
    one of after `enable_mouse_support`: SGR (`ESC [ < b ; x ; y M`, b 64 or 65 plus modifier
    bits), urxvt (`ESC [ b ; x ; y M`, b 96 / 97) and the legacy one (`ESC [ M` and three bytes
    from 32)."""
    try:
        if data.startswith("\x1b[<") and data.endswith(("M", "m")):
            code = int(data[3:].partition(";")[0])
        elif data.startswith("\x1b[M") and len(data) == 6:
            code = ord(data[3]) - 32
        elif data.startswith("\x1b[") and data.endswith("M"):
            code = int(data[2:].partition(";")[0]) - 32
        else:
            return 0
    except ValueError:
        return 0
    if 64 <= code < 96 and (code - 64) % 4 == 0:
        return 1
    if 65 <= code < 97 and (code - 65) % 4 == 0:
        return -1
    return 0


def dispatch(event: Any) -> Any:
    """prompt_toolkit's handling of a mouse packet: the window under the pointer (a click moves the
    input's cursor, a drag selects); `NotImplemented` when nothing changed — the binding returns it."""
    return _PT_MOUSE(event)
