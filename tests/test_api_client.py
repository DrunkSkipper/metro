"""metro's own API client against the wire as it was recorded — the real frames z.ai sent (`tests/fixtures/
wire/`, `notes/scratch/wire_record.py`, 2026-12-09), replayed through `httpx2.MockTransport`. The SDK's own
suite (`test_anthropic_provider.py`) is the regression oracle; this is the wire's own: what the recording
showed that hand-written frames had not.

- a thinking block's `signature_delta`: kept, so a resent thinking block is not refused;
- usage split between `message_start` (zeros on z.ai) and `message_delta` (the real counts): merged;
- the endpoint's refusal as it comes (a 400 with `type`/`code`/`message`/`request_id`): classified by
  status and type, the endpoint's message kept, `retry-after` carried;
- the request as sent: bearer or `x-api-key`, `anthropic-version`, and no telemetry;
- the models page in z.ai's camelCase and anthropic's snake_case, both read.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import pytest

from metro.provider import AnthropicProvider, ProviderError, RetryableProviderError, transport
from metro.types import MessageDone, MessageStart, StopReason, TextDelta, ThinkingBlock, ToolUseBlock, user_message

WIRE = Path(__file__).parent / "fixtures" / "wire"


def recorded(name: str) -> dict[str, Any]:
    return json.loads((WIRE / f"{name}.json").read_text())


def sse_bytes(name: str) -> bytes:
    """The recorded frames back as the SSE bytes they were (`event:` / `data:` pairs)."""
    return "".join(f"event: {f['event']}\ndata: {json.dumps(f['data'], ensure_ascii=False)}\n\n" for f in recorded(name)["frames"]).encode()


class Replayer:
    """The transport's stand-in: every request recorded, the answers queued as recorded."""

    def __init__(self, *responses: httpx2.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.responses.pop(0)


def make(replayer: Replayer, **kw: Any) -> AnthropicProvider:
    return AnthropicProvider(
        auth_token="test-token",
        base_url="https://api.z.ai/api/anthropic",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(replayer)),
        **kw,
    )


async def drain(provider: AnthropicProvider, **kw: Any) -> tuple[list[Any], MessageDone]:
    events, done = [], None
    call = {
        "model": "m",
        "system": "s",
        "messages": [user_message("hi")],
        "tools": [],
        "max_tokens": 64,
        **kw,
    }  # a test's own arguments win
    async for ev in provider.stream(**call):
        if isinstance(ev, MessageDone):
            done = ev
        else:
            events.append(ev)
    assert done is not None
    return events, done


def recorded_response(name: str) -> httpx2.Response:
    doc = recorded(name)
    if doc["frames"] and "raw" in doc["frames"][0]:  # a one-shot's JSON, or a refusal
        return httpx2.Response(doc["status"], headers=doc["headers"], text=doc["frames"][0]["raw"])
    return httpx2.Response(doc["status"], headers=doc["headers"], content=sse_bytes(name))


async def test_the_recorded_tool_call_keeps_the_thinking_signature_and_joins_the_input() -> None:
    """z.ai's real frames (`tool.json`): a thinking block closed by a `signature_delta`, a tool call whose
    input came in six `input_json_delta` pieces. The SDK's final message carried the signature into the
    transcript; the assembler must too — else a resent thinking block is refused on the next turn."""
    rp = Replayer(recorded_response("tool"))
    provider = make(rp)
    events, done = await drain(provider)
    assert isinstance(events[0], MessageStart) and events[0].usage.input_tokens == 0  # z.ai: zeros at the start
    kinds = [type(e).__name__ for e in events]
    assert kinds.count("ThinkingDelta") == 16 and kinds.count("ToolInputDelta") == 6 and "ToolUseStart" in kinds
    thinking, use = done.message.content
    assert isinstance(thinking, ThinkingBlock) and thinking.signature and thinking.thinking.startswith("The user wants")
    assert isinstance(use, ToolUseBlock) and use.name == "get_weather" and use.input == {"city": "Paris"}
    assert use.id == "call_e1ce09beba3e431380cd7abb" and done.message.stop_reason is StopReason.TOOL_USE
    assert done.message.usage.input_tokens == 165 and done.message.usage.output_tokens == 28  # merged from `message_delta`
    # and as the next turn resends it: the signature rides along
    rp2 = Replayer(recorded_response("text"))
    await drain(make(rp2), messages=[user_message("Weather?"), done.message, user_message(blocks=[])])
    sent = json.loads(rp2.requests[0].content)["messages"][1]["content"][0]
    assert sent["type"] == "thinking" and sent["signature"] == thinking.signature


