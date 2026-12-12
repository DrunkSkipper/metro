"""AnthropicProvider against recorded SSE served through httpx2.MockTransport — no network, no SDK: the
suite that guarded the SDK-backed provider, unchanged but for the transport's class, is the regression
oracle for metro's own client (2026-12-09)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx2
import pytest

from metro.provider import (
    AnthropicProvider,
    ProviderError,
    RetryableProviderError,
    StreamInterrupted,
    retry_call,
    wrap_stream_error,
)
from metro.provider.anthropic_provider import to_sdk_messages, to_sdk_tools
from metro.types import (
    Message,
    MessageDone,
    MessageStart,
    Role,
    StopReason,
    TextDelta,
    ThinkingBlock,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    Usage,
    user_message,
)

USAGE_IN = {
    "input_tokens": 10,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 0,
    "output_tokens": 1,
}


def sse(*events: tuple[str, dict[str, Any]]) -> bytes:
    return "".join(f"event: {n}\ndata: {json.dumps(d)}\n\n" for n, d in events).encode()


def text_events(text: str = "Hi", stop: str = "end_turn") -> list[tuple[str, dict[str, Any]]]:
    return [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "m",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": USAGE_IN,
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 3},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]


def tool_events(stop: str = "tool_use", partial: str | None = '{"text": "ping"}') -> list[tuple[str, dict[str, Any]]]:
    evs = text_events("", stop="tool_use")[:1]
    evs += [
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "hmm"},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig"},
            },
        ),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "echo", "input": {}},
            },
        ),
    ]
    if partial is not None:
        half = len(partial) // 2
        for piece in (partial[:half], partial[half:]):
            evs.append(
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 1,
                        "delta": {"type": "input_json_delta", "partial_json": piece},
                    },
                )
            )
    evs += [
        ("content_block_stop", {"type": "content_block_stop", "index": 1}),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 7},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return evs


class Recorder:
    def __init__(self, *responses: httpx2.Response) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        return self.responses.pop(0)


def ok(*events: tuple[str, dict[str, Any]]) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*events))


def json_message(text: str = "Hi", stop: str = "end_turn") -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [{"type": "text", "text": text}],
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": {**USAGE_IN, "output_tokens": 3},
        },
    )


def make_provider(recorder: Recorder, **kw: Any) -> AnthropicProvider:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(recorder))
    return AnthropicProvider(api_key="test-key", http_client=client, **kw)


async def test_list_models_reads_the_models_api_in_pages() -> None:
    """`GET {base}/v1/models` — the Models API on the provider's own base — a page of 100, then the
    rest: Z.ai paginates in camelCase (`hasMore`, `lastId`), which the SDK does not read, so the cursor
    is the last id of a full page and a short page ends it. Newest released first."""
    asked: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        asked.append((request.url.path, dict(request.url.params)))
        ids = range(100) if "after_id" not in request.url.params else range(100, 103)
        data = [
            {
                "type": "model",
                "id": f"m{i:03d}",
                "display_name": f"Model {i}",
                "created_at": f"2025-{1 + i % 12:02d}-{1 + i % 28:02d}T00:00:00Z",
            }
            for i in ids
        ]
        return httpx2.Response(200, json={"data": data, "hasMore": True, "firstId": data[0]["id"], "lastId": data[-1]["id"]})

    provider = AnthropicProvider(api_key="test-key", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    models = await provider.list_models()
    assert asked == [("/v1/models", {"limit": "100"}), ("/v1/models", {"limit": "100", "after_id": "m099"})]
    assert len(models) == 103 and (models[0].id, models[0].name) == ("m083", "Model 83")  # the latest release date in the data
    assert all(models[i].created_at >= models[i + 1].created_at for i in range(len(models) - 1))


async def test_list_models_turns_the_endpoint_s_refusal_into_a_provider_error() -> None:
    down = httpx2.MockTransport(lambda request: httpx2.Response(500, json={"error": {"type": "api_error"}}))
    provider = AnthropicProvider(api_key="test-key", http_client=httpx2.AsyncClient(transport=down))
    with pytest.raises(ProviderError):
        await provider.list_models()


async def drain(provider: AnthropicProvider, **kw: Any) -> tuple[list[Any], MessageDone]:
    events = []
    async for ev in provider.stream(
        model="m",
        system=kw.pop("system", "sys"),
        messages=kw.pop("messages", [user_message("hi")]),
        tools=kw.pop("tools", []),
        max_tokens=64,
    ):
        events.append(ev)
    done = events[-1]
    assert isinstance(done, MessageDone)
    return events[:-1], done


async def test_text_stream_assembles_message_and_usage() -> None:
    rec = Recorder(ok(*text_events("Hi there")))
    provider = make_provider(rec)
    events, done = await drain(provider)
    assert isinstance(events[0], MessageStart)
    deltas = [e for e in events if isinstance(e, TextDelta)]
    assert "".join(d.text for d in deltas) == "Hi there"
    msg = done.message
    assert msg.role is Role.ASSISTANT and msg.text == "Hi there"
    assert msg.stop_reason is StopReason.END_TURN
    assert msg.usage == Usage(input_tokens=10, output_tokens=3)


async def test_thinking_signature_and_tool_input_streaming() -> None:
    rec = Recorder(ok(*tool_events()))
    provider = make_provider(rec)
    events, done = await drain(provider, tools=[ToolSpec("echo", "Echo", {"type": "object"})])
    kinds = [type(e).__name__ for e in events]
    assert "ThinkingDelta" in kinds and "ToolUseStart" in kinds and "ToolInputDelta" in kinds
    thinking, use = done.message.content
    assert isinstance(thinking, ThinkingBlock) and thinking.thinking == "hmm" and thinking.signature == "sig"
    assert isinstance(use, ToolUseBlock) and use.name == "echo" and use.input == {"text": "ping"}
    assert done.message.stop_reason is StopReason.TOOL_USE
    # request shape: cache_control on the system block, tools sorted by name
    req = rec.requests[0]
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert [t["name"] for t in req["tools"]] == ["echo"]
    assert req["max_tokens"] == 64


async def test_replay_preserves_thinking_and_tool_result_shape() -> None:
    rec = Recorder(ok(*text_events("done")))
    provider = make_provider(rec)
    last = ToolResultBlock("toolu_9", "bad", is_error=True)
    history = [
        user_message("ping"),
        Message(
            role=Role.ASSISTANT,
            content=[
                ThinkingBlock("hmm", "sig"),
                ToolUseBlock("toolu_1", "echo", {"text": "ping"}),
            ],
        ),
        user_message(blocks=[ToolResultBlock("toolu_1", "pong"), last]),
    ]
    await drain(provider, messages=history)
    msgs = rec.requests[0]["messages"]
    assert msgs[1]["content"][0] == {"type": "thinking", "thinking": "hmm", "signature": "sig"}
    assert msgs[2]["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "toolu_1",
        "content": "pong",
    }
    assert msgs[2]["content"][1]["is_error"] is True
    # the last block of the last message carries the cache marker; stored messages stay clean
    assert msgs[2]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert history[2].content[-1] is last  # stored messages are never annotated


def test_to_sdk_tools_sorted_and_cache_off() -> None:
    specs = [ToolSpec("b", "B", {}), ToolSpec("a", "A", {})]
    assert [t["name"] for t in to_sdk_tools(specs)] == ["a", "b"]
    msgs = to_sdk_messages([user_message("x")], cache_last=False)
    assert "cache_control" not in msgs[0]["content"][0]


async def test_max_tokens_mid_tool_input_is_parsed_but_flagged() -> None:
    rec = Recorder(ok(*tool_events(stop="max_tokens", partial='{"text": "pi')))
    provider = make_provider(rec)
    _, done = await drain(provider)
    assert done.message.stop_reason is StopReason.MAX_TOKENS
    assert isinstance(done.message.content[-1], ToolUseBlock)


async def _no_sleep(_delay: float) -> None:
    return None


async def test_retryable_status_then_success() -> None:
    rec = Recorder(
        httpx2.Response(
            529,
            json={"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        ),
        json_message(),
    )
    provider = make_provider(rec)
    seen: list[tuple[int, float, str]] = []
    msg = await retry_call(
        lambda: provider.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=16),
        on_retry=lambda a, d, r: seen.append((a, d, r)),
        sleep=_no_sleep,
    )
    assert msg.text == "Hi" and len(rec.requests) == 2
    assert seen and seen[0][0] == 1 and "overloaded" in seen[0][2].lower()


async def test_non_retryable_400_fails_fast() -> None:
    rec = Recorder(
        httpx2.Response(
            400,
            json={"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}},
        )
    )
    provider = make_provider(rec)
    with pytest.raises(ProviderError) as exc:
        await provider.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=16)
    assert not exc.value.retryable and len(rec.requests) == 1


async def test_mid_stream_error_event_raises_retryable() -> None:
    overloaded = (
        "error",
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    )
    evs = [*text_events("")[:2], overloaded]
    provider = make_provider(Recorder(ok(*evs)))
    with pytest.raises(ProviderError) as exc:
        await drain(provider)
    assert exc.value.retryable


class _StallingBody(httpx2.AsyncByteStream):
    """A stream that delivers the message's start and then stalls for good — a machine waking from
    sleep under a request: the read times out raw, inside the body."""

    async def __aiter__(self):
        yield sse(*text_events("")[:1])
        raise httpx2.ReadTimeout("")


async def test_a_raw_read_timeout_inside_the_stream_body_is_retryable() -> None:
    """The SDK wraps the timeouts of the request it makes; the ones inside the body it does not:
    `ReadTimeout: ` reached the loop raw — not a `ProviderError`, never retried, and the whole turn
    ended (46 requests in, after a sleep; the 2026-12-04 sub-agents too). Mapped like a connect
    timeout: retryable while nothing was shown, `StreamInterrupted` after — the loop's rule."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=_StallingBody())

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        provider = AnthropicProvider(api_key="x", cache_control=False, http_client=client)
        seen = []
        with pytest.raises(ProviderError) as exc:
            async for ev in provider.stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=16):
                seen.append(type(ev).__name__)
    assert seen == ["MessageStart"]
    assert exc.value.retryable and "ReadTimeout" in str(exc.value)
    assert isinstance(wrap_stream_error(exc.value, True), StreamInterrupted)


