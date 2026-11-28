"""CLI: version, one-shot with an injected runtime, exit codes, verb dispatch."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from conftest import FakeProvider, Say

from metro import __version__
from metro.app import build_runtime
from metro.cli import build_parser, main, run_oneshot
from metro.config import Config
from metro.provider import ProviderError
from metro.render import Printer


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert f"metro {__version__}" in capsys.readouterr().out


def test_parser_flags() -> None:
    ns = build_parser().parse_args(
        ["hello", "--model", "m", "--permission-mode", "yolo", "--no-mcp", "--max-turns", "3"]
    )
    assert (
        ns.prompt == ["hello"]
        and ns.model == "m"
        and ns.permission_mode == "yolo"
        and ns.no_mcp
        and ns.max_turns == 3
    )


def test_unknown_verb_and_future_verbs(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["sessions"]) == 1
    assert "phase 4" in capsys.readouterr().err
    assert main(["mcp", "telegram"]) == 1


def test_repl_placeholder_without_prompt(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert main([]) == 1
    assert "phase 3" in capsys.readouterr().err


async def test_one_shot_with_injected_runtime(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeProvider([Say("Hello from fake")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    assert rt.session.path.exists()
    code = await run_oneshot(rt.cfg, "hi", tmp_path, runtime=rt)
    out = capsys.readouterr().out
    assert code == 0 and "Hello from fake" in out and "api turn" in out
    assert fake.requests[0]["system"].startswith("You are metro")
    assert f"Working directory: {tmp_path.resolve()}" in fake.requests[0]["system"]  # noqa: ASYNC240


async def test_one_shot_loop_error_exit_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from conftest import Fail

    fake = FakeProvider([Fail(ProviderError("boom"))])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    code = await run_oneshot(rt.cfg, "hi", tmp_path, runtime=rt)
    assert code == 1 and "boom" in capsys.readouterr().out


def test_config_error_exit_code(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main(["--config", str(tmp_path / "nope.toml"), "hi"]) == 2
    assert "not found" in capsys.readouterr().err


async def test_printer_handles_events(tmp_path: Path) -> None:
    from metro.types import StopReason, TextDelta, ToolCallFinished, TurnFinished, Usage

    out = io.StringIO()
    p = Printer(out=out, color=False, context_limit=1000)
    await p.handle(TextDelta("Hel"))
    await p.handle(TextDelta("lo\n"))
    await p.handle(ToolCallFinished("1", "bash", True, "exit 1", 1200.0, False))
    await p.handle(
        TurnFinished(StopReason.END_TURN, Usage(input_tokens=10, output_tokens=5), 0.0, 1, False)
    )
    text = out.getvalue()
    assert (
        "Hello\n" in text
        and "exit 1" in text
        and "1.2s" in text
        and "in 10" in text
        and "ctx 15/1.0k" in text
    )