async def test_the_recorded_text_stream_and_the_split_usage() -> None:
    events, done = await drain(make(Replayer(recorded_response("text"))))
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == "Hello there, friend!"
    assert done.message.text == "Hello there, friend!" and done.message.stop_reason is StopReason.END_TURN
    assert done.message.usage == done.message.usage.__class__(input_tokens=22, output_tokens=7)


async def test_the_request_is_sent_as_the_endpoint_takes_it_with_no_telemetry() -> None:
    """Bearer by `auth_token`, `x-api-key` by `api_key`; `anthropic-version` from the config; no
    `X-Stainless-*` (the SDK's telemetry, not the API's); the stream's `accept`."""
    for kw, header in (({"auth_token": "tok"}, ("authorization", "Bearer tok")), ({"api_key": "k"}, ("x-api-key", "k"))):
        rp = Replayer(recorded_response("text"))
        provider = AnthropicProvider(
            base_url="https://api.z.ai/api/anthropic", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(rp)), **kw
        )
        await drain(provider)
        headers = rp.requests[0].headers
        assert headers[header[0]] == header[1]
        assert headers["anthropic-version"] == transport.DEFAULT_API_VERSION and headers["accept"] == "text/event-stream"
        assert not any(name.lower().startswith("x-stainless") for name in headers)
        assert json.loads(rp.requests[0].content)["stream"] is True
    req = transport.build_request("GET", "https://x/v1/models", key="k", auth="bearer", api_version="2025-01-01", params={"limit": 3})
    assert req.headers["anthropic-version"] == "2025-01-01" and req.url.params["limit"] == "3"


@pytest.mark.parametrize("name", ["error-model", "error-mid"])
async def test_a_recorded_refusal_is_classified_and_keeps_the_endpoint_s_words(name: str) -> None:
    """A 400 as z.ai sends it: `type`, `code`, `message`, `request_id` — not retryable, the message the
    endpoint's own (the loop's error line and the session's `turn_error` say what it said)."""
    rp = Replayer(recorded_response(name))
    with pytest.raises(ProviderError) as exc:
        await drain(make(rp))
    assert not exc.value.retryable
    body = recorded(name)["frames"][0]["raw"]
    assert json.loads(body)["error"]["message"] in str(exc.value) and str(exc.value).startswith("HTTP 400 invalid request")


async def test_the_classification_is_a_function_of_status_and_type() -> None:
    """By status (529, 503, 429…), else by the error's own type — a mid-stream `event: error` arrives on
    a 200, its type is all there is; a `retry-after` header rides along; what names none of them is fatal."""
    assert (
        transport.classify(529, None) and transport.classify(503, {}) and transport.classify(200, {"error": {"type": "overloaded_error"}})
    )
    assert transport.classify(400, {"error": {"type": "api_error"}}) and not transport.classify(
        400, {"error": {"type": "invalid_request_error"}}
    )
    err = transport.to_provider_error(transport.ApiError(429, {"error": {"type": "rate_limit_error", "message": "slow down"}}, "3"))
    assert err.retryable and err.retry_after == "3" and "slow down" in str(err) and "rate limited" in str(err)
    fatal = transport.to_provider_error(transport.ApiError(401, {"error": {"type": "authentication_error", "message": "bad key"}}))
    assert not fatal.retryable and "authentication" in str(fatal) and "bad key" in str(fatal)
    assert transport.describe_body({"error": {"type": "x"}}) == "x" and transport.describe_body("plain") == "plain"


