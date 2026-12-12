"""Defined sub-agents (`metro/agents.py`, the `Agent` tool's `agent` argument) and the `subagent` record.

A definition is a front-matter file: `~/.metro/agents/<name>.md` or `<project>/.metro/agents/<name>.md` — the
prompt, the model (`fast` or `main`), the step budget. A call names one; its prompt comes before the brief, its model
and budget apply. And what a sub-agent read stays in the audit log: one `subagent` record in the parent's session.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import Call, FakeProvider, Say, collect
from test_agent import OUTER, ByPrompt

from metro.agents import discover, listing
from metro.app import build_runtime, build_tools
from metro.config import Config
from metro.session import read_records
from metro.skills import SkillRegistry
from metro.tools import ToolContext
from metro.types import Role

EXPLORER = """---
name: explorer
description: finds every place a rule lives
model: fast
max-turns: 12
---
You map code by data flow, never by name: follow every read and write, and count the seam.
"""


def test_a_definition_is_loaded_from_the_user_s_and_the_project_s_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user's under `home/agents/`, the project's under `<repo>/.metro/agents/`; the project's wins on a
    name clash (as its skills do); a malformed file is skipped, never an error."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "home"))
    (tmp_path / "home" / "agents").mkdir(parents=True)
    (tmp_path / "home" / "agents" / "explorer.md").write_text(EXPLORER)
    (tmp_path / "home" / "agents" / "reviewer.md").write_text(
        "---\nname: reviewer\nmodel: main\ntools: Read, Grep\n---\nJudge the change.\n"
    )
    (tmp_path / "home" / "agents" / "broken.md").write_text("---\nname: !!\n---\nno\n")
    proj = tmp_path / "proj"
    (proj / ".metro" / "agents").mkdir(parents=True)
    (proj / ".metro" / "agents" / "explorer.md").write_text("---\nname: explorer\ndescription: the project's own\n---\nLook here first.\n")
    monkeypatch.chdir(proj)
    defs = discover(proj, tmp_path / "home")
    assert set(defs) == {"explorer", "reviewer"}  # the broken one skipped
    assert defs["explorer"].source == "project" and defs["explorer"].prompt == "Look here first." and defs["explorer"].model == "main"
    assert defs["reviewer"].tools == ["Read", "Grep"] and defs["reviewer"].max_turns is None
    assert "`explorer` (model: main) — the project's own" in listing(defs) and "`reviewer` (model: main)" in listing(defs)


async def test_a_named_agent_s_prompt_model_and_budget_apply_and_its_record_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`agent: "explorer"`: the definition's prompt before the brief (the sub-agent's first request carries both),
    the fast model, its step budget (under the tool's cap). And the parent's session holds a `subagent` record with
    the sub-agent's messages — what it read stays in the audit log (G6, 2026-12-12)."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "home"))
    (tmp_path / "home" / "agents").mkdir(parents=True)
    (tmp_path / "home" / "agents" / "explorer.md").write_text(EXPLORER)
    cfg = Config()
    cfg.no_hooks = True
    cfg.no_mcp = True
    asked = "You map code by data flow, never by name: follow every read and write, and count the seam.\n\n---\n\n" + OUTER
    fake = ByPrompt(
        [Call("Agent", {"description": "map it", "prompt": OUTER, "agent": "explorer"}), Say("done")], inner={asked: Say("three places")}
    )
    rt = build_runtime(cfg, tmp_path, provider=fake)
    tool = rt.loop.tools.get("Agent")
    assert "agent" in tool.input_schema["properties"] and tool.input_schema["properties"]["agent"]["enum"] == ["explorer"]
    assert "`explorer` (model: fast, at most 12 steps) — finds every place a rule lives" in tool.description
    try:
        events = await collect(rt.loop, "go")
        assert not any(type(e).__name__ == "LoopError" for e in events)
    finally:
        await rt.aclose("exit")
    first = fake.inner_requests[0]
    asked = first["messages"][-1].text
    assert "follow every read and write" in asked and OUTER in asked and asked.index("follow every read and write") < asked.index(OUTER)
    assert first["model"] == rt.loop.fast_model  # `model: fast`
    (rec,) = [r for r in read_records(rt.session.path) if r["type"] == "subagent"]
    assert rec["agent"] == "explorer" and rec["description"] == "map it" and rec["model"] == rt.loop.fast_model
    assert rec["messages"] and rec["messages"][0]["role"] == "user" and rec["steps"] >= 1 and rec["error"] is None
    assert rec["usage"]["output_tokens"] > 0


async def test_an_unknown_agent_name_is_an_error_nothing_runs(tmp_path: Path) -> None:
    cfg = Config()
    cfg.no_hooks = True
    cfg.no_mcp = True
    fake = FakeProvider([Call("Agent", {"description": "d", "prompt": OUTER, "agent": "nope"}), Say("done")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    try:
        await collect(rt.loop, "go")
        result = next(m.content[0] for m in rt.loop.messages if m.role is Role.USER and m.tool_results())
        assert result.is_error and "no agent named 'nope'" in result.content and "none are defined" in result.content
        assert not [r for r in read_records(rt.session.path) if r["type"] == "subagent"]
    finally:
        await rt.aclose("exit")


def test_without_definitions_the_tool_is_as_it_was(tmp_path: Path) -> None:
    """No definition files: no `agent` argument, no listing in the description — the tool's spec unchanged."""
    tools = build_tools(Config(), tmp_path, ToolContext(root=tmp_path), SkillRegistry([]))
    tool = tools.get("Agent")
    assert "agent" not in tool.input_schema["properties"] and "Defined agents" not in tool.description