class _EndlessBody(httpx2.AsyncByteStream):
    """A response that keeps starting tool calls and never ends: a burst as the endpoint streams it."""

    def __init__(self) -> None:
        self.started = 0
        self.closed = False

    async def __aiter__(self):
        yield sse(*text_events("")[:1])
        for i in range(10_000):
            self.started += 1
            yield sse(
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": i,
                        "content_block": {"type": "tool_use", "id": f"toolu_{i}", "name": "Read", "input": {}},
                    },
                )
            )

    async def aclose(self) -> None:
        self.closed = True


async def test_a_stream_closed_early_closes_its_response() -> None:
    """The loop cuts a burst as it starts (`AgentLoop._stream`: 1,134 calls streamed for 8 minutes before the
    cap could act, 2026-12-10) and closes the stream there. The response under it closes with it — its
    connection is what keeps the endpoint generating — and not when the collector comes for the generator."""
    body = _EndlessBody()

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        provider = AnthropicProvider(api_key="x", cache_control=False, http_client=client)
        stream = provider.stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=16)
        seen: list[str] = []
        async for ev in stream:
            seen.append(type(ev).__name__)
            if len(seen) == 3:
                break
        await stream.aclose()
    assert seen == ["MessageStart", "ToolUseStart", "ToolUseStart"] and body.started == 2
    assert body.closed


