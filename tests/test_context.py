"""`/context` — what one request is made of (`metro.context`, `Repl._cmd_context`), and the start's note
over the budget (B1 of `notes/reviews/harness-gaps-2026-12-10.md`, 2026-12-11)."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

from conftest import FakeProvider
from test_repl import ScriptedRepl

from metro.app import build_runtime, prompt_parts
from metro.config import Config
from metro.context import PROMPT_BUDGET, build_report, conversation_chars, est_tokens, format_report, spec_chars, start_note, tool_groups
from metro.types import Message, Role, ToolResultBlock, ToolUseBlock, user_message


def test_the_prompt_is_its_named_parts_joined() -> None:
    """`compose_prompt` joins `prompt_parts`: the sum of the parts is the prompt, byte for byte, and each
    part has a name `/context` can print. Until 2026-12-11 the prompt was one string and only `doctor`
    could say what it weighed."""
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    cwd = Path.cwd()
    from metro.app import compose_prompt

    parts = prompt_parts(cfg, cwd)
    assert "\n".join(text for _, text in parts) == compose_prompt(cfg, cwd)
    names = [name for name, _ in parts]
    assert names[:3] == ["base rules", "environment", "changing metro itself"] and "memory contract" in names
    assert all(text for _, text in parts)  # an empty part is dropped (metro's block outside a checkout)


def test_the_report_sizes_each_part_and_names_the_largest_over_the_budget() -> None:
    """A bar a part, a mark on a third of the prompt, the instructions by file, the tools by owner, the
    first request (prompt + tools) against the budget, the conversation beside the model's own count.
    `start_note` names the largest part when the first request is over the budget, and says nothing under."""
    parts = [("base rules", "a" * 3800), ("environment", "b" * 760), ("instructions (METRO.md, rules)", "c" * 38_000)]
    report = build_report(
        parts,
        [(Path("/x/METRO.md"), "global", "c" * 38_000)],
        {"gitlab": 192_000, "metro": 4_000},  # the tools heavier than the budget: a request like 2026-12-10's
        deferred=3,
        conversation_chars=380_000,
        limit=1_000_000,
        used=250_000,
    )
    assert report.prompt_tokens == est_tokens(42_560) and report.tools_tokens == est_tokens(196_000)
    assert report.first_request_tokens == report.prompt_tokens + report.tools_tokens
    text = "\n".join(format_report(report, turn=3))
    for needle in (
        "system prompt ·",
        "base rules",
        "instructions (METRO.md, rules)  ← a third of the prompt",
        "/x/METRO.md  (global)",
        "3 deferred",
        "gitlab",
        "metro",
        "first request of a fresh session ·",
        "← over the 50k budget",
        "model's count 25% of 1000.0k (250.0k) · turn 3",
    ):
        assert needle in text, needle
    tools_block = text[text.index("tools ·") : text.index("first request")].splitlines()[1:]  # the owner rows
    assert [ln.split()[-1] for ln in tools_block] == ["gitlab", "metro"]  # heaviest first
    note = start_note(report)
    assert note is not None and "over the 50k budget" in note and "gitlab" in note  # the largest part named
    small = build_report([("base rules", "a" * 3800)], [], {}, deferred=0, conversation_chars=0, limit=1_000_000, used=0)
    assert small.first_request_tokens < PROMPT_BUDGET and start_note(small) is None


def test_the_weights_are_counted_as_the_wire_sends_them() -> None:
    """A tool: name + description + schema; the conversation: each block through `block_to_dict`; a tool
    group: metro's own, or a server's by the `mcp__<server>__` prefix."""
    from metro.tools import ToolSpec

    spec = ToolSpec("Grep", "search", {"type": "object", "properties": {"pattern": {"type": "string"}}})
    assert spec_chars(spec) == len("Grep") + len("search") + len('{"type":"object","properties":{"pattern":{"type":"string"}}}')
    groups = tool_groups(
        [
            spec,
            ToolSpec("mcp__gitlab__get_issue", "x", {}),
            ToolSpec("mcp__gitlab__list", "y", {}),
            ToolSpec("mcp__youtrack__find", "z", {}),
        ],
        spec_chars,
    )
    assert set(groups) == {"metro", "gitlab", "youtrack"} and groups["gitlab"] == spec_chars(
        ToolSpec("mcp__gitlab__get_issue", "x", {})
    ) + spec_chars(ToolSpec("mcp__gitlab__list", "y", {}))
    messages = [
        user_message("find it"),
        Message(Role.ASSISTANT, [ToolUseBlock("c1", "Grep", {"pattern": "x"})]),
        user_message(blocks=[ToolResultBlock("c1", "found", False)]),
    ]
    assert conversation_chars(messages) > len("find it") + len("found")


async def test_context_prints_the_report_and_the_start_says_when_a_fresh_request_is_over_the_budget(tmp_path: Path, monkeypatch) -> None:
    """`/context` at the prompt prints the rows; at a session's start a fresh request over `PROMPT_BUDGET`
    is said once, with its largest part (`metro: context: a fresh request is …`)."""
    import metro.context as ctx

    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    repl = ScriptedRepl(
        cfg, tmp_path, script=[], runtime=build_runtime(cfg, tmp_path, provider=FakeProvider([])), out=io.StringIO(), history=None
    )
    try:
        assert repl._cmd_context("") is False
        out = repl.out.getvalue()
        assert "context · what one request is made of" in out and "base rules" in out and "first request of a fresh session ·" in out
        assert "the session's prompt was composed before" not in out  # a fresh session: composed now
        assert repl._context_budget_note() is None  # a small fixture prompt: under the budget
        monkeypatch.setattr(ctx, "PROMPT_BUDGET", 1)  # the budget lowered: said, with the largest part
        note = repl._context_budget_note()
        assert note is not None and note.startswith("context: a fresh request is") and "the largest part is" in note
        repl.rt.loop.system = "stale"  # a resumed session's prompt: the report sizes what is composed now
        assert repl._cmd_context("") is False and "the session's prompt was composed before" in repl.out.getvalue()
    finally:
        await repl.rt.aclose("exit")
