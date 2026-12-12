"""The Messages API client: Anthropic's wire format over `httpx2`, with no SDK — works against real Anthropic
and against Z.ai's Anthropic-compatible endpoint (base URL + bearer auth).

Three operations (`Provider`, `base.py`): a streamed message (`stream`: the SSE frames as metro's events,
the final message assembled from them), a one-shot (`complete`), and the models list (`GET {base}/v1/models`).
The frames are `httpx2.EventSource`'s; the request and the failure classification are `transport.py`'s.
With `--debug` (`wire_log`, `debug.py`) each request leaves one line: its shape, its time, its usage — never a body.

What the assembler carries that the frames only imply (the wire recorded raw, `tests/fixtures/wire/`,
2026-12-09):
- a thinking block's **signature arrives in a `signature_delta`** after its text — kept, or a resent
  thinking block is refused;
- **usage is split**: `message_start` may report zeros (z.ai does) and `message_delta` the real counts —
  merged at the end;
- a **tool call's input** comes in `input_json_delta` pieces; a cut one (`max_tokens`) is a partial value,
  kept as such, bounded (`ToolUseBlock.input = {"_raw": …}`, `types.cut_input`);
- the endpoint's **own tool blocks** (`mcp_tool_use`, `mcp_tool_result`, `server_tool_use`) are `RawBlock`s,
  answered by nobody here;
- a **stream that ends without a `message_stop`** is a failure, never a finished message.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

import httpx2

from metro.provider import debug, transport
from metro.provider.base import Provider, ProviderError, RetryableProviderError
from metro.types import (
    Message,
    MessageDone,
    MessageStart,
    ModelInfo,
    ProviderEvent,
    Role,
    StopReason,
    TextDelta,
    ThinkingDelta,
    ToolInputDelta,
    ToolSpec,
    ToolUseStart,
    Usage,
    block_from_dict,
    block_to_dict,
    cut_input,
)

# the endpoint's own tools (ProviderConfig.server_tools): run server-side, their blocks in the answer
SERVER_TOOLS = {
    "web_fetch": {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 5},
    "web_search": {"type": "web_search_20250305", "name": "web_search", "max_uses": 5},
}
LIST_MODELS_PAGE = 100
LIST_MODELS_TIMEOUT = 10.0


def describe(e: BaseException) -> str:
    return f"{type(e).__name__}: {getattr(e, 'message', None) or str(e) or 'the endpoint went silent'}"


def usage_of(u: Any) -> Usage:
    """A usage object off the wire: the keys present are the keys counted (an absent one is zero)."""
    u = u if isinstance(u, dict) else {}
    return Usage(
        input_tokens=int(u.get("input_tokens") or 0),
        output_tokens=int(u.get("output_tokens") or 0),
        cache_read_input_tokens=int(u.get("cache_read_input_tokens") or 0),
        cache_creation_input_tokens=int(u.get("cache_creation_input_tokens") or 0),
    )


def _merge_usage(start: Usage, end: Usage) -> Usage:
    """The end's counts, where it has them; the start's otherwise (z.ai: zeros at the start, the real counts
    in `message_delta`; anthropic: input at the start, output at the end)."""
    return Usage(
        input_tokens=end.input_tokens or start.input_tokens,
        output_tokens=end.output_tokens or start.output_tokens,
        cache_read_input_tokens=end.cache_read_input_tokens or start.cache_read_input_tokens,
        cache_creation_input_tokens=end.cache_creation_input_tokens or start.cache_creation_input_tokens,
    )


def message_from_wire(m: dict[str, Any]) -> Message:
    """A message object off the wire (a one-shot's, a stream's `message_start`): metro's `Message`."""
    return Message(
        role=Role.ASSISTANT,
        content=[block_from_dict(b) for b in (m.get("content") or [])],
        stop_reason=StopReason.parse(m.get("stop_reason")),
        usage=usage_of(m.get("usage")),
    )