async def test_a_transport_failure_anywhere_is_retryable() -> None:
    """A dropped connection, a read that timed out — before the first frame and inside the body: named
    by httpx2's class (the SDK's wrapped the request's and left the body's raw, 2026-12-05)."""
    rp = Replayer(httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse_bytes("text")[:120]))
    # the stream ends mid-frame: no message_stop — the connection's end, retryable
    with pytest.raises(ProviderError) as exc:
        await drain(make(rp))
    assert exc.value.retryable and "message_stop" in str(exc.value)

    class StallingBody(httpx2.AsyncByteStream):
        """The message's start, then a stall for good: the read times out raw, inside the body."""

        async def __aiter__(self):
            whole = sse_bytes("text")
            yield whole[: whole.index(b"\n\n") + 2]  # the first frame whole (`message_start`), then the stall
            raise httpx2.ReadTimeout("the body stalled")

    rp2 = Replayer(httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=StallingBody()))
    seen: list[str] = []
    with pytest.raises(RetryableProviderError) as exc2:
        async for ev in make(rp2).stream(model="m", system="s", messages=[user_message("hi")], tools=[], max_tokens=64):
            seen.append(type(ev).__name__)
    assert "ReadTimeout" in str(exc2.value) and seen == ["MessageStart"]  # the first frame came, then the stall


async def test_complete_reads_a_recorded_one_shot_and_the_models_page_in_either_case() -> None:
    """The one-shot's JSON as it came; the models page in z.ai's camelCase (`hasMore`, `lastId`) and in
    anthropic's snake_case, both followed while a page comes back full."""
    msg = await make(Replayer(recorded_response("ping"))).complete(model="m", system="s", messages=[user_message("hi")], max_tokens=16)
    assert msg.text == "ok" and msg.stop_reason is StopReason.END_TURN and msg.usage.input_tokens == 16

    def page(ids: range, **tail: Any) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "data": [{"id": f"m{i}", "display_name": f"Model {i}", "created_at": f"2025-{1 + i % 12:02d}-01T00:00:00Z"} for i in ids],
                **tail,
            },
        )

    models = recorded("models")
    assert models["keys"] == ["data", "firstId", "hasMore", "lastId"]  # what z.ai sends
    rp = Replayer(page(range(100), hasMore=True, lastId="m99"), page(range(100, 103), hasMore=None))
    found = await make(rp).list_models()
    assert len(found) == 103 and rp.requests[1].url.params["after_id"] == "m99"  # the camelCase cursor read
    rp = Replayer(page(range(3), has_more=False, last_id="m2"))
    assert len(await make(rp).list_models()) == 3 and len(rp.requests) == 1  # the snake_case end read


async def test_list_models_refusal_and_a_hang_are_provider_errors() -> None:
    rp = Replayer(httpx2.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "down"}}))
    with pytest.raises(RetryableProviderError) as exc:
        await make(rp).list_models()
    assert "down" in str(exc.value)
    import asyncio

    import metro.provider.base_provider as mod  # the paging and its bound are `BaseProvider`'s since 2026-12-18

    old = mod.LIST_MODELS_TIMEOUT
    mod.LIST_MODELS_TIMEOUT = 0.05

    def hang(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"data": []}, extensions={})  # never reached: the send below sleeps for good

    class Hanging(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            await asyncio.sleep(10)
            return hang(request)

    try:
        provider = AnthropicProvider(auth_token="t", base_url="https://x", http_client=httpx2.AsyncClient(transport=Hanging()))
        with pytest.raises(ProviderError) as exc2:
            await provider.list_models()
        assert not exc2.value.retryable and "no answer" in str(exc2.value)
    finally:
        mod.LIST_MODELS_TIMEOUT = old
