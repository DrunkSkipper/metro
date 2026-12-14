"""`--output-format json`: a turn as JSON lines (`json_ui.JsonFrontend`) — alone, driven from stdin, failed,
and with the driver gone."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, Fail, FakeProvider, Say

from metro.app import build_runtime
from metro.cli import build_parser, main, run_oneshot
from metro.config import Config
from metro.json_ui import JsonFrontend
from metro.provider import ProviderError

SPEC = {
    "question": "Which design?",
    "options": [{"label": "Unbounded", "description": "waits for the user"}, {"label": "Bounded", "description": "300 s"}],
    "default": "Unbounded",
}


def _rows(out: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def _kinds(rows: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(r["type"], r.get("subtype", "")) for r in rows]


def _of(rows: list[dict[str, Any]], subtype: str) -> dict[str, Any]:
    return next(r for r in rows if r.get("subtype") == subtype)


async def test_a_turn_is_json_lines_and_asks_are_the_pipe_s(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`--output-format json`: one object a line in Claude Code's stream-json shapes — `system/init`, each
    message whole after its step, a `result` at the turn's end. Without `--input-format json` an ask is the
    pipe's: denied, a question's default taken — the ask and its decision lines of their own."""
    cfg = replace(Config(), permission_mode="ask")
    fake = FakeProvider([Call("Bash", {"command": "touch asked.txt"}), Call("Question", SPEC), Say("done")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    assert await run_oneshot(cfg, "hi", tmp_path, runtime=rt, output_format="json") == 0
    rows = _rows(capsys.readouterr().out)
    kinds = _kinds(rows)
    assert kinds[0] == ("system", "init") and kinds[-1] == ("result", "success")
    assert rows[0]["session_id"] == rt.session.id and rows[0]["model"] == rt.loop.model and rows[0]["cwd"] == str(rt.cwd)
    asked, decided = _of(rows, "permission_request"), _of(rows, "permission")
    assert asked["tool"] == "Bash" and asked["preview"] and decided["allowed"] is False
    assert decided["call_id"] == asked["call_id"] and kinds.index(("system", "permission_request")) < kinds.index(("system", "permission"))
    question = [r for r in rows if r.get("subtype") in ("question_request", "question")]
    assert [r["subtype"] for r in question] == ["question_request", "question"] and question[1]["answer"] == ""
    assert question[0]["question"] == "Which design?" and question[0]["options"][0]["label"] == "Unbounded"
    messages = [r["message"] for r in rows if r["type"] in ("assistant", "user")]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant", "user", "assistant"]
    assert messages[0]["content"] == [{"type": "text", "text": "hi"}]
    assert messages[1]["content"][0]["type"] == "tool_use" and messages[1]["content"][0]["name"] == "Bash"
    assert messages[2]["content"][0]["type"] == "tool_result" and messages[2]["content"][0]["is_error"] is True
    result = rows[-1]
    assert result["result"] == "done" and result["is_error"] is False and result["num_turns"] == 3
    assert result["usage"]["output_tokens"] >= 0 and result["total_cost_usd"] >= 0 and result["duration_ms"] >= 0


async def test_stdin_s_lines_drive_it_asks_answered_and_turns_until_eof(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`--input-format json`: a `permission` line answers the ask, a `question` line the question, and a
    `user` line starts the next turn on the same session until EOF. The loop asks one at a time, so a line
    naming no ask is the next one's — waiting or not yet asked."""
    cfg = replace(Config(), permission_mode="ask")
    fake = FakeProvider([Call("Bash", {"command": "touch asked.txt"}), Say("first"), Call("Question", SPEC), Say("second")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    stdin = io.StringIO(
        '{"type": "permission", "allow": true}\n{"type": "user", "text": "and now?"}\n{"type": "question", "answer": "Bounded"}\n'
    )
    code = await run_oneshot(cfg, "hi", tmp_path, runtime=rt, output_format="json", input_format="json", stdin=stdin)
    assert code == 0
    rows = _rows(capsys.readouterr().out)
    assert _of(rows, "permission")["allowed"] is True and _of(rows, "question")["answer"] == "Bounded"
    assert not rt.loop.messages[2].tool_results()[0].is_error  # the call ran
    assert [r["result"] for r in rows if r["type"] == "result"] == ["first", "second"]
    assert _kinds(rows).count(("system", "init")) == 1  # one session
    assert [m.text for m in rt.loop.messages if m.role.value == "user" and not m.tool_results()][1] == "and now?"


async def test_an_ask_still_waiting_at_stdin_s_end_or_after_it_is_denied(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """EOF is the driver gone: an ask waiting then is denied, and so is one that arrives after — never a
    hang on a future nobody will set (the user's rule: a test may not hang)."""
    cfg = replace(Config(), permission_mode="ask")
    fake = FakeProvider([Call("Bash", {"command": "touch asked.txt"}), Say("done")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    stdin = io.StringIO("")
    assert await run_oneshot(cfg, "hi", tmp_path, runtime=rt, output_format="json", input_format="json", stdin=stdin) == 0
    rows = _rows(capsys.readouterr().out)
    assert _of(rows, "permission")["allowed"] is False and rows[-1]["result"] == "done"


async def test_a_failed_turn_is_an_error_result_and_the_code_is_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Fail(ProviderError("boom"))]))
    assert await run_oneshot(rt.cfg, "hi", tmp_path, runtime=rt, output_format="json") == 1
    rows = _rows(capsys.readouterr().out)
    assert rows[-1]["type"] == "result" and rows[-1]["subtype"] == "error" and rows[-1]["is_error"] is True
    assert "boom" in rows[-1]["result"]


class _DriverGone(io.StringIO):
    def write(self, s: str) -> int:
        raise BrokenPipeError


async def test_a_driver_gone_ends_the_run_as_a_cancel_does(tmp_path: Path) -> None:
    """The first line meets a closed pipe: nothing waits on the driver, and the runtime is closed as every
    way out closes it."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("x")]))
    try:
        assert await JsonFrontend(rt, out=_DriverGone()).run(("hi", ())) == 0
    finally:
        await rt.aclose("test")


def test_the_flags_and_the_guard_between_them(capsys: pytest.CaptureFixture[str]) -> None:
    """`--input-format json` needs `--output-format json`: its answers would land in text nobody can parse."""
    args = build_parser().parse_args(["hi", "--output-format", "json", "--input-format", "json"])
    assert (args.output_format, args.input_format) == ("json", "json")
    assert build_parser().parse_args(["hi"]).output_format == "text"
    assert main(["hi", "--input-format", "json"]) == 2
    assert "needs --output-format json" in capsys.readouterr().err
