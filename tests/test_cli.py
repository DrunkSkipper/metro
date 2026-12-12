"""CLI: version, one-shot with an injected runtime, exit codes, verb dispatch."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import FakeProvider, Say

from metro import __version__
from metro.app import build_runtime
from metro.cli import apply_overrides, build_parser, main, run_oneshot
from metro.config import Config
from metro.provider import ProviderError
from metro.render import Printer

SPEC = {
    "question": "Which design?",
    "options": [
        {"label": "Unbounded", "description": "waits for the user"},
        {"label": "Bounded", "description": "300 s, then the default"},
    ],
    "default": "Unbounded",
}


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert f"metro {__version__}" in capsys.readouterr().out


def test_parser_flags() -> None:
    ns = build_parser().parse_args(["hello", "--model", "m", "--permission-mode", "yolo", "--no-mcp", "--max-turns", "3"])
    assert ns.prompt == ["hello"] and ns.model == "m" and ns.permission_mode == "yolo" and ns.no_mcp and ns.max_turns == 3


def test_resume_is_the_one_flag_and_takes_an_id_or_nothing() -> None:
    """`--resume` alone (or `latest`) resumes the newest session of this directory; with an id
    (or a prefix) that one. The id goes as `--resume=<id>` or before a one-shot prompt — after
    `metro --resume fix the bug` the id would be "fix". `--session` and `--continue` are gone."""
    parse = build_parser().parse_args
    assert parse(["--resume"]).resume == "latest" and parse(["--resume", "latest"]).resume == "latest"
    assert parse(["--resume", "abc"]).resume == "abc" and parse(["--resume=abc"]).resume == "abc"
    ns = parse(["fix", "the", "bug", "--resume"])  # the prompt first, the flag last
    assert ns.prompt == ["fix", "the", "bug"] and ns.resume == "latest"
    assert parse(["hi"]).resume is None
    for gone in ("--session", "--continue"):
        with pytest.raises(SystemExit):
            parse([gone])


def test_auto_mode_model_flag_is_the_top_level_override() -> None:
    """`--auto-mode-model` names the permission classifier's model for the run, like `--model`
    names the main one; the config's top-level key is its persistent form."""
    ns = build_parser().parse_args(["--auto-mode-model", "glm-5.4"])
    assert ns.auto_mode_model == "glm-5.4" and apply_overrides(Config(), ns).active_provider().auto_mode_model == "glm-5.4"
    assert apply_overrides(Config(), build_parser().parse_args([])).active_provider().auto_mode_model == "glm-5.3-flash"


def test_unknown_verb_and_future_verbs(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["sessions"]) == 0
    assert "no sessions" in capsys.readouterr().out
    assert main(["mcp"]) == 2 and "usage: metro mcp telegram" in capsys.readouterr().err