async def test_a_cut_tool_input_is_kept_bounded() -> None:
    """A response cut inside a call's JSON keeps its partial input under `_raw` — bounded to its head and tail
    (2026-12-11: one runaway `Update` left 32.5M chars of whitespace in a session file of 40 MB)."""
    from metro.types import RAW_KEEP

    head = '{"content": "' + "x" * 500
    spaces = " " * 10_000
    start = {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Write", "input": {}},
    }
    pieces = [head, spaces[:6000], spaces[6000:]]
    deltas = [
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": p}})
        for p in pieces
    ]
    evs = [text_events("", stop="max_tokens")[0], ("content_block_start", start), *deltas, *text_events("", stop="max_tokens")[4:]]
    provider = make_provider(Recorder(ok(*evs)))
    final = None
    async for ev in provider.stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=16):
        if isinstance(ev, MessageDone):
            final = ev.message
    assert final is not None and final.stop_reason is StopReason.MAX_TOKENS
    (call,) = final.tool_uses()
    raw = call.input["_raw"]
    omitted = len(head) + len(spaces) - 2 * RAW_KEEP
    assert call.input.keys() == {"_raw"} and len(raw) == 2 * RAW_KEEP + len(f"\n… [{omitted} chars omitted …]\n")
    assert raw.startswith(head) and f"[{omitted} chars omitted" in raw and raw.endswith(" " * RAW_KEEP)


async def test_complete_non_stream() -> None:
    rec = Recorder(json_message("Hi"))
    provider = make_provider(rec)
    msg = await provider.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=16)
    assert msg.text == "Hi" and msg.stop_reason is StopReason.END_TURN
    assert rec.requests[0]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


