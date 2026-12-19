"""The Agent tool: sub-agents run beside the turn, read-only, capped, their usage in the totals."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, Calls, Fail, FakeProvider, ProviderEvent, Say

from metro.app import build_runtime, build_tools
from metro.config import Config, apply_toml
from metro.hooks import Hook, HookGroup, Hooks
from metro.permissions import PermissionPolicy
from metro.prompts import BUDGET_NOTE
from metro.provider import ProviderError
from metro.skills import SkillRegistry
from metro.tools import ToolContext
from metro.tools.agent import CANCELLED, WRAP_UP_NOTE, AgentRegistry
from metro.types import Message, ToolUseBlock, TurnFinished

OUTER = "survey the code for me"


class ByPrompt(FakeProvider):
    """The outer turn follows the script; a sub-agent's request is answered by its prompt —
    sub-agents' requests are not in script order, several run at once. A sub-agent's first
    request waits on its gate, so a test holds and releases each one; its later requests (after
    a tool result, a message without text) get `after`."""

    def __init__(
        self,
        script: Sequence[Any],
        inner: dict[str, Any] | None = None,
        *,
        after: Any = None,
        gates: dict[str, asyncio.Event] | None = None,
        after_gate: asyncio.Event | None = None,
    ) -> None:
        super().__init__(list(script))
        self.inner = inner or {}
        self.after = after
        self.gates = gates or {}
        self.after_gate = after_gate  # held before each later request, until a test releases it
        self.started: list[str] = []
        self.inner_requests: list[dict[str, Any]] = []

    async def stream(self, **kw: Any) -> AsyncIterator[ProviderEvent]:
        if "# Sub-agent" not in kw["system"]:
            async for ev in super().stream(**kw):
                yield ev
            return
        recorded = {**kw, "messages": list(kw["messages"]), "tools": list(kw["tools"])}
        self.requests.append(recorded)  # copies: the loop appends to its own list afterwards
        self.inner_requests.append(recorded)
        text = kw["messages"][-1].text
        if text.startswith("You have at most "):  # the budget line the tool puts before the task
            text = text.split("\n\n", 1)[1]
        if text in self.inner:
            self.started.append(text)
            if text in self.gates:
                await self.gates[text].wait()
            step = self.inner[text]
        else:
            assert self.after is not None, "a sub-agent's later request needs `after`"
            if self.after_gate is not None:
                await self.after_gate.wait()
            step = self.after
        one = FakeProvider([step])
        async for ev in one.stream(**kw):
            yield ev


def _runtime(tmp_path: Path, fake: ByPrompt, **cfg: Any) -> Any:
    return build_runtime(replace(Config(), **cfg), tmp_path, provider=fake)


async def _run(rt: Any, prompt: str = OUTER) -> list[Any]:
    return [ev async for ev in rt.loop.run_turn(prompt)]


def _uses(msg: Message) -> dict[str, ToolUseBlock]:
    return {b.input.get("description", ""): b for b in msg.content if isinstance(b, ToolUseBlock)}


async def _until(pred: Any) -> None:
    async with asyncio.timeout(5):
        while not pred():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_sub_agents_run_in_parallel_and_answer_as_tool_results(tmp_path: Path) -> None:
    """Two Agent calls in one response run at once: each sub-agent's first request waits on its
    gate, and both are released only once both have started — a sequential start would hang on
    the first gate. The answers come back as the tool results, under the same call ids."""
    gates = {"research a": asyncio.Event(), "research b": asyncio.Event()}
    fake = ByPrompt(
        [
            Calls(
                ("Agent", {"description": "find a", "prompt": "research a"}),
                ("Agent", {"description": "find b", "prompt": "research b"}),
            ),
            Say("done"),
        ],
        {"research a": Say("a: the answer"), "research b": Say("b: the answer")},
        gates=gates,
    )
    rt = _runtime(tmp_path, fake)
    run = asyncio.ensure_future(_run(rt))
    await _until(lambda: len(fake.started) == 2)
    assert fake.started == ["research a", "research b"]  # both started before either was released
    for g in gates.values():
        g.set()
    events = await run
    assert isinstance(events[-1], TurnFinished) and not events[-1].cancelled
    results = rt.loop.messages[2].tool_results()
    uses = _uses(rt.loop.messages[1])
    assert [r.tool_use_id for r in results] == [uses["find a"].id, uses["find b"].id]
    assert [r.content for r in results] == ["a: the answer", "b: the answer"]
    assert not any(r.is_error for r in results)
    assert rt.loop.messages[-1].text == "done"  # the parent went on with both answers


async def test_a_sub_agent_gets_the_read_only_tools_and_never_the_agent_itself(
    tmp_path: Path,
) -> None:
    """A sub-agent's request carries the session's prompt plus the sub-agent note, only the
    read-only tools, and no Agent — it cannot write, run a shell or spawn another sub-agent."""
    fake = ByPrompt(
        [Call("Agent", {"description": "find", "prompt": "research"}), Say("done")],
        {"research": Say("the answer")},
    )
    rt = _runtime(tmp_path, fake)
    await _run(rt)
    (req,) = fake.inner_requests
    assert req["system"].startswith(rt.loop.system)
    assert "# Sub-agent" in req["system"][len(rt.loop.system) :]
    assert [t.name for t in req["tools"]] == [
        "Fetch",
        "Git",
        "Glob",
        "Grep",
        "List_dir",
        "Read",
        "Skill",
    ]  # sorted by name; `Git` as its read-only view; `Fetch` a read since 2026-12-19
    assert [m.text for m in req["messages"]] == [
        BUDGET_NOTE.format(max_turns=60) + "research"
    ]  # a fresh transcript: the budget line, then the task
    assert "Agent" in [t.name for t in fake.requests[0]["tools"]]  # …while the parent has it


async def test_sub_agent_usage_is_in_the_turn_totals(tmp_path: Path) -> None:
    """What a sub-agent spends reaches the parent's turn: each response here is 150 input tokens
    (100 + 50 cached), so two parent responses plus two sub-agents make 600."""
    fake = ByPrompt(
        [
            Calls(
                ("Agent", {"description": "a", "prompt": "a"}),
                ("Agent", {"description": "b", "prompt": "b"}),
            ),
            Say("done"),
        ],
        {"a": Say("a"), "b": Say("b")},
    )
    rt = _runtime(tmp_path, fake)
    events = await _run(rt)
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].usage.total_input == 600 and events[-1].usage.output_tokens == 20
    plain = _runtime(tmp_path, ByPrompt([Say("done")]))
    events2 = await _run(plain)
    assert isinstance(events2[-1], TurnFinished) and events2[-1].usage.total_input == 150


async def test_no_more_sub_agents_than_max_agents_at_a_time(tmp_path: Path) -> None:
    """Three Agent calls with `max_agents = 2`: the third starts only when the first has finished —
    the semaphore hands over in launch order."""
    gates = {"a": asyncio.Event(), "b": asyncio.Event(), "c": asyncio.Event()}
    fake = ByPrompt(
        [
            Calls(
                ("Agent", {"description": "a", "prompt": "a"}),
                ("Agent", {"description": "b", "prompt": "b"}),
                ("Agent", {"description": "c", "prompt": "c"}),
            ),
            Say("done"),
        ],
        {k: Say(f"{k} answered") for k in "abc"},
        gates=gates,
    )
    rt = _runtime(tmp_path, fake, max_agents=2)
    agent = rt.loop.tools.get("Agent")
    assert agent is not None and "2 at a time" in agent.description
    run = asyncio.ensure_future(_run(rt))
    await _until(lambda: len(fake.started) == 2)
    await asyncio.sleep(0.02)
    assert fake.started == ["a", "b"]  # c waits for a slot
    gates["a"].set()
    await _until(lambda: len(fake.started) == 3)
    assert fake.started == ["a", "b", "c"]
    for g in gates.values():
        g.set()
    events = await run
    assert isinstance(events[-1], TurnFinished)
    assert [r.content for r in rt.loop.messages[2].tool_results()] == [
        "a answered",
        "b answered",
        "c answered",
    ]


async def test_a_sub_agent_cannot_ask_and_stops_at_its_step_limit(tmp_path: Path) -> None:
    """A sub-agent whose tool is denied gets the denial as its result and goes on — it cannot
    ask, nothing is there to answer; one that reaches `max_turns` mid-task gets one last step without
    tools and its answer is its result with a note, not an error — in the sub-agent's own wording
    rather than the parent's `--max-turns`."""
    fake = ByPrompt(
        [
            Calls(
                ("Agent", {"description": "denied", "prompt": "read something"}),
                ("Agent", {"description": "endless", "prompt": "keep going", "max_turns": 1}),
            ),
            Say("done"),
        ],
        {
            "read something": Call("Read", {"path": "x"}),
            "keep going": Call("Read", {"path": "y"}),
        },
        after=Say("I was refused, so no findings."),
    )
    rt = _runtime(tmp_path, fake)
    rt.loop.permissions = PermissionPolicy(mode="ask", deny_tools=["Read"])
    await _run(rt)
    results = {r.tool_use_id: r for r in rt.loop.messages[2].tool_results()}
    uses = _uses(rt.loop.messages[1])
    denied = results[uses["denied"].id]
    assert denied.content == "I was refused, so no findings." and not denied.is_error
    capped = results[uses["endless"].id]
    # at the cap one last step without tools writes the answer down: the result is that answer and
    # the note, not an error — an error made the parent ask again (4 of 18 sub-agents, 2026-11-28..12-03)
    assert not capped.is_error and capped.content.endswith(
        "\n\n[stopped after 1 steps without finishing; ask again with a narrower prompt or a higher max_turns]"
    )
    assert capped.content.startswith("I was refused, so no findings.")  # the wrap-up's text, the shared `after`
    assert "raise --max-turns" not in capped.content  # one step asked for, the cap 60: a higher ask is possible
    # the first sub-agent saw its denial as a tool result, never as a question
    assert any("Permission denied" in r.content for req in fake.inner_requests for m in req["messages"] for r in m.tool_results())


