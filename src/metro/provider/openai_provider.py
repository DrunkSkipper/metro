"""The OpenAI-compatible wire as a specialization of the generalized provider (`base_provider.py`):
`POST {base}/chat/completions`, its chunks over SSE, `GET {base}/models` — the API ollama, vLLM, LM Studio
and OpenAI itself serve. One class, no SDK; the loop, the failures, `complete` and the wire log are
`BaseProvider`'s.

What is the wire's own, and here:
- the **body**: the system prompt a `role: "system"` message; metro's blocks as content parts (text, a
  picture as an `image_url` with its data URL, a tool call's name and arguments per `tool_calls`, a result as
  a `role: "tool"` message with pictures as `image_url` parts after its text); tools as `functions`; the
  reasoning effort `reasoning_effort` when the config names one; the output cap under the name the server
  takes (`ProviderConfig.max_tokens_name`: the API's `max_completion_tokens`, or the older `max_tokens` where
  the other is ignored — ollama's, recorded 2026-12-19); a schema the server is asked to force
  (`BaseProvider.json_schema` → `response_format: json_schema`: a shadow classifier's provider — ollama and
  OpenAI take it);
- the **assembler**: the content pieces of the deltas (`delta.content` is a string or a list of parts),
  `delta.reasoning` (ollama's, recorded) or `delta.reasoning_content` (vLLM's, DeepSeek's) as thinking — never
  resent: the OpenAI wire has no signed thinking to carry back —, `delta.tool_calls` joined by index (an id and
  a name on the first piece, the arguments as they stream), `finish_reason` as the stop reason (`stop` →
  `end_turn`, `tool_calls` →
  `tool_use`, `length` → `max_tokens`), the usage of the final chunk when `stream_options` asked for it
  (`prompt_tokens` with its `cached_tokens`, `completion_tokens`); the stream's end is the line `[DONE]`;
- the **one-shot**: `choices[0].message` read the same way; the **models list**: `data` rows, no paging.

Thinking is never sent back (`_params` leaves a `ThinkingBlock` out): the wire has no signed thinking to
resent, and the loop's `keep_thinking_turns` is the Anthropic wire's economy.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from metro.provider.base_provider import Assembler, BaseProvider
from metro.types import (
    ImageBlock,
    Message,
    ModelInfo,
    ProviderEvent,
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
    cut_input,
)

DEFAULT_BASE = "http://127.0.0.1:11434/v1"  # ollama's
STOP_REASONS = {
    "stop": StopReason.END_TURN,
    "tool_calls": StopReason.TOOL_USE,
    "length": StopReason.MAX_TOKENS,
    "function_call": StopReason.TOOL_USE,
}
END_DATA = "[DONE]"


def _parts(content: Any) -> tuple[str, list[dict[str, Any]]]:
    """A message's content on this wire: a string, or a list of parts (a `text`, an `image_url`) — the text
    joined, the pictures as they are."""
    if isinstance(content, str):
        return content, []
    text, images = "", []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            text += part.get("text") or ""
        elif part.get("type") == "image_url":
            images.append(part)
    return text, images


def _usage_of(u: Any) -> Usage:
    u = u if isinstance(u, dict) else {}
    cached = (
        int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0) if isinstance(u.get("prompt_tokens_details"), dict) else 0
    )
    return Usage(
        input_tokens=int(u.get("prompt_tokens") or 0),
        output_tokens=int(u.get("completion_tokens") or 0),
        cache_read_input_tokens=cached,
        cache_creation_input_tokens=0,
    )


def _content_parts(blocks: Sequence[Any]) -> list[dict[str, Any]]:
    """Metro's blocks as one user message's content parts: text and pictures, a `tool_result`'s text and its
    pictures (the `role: "tool"` message carries the result itself)."""
    out: list[dict[str, Any]] = []
    for b in blocks:
        if isinstance(b, TextBlock):
            out.append({"type": "text", "text": b.text})
        elif isinstance(b, ImageBlock):
            out.append({"type": "image_url", "image_url": {"url": f"data:{b.media_type};base64,{b.load()}"}})
    return out


def _assistant_message(blocks: Sequence[Any]) -> dict[str, Any]:
    calls = []
    for b in blocks:
        if isinstance(b, ToolUseBlock):
            calls.append(
                {
                    "id": b.id,
                    "type": "function",
                    "function": {"name": b.name, "arguments": json.dumps(b.input) if isinstance(b.input, dict) else "{}"},
                }
            )
    text = "".join(b.text for b in blocks if isinstance(b, TextBlock))
    if not text and not calls:
        text = "..."  # the wire refuses an empty assistant message; the loop's wire view never strips one to nothing (prune.py)
    return {"role": "assistant", "content": text or None, **({"tool_calls": calls} if calls else {})}


def _tool_messages(blocks: Sequence[Any]) -> list[dict[str, Any]]:
    """Each tool result its own `role: "tool"` message, named by its call's id — the pictures it carries as
    `image_url` parts after its text (vision models read them; a text-only server answers about the shape)."""
    out: list[dict[str, Any]] = []
    for b in blocks:
        if isinstance(b, ToolResultBlock):
            parts = [*([{"type": "text", "text": b.content}] if b.content else []), *_content_parts(b.images)]
            out.append({"role": "tool", "tool_call_id": b.tool_use_id, "content": b.content if not b.images else parts})
    return out


def _function(spec: ToolSpec) -> dict[str, Any]:
    return {"type": "function", "function": {"name": spec.name, "description": spec.description, "parameters": spec.input_schema}}


class _Assembler:
    """The stream's state, chunk by chunk: the text, the thought, the tool calls as they grow, the usage when the
    last chunk carries it. `feed` returns metro's events for a chunk; `message` is the finished message."""

    def __init__(self) -> None:
        self.text = ""
        self.thinking = ""
        self.calls: dict[int, dict[str, str]] = {}  # index → id, name, arguments
        self.usage = Usage()
        self.stop: StopReason | None = None
        self.stopped = False

    def feed(self, frame: dict[str, Any]) -> list[ProviderEvent]:
        if frame.get("usage"):  # the final chunk, when `stream_options` asked for it
            self.usage = _usage_of(frame["usage"])
        choices = frame.get("choices") or []
        if not choices:  # the usage-only chunk some servers append
            return []
        choice = choices[0]
        delta = choice.get("delta") or {}
        out: list[ProviderEvent] = []
        text, _ = _parts(delta.get("content"))
        if text:
            self.text += text
            out.append(TextDelta(text))
        # the thought under either name: ollama sends `delta.reasoning` (recorded 2026-12-18, qwen3:4b), vLLM and
        # DeepSeek `delta.reasoning_content` — beside an empty `content`, never inside it
        thought = str(delta.get("reasoning") or delta.get("reasoning_content") or "")
        if thought:
            self.thinking += thought
            out.append(ThinkingDelta(thought))
        for call in delta.get("tool_calls") or []:
            idx = int(call.get("index") or 0)
            fn = call.get("function") or {}
            slot = self.calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
            if call.get("id"):
                slot["id"] = str(call["id"])
            if fn.get("name"):
                slot["name"] = str(fn["name"])
                out.append(ToolUseStart(slot["id"], slot["name"]))  # once per call, with its name
            piece = str(fn.get("arguments") or "")
            if piece:
                slot["arguments"] += piece
                out.append(ToolInputDelta(slot["id"], piece))
        if choice.get("finish_reason") is not None:
            self.stop = STOP_REASONS.get(str(choice["finish_reason"]), StopReason.UNKNOWN)
        return out

    def message(self) -> Message:
        blocks: list[Any] = []
        if self.thinking:
            blocks.append(ThinkingBlock(self.thinking, ""))
        if self.text:
            blocks.append(TextBlock(self.text))
        for idx in sorted(self.calls):
            call = self.calls[idx]
            blocks.append(ToolUseBlock(call["id"], call["name"], cut_input(call["arguments"]) if call["arguments"] else {}))
        return Message(role=Role.ASSISTANT, content=blocks, stop_reason=self.stop or StopReason.UNKNOWN, usage=self.usage)

    def _one_message(self, m: dict[str, Any], finish: str | None, usage: Any) -> Message:
        """A one-shot's choice, read as the stream would have chunked it: its message, its `finish_reason`, the
        document's `usage` — the same `feed`, so the two paths cannot drift apart."""
        self.feed({"choices": [{"delta": m, "finish_reason": finish}], "usage": usage})
        return self.message()