def to_sdk_messages(messages: Sequence[Message], *, cache_last: bool) -> list[dict[str, Any]]:
    """Metro's messages as the API takes them (`to_sdk` is the name the tests and `test_images` know: the
    API's shape, which was the SDK's). The cache marker on the last block of the last message, on a copy:
    a stored message is never annotated."""
    out: list[dict[str, Any]] = []
    for m in messages:
        blocks = [copy.deepcopy(block_to_dict(b)) for b in m.content]
        out.append({"role": m.role.value, "content": blocks})
    if cache_last and out and out[-1]["content"]:
        out[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return out


def to_sdk_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    # sorted by name: deterministic order keeps the cached prefix (tools render before system)
    return [{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in sorted(tools, key=lambda t: t.name)]


class _Assembler:
    """The stream's state, frame by frame: the blocks as they grow, the usage as it is reported, the stop
    reason when it comes. `feed` returns metro's events for a frame; `message` is the finished message."""

    def __init__(self) -> None:
        self.blocks: list[dict[str, Any]] = []
        self.usage = Usage()
        self.stop: str | None = None
        self.stopped = False

    def _block(self, index: int) -> dict[str, Any]:
        while len(self.blocks) <= index:
            self.blocks.append({"type": "text", "text": ""})
        return self.blocks[index]

    def feed(self, ev: dict[str, Any]) -> list[ProviderEvent]:
        """One frame's events (0, 1 or 2). A malformed frame is ignored: the stream's end is the check."""
        kind = ev.get("type")
        out: list[ProviderEvent] = []
        if kind == "message_start":
            self.usage = usage_of((ev.get("message") or {}).get("usage"))
            out.append(MessageStart(self.usage))
        elif kind == "content_block_start":
            cb = ev.get("content_block") or {}
            index = int(ev.get("index") or 0)
            while len(self.blocks) <= index:
                self.blocks.append({"type": "text", "text": ""})
            self.blocks[index] = dict(cb)
            if cb.get("type") == "tool_use":
                out.append(ToolUseStart(str(cb.get("id") or ""), str(cb.get("name") or "")))
        elif kind == "content_block_delta":
            d = ev.get("delta") or {}
            index = int(ev.get("index") or 0)
            b = self._block(index)
            t = d.get("type")
            if t == "text_delta":
                b["text"] = b.get("text", "") + (d.get("text") or "")
                out.append(TextDelta(str(d.get("text") or "")))
            elif t == "thinking_delta":
                b["thinking"] = b.get("thinking", "") + (d.get("thinking") or "")
                out.append(ThinkingDelta(str(d.get("thinking") or "")))
            elif t == "signature_delta":
                b["signature"] = b.get("signature", "") + (d.get("signature") or "")  # kept: resent thinking must carry it
            elif t == "input_json_delta":
                b["_json"] = b.get("_json", "") + (d.get("partial_json") or "")
                out.append(ToolInputDelta(str(b.get("id") or ""), str(d.get("partial_json") or "")))
        elif kind == "message_delta":
            d = ev.get("delta") or {}
            if d.get("stop_reason") is not None:
                self.stop = str(d["stop_reason"])
            if ev.get("usage") is not None:
                self.usage = _merge_usage(self.usage, usage_of(ev["usage"]))
        elif kind == "message_stop":
            self.stopped = True
        elif kind == "error":
            raise transport.ApiError(200, ev)
        return out

    def message(self) -> Message:
        """The finished message: each block as it grew, a tool call's input its pieces joined and parsed —
        a cut one (`max_tokens` mid-JSON) is the joined text under `_raw`, bounded (`types.cut_input`), as
        `block_from_dict` keeps a value that is not an object."""
        blocks = []
        for b in self.blocks:
            out = {k: v for k, v in b.items() if not k.startswith("_")}
            if out.get("type") == "tool_use":
                joined = b.get("_json", "")
                if joined:
                    out["input"] = cut_input(joined)
            blocks.append(out)
        return Message(
            role=Role.ASSISTANT,
            content=[block_from_dict(b) for b in blocks],
            stop_reason=StopReason.parse(self.stop),
            usage=self.usage,
        )


class AnthropicProvider:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        auth_token: str | None = None,
        base_url: str | None = None,
        cache_control: bool = True,
        thinking: dict[str, Any] | None = None,
        effort: str = "medium",
        http_client: Any = None,
        timeout: Any = None,
        server_tools: tuple[str, ...] = (),
        api_version: str = transport.DEFAULT_API_VERSION,
        wire_log: debug.WireLog | None = None,
    ) -> None:
        self.base_url = (base_url or transport.ANTHROPIC_BASE).rstrip("/")
        self.key = auth_token or api_key or ""
        self.auth = "bearer" if auth_token else "api_key"
        self.api_version = api_version
        self.cache_control = cache_control
        self.thinking = thinking
        self.effort = effort  # output_config.effort; read per request so the REPL can change it live
        self.utility_effort = "low"  # complete(): the classifier and compaction summaries
        self.server_tools = tuple(server_tools)  # the endpoint's own: declared, never run here
        self.timeout = timeout or httpx2.Timeout(600.0, connect=10.0, read=180.0, write=30.0)
        self._client: httpx2.AsyncClient = http_client or httpx2.AsyncClient(timeout=self.timeout)
        self._own_client = http_client is None
        self.wire_log = wire_log  # `--debug`: one line per request (`debug.py`); None writes nothing

    async def close(self) -> None:
        if self._own_client:
            await self._client.aclose()

    @property
    def client(self) -> httpx2.AsyncClient:
        return self._client

    def _params(
        self,
        *,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
        max_tokens: int,
        effort: str | None = None,
    ) -> dict[str, Any]:
        system_block: dict[str, Any] = {"type": "text", "text": system}
        if self.cache_control:
            system_block["cache_control"] = {"type": "ephemeral"}
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [system_block],
            "messages": to_sdk_messages(messages, cache_last=self.cache_control),
        }
        sdk_tools = to_sdk_tools(tools)
        for name in self.server_tools:
            sdk_tools.append(SERVER_TOOLS[name])
        if sdk_tools:
            params["tools"] = sdk_tools
        if self.thinking:
            params["thinking"] = self.thinking
        # GA on the Messages API (Z.ai's endpoint takes it too, doctor 2026-11-29): the effort
        # knob, with adaptive thinking deciding when to think. Omitted = the server's default.
        level = self.effort if effort is None else effort
        if level:
            params["output_config"] = {"effort": level}
        return params

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    async def _frames(self, params: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """The stream's frames, one by one, each parsed. The response is closed when the loop ends."""
        req = transport.build_request(
            "POST",
            self._url("/v1/messages"),
            key=self.key,
            auth=self.auth,
            api_version=self.api_version,
            json_body=params,
            accept="text/event-stream",
        )
        resp = await transport.send(self._client, req)
        source = httpx2.EventSource(resp)
        try:
            async for sse in source:
                if sse.event == "error" or (sse.event in ("message", "") and sse.data.lstrip().startswith('{"type":"error"')):
                    raise transport.ApiError(200, json.loads(sse.data))
                if sse.event in ("ping", "message") and not sse.data.strip().startswith("{"):
                    continue
                try:
                    yield json.loads(sse.data) if sse.data else {}
                except ValueError:
                    continue  # a frame metro cannot read: the stream's end is the check, not one frame
        finally:
            await resp.aclose()

    async def stream(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> AsyncIterator[ProviderEvent]:
        params = {**self._params(model=model, system=system, messages=messages, tools=tools, max_tokens=max_tokens), "stream": True}
        asm = _Assembler()
        rec = debug.follow(self.wire_log, "stream", params)  # `--debug`: one line when the stream ends, is cut or fails
        failure: BaseException | None = None
        try:
            async with contextlib.aclosing(self._frames(params)) as frames:
                # closed here when the loop leaves early (a degenerate loop, a burst cut), not when the collector
                # comes for the generator: the response's connection is what keeps the endpoint generating
                async for frame in frames:
                    for ev in asm.feed(frame):
                        yield ev
            if not asm.stopped:
                raise RetryableProviderError("stream closed without a message_stop")
            message = asm.message()
            if rec is not None:
                rec.close(message)
            yield MessageDone(message)
        except transport.ApiError as e:
            failure = err = transport.to_provider_error(e)  # as the caller sees it
            raise err from e
        except httpx2.HTTPError as e:  # a transport that dropped, a read that timed out, SSEError: all retryable
            failure = err = RetryableProviderError(describe(e))
            raise err from e
        finally:
            if rec is not None:
                rec.close(error=failure)  # already closed on success: an error, or `cut` where the caller left

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        max_tokens: int,
        tools: list[ToolSpec] | None = None,
        on_text: Callable[[str], None] | None = None,
    ) -> Message:
        """One answer, no tools, at `utility_effort`. With `on_text` the same request is streamed and every
        text delta reported on the way (a compaction's `% complete`); the answer is the same message."""
        params = self._params(
            model=model, system=system, messages=messages, tools=tools or [], max_tokens=max_tokens, effort=self.utility_effort
        )
        rec = debug.follow(self.wire_log, "complete", params)
        failure: BaseException | None = None
        try:
            if on_text is None:
                req = transport.build_request(
                    "POST", self._url("/v1/messages"), key=self.key, auth=self.auth, api_version=self.api_version, json_body=params
                )
                resp = await transport.send(self._client, req)
                try:
                    message = message_from_wire(json.loads(await resp.aread()))
                finally:
                    await resp.aclose()
            else:
                asm = _Assembler()
                async with contextlib.aclosing(self._frames({**params, "stream": True})) as frames:
                    async for frame in frames:
                        for ev in asm.feed(frame):
                            if isinstance(ev, TextDelta):
                                on_text(ev.text)
                if not asm.stopped:
                    raise RetryableProviderError("stream closed without a message_stop")
                message = asm.message()
            if rec is not None:
                rec.close(message)
            return message
        except transport.ApiError as e:
            failure = err = transport.to_provider_error(e)
            raise err from e
        except httpx2.HTTPError as e:
            failure = err = RetryableProviderError(describe(e))
            raise err from e
        except ValueError as e:
            failure = err = RetryableProviderError(f"unreadable answer: {e}")
            raise err from e
        finally:
            if rec is not None:
                rec.close(error=failure)

    async def list_models(self) -> list[ModelInfo]:
        """The endpoint's models: `GET {base_url}/v1/models` — the Models API, which z.ai serves on its
        Anthropic-compatible base. Pages followed while one comes back full (the cursor its last id: z.ai
        paginates in camelCase, `hasMore`/`lastId`, anthropic in snake_case — both read). Newest first."""
        found: dict[str, ModelInfo] = {}
        after: str | None = None
        rec = debug.follow(self.wire_log, "models", {})
        failure: BaseException | None = None
        try:
            while True:
                params: dict[str, Any] = {"limit": LIST_MODELS_PAGE}
                if after:
                    params["after_id"] = after
                req = transport.build_request(
                    "GET", self._url("/v1/models"), key=self.key, auth=self.auth, api_version=self.api_version, params=params
                )
                resp = await asyncio.wait_for(transport.send(self._client, req), LIST_MODELS_TIMEOUT)
                try:
                    doc = json.loads(await resp.aread())
                finally:
                    await resp.aclose()
                rows = doc.get("data") or []
                for m in rows:
                    found[m["id"]] = ModelInfo(
                        id=str(m.get("id") or ""),
                        name=str(m.get("display_name") or ""),
                        created_at=str(m.get("created_at") or ""),
                    )
                has_more = doc.get("has_more", doc.get("hasMore"))
                last = str(doc.get("last_id") or doc.get("lastId") or (rows[-1].get("id") if rows else "") or "")
                if has_more is False or not last or len(rows) < LIST_MODELS_PAGE or last == after:
                    break
                after = last
        except TimeoutError:
            failure = err = ProviderError(f"model list: no answer in {LIST_MODELS_TIMEOUT:.0f}s")
            raise err from None
        except transport.ApiError as e:
            failure = err = transport.to_provider_error(e)
            raise err from e
        except httpx2.HTTPError as e:
            failure = err = RetryableProviderError(describe(e))
            raise err from e
        finally:
            if rec is not None:
                rec.close(models=len(found), error=failure)
        return sorted(found.values(), key=lambda m: (m.created_at, m.id), reverse=True)


__all__ = [
    "AnthropicProvider",
    "Provider",
    "ProviderError",
    "RetryableProviderError",
    "message_from_wire",
    "to_sdk_messages",
    "to_sdk_tools",
    "usage_of",
]
