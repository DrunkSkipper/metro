"""The real prompt_toolkit + patch_stdout path in a pty with an emulated terminal.

`tests/fixtures/_pty.py` runs the REPL as a child process (ScriptedRepl writes to StringIO and
overrides `_prompt`, so it never exercises the terminal); the parent answers the cursor-position
queries, so the bottom-pinned layout appears at once.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "_pty.py"


def _fixture() -> ModuleType:
    spec = importlib.util.spec_from_file_location("metro_pty_fixture", FIXTURE)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.slow
def test_prompt_sits_at_the_bottom_with_rules_and_finished_bullets_recoloured() -> None:
    screen, shots = _fixture().run_repl(80, 14)  # tall enough to keep both bullets on screen
    rows = screen.display
    # the block is the last five rows: rule / input / rule / toolbar / hint row; output above
    y = next(i for i, r in enumerate(rows) if r.startswith("›"))  # noqa: RUF001
    assert y == len(rows) - 4 and rows[y - 1].startswith("─") and rows[y + 1].startswith("─")
    assert rows[y + 2].startswith("✻") and "effort high" in rows[y + 2]
    assert "yolo mode" in rows[y + 3] and "Shift+Tab" in rows[y + 3]  # hint row (fixture is yolo)
    assert "done" in "\n".join(rows[: y - 1]) and "api turn" in "\n".join(rows[: y - 1])
    assert shots["startup"].display[y].startswith("›")  # noqa: RUF001 — at the bottom from the start
    # the two scripted bash calls finished: ● green for `echo ok`, red for `false`
    bullets = [
        (rows_cells[0].fg, "".join(c.data for c in rows_cells.values()).strip())
        for y, rows_cells in screen.buffer.items()
        if rows_cells and rows_cells[0].data == "●"
    ]
    assert [fg for fg, _ in bullets] == ["green", "red"]
    assert bullets[0][1].endswith("echo ok") and bullets[1][1].endswith("false")


@pytest.mark.slow
def test_ctrl_t_effort_slider_is_a_popup_over_the_input_block() -> None:
    """The real key path: Ctrl-T floats the box over the input block's bottom rows (input, lower
    rule, toolbar, hint row — blank flanks, nothing else moves), → moves the knob, Esc closes it
    with the level untouched, Ctrl-T + ← + Enter sets the pick."""
    shots: dict[str, Any] = _fixture().run_slider(80, 14)

    def popup_rows(shot: Any) -> list[int]:
        """The box's screen rows; it is centred, so its lines start with padding."""
        return [i for i, r in enumerate(shot.display) if r.strip().startswith(("╭─", "│", "╰"))]

    def popup(shot: Any) -> list[str]:
        return [shot.display[i].strip() for i in popup_rows(shot)]

    def toolbar(shot: Any) -> str:
        return next(r for r in shot.display if r.startswith("✻"))

    def input_row(shot: Any) -> int:
        return next(i for i, r in enumerate(shot.display) if r.startswith("›"))  # noqa: RUF001

    rows = shots["startup"].display
    y = input_row(shots["startup"])  # the block: rule / input / rule / toolbar / hint row
    assert popup_rows(shots["startup"]) == []  # closed: nothing floats
    box = popup(shots["open"])
    assert popup_rows(shots["open"]) == list(range(y, len(rows)))  # the block's bottom four rows
    assert box[0].startswith("╭─ effort") and box[1].endswith("max │")
    assert box[2] == "│ " + "━" * 18 + "●" + "─" * 18 + " │"  # the knob under high (stop 18)
    assert box[3] == "╰── ←/→ move · enter set · esc cancel ──╯"
    assert shots["open"].display[y - 1].startswith("─")  # the upper rule stays above the box
    assert "›" not in shots["open"].display[y] and "✻" not in "\n".join(shots["open"].display)  # noqa: RUF001
    assert "━" * 27 + "●" in popup(shots["moved"])[2]  # xhigh
    assert popup_rows(shots["reverted"]) == [] and "effort high" in toolbar(shots["reverted"])
    assert "━" * 9 + "●" in popup(shots["picked"])[2]  # medium
    assert popup_rows(shots["kept"]) == [] and "effort medium" in toolbar(shots["kept"])
    # nothing moved: the block is where it was, with the input back
    assert [input_row(shots[s]) for s in ("startup", "reverted", "kept")] == [y] * 3
    assert shots["kept"].display[y - 1].startswith("─")