async def test_a_sub_agent_that_ran_out_at_the_cap_is_told_so(tmp_path: Path) -> None:
    """At the cap there is no higher `max_turns` to ask for: the note names the config key that
    lifts the cap instead of sending the parent round for a bigger number it cannot get."""
    fake = ByPrompt(
        [Calls(("Agent", {"description": "endless", "prompt": "keep going", "max_turns": 1})), Say("done")],
        {"keep going": Call("Read", {"path": "y"})},
        after=Say("not done yet"),
    )
    rt = _runtime(tmp_path, fake)
    rt.loop.tools.get("Agent").max_turns_cap = 1  # type: ignore[union-attr]
    await _run(rt)
    uses = _uses(rt.loop.messages[1])
    capped = {r.tool_use_id: r for r in rt.loop.messages[2].tool_results()}[uses["endless"].id]
    note = "[stopped after 1 steps without finishing; ask again with a narrower prompt"
    note += " (it ran at the cap, 1: `max_agent_turns` in the config lifts it)]"
    assert not capped.is_error and capped.content == "not done yet\n\n" + note
    assert "higher max_turns" not in capped.content


async def test_a_capped_sub_agent_gets_one_last_step_without_tools_to_write_its_findings_down(tmp_path: Path) -> None:
    """At the cap the last message carried the tool calls, so its text is narration, not an answer:
    `AgentLoop.wrap_up` sends one more request — no tools, the note as the next user message — and
    that answer is the call's result with the note after it, not an error (an error made the parent
    ask again and the work was done twice: 4 of 18 sub-agents, 2026-11-28..12-03). The answer and its
    note are in the sub-agent's history; the extra request is counted on the record."""
    note = "[stopped after 1 steps without finishing; ask again with a narrower prompt or a higher max_turns]"
    fake = ByPrompt(
        [Calls(("Agent", {"description": "survey", "prompt": "look around", "max_turns": 1})), Say("done")],
        {"look around": Call("Read", {"path": "y"}, text="Let me look at y.")},
        after=Say("Found: a.py:1 is the entry point", think="gathering"),
    )
    rt = _runtime(tmp_path, fake)
    await _run(rt)
    uses = _uses(rt.loop.messages[1])
    found = {r.tool_use_id: r for r in rt.loop.messages[2].tool_results()}[uses["survey"].id]
    assert not found.is_error and found.content == "Found: a.py:1 is the entry point\n\n" + note
    assert found.summary.startswith("Found: a.py:1") and "stopped after" in found.summary  # the call line shows both
    wrap = fake.inner_requests[-1]
    assert wrap["tools"] == [] and wrap["messages"][-1].text == WRAP_UP_NOTE
    assert "Let me look at y." in "\n".join(m.text for m in wrap["messages"][1:-1])  # the transcript is there, the narration included
    rec = rt.agents.records[0]
    assert rec.api_turns == 2 and [m.text for m in rec.loop.messages[-2:]] == [WRAP_UP_NOTE, "Found: a.py:1 is the entry point"]


