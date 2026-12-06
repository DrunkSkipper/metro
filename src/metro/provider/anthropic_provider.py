"""Anthropic Messages API provider: SDK streaming, dataclass<->SDK conversion, cache_control.

Works against real Anthropic and against Z.ai's Anthropic-compatible endpoint (base_url +
Bearer auth). The SDK has no typed error events in 2.x: mid-stream `event: error` raises from
the iterator, which `map_sdk_error` turns into metro's retryable / fatal classes.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

import anthropic
import httpx2
from anthropic import AsyncAnthropic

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
)

RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
RETRYABLE_ERROR_TYPES = {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}
# the endpoint's own tools (ProviderConfig.server_tools): run server-side, their blocks in the answer
SERVER_TOOLS = {
    "web_fetch": {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 5},
    "web_search": {"type": "web_search_20250305", "name": "web_search", "max_uses": 5},
}


def describe(e: BaseException) -> str:
    # SDK messages already embed the response body; keep the type for the UI/log
    msg = getattr(e, "message", None) or str(e) or "the endpoint went silent"
    return f"{type(e).__name__}: {msg}"


def map_sdk_error(e: BaseException) -> BaseException:
    if isinstance(e, anthropic.RateLimitError | anthropic.InternalServerError | anthropic.APIConnectionError):
        return RetryableProviderError(describe(e))
    # a timeout inside the stream body is httpx2's own: the SDK wraps the request's, not the
    # iterator's. Raw it was never a ProviderError — never retried, and the turn ended
    # (`ReadTimeout: ` after a sleep under a turn of 46 requests, 2026-12-05; the 12-04 sub-agents)
    if isinstance(e, httpx2.TimeoutException):
        return RetryableProviderError(describe(e))
    if isinstance(e, anthropic.APIStatusError):
        body = getattr(e, "body", None)
        etype = body.get("error", {}).get("type") if isinstance(body, dict) else None
        # mid-stream `event: error` arrives on a 200 response: classify by the error type instead
        retryable = e.status_code in RETRYABLE_STATUS or etype in RETRYABLE_ERROR_TYPES
        cls = RetryableProviderError if retryable else ProviderError
        err = cls(describe(e))
        err.retry_after = e.response.headers.get("retry-after") if e.response is not None else None
        return err
    return e


def usage_from_sdk(u: Any) -> Usage:
    return Usage(
        input_tokens=int(getattr(u, "input_tokens", 0) or 0),
        output_tokens=int(getattr(u, "output_tokens", 0) or 0),
        cache_read_input_tokens=int(getattr(u, "cache_read_input_tokens", 0) or 0),
        cache_creation_input_tokens=int(getattr(u, "cache_creation_input_tokens", 0) or 0),
    )


def as_dict(obj: Any) -> dict[str, Any]:
    if hasattr(obj, "model_dump"):
        d = obj.model_dump()
    elif hasattr(obj, "to_dict"):
        d = obj.to_dict()
    else:
        d = dict(obj)
    return {k: v for k, v in d.items() if v is not None}


def message_from_sdk(m: Any) -> Message:
    blocks = [block_from_dict(as_dict(b)) for b in m.content]
    return Message(
        role=Role.ASSISTANT,
        content=blocks,
        stop_reason=StopReason.parse(m.stop_reason),
        usage=usage_from_sdk(m.usage),
    )


def to_sdk_messages(messages: Sequence[Message], *, cache_last: bool) -> list[dict[str, Any]]:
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


LIST_MODELS_PAGE = 100
LIST_MODELS_TIMEOUT = 10.0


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
    ) -> None:
        self._client = AsyncAnthropic(
            api_key=api_key,
            auth_token=auth_token,
            base_url=base_url or None,
            timeout=timeout or anthropic.Timeout(600.0, connect=10.0, read=180.0, write=30.0),
            max_retries=0,
            http_client=http_client,
        )
        self.cache_control = cache_control
        self.thinking = thinking
        self.effort = effort  # output_config.effort; read per request so the REPL can change it live
        self.utility_effort = "low"  # complete(): the classifier and compaction summaries
        self.server_tools = tuple(server_tools)  # the endpoint's own: declared, never run here

    async def close(self) -> None:
        await self._client.close()

    @property
    def client(self) -> AsyncAnthropic:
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

    async def stream(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> AsyncIterator[ProviderEvent]:
        params = self._params(model=model, system=system, messages=messages, tools=tools, max_tokens=max_tokens)
        final = None
        try:
            async with self._client.messages.stream(**params) as s:
                current_tool_id = ""
                # parsed events use the plain SSE names, not the raw_* wire union
                async for ev in s:
                    t = ev.type
                    if t == "message_start":
                        yield MessageStart(usage_from_sdk(ev.message.usage))
                    elif t == "content_block_start":
                        cb = ev.content_block
                        if getattr(cb, "type", "") == "tool_use":
                            current_tool_id = cb.id
                            yield ToolUseStart(cb.id, cb.name)
                    elif t == "content_block_delta":
                        d = ev.delta
                        if d.type == "text_delta":
                            yield TextDelta(d.text)
                        elif d.type == "thinking_delta":
                            yield ThinkingDelta(d.thinking)
                        elif d.type == "input_json_delta":
                            yield ToolInputDelta(current_tool_id, d.partial_json)
                    elif t == "error":
                        raise RetryableProviderError(str(getattr(ev, "error", ev)))
                final = await s.get_final_message()
        except Exception as e:
            raise map_sdk_error(e) from e
        if final is None or final.stop_reason is None:
            raise RetryableProviderError("stream closed without a stop_reason")
        yield MessageDone(message_from_sdk(final))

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
        """One answer, no tools, at `utility_effort`. With `on_text` the same request is streamed
        and every text delta reported on the way (a compaction's `% complete`); the answer is the
        same message either way."""
        params = self._params(
            model=model,
            system=system,
            messages=messages,
            tools=tools or [],
            max_tokens=max_tokens,
            effort=self.utility_effort,  # short utility answers: no deep reasoning
        )
        params.pop("stream", None)
        try:
            if on_text is None:
                msg = await self._client.messages.create(**params)
            else:
                async with self._client.messages.stream(**params) as s:
                    async for ev in s:
                        if ev.type == "content_block_delta" and ev.delta.type == "text_delta":
                            on_text(ev.delta.text)
                    msg = await s.get_final_message()
        except Exception as e:
            raise map_sdk_error(e) from e
        return message_from_sdk(msg)

    async def list_models(self) -> list[ModelInfo]:
        """The endpoint's models — the Models API, `GET {base_url}/v1/models`, which is what the SDK's
        `models.list()` calls: Z.ai serves it on its Anthropic-compatible base (probed 2026-12-06:
        thirteen ids, Bearer, the same client). Newest released first. Pages are followed while one
        comes back full, the cursor its last id: Z.ai paginates in camelCase (`hasMore`, `lastId`),
        which the SDK does not read, so `has_more` and `last_id` are None there."""
        found: dict[str, ModelInfo] = {}
        after: str | None = None
        try:
            while True:
                page = await asyncio.wait_for(
                    self._client.models.list(limit=LIST_MODELS_PAGE, **({"after_id": after} if after else {})),
                    timeout=LIST_MODELS_TIMEOUT,
                )
                for m in page.data:
                    found[m.id] = ModelInfo(
                        id=m.id,
                        name=str(getattr(m, "display_name", "") or ""),
                        created_at=str(getattr(m, "created_at", "") or ""),
                    )
                last = page.data[-1].id if page.data else None
                if page.has_more is False or not last or len(page.data) < LIST_MODELS_PAGE or last == after:
                    break
                after = last
        except TimeoutError:
            raise ProviderError(f"model list: no answer in {LIST_MODELS_TIMEOUT:.0f}s") from None
        except Exception as e:
            raise map_sdk_error(e) from e
        return sorted(found.values(), key=lambda m: (m.created_at, m.id), reverse=True)


__all__ = [
    "AnthropicProvider",
    "Provider",
    "ProviderError",
    "RetryableProviderError",
    "message_from_sdk",
    "to_sdk_messages",
    "to_sdk_tools",
    "usage_from_sdk",
]
