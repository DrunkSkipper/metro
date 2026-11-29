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
    screen, shots = _fixture().run_repl(80, 10)
    rows = screen.display
    # rule / input / rule / toolbar are the last four rows; the output scrolled above them
    assert rows[6].startswith("─") and rows[7].startswith("›") and rows[8].startswith("─")  # noqa: RUF001
    assert rows[9].startswith("✻") and "effort high" in rows[9]
    assert "done" in "\n".join(rows[:6]) and "api turn" in "\n".join(rows[:6])
    startup = shots["startup"].display[7]
    assert startup.startswith("›")  # noqa: RUF001 — at the bottom from the start
    # the two scripted bash calls finished: ● green for `echo ok`, red for `false`
    bullets = [
        (rows_cells[0].fg, "".join(c.data for c in rows_cells.values()).strip())
        for y, rows_cells in screen.buffer.items()
        if rows_cells and rows_cells[0].data == "●"
    ]
    assert [fg for fg, _ in bullets] == ["green", "red"]
    assert bullets[0][1].endswith("echo ok") and bullets[1][1].endswith("false")