async def test_sessions_flag_lists_without_starting_anything(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`metro --sessions` is the sessions table of this directory and an exit — no config read, no
    provider, no REPL (`--sessions all`: every directory's; `--cwd` picks the directory), the
    verb's table with the same shape; a session of another directory is not in the plain list."""
    from conftest import FakeProvider, Say, collect

    import metro.repl as repl_mod

    started: list[Path] = []

    class FakeRepl:
        def __init__(self, cfg, cwd, **kw):
            started.append(cwd)

        async def run(self) -> int:
            return 0

    monkeypatch.setattr(repl_mod, "Repl", FakeRepl)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setenv("COLUMNS", "160")  # rich reads it: the table whole, the ids uncut
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one")]))
    await collect(rt.loop, "hi")
    await rt.aclose()
    sid = rt.session.id
    assert main(["--cwd", str(tmp_path), "--sessions"]) == 0
    out = capsys.readouterr().out
    assert sid in out and "started" in out and "prompt" in out and "hi" in out  # the table: id, when, the first prompt
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert main(["--cwd", str(elsewhere), "--sessions"]) == 0
    assert capsys.readouterr().out == "no sessions\n"
    assert main(["--cwd", str(elsewhere), "--sessions", "all"]) == 0
    assert sid[:18] in capsys.readouterr().out
    assert main(["--sessions", "hi", "--resume"]) == 0  # a listing wins over a prompt or a resume
    capsys.readouterr()
    assert started == []


async def test_one_shot_with_injected_runtime(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeProvider([Say("Hello from fake")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    assert not rt.session.path.exists()  # a session is saved by its first record, not by starting
    code = await run_oneshot(rt.cfg, "hi", tmp_path, runtime=rt)
    out = capsys.readouterr().out
    assert code == 0 and "Hello from fake" in out and "api turn" in out
    assert rt.session.path.exists()
    assert fake.requests[0]["system"].startswith("You are metro")
    assert f"Working directory: {tmp_path.resolve()}" in fake.requests[0]["system"]  # noqa: ASYNC240


async def test_one_shot_loop_error_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from conftest import Fail

    fake = FakeProvider([Fail(ProviderError("boom"))])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    code = await run_oneshot(rt.cfg, "hi", tmp_path, runtime=rt)
    assert code == 1 and "boom" in capsys.readouterr().out


async def test_a_one_shot_takes_an_mcp_prompt_as_its_prompt(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`/server:prompt args` as the one-shot's prompt: the servers connect first, the prompt is fetched,
    and what comes back — its pictures beside it — is the turn's prompt. What cannot be resolved is said
    on stderr and exits 1, with no turn."""
    from conftest import PromptMCP

    from metro.mcp_client import PromptReply
    from metro.types import ImageBlock, Role

    picture = ImageBlock("image/png", "AAAA")
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("hello")]))
    rt.mcp = PromptMCP(reply=PromptReply(text="Say hello to world!", images=[picture]))
    assert await run_oneshot(rt.cfg, "/echo:greet world", tmp_path, runtime=rt) == 0
    (user,) = [m for m in rt.loop.messages if m.role is Role.USER]
    assert user.text == "Say hello to world!" and [b for b in user.content if isinstance(b, ImageBlock)] == [picture]

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("never")]))
    rt.mcp = PromptMCP()
    assert await run_oneshot(rt.cfg, "/echo:greet", tmp_path, runtime=rt) == 1
    assert "missing: name=…" in capsys.readouterr().err and rt.loop.messages == []
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("never")]))
    assert await run_oneshot(rt.cfg, "/nowhere:greet x", tmp_path, runtime=rt) == 1
    assert "unknown command or skill: /nowhere:greet" in capsys.readouterr().err and rt.loop.messages == []


def test_config_error_exit_code(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main(["--config", str(tmp_path / "nope.toml"), "hi"]) == 2
    assert "not found" in capsys.readouterr().err


async def test_a_one_shot_on_a_pipe_asks_nobody_and_takes_the_default(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A question in a one-shot with no terminal: what was asked is printed, and nobody could be asked —
    the default is the result, saying so. Scripts never hang on a prompt."""
    from conftest import Call

    from metro.types import ToolResultBlock

    fake = FakeProvider([Call("Question", SPEC), Say("done")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    assert await run_oneshot(rt.cfg, "hi", tmp_path, runtime=rt) == 0
    (block,) = [b for m in rt.loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
    assert block.content.startswith("Unbounded") and "nobody could be asked" in block.content and not block.is_error
    out = capsys.readouterr().out
    assert "? Which design?" in out and "no menu here" in out and "done" in out


async def test_a_one_shot_on_a_terminal_asks_on_stdin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A one-shot with a prompt argument runs on a terminal: the menu is read on stdin, by the same
    `input` the permission ask uses — a digit picks, anything else is the answer itself, an empty
    line skips (an error result: the model decides and says so)."""
    from conftest import Call

    from metro.render import make_terminal_question
    from metro.types import ToolResultBlock

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    typed: list[str] = []
    answers: list[str] = []

    def fake_input(prompt: str = "") -> str:
        typed.append(prompt)
        return answers.pop(0)

    # the factory is the injection point: `input` is bound as its default argument at definition time,
    # so patching the module's name afterwards changes nothing (the `sleep` trap)
    monkeypatch.setattr("metro.cli.make_terminal_question", lambda: make_terminal_question(input_fn=fake_input))
    for n, (given, expected) in enumerate((("2", "Bounded"), ("my own words", "my own words"), ("", None))):
        answers = [given]
        fake = FakeProvider([Call("Question", SPEC), Say("done")])
        rt = build_runtime(Config(), tmp_path / f"case{n}", provider=fake)
        assert await run_oneshot(rt.cfg, "hi", rt.cwd, runtime=rt) == 0
        (block,) = [b for m in rt.loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
        want = ("the user dismissed the question", True) if expected is None else (expected, False)
        assert (block.content, block.is_error) == want, given
    out = capsys.readouterr().out
    assert "● 1 · Unbounded — waits for the user" in out and "2 · Bounded — 300 s, then the default" in out
    assert typed == ["  ? "] * 3 and not answers


async def test_printer_handles_events(tmp_path: Path) -> None:
    from metro.types import StopReason, TextDelta, ToolCallFinished, TurnFinished, Usage

    out = io.StringIO()
    p = Printer(out=out, color=False, context_limit=1000)
    await p.handle(TextDelta("Hel"))
    await p.handle(TextDelta("lo\n"))
    await p.handle(ToolCallFinished("1", "Bash", True, "exit 1", 1200.0, False))
    await p.handle(TurnFinished(StopReason.END_TURN, Usage(input_tokens=10, output_tokens=5), 0.0, 1, False, 15))
    text = out.getvalue()
    assert "Hello\n" in text and "exit 1" in text and "1.2s" in text and "in 10" in text and "ctx 15/1.0k" in text


def test_short_permission_flag() -> None:
    ns = build_parser().parse_args(["-p", "yolo", "hi"])
    assert ns.permission_mode == "yolo" and ns.prompt == ["hi"]


def test_bare_metro_on_a_tty_reaches_the_repl(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Regression: a leftover empty-prompt check made bare `metro` exit 2 (no REPL)."""
    import metro.repl as repl_mod

    calls: list[Path] = []

    class FakeRepl:
        def __init__(self, cfg, cwd, **kw):
            calls.append(cwd)

        async def run(self) -> int:
            return 0

    monkeypatch.setattr(repl_mod, "Repl", FakeRepl)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    assert main(["--cwd", str(tmp_path)]) == 0
    assert calls == [tmp_path]
    assert "empty prompt" not in capsys.readouterr().err


def test_max_agents_zero_is_a_value_not_unset() -> None:
    """`--max-agents 0` turns sub-agents off; it must not read as "not given" and fall back to 4."""
    ns = build_parser().parse_args(["hi", "--max-agents", "0"])
    assert apply_overrides(Config(), ns).max_agents == 0
    assert apply_overrides(Config(), build_parser().parse_args(["hi"])).max_agents == 4
    assert apply_overrides(replace(Config(), max_agents=2), build_parser().parse_args(["hi"])).max_agents == 2


def test_keep_turns_flags_are_values_not_unset() -> None:
    """`--keep-thinking-turns 0` sends every turn's thinking; it must not read as "not given"."""
    ns = build_parser().parse_args(["hi", "--keep-thinking-turns", "0", "--keep-results-turns", "5", "--keep-input-turns", "0"])
    assert apply_overrides(Config(), ns).keep_thinking_turns == 0
    assert apply_overrides(Config(), ns).keep_results_turns == 5
    assert apply_overrides(Config(), ns).keep_input_turns == 0
    assert apply_overrides(Config(), build_parser().parse_args(["hi"])).keep_thinking_turns == 1  # the default
    kept = apply_overrides(replace(Config(), keep_results_turns=4), build_parser().parse_args(["hi"]))
    assert kept.keep_results_turns == 4  # the config's, with the flag absent
    assert kept.keep_input_turns == 2
    assert apply_overrides(Config(), build_parser().parse_args(["hi"])).debug is False  # `--debug` is the flag's alone
    assert apply_overrides(Config(), build_parser().parse_args(["hi", "--debug"])).debug is True


def test_no_clear_keeps_the_shell_page() -> None:
    assert apply_overrides(Config(), build_parser().parse_args(["hi"])).clear_screen
    assert not apply_overrides(Config(), build_parser().parse_args(["--no-clear"])).clear_screen


def test_no_auto_restart_keeps_the_session_across_source_changes() -> None:
    assert apply_overrides(Config(), build_parser().parse_args(["hi"])).auto_restart
    assert not apply_overrides(Config(), build_parser().parse_args(["--no-auto-restart"])).auto_restart


def test_scroll_flag_picks_who_scrolls() -> None:
    assert apply_overrides(Config(), build_parser().parse_args(["hi"])).scroll == "metro"
    assert apply_overrides(Config(), build_parser().parse_args(["--scroll", "terminal"])).scroll == "terminal"
    assert apply_overrides(replace(Config(), scroll="terminal"), build_parser().parse_args(["hi"])).scroll == "terminal"