async def test_a_capped_sub_agent_whose_wrap_up_fails_is_still_an_error(tmp_path: Path) -> None:
    """The wrap-up is one request like any other: when it fails, the result is the old one — the
    narration and the note, an error — and the note says why there are no findings."""
    fake = ByPrompt(
        [Calls(("Agent", {"description": "survey", "prompt": "look around", "max_turns": 1})), Say("done")],
        {"look around": Call("Read", {"path": "y"}, text="Let me look at y.")},
        after=Fail(ProviderError("the endpoint went away")),
    )
    rt = _runtime(tmp_path, fake)
    await _run(rt)
    uses = _uses(rt.loop.messages[1])
    found = {r.tool_use_id: r for r in rt.loop.messages[2].tool_results()}[uses["survey"].id]
    assert found.is_error
    assert found.content == (
        "Let me look at y.\n\n[stopped after 1 steps without finishing; ask again with a narrower prompt"
        " or a higher max_turns; its last step failed: the endpoint went away]"
    )
    assert rt.agents.records[0].api_turns == 1  # the failed request is not counted


async def test_a_sub_agent_killed_by_a_provider_failure_hands_back_what_it_wrote(tmp_path: Path) -> None:
    """How the 2026-12-04 architecture pass lost two of its three sub-agents: a provider read timeout
    8-10 minutes in, and each call answered `[ReadTimeout: ]` — every finding died with it. The
    turn ends as it did; the result is now the text the sub-agent wrote as it went (`SUBAGENT_PROMPT`:
    a finding is written down the moment it is confirmed) with a note saying how it ended — a
    result, as at the cap, not an error the parent would re-ask from nothing. Its spend still
    reaches the turn."""
    fake = ByPrompt(
        [Call("Agent", {"description": "audit", "prompt": "the trust rule"}), Say("done")],
        {"the trust rule": Call("Grep", {"pattern": "trust"}, text="Found: the trust rule lives in app.trust_of and load_server_specs.")},
        after=Fail(ProviderError("ReadTimeout: read timed out")),
    )
    rt = _runtime(tmp_path, fake)
    events = await _run(rt)
    assert isinstance(events[-1], TurnFinished) and not events[-1].cancelled
    found = rt.loop.messages[2].tool_results()[0]
    assert found.content == (
        "Found: the trust rule lives in app.trust_of and load_server_specs.\n\n"
        "[ended early after 1 steps: ReadTimeout: read timed out — the text above is what it had found so far]"
    )
    assert (
        not found.is_error and found.markdown and found.summary.startswith("Found: the trust rule")
    )  # findings on it: prose for the reader
    assert rt.loop.messages[-1].text == "done"  # the parent went on with what there was
    assert events[-1].usage.total_input == 450  # the call, the sub-agent's one step, `done`: 150 each
    assert rt.agents.records[0].state == "done" and rt.agents.records[0].api_turns == 2  # the request that died was made: it counts