class OpenAIProvider(BaseProvider):
    DEFAULT_BASE = DEFAULT_BASE
    messages_path = "/chat/completions"
    models_path = "/models"
    end_data = END_DATA
    end_mark = "[DONE]"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        effort: str = "",
        max_tokens_name: str = "max_completion_tokens",
        http_client: Any = None,
        timeout: Any = None,
        wire_log: Any = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            key=api_key or "",
            auth="bearer",
            api_version=None,  # this wire has no version header
            http_client=http_client,
            timeout=timeout,
            wire_log=wire_log,
        )
        self.effort = effort  # `reasoning_effort` when set; read per request so the REPL can change it live
        self.max_tokens_name = max_tokens_name  # the cap's name this server takes: see the module's docstring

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
        wire: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in messages:
            if m.role == Role.ASSISTANT:
                wire.append(_assistant_message(m.content))
            else:
                results = [b for b in m.content if isinstance(b, ToolResultBlock)]
                if results:  # a step's results: one `role: "tool"` message each, in order
                    wire.extend(_tool_messages(m.content))
                else:
                    parts = _content_parts(m.content)
                    wire.append({"role": "user", "content": parts[0]["text"] if len(parts) == 1 and parts[0]["type"] == "text" else parts})
        params: dict[str, Any] = {"model": model, "messages": wire, self.max_tokens_name: max_tokens}
        if tools:
            params["tools"] = [_function(t) for t in sorted(tools, key=lambda t: t.name)]  # sorted: the cached prefix
        level = self.effort if effort is None else effort
        if level:
            params["reasoning_effort"] = level
        if self.json_schema is not None:
            # the shape ollama took (recorded 2026-12-19): with thinking off, qwen3:4b answers in 1.3 s where it
            # thinks for 70 s and reaches no verdict — a shadow classifier's private provider, never a loop's
            params["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "verdict", "schema": self.json_schema, "strict": True},
            }
        if self.temperature is not None:
            params["temperature"] = self.temperature
        return params

    def _stream_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return {**params, "stream": True, "stream_options": {"include_usage": True}}  # the usage in a final chunk

    def _assembler(self) -> Assembler:
        return _Assembler()

    def _one_shot(self, doc: dict[str, Any]) -> Message:
        choices = doc.get("choices") or []
        choice = choices[0] if choices else {}
        return _Assembler()._one_message(choice.get("message") or {}, choice.get("finish_reason"), doc.get("usage"))

    def _models_page(self, doc: Any) -> tuple[list[ModelInfo], str | None]:
        doc = doc if isinstance(doc, dict) else {}
        out = [
            ModelInfo(id=str(m.get("id") or ""), created_at=str(m.get("created") or ""))
            for m in (doc.get("data") or [])
            if isinstance(m, dict)
        ]
        return out, None  # this wire's list is one page


__all__ = ["OpenAIProvider"]
