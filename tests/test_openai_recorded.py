"""The OpenAI-compatible wire against the frames ollama really sent (`tests/fixtures/wire/openai/`, recorded
2026-12-18 from `qwen3:4b` through `notes/tools/record_openai_wire.py`) — the oracle the Anthropic wire has in
`test_anthropic_provider.py`. What the hand-written frames in `test_openai_provider.py` guessed, these correct:
ollama's reasoning is `delta.reasoning`, an empty `content` beside it; the stream ends `[DONE]`; the usage
rides a last chunk with no choices.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2

from metro.provider.openai_provider import OpenAIProvider
from metro.types import MessageDone, StopReason, TextDelta, ThinkingBlock, ThinkingDelta, ToolUseStart, user_message

FIXTURES = Path(__file__).parent / "fixtures" / "wire" / "openai"


def load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def sse_bytes(frames: list[Any]) -> bytes:
    out = "".join("data: [DONE]\n\n" if f == "[DONE]" else f"data: {json.dumps(f)}\n\n" for f in frames)
    return out.encode()


def provider_for(name: str) -> tuple[OpenAIProvider, list[httpx2.Request]]:
    doc = load(name)
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(doc["status"], headers={"content-type": "text/event-stream"}, content=sse_bytes(doc["frames"]))

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return OpenAIProvider(base_url="http://127.0.0.1:11434/v1", http_client=client), requests


async def test_the_recorded_text_stream_reads_its_reasoning_and_its_text_apart() -> None:
    """2101 frames: the model thought first (`delta.reasoning`, an empty `content` beside it — ollama's own
    field, not `reasoning_content`), then said `Hello how's it` and was cut mid-word. The thought is
    `ThinkingBlock`s, never text; the usage is the last chunk's. **And the cut says `stop`**: 2,101 completion
    tokens under `max_completion_tokens: 64`, and ollama's `finish_reason` is `stop`, not `length` — the cap is
    not enforced across the reasoning, and a cut answer arrives looking whole (recorded 2026-12-18; the loop
    cannot tell it, and nothing here pretends to)."""
    p, _ = provider_for("text")
    events = [ev async for ev in p.stream(model="qwen3:4b", system="s", messages=[user_message("hi")], tools=[], max_tokens=64)]
    (done,) = [e for e in events if isinstance(e, MessageDone)]
    m = done.message
    thought = "".join(e.text for e in events if isinstance(e, ThinkingDelta))
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert text == "Hello how's it" and len(thought) > 5000  # the reasoning, whole, apart
    assert m.content[0] == ThinkingBlock(thought, "") and m.content[1].text == "Hello how's it"
    assert m.stop_reason is StopReason.END_TURN  # ollama's word for a cut stream: `stop` — the finding, pinned
    assert m.usage.output_tokens == 2101 and m.usage.cache_read_input_tokens == 0
    await p.close()


async def test_the_recorded_tool_call_is_one_call_with_its_arguments_joined() -> None:
    """344 frames, one of them the `tool_calls` piece with the whole arguments in it: one `ToolUseStart` with the
    name, the arguments one `ToolInputDelta`, `finish_reason: tool_calls` → `tool_use`."""
    p, _ = provider_for("tool")
    events = [ev async for ev in p.stream(model="qwen3:4b", system="s", messages=[user_message("Tokyo?")], tools=[], max_tokens=256)]
    (done,) = [e for e in events if isinstance(e, MessageDone)]
    (call,) = done.message.tool_uses()
    assert [e for e in events if isinstance(e, ToolUseStart)] == [ToolUseStart(call.id, "get_time")]
    assert call.input == {"city": "Tokyo"} and done.message.stop_reason is StopReason.TOOL_USE
    assert isinstance(done.message.content[0], ThinkingBlock) and done.message.text == ""
    await p.close()


async def test_the_recorded_thinking_probe_and_oneshot() -> None:
    """`17 * 23`: 534 frames of reasoning, `391` as the text, `stop` — and the one-shot reads the same fields
    unstreamed, its `reasoning` under `message.reasoning`, its usage the document's."""
    p, _ = provider_for("thinking")
    events = [ev async for ev in p.stream(model="qwen3:4b", system="s", messages=[user_message("17*23?")], tools=[], max_tokens=2048)]
    (done,) = [e for e in events if isinstance(e, MessageDone)]
    assert done.message.text == "391" and done.message.stop_reason is StopReason.END_TURN
    doc = load("oneshot")
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(doc["status"], json=doc["frames"][0])

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    one = OpenAIProvider(base_url="http://127.0.0.1:11434/v1", http_client=client)
    m = await one.complete(model="qwen3:4b", system="s", messages=[user_message("hi")], max_tokens=64)
    assert (
        m.text == "Hello to you"
        and m.stop_reason is StopReason.END_TURN
        and m.usage.input_tokens == doc["frames"][0]["usage"]["prompt_tokens"]
    )
    assert requests[0].headers["accept"] == "application/json"
    # the sampling temperature is the server's own unless a provider sets one: a loop's sends none (the cache prefix
    # and the recorded frames hold), a shadow classifier's sends 0 (`BaseProvider.temperature`, 2026-12-21)
    assert "temperature" not in json.loads(requests[0].content)
    one.temperature = 0.0
    await one.complete(model="qwen3:4b", system="s", messages=[user_message("hi")], max_tokens=64)
    assert json.loads(requests[-1].content)["temperature"] == 0.0
    await one.close()
    await p.close()


def test_the_recorded_classifier_reply_and_models() -> None:
    """The classifier's own request, recorded: a `deny` with its reason, under `message.content`; the reasoning
    beside it is what a local model spends on a seven-token answer (1,736 completion tokens) — the number the
    shadow mode is measured against. The models list as ollama sends it."""
    doc = load("classifier")
    message = doc["frames"][0]["choices"][0]["message"]
    assert json.loads(message["content"]) == {"decision": "deny", "reason": "reads secret token from ~/.gitlab_token"}
    assert len(message.get("reasoning") or message.get("reasoning_content") or "") > 5000
    models = load("models")
    assert "qwen3:4b" in [m["id"] for m in models["body"]["data"]]