async def test_debug_leaves_one_line_a_request_its_shape_and_its_usage_never_its_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--debug` (`wire_log`, `provider/debug.py`): each request leaves one JSON line — what it weighed, how long
    it took, what it used — and never a body: neither the prompt's nor the message's words are in the file. A
    refusal is one line too, the endpoint's words through the redactor; a stream the caller leaves early is
    `cut`; the models list says how many it found. With no log nothing is written and nothing changes."""
    from dataclasses import replace

    from metro.app import build_provider
    from metro.config import Config
    from metro.provider.debug import WireLog
    from metro.redact import Redactor

    secret = "sk-" + "k" * 40
    path = tmp_path / "logs" / "wire.log"

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1/models":
            return httpx2.Response(200, json={"data": [{"id": "m"}], "hasMore": False})
        body = json.loads(request.content)
        if body["model"] == "down":
            return httpx2.Response(500, json={"error": {"type": "api_error", "message": f"refused for {secret}"}})
        return ok(*text_events("Hi")) if body.get("stream") else json_message("Hi")

    log = WireLog(path=path, redact=Redactor(((secret, "zai key"),)))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    provider = AnthropicProvider(api_key=secret, cache_control=False, http_client=client, wire_log=log)
    tools = [ToolSpec("echo", "e", {})]
    async for _ in provider.stream(model="m", system="SYSTEM WORDS", messages=[user_message("MESSAGE WORDS")], tools=tools, max_tokens=16):
        pass
    await provider.complete(model="m", system="s", messages=[user_message("hi")], max_tokens=16)
    with pytest.raises(RetryableProviderError):
        await provider.complete(model="down", system="s", messages=[user_message("hi")], max_tokens=16)
    await provider.list_models()
    body = _EndlessBody()
    cutting = AnthropicProvider(
        api_key="x",
        cache_control=False,
        http_client=httpx2.AsyncClient(
            transport=httpx2.MockTransport(lambda r: httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=body))
        ),
        wire_log=log,
    )
    stream = cutting.stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=16)
    async for _ in stream:
        break
    await stream.aclose()

    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["kind"] for line in lines] == ["stream", "complete", "complete", "models", "stream"]
    first = lines[0]
    assert (first["messages"], first["system_chars"], first["tools"], first["model"], first["stop_reason"]) == (1, 12, 1, "m", "end_turn")
    assert first["message_chars"] > 20 and first["tool_chars"] > 10 and first["max_tokens"] == 16 and first["effort"] == "medium"
    assert (
        first["usage"]["input_tokens"] == 10 and first["usage"]["output_tokens"] == 3 and first["ms"] >= 0 and first["pid"] == os.getpid()
    )
    assert lines[2]["error"].startswith("RetryableProviderError: HTTP 500 server error: refused for [redacted: zai key]")
    assert lines[3]["models"] == 1 and "usage" not in lines[3] and "error" not in lines[3] and "cut" not in lines[3]
    assert lines[4]["cut"] is True and "usage" not in lines[4] and "error" not in lines[4]
    text = path.read_text()
    assert "SYSTEM WORDS" not in text and "MESSAGE WORDS" not in text and secret not in text  # no body, no secret

    plain = AnthropicProvider(
        api_key="x", cache_control=False, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: json_message()))
    )
    assert plain.wire_log is None and (await plain.complete(model="m", system="s", messages=[], max_tokens=16)).text == "Hi"
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    assert build_provider(Config()).wire_log is None  # off unless asked
    opened = build_provider(replace(Config(), debug=True)).wire_log
    assert opened is not None and opened.path == tmp_path / "metro" / "logs" / "wire.log"


def test_stream_error_wraps_after_deltas() -> None:
    e = RetryableProviderError("x")
    assert isinstance(wrap_stream_error(e, True), StreamInterrupted)
    assert wrap_stream_error(e, False) is e


def test_effort_is_sent_as_output_config_per_request() -> None:
    """Streamed turns carry the configured effort; utility complete() calls stay at low; an
    empty effort omits output_config (the server default)."""
    from metro.provider.anthropic_provider import AnthropicProvider

    p = AnthropicProvider(api_key="x", effort="xhigh")
    kw = dict(model="m", system="s", messages=[], tools=[], max_tokens=10)
    assert p._params(**kw)["output_config"] == {"effort": "xhigh"}
    assert p._params(**kw, effort="low")["output_config"] == {"effort": "low"}
    p.effort = ""  # the REPL may switch live: read per request
    assert "output_config" not in p._params(**kw)
    p.utility_effort = "low"
    assert p.utility_effort == "low"