async def test_a_sub_agent_killed_by_a_fault_is_an_error_with_its_notes_on_it(tmp_path: Path) -> None:
    """A crash that is not the endpoint's — a bug, an invariant — stays an error: the caller must
    not read it as an answer. What the sub-agent wrote is still on it."""
    fake = ByPrompt(
        [Call("Agent", {"description": "audit", "prompt": "the trust rule"}), Say("done")],
        {"the trust rule": Call("Grep", {"pattern": "trust"}, text="Found: the trust rule lives in app.trust_of.")},
        after=Fail(TypeError("boom in a tool")),
    )
    rt = _runtime(tmp_path, fake)
    await _run(rt)
    found = rt.loop.messages[2].tool_results()[0]
    assert found.is_error and not found.markdown
    assert found.content == "Found: the trust rule lives in app.trust_of.\n\n[ended early after 1 steps: TypeError: boom in a tool]"


async def test_a_sub_agent_cancelled_mid_task_hands_back_what_it_wrote(tmp_path: Path) -> None:
    """`cancel` from the menu stops the sub-agent and its call still answers with the error — now
    carrying what it had written down: a stop at "enough, I see where this goes" keeps the findings."""
    gate = asyncio.Event()
    fake = ByPrompt(
        [Call("Agent", {"description": "survey", "prompt": "look"}), Say("outer done")],
        {"look": Call("Read", {"path": "y"}, text="Found: a.py:1 is the entry point")},
        after=Say("never"),
        after_gate=gate,
    )
    rt = _runtime(tmp_path, fake)
    run = asyncio.ensure_future(_run(rt))
    await _until(lambda: len(fake.inner_requests) == 2)  # one finding written, the next step held
    rec = rt.agents.get(1)
    assert rec is not None and rt.agents.cancel(1)
    events = await run
    gate.set()
    assert isinstance(events[-1], TurnFinished) and not events[-1].cancelled
    found = rt.loop.messages[2].tool_results()[0]
    assert found.is_error and found.summary == CANCELLED
    assert found.content == f"{CANCELLED}\n\nIts findings so far:\nFound: a.py:1 is the entry point"


