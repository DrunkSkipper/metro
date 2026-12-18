"""The OpenAI-compatible wire against hand-written chunks — `OpenAIProvider`, the specialization of
`BaseProvider` (2026-12-18). The shapes are the API's (`chat/completions`, `choices[0].delta`, `tool_calls`
by index, `finish_reason`, `usage` in the last chunk, the line `[DONE]`); the frames ollama really sent are
`tests/fixtures/wire/openai/` once they are recorded (`test_api_client.py`'s way), and these hand-written ones
stay as the reading of the API's contract.
"""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest

from metro.auto_mode import VERDICT_SCHEMA
from metro.provider.base import ProviderError, RetryableProviderError
from metro.provider.openai_provider import OpenAIProvider
from metro.types import (
    Message,
    MessageDone,
    MessageStart,
    Role,
    StopReason,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolInputDelta,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    ToolUseStart,
    Usage,
    user_message,
)


def sse(*chunks: dict[str, Any]) -> bytes:
    """The chunks as `data:` lines, `[DONE]` last — the wire's stream as a server sends it."""
    out = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
    return (out + "data: [DONE]\n\n").encode()


def chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **extra,
    }


USAGE = {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13, "prompt_tokens_details": {"cached_tokens": 4}}


class Recorder:
    def __init__(self, *responses: httpx2.Response) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content) if request.content else {})
        self.headers.append({k.lower(): v for k, v in request.headers.items()})
        return self.responses.pop(0)


def ok(*chunks: dict[str, Any]) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*chunks))


def one_shot(content: str = "Hi", finish: str = "stop") -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish}],
            "usage": USAGE,
        },
    )


def make(recorder: Recorder, **kw: Any) -> OpenAIProvider:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(recorder))
    return OpenAIProvider(base_url="http://127.0.0.1:11434/v1", http_client=client, **kw)


async def drain(stream: Any) -> tuple[list[Any], Message]:
    events = [ev async for ev in stream]
    done = [ev for ev in events if isinstance(ev, MessageDone)]
    assert len(done) == 1
    return events, done[0].message


async def test_a_text_stream_and_its_usage_and_headers() -> None:
    """Content pieces as text deltas; the usage of the final chunk (`prompt_tokens`, its cached part, the
    completion's); `[DONE]` ends the stream. Bearer with a key, `anthropic-version` never, and no auth header
    at all without a key — a server on localhost asks none."""
    rec = Recorder(
        ok(
            chunk({"role": "assistant", "content": ""}),
            chunk({"content": "Hi "}),
            chunk({"content": "there"}, "stop"),
            {"choices": [], "usage": USAGE},
        )
    )
    p = make(rec)
    events, message = await drain(p.stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=50))
    assert [e for e in events if isinstance(e, TextDelta)] == [TextDelta("Hi "), TextDelta("there")]
    assert message.text == "Hi there" and message.stop_reason is StopReason.END_TURN
    assert message.usage == Usage(input_tokens=10, output_tokens=3, cache_read_input_tokens=4)
    assert not any(isinstance(e, MessageStart) for e in events)  # no usage at the start on this wire: the loop's stand-in holds
    headers = rec.headers[0]
    assert "authorization" not in headers and "anthropic-version" not in headers and headers["accept"] == "text/event-stream"
    rec2 = Recorder(ok(chunk({"content": "x"}, "stop")))
    await drain(make(rec2, api_key="k").stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=50))
    assert rec2.headers[0]["authorization"] == "Bearer k"


async def test_reasoning_is_thinking_and_never_resent() -> None:
    """`delta.reasoning_content` (ollama's, vLLM's) is a `ThinkingBlock` — with no signature, never sent back:
    the next request's messages carry no `reasoning_content` and no `thinking`."""
    rec = Recorder(ok(chunk({"reasoning_content": "let me "}), chunk({"reasoning_content": "think"}), chunk({"content": "ok"}, "stop")))
    events, message = await drain(make(rec).stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=50))
    assert [e for e in events if isinstance(e, ThinkingDelta)] == [ThinkingDelta("let me "), ThinkingDelta("think")]
    assert message.content == [ThinkingBlock("let me think", ""), TextBlock("ok")]
    rec2 = Recorder(one_shot())
    await make(rec2).complete(model="m", system="s", messages=[message, user_message("and?")], max_tokens=20)
    sent = rec2.requests[0]["messages"]
    assert all("reasoning" not in json.dumps(m) and "thinking" not in json.dumps(m) for m in sent)  # the thought is not resent


