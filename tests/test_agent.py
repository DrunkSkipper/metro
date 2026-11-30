"""The Agent tool: sub-agents run beside the turn, read-only, capped, their usage in the totals."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, Calls, FakeProvider, ProviderEvent, Say

from metro.app import build_runtime
from metro.config import Config
from metro.permissions import PermissionPolicy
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
    ) -> None:
        super().__init__(list(script))
        self.inner = inner or {}
        self.after = after
        self.gates = gates or {}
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
        if text in self.inner:
            self.started.append(text)
            if text in self.gates:
                await self.gates[text].wait()
            step = self.inner[text]
        else:
            assert self.after is not None, "a sub-agent's later request needs `after`"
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
    assert [t.name for t in req["tools"]] == ["Skill", "glob", "grep", "list_dir", "read_file"]
    assert [m.text for m in req["messages"]] == ["research"]  # a fresh transcript: the task only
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
    ask, nothing is there to answer; one that reaches `max_turns` mid-task reports what it has
    with a note, as an error, in its own wording rather than the parent's `--max-turns`."""
    fake = ByPrompt(
        [
            Calls(
                ("Agent", {"description": "denied", "prompt": "read something"}),
                ("Agent", {"description": "endless", "prompt": "keep going", "max_turns": 1}),
            ),
            Say("done"),
        ],
        {
            "read something": Call("read_file", {"path": "x"}),
            "keep going": Call("read_file", {"path": "y"}),
        },
        after=Say("I was refused, so no findings."),
    )
    rt = _runtime(tmp_path, fake)
    rt.loop.permissions = PermissionPolicy(mode="ask", deny_tools=["read_file"])
    await _run(rt)
    results = {r.tool_use_id: r for r in rt.loop.messages[2].tool_results()}
    uses = _uses(rt.loop.messages[1])
    denied = results[uses["denied"].id]
    assert denied.content == "I was refused, so no findings." and not denied.is_error
    capped = results[uses["endless"].id]
    assert capped.is_error and "stopped after 1 steps without finishing" in capped.content
    assert "raise --max-turns" not in capped.content
    # the first sub-agent saw its denial as a tool result, never as a question
    assert any(
        "Permission denied" in r.content
        for req in fake.inner_requests
        for m in req["messages"]
        for r in m.tool_results()
    )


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
    assert "the answer" in rt.loop.messages[2].tool_results()[0].content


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
    rt.loop._on_activity = activities.append
    out = io.StringIO()
    printer = Printer(out=out)
    async for ev in rt.loop.run_turn(OUTER):
        await printer.handle(ev)
    text = out.getvalue()
    assert text.splitlines()[0] == "● Agent  find the tests"  # by its description, not the prompt
    assert "⎿ tests/test_agent.py:1" in text
    assert "⏵ Agent find the tests" in activities