async def test_cancelling_the_turn_cancels_the_sub_agents(tmp_path: Path) -> None:
    """Ctrl-C on the parent reaches its sub-agents: their requests are abandoned, the parent's
    open calls get the interrupted result, and no tool is left active."""
    gates = {"slow": asyncio.Event()}
    fake = ByPrompt(
        [Call("Agent", {"description": "slow", "prompt": "slow"})],
        {"slow": Say("never")},
        gates=gates,
    )
    rt = _runtime(tmp_path, fake)
    run = asyncio.ensure_future(_run(rt))
    await _until(lambda: bool(fake.started))
    run.cancel()
    (outcome,) = await asyncio.gather(run, return_exceptions=True)
    assert isinstance(outcome, list) and outcome[-1].cancelled  # the turn ended as cancelled
    assert rt.loop._active_tools == 0
    (r,) = rt.loop.messages[-1].tool_results()
    assert r.is_error and r.content.startswith("Interrupted")


async def test_the_sub_agent_transcript_is_not_recorded(tmp_path: Path) -> None:
    """Nothing of a sub-agent reaches the session file — not its turn, not its messages: only
    the parent's tool_result carries its answer."""
    from metro.session import read_records

    fake = ByPrompt(
        [Call("Agent", {"description": "find", "prompt": "research"}), Say("done")],
        {"research": Say("the answer")},
    )
    rt = _runtime(tmp_path, fake)
    await _run(rt)
    records = read_records(rt.session.path)
    assert sum(1 for r in records if r["type"] == "turn_start") == 1
    assert sum(1 for r in records if r["type"] == "turn_end") == 1
    found = rt.loop.messages[2].tool_results()[0]
    assert "the answer" in found.content and found.markdown  # the report: prose for the reader


def test_the_tool_is_read_only_and_its_description_names_the_cap() -> None:
    from metro.tools import ToolRegistry
    from metro.tools.agent import Agent
    from metro.types import preview_of

    (spec,) = ToolRegistry([Agent(7)]).specs()
    assert spec.name == "Agent" and "7 at a time" in spec.description
    assert Agent(7).is_read_only  # runs beside its siblings, allowed like a read
    assert preview_of("Agent", {"description": "find a", "prompt": "long " * 50}) == "find a"
    assert list(spec.input_schema["required"]) == ["description", "prompt"]


@pytest.mark.parametrize("max_agents", [1, 4, 9])
def test_max_agents_is_configurable(max_agents: int) -> None:
    assert replace(Config(), max_agents=max_agents).max_agents == max_agents
    assert Config().max_agents == 4  # the default


async def test_an_agent_call_renders_like_any_call(tmp_path: Path) -> None:
    """The REPL shows the call by its description and the answer as the result line; the
    toolbar's activity while it runs is `⏵ Agent <description>`."""
    import io

    from metro.render import Printer

    fake = ByPrompt(
        [Call("Agent", {"description": "find the tests", "prompt": "research"}), Say("done")],
        {"research": Say("tests/test_agent.py:1")},
    )
    rt = _runtime(tmp_path, fake)
    activities: list[str | None] = []
    rt.loop.on_activity = activities.append
    out = io.StringIO()
    printer = Printer(out=out)
    async for ev in rt.loop.run_turn(OUTER):
        await printer.handle(ev)
    text = out.getvalue()
    assert text.splitlines()[0] == "● Agent (find the tests)"  # by its description, not the prompt
    assert "⎿ tests/test_agent.py:1" in text
    assert "⏵ executing Agent" in activities  # the bar names the tool, not the call


# -- review fixes ----------------------------------------------------------------------------