async def test_a_tool_call_in_pieces_and_the_body_of_the_next_request() -> None:
    """`tool_calls` joined by index: the id and the name on the first piece, the arguments as they stream — one
    `ToolUseStart` with the name, the pieces as `ToolInputDelta`; `finish_reason: tool_calls` is `tool_use`. The
    next request carries the call as an assistant `tool_calls` message and the result as a `role: "tool"`
    message; tools go as functions, sorted by name."""
    args = json.dumps({"path": "a.txt", "old": "1", "new": "2"})
    rec = Recorder(
        ok(
            chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "Update", "arguments": ""}}]}),
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[:10]}}]}),
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": args[10:]}}]}, "tool_calls"),
        )
    )
    events, message = await drain(
        make(rec).stream(
            model="m", system="s", messages=[user_message("edit")], tools=[ToolSpec("Update", "an edit", {"type": "object"})], max_tokens=99
        )
    )
    assert [e for e in events if isinstance(e, ToolUseStart)] == [ToolUseStart("call_1", "Update")]
    assert "".join(e.partial_json for e in events if isinstance(e, ToolInputDelta)) == args
    assert message.content == [ToolUseBlock("call_1", "Update", {"path": "a.txt", "old": "1", "new": "2"})]
    assert message.stop_reason is StopReason.TOOL_USE
    body = rec.requests[0]
    assert body["stream"] is True and body["stream_options"] == {"include_usage": True} and body["max_completion_tokens"] == 99
    assert body["tools"] == [
        {"type": "function", "function": {"name": "Update", "description": "an edit", "parameters": {"type": "object"}}}
    ]
    assert "reasoning_effort" not in body  # the wire's knob only when one is set
    # the next request: the assistant's call, then the result under its call's id
    history = [user_message("edit"), message, Message(role=Role.USER, content=[ToolResultBlock("call_1", "ok", False)])]
    rec2 = Recorder(one_shot())
    await make(rec2).complete(model="m", system="s", messages=history, max_tokens=20)
    sent = rec2.requests[0]["messages"]
    assert sent[0] == {"role": "system", "content": "s"}
    assert sent[1] == {"role": "user", "content": "edit"}
    assert sent[2]["role"] == "assistant" and sent[2]["tool_calls"][0]["function"]["name"] == "Update" and sent[2]["content"] is None
    assert sent[3] == {"role": "tool", "tool_call_id": "call_1", "content": "ok"}
    # the effort is the wire's own knob, read per request
    p = make(Recorder(one_shot()), effort="low")
    p.effort = "high"
    await p.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=20)
    assert make(Recorder()).effort == "" and p.effort == "high"


async def test_effort_is_sent_as_reasoning_effort() -> None:
    rec = Recorder(one_shot())
    p = make(rec, effort="low")
    p.utility_effort = "minimal"  # complete() asks at the utility level, as on every wire
    await p.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=20)
    assert rec.requests[0]["reasoning_effort"] == "minimal"
    p2 = make(Recorder(one_shot()), effort="low")
    body = p2._params(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=5)
    assert body["reasoning_effort"] == "low"


async def test_a_json_schema_rides_as_the_response_format() -> None:
    """`json_schema` set (`app.attach_shadow`: a local shadow classifier's own provider): every request asks the
    server to force it — the shape ollama took, qwen3:4b at 1.3 s a verdict (`notes/tools/ollama_speed_probe.py`,
    2026-12-19); a provider without one sends nothing of the sort."""
    rec = Recorder(one_shot(), one_shot())
    p = make(rec, effort="low")
    await p.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=20)
    assert "response_format" not in rec.requests[0]
    p.json_schema, p.utility_effort = VERDICT_SCHEMA, "none"  # the shadow's two switches
    await p.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=20)
    assert rec.requests[1]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "verdict", "schema": VERDICT_SCHEMA, "strict": True},
    }
    assert rec.requests[1]["reasoning_effort"] == "none"  # and no thinking before the forced answer


async def test_a_stream_without_done_is_a_retryable_failure_and_a_frame_error_is_raised() -> None:
    """The stream's end is `[DONE]`: one that closes without it is retryable, never a finished message. A
    server that answers 200 and says its error in a chunk (`{"error": {...}}`) is that error, at once."""
    body = (json.dumps(chunk({"content": "partial"})) + "\n\n").join(["data: ", ""]).encode()  # no [DONE]
    rec = Recorder(httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body))
    with pytest.raises(RetryableProviderError) as exc:
        await drain(make(rec).stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=20))
    assert "[DONE]" in str(exc.value)
    rec2 = Recorder(
        httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"error": {"message": "model not found", "type": "api_error", "code": 404}}\n\n',
        )
    )
    with pytest.raises(ProviderError) as exc2:
        await drain(make(rec2).stream(model="nope", system="s", messages=[user_message("hi")], tools=[], max_tokens=20))
    assert "model not found" in str(exc2.value)


async def test_a_refused_status_is_classified_and_named() -> None:
    rec = Recorder(httpx2.Response(401, json={"error": {"message": "bad key", "type": "invalid_api_key"}}))
    with pytest.raises(ProviderError) as exc:
        await make(rec, api_key="bad").complete(model="m", system="s", messages=[user_message("hi")], max_tokens=20)
    assert not exc.value.retryable and "authentication" in str(exc.value) and "bad key" in str(exc.value)
    rec2 = Recorder(httpx2.Response(500, json={"error": {"message": "down", "type": "server_error"}}))
    with pytest.raises(RetryableProviderError):
        await make(rec2).list_models()


async def test_complete_one_shot_streamed_and_models() -> None:
    """A one-shot answer from `choices[0].message`; with `on_text` the same request streamed, its text reported
    on the way; `GET {base}/models` — `data` rows, one page."""
    rec = Recorder(one_shot("Hi there"))
    message = await make(rec).complete(model="m", system="s", messages=[user_message("hi")], max_tokens=20)
    assert message.text == "Hi there" and message.stop_reason is StopReason.END_TURN and message.usage.input_tokens == 10
    assert rec.requests[0].get("stream") is None and rec.headers[0]["accept"] == "application/json"
    rec2 = Recorder(ok(chunk({"content": "a "}), chunk({"content": "b"}, "stop")))
    seen: list[str] = []
    message2 = await make(rec2).complete(model="m", system="s", messages=[user_message("hi")], max_tokens=20, on_text=seen.append)
    assert message2.text == "a b" and seen == ["a ", "b"]
    rec3 = Recorder(
        httpx2.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "qwen3:4b", "object": "model", "created": 1700000000},
                    {"id": "bge-m3", "object": "model", "created": 1700000001},
                ],
            },
        )
    )
    models = await make(rec3).list_models()
    assert [m.id for m in models] == ["bge-m3", "qwen3:4b"] and models[0].created_at == "1700000001"  # newest first
    assert rec3.headers[0]["accept"] == "application/json"
