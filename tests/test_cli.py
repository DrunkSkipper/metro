"""CLI smoke tests (grows with every phase)."""

from __future__ import annotations

import pytest

from metro import __version__
from metro.cli import main


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert f"metro {__version__}" in capsys.readouterr().out