async def test_a_sub_agents_reads_do_not_count_as_the_parent_s(tmp_path: Path) -> None:
    """The read-before-write guard: a sub-agent's `read_file` happens on a copy of the context, so
    the parent still has to read a file itself before it may replace it."""
    (tmp_path / "x.txt").write_text("secret content\n")
    fake = ByPrompt(
        [Call("Agent", {"description": "read", "prompt": "read x.txt"}), Say("done")],
        {"read x.txt": Call("Read", {"path": "x.txt"})},
        after=Say("I read it: secret content"),
    )
    rt = _runtime(tmp_path, fake)
    await _run(rt)
    assert "secret content" in rt.loop.messages[2].tool_results()[0].content  # the sub-agent read it
    assert rt.loop.ctx.read_files == {}  # …but the parent did not


async def test_a_sub_agent_never_reaches_the_auto_classifier(tmp_path: Path) -> None:
    """In auto mode with a read tool in `ask_tools`, a sub-agent's read would go to the classifier
    and its spend would be lost with the sub-loop; the sub-loop gets the rules without the
    classifier — the ask stands, and the Agent tool denies it."""
    from metro.auto_mode import Verdict
    from metro.permissions import PermissionPolicy

    calls: list[str] = []

    class Classifier:
        model = "auto"

        class turn_usage:  # the attribute the parent's loop reads
            total_input = 0

        async def classify(self, call, tool, ctx, request):
            calls.append(call.name)
            return Verdict("allow", "test")

    fake = ByPrompt(
        [Call("Agent", {"description": "read", "prompt": "read x"}), Say("done")],
        {"read x": Call("Read", {"path": "x.txt"})},
        after=Say("refused, nothing found"),
    )
    rt = _runtime(tmp_path, fake)
    policy = PermissionPolicy(mode="auto", ask_tools=["Read"])
    policy.auto = Classifier()
    rt.loop.permissions = policy
    await _run(rt)
    assert calls == []  # the classifier never saw the sub-agent's read
    assert rt.loop.messages[2].tool_results()[0].content == "refused, nothing found"
    assert policy.auto is not None  # the parent's policy is untouched


async def test_a_cancelled_sub_agent_cancels_the_call(tmp_path: Path) -> None:
    """`Agent.run` awaited directly (not through the loop's gather) must not return normally from
    a cancellation: the sub-loop absorbs it into `TurnFinished(cancelled)`, the tool re-raises."""
    gates = {"slow": asyncio.Event()}
    fake = ByPrompt([], {"slow": Say("never")}, gates=gates)
    rt = _runtime(tmp_path, fake)
    agent = rt.loop.tools.get("Agent")
    assert agent is not None
    run = asyncio.ensure_future(agent.run({"description": "slow", "prompt": "slow"}, rt.loop.ctx))
    await _until(lambda: bool(fake.started))
    run.cancel()
    (outcome,) = await asyncio.gather(run, return_exceptions=True)
    assert isinstance(outcome, asyncio.CancelledError)


def test_max_turns_is_clamped_to_one_step_and_the_cap() -> None:
    """The model's `max_turns` lands in `1..cap`: the default cap is `Config.max_agent_turns`' (60),
    the tool's own cap is whatever the config gave it — never the model's call to lift."""
    from metro.config import DEFAULT_MAX_TURNS
    from metro.tools.agent import Agent, _clamp_max_turns

    assert DEFAULT_MAX_TURNS == 60 and Config().max_agent_turns == 60
    assert _clamp_max_turns(None) == 60 and _clamp_max_turns("abc") == 60  # the default
    assert _clamp_max_turns(3) == 3
    assert _clamp_max_turns(0) == 1 and _clamp_max_turns(-5) == 1  # at least one step
    assert _clamp_max_turns(999) == 60  # never past the default
    assert _clamp_max_turns(999, 100) == 100 and _clamp_max_turns(None, 7) == 7  # a configured cap
    told = Agent(2, max_turns_cap=120).input_schema["properties"]["max_turns"]["description"]
    assert Agent(2, max_turns_cap=120).max_turns_cap == 120 and "at most 120" in told
    assert Agent(2, max_turns_cap=0).max_turns_cap == 1  # the cap itself never goes under one step
    cfg = apply_toml(Config(), {"max_agent_turns": 150})
    ctx = ToolContext(root=Path("."))
    tool = build_tools(cfg, Path("."), ctx, SkillRegistry([])).get("Agent")
    assert cfg.max_agent_turns == 150 and tool.max_turns_cap == 150


def test_max_agents_zero_means_no_agent_tool(tmp_path: Path) -> None:
    """`max_agents = 0` removes the tool from the registry — consistently with `--max-agents 0`;
    a negative or zero `Agent(...)` is a programming error."""
    from metro.tools.agent import Agent

    rt = build_runtime(replace(Config(), max_agents=0), tmp_path, provider=ByPrompt([]))
    assert rt.loop.tools.get("Agent") is None
    assert "Agent" not in [t.name for t in rt.loop.tools.specs()]
    with pytest.raises(ValueError):
        Agent(0)


def test_preview_of_the_agent_is_keyed_on_the_tool_not_the_argument() -> None:
    """Only the Agent tool previews by `description`; another tool with a `description` argument
    (an MCP issue creator, say) keeps its full preview — the title, the branch, not the body."""
    from metro.types import preview_of

    args = {"title": "Fix X", "target_branch": "main", "description": "body line 1\nline 2"}
    got = preview_of("mcp__gitlab__create_merge_request", args)
    assert "Fix X" in got and "main" in got
    assert preview_of("Agent", {"description": "find a", "prompt": "long " * 50}) == "find a"


async def test_the_usage_line_counts_a_sub_agents_requests(tmp_path: Path) -> None:
    fake = ByPrompt(
        [
            Calls(
                ("Agent", {"description": "a", "prompt": "a"}),
                ("Agent", {"description": "b", "prompt": "b"}),
            ),
            Say("done"),
        ],
        {"a": Say("a"), "b": Say("b")},
    )
    rt = _runtime(tmp_path, fake)
    events = await _run(rt)
    assert isinstance(events[-1], TurnFinished) and events[-1].api_turns == 4  # 2 + 2


# --- the control menu's handle on a sub-agent: the registry, pause, resume, cancel ----------------


def test_the_registry_tracks_states_and_refuses_what_does_not_apply() -> None:
    """`add` → waiting; pause only a running one (its gate shuts), resume only a paused one, cancel
    only one in flight (a waiting one has no task to stop yet); every change reaches `on_change`."""
    reg = AgentRegistry()
    changes: list[int] = []
    reg.on_change = lambda: changes.append(1)
    rec = reg.add("survey", "look")
    assert rec.state == "waiting" and reg.active == [rec] and reg.get(1) is rec and changes
    assert not reg.pause(1) and not reg.resume(1) and not reg.cancel(2)
    assert reg.cancel(1) and rec.state == "cancelled" and not reg.active  # a waiting one: marked
    assert not reg.cancel(1)  # no longer in flight
    rec = reg.add("second", "look")
    rec.state = "running"
    assert reg.pause(2) and rec.state == "paused" and not rec.gate.is_set()
    assert not reg.pause(2)
    assert reg.resume(2) and rec.state == "running" and rec.gate.is_set()
    assert reg.cancel(2) and rec.state == "cancelled" and not reg.active
    assert not reg.cancel(2) and len(changes) == 6


async def test_a_sub_agent_is_paused_and_resumed_from_the_registry(tmp_path: Path) -> None:
    """`pause` shuts the sub-loop's gate before its first step: no request goes out until `resume`
    opens it; the parent's turn waits on the call like on any tool, and goes on when it answers."""
    fake = ByPrompt(
        [Call("Agent", {"description": "survey", "prompt": "look"}), Say("outer done")],
        {"look": Say("surveyed")},
    )
    rt = _runtime(tmp_path, fake)
    paused: list[int] = []

    def pause_as_it_runs() -> None:  # the moment the record turns `running`, before its task starts
        for rec in rt.agents.active:
            if rec.state == "running" and rec.id not in paused:
                assert rt.agents.pause(rec.id)
                paused.append(rec.id)

    rt.agents.on_change = pause_as_it_runs
    run = asyncio.ensure_future(_run(rt))
    await _until(lambda: rt.agents.get(1) is not None and rt.agents.get(1).state == "paused")
    rec = rt.agents.get(1)
    assert rec is not None
    await asyncio.sleep(0.02)
    assert fake.inner_requests == []  # held before its first request
    assert rec.description == "survey" and rec.steps == 0 and paused == [1]
    assert rt.agents.resume(1) and rec.state == "running"
    events = await run
    assert isinstance(events[-1], TurnFinished) and not events[-1].cancelled
    assert [r.content for r in rt.loop.messages[2].tool_results()] == ["surveyed"]
    assert rec.state == "done" and not rt.agents.active and rec.steps == 1


async def test_a_sub_agent_cancelled_before_it_starts_answers_its_call_with_an_error(
    tmp_path: Path,
) -> None:
    """`cancel` stops that sub-agent alone: its call answers `[sub-agent cancelled by the user]`
    as an error result and the parent's turn goes on to its end — Ctrl-C would have cancelled
    both. Stopped between the registry's word and its task, the task is cancelled as it is made."""
    fake = ByPrompt(
        [Call("Agent", {"description": "survey", "prompt": "look"}), Say("outer done")],
        {"look": Say("never seen")},
    )
    rt = _runtime(tmp_path, fake)
    stopped: list[int] = []

    def cancel_as_it_runs() -> None:
        for rec in rt.agents.active:
            if rec.id not in stopped:
                rt.agents.cancel(rec.id)
                stopped.append(rec.id)

    rt.agents.on_change = cancel_as_it_runs
    events = await _run(rt)
    assert isinstance(events[-1], TurnFinished) and not events[-1].cancelled
    (result,) = rt.loop.messages[2].tool_results()
    assert result.is_error and result.content == CANCELLED and stopped == [1]
    assert fake.inner_requests == [] and rt.agents.get(1).state == "cancelled"


async def test_a_cancel_reaches_a_sub_agent_mid_request(tmp_path: Path) -> None:
    """A sub-agent waiting on its provider is cancelled through its task: the sub-loop absorbs the
    cancellation, the call answers with the error, the parent finishes its turn."""
    gate = asyncio.Event()
    fake = ByPrompt(
        [Call("Agent", {"description": "survey", "prompt": "look"}), Say("outer done")],
        {"look": Say("late")},
        gates={"look": gate},
    )
    rt = _runtime(tmp_path, fake)
    run = asyncio.ensure_future(_run(rt))
    await _until(lambda: fake.started == ["look"])
    rec = rt.agents.get(1)
    assert rec is not None and rec.task is not None and rt.agents.cancel(1)
    events = await run
    assert isinstance(events[-1], TurnFinished) and not events[-1].cancelled
    assert rt.loop.messages[2].tool_results()[0].content == CANCELLED
    assert rec.state == "cancelled"
    gate.set()  # the held request goes free: its task ends, and the loop's close does not wait on it


async def test_subagent_start_fires_with_the_parent_s_hooks_and_a_block_vetoes_the_spawn(tmp_path: Path) -> None:
    """`SubagentStart` (2026-12-10) is the parent's moment, as its stop is: fired once the sub-agent has its
    slot, with the call's input and the agent's id. An exit 2 vetoes the spawn — no loop is built, no
    request is made, the call answers with the hook's reason and the record closes as a cancel's does."""

    def hooks(answer: str) -> Hooks:
        command = f"sh -c {json.dumps(f'cat >{tmp_path / "payload.json"}; {answer}')}"
        return Hooks(
            {"SubagentStart": (HookGroup(None, (Hook(command, 5.0),)),)},
            cwd=tmp_path,
            session_id="s1",
            transcript_path=tmp_path / "s1.jsonl",
        )

    fake = ByPrompt([Call("Agent", {"description": "find a", "prompt": "research a"}), Say("done")], {"research a": Say("found it")})
    rt = _runtime(tmp_path, fake)
    rt.loop.hooks = hooks("exit 0")  # the Agent tool reads the parent loop's hooks
    events = await _run(rt)
    assert isinstance(events[-1], TurnFinished) and not events[-1].cancelled
    assert "found it" in rt.loop.messages[2].tool_results()[0].content and fake.inner_requests
    payload = json.loads((tmp_path / "payload.json").read_text())
    assert payload["hook_event_name"] == "SubagentStart" and payload["agent_id"] == "1" and payload["tool_name"] == "Agent"
    await rt.aclose("test")

    fake = ByPrompt([Call("Agent", {"description": "find a", "prompt": "research a"}), Say("done")], {"research a": Say("found it")})
    rt = _runtime(tmp_path, fake)
    rt.loop.hooks = hooks("echo 'not during a release' >&2; exit 2")
    events = await _run(rt)
    result = rt.loop.messages[2].tool_results()[0]
    assert result.is_error and "Blocked by a SubagentStart hook: not during a release" in result.content
    assert not fake.inner_requests and rt.agents.records[0].state == "done"  # no request, no record lingering as live
    await rt.aclose("test")
