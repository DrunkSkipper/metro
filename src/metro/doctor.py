"""`metro doctor`: live probe of the configured provider.

The compatibility report that drives the `[providers.*]` flags (thinking, cache_control,
max_tokens): SSE shapes, tool-input streaming, stop reasons, cache behaviour, limits,
error shapes, concurrency.
Never raises on provider failures — every check becomes a row.
Over metro's own client (`provider/transport.py`: the wire, raw) — every probe sends the request a
Messages API endpoint takes and reads the frames as they come, so the report says what the endpoint
does, not what a client library made of it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import time
import zlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx2
from rich.console import Console
from rich.table import Table

from metro.app import build_provider, compose_prompt
from metro.config import Config, ConfigError, cwd_trusted, metro_dir
from metro.instructions import global_memory_dir, load_instructions, load_memory_index, memory_dir
from metro.provider import AnthropicProvider, BaseProvider, OpenAIProvider, ProviderError, transport
from metro.prune import DEFAULT_KEEP_INPUT_TURNS, wire_messages
from metro.types import (
    Message,
    Role,
    StopReason,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolSpec,
    ToolUseBlock,
    Usage,
    block_to_dict,
    user_message,
)

FILLER = "The quick brown fox jumps over the lazy dog. " * 400  # ~3k tokens, cacheable prefix


def disc_png(size: int = 64) -> str:
    """A generated picture — a red disc on white, drawn by hand (no image library) — as base64: the probe of
    whether the model can see (2026-12-08: it can, in a prompt and in a tool result alike)."""
    rows = bytearray()
    for y in range(size):
        rows.append(0)  # each scanline's filter byte
        for x in range(size):
            inside = (x - size / 2) ** 2 + (y - size / 2) ** 2 < (size / 3) ** 2
            rows += b"\xe0\x20\x20" if inside else b"\xff\xff\xff"

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )
    return base64.b64encode(png).decode()


@dataclass
class Row:
    check: str
    status: str  # ok | warn | fail | info
    detail: str


def _mask(key: str) -> str:
    """The key as a row may name it: its first four characters, the length — never the key. An empty one (a
    server on localhost asks none) is said so."""
    if not key:
        return "(none)"
    return f"{key[:6]}…{key[-4:]} ({len(key)} chars)" if len(key) > 14 else "***"


def _keys(u: Any) -> str:
    d = u if isinstance(u, dict) else (u.model_dump() if hasattr(u, "model_dump") else dict(u))
    return ", ".join(f"{k}={v}" for k, v in d.items() if v) or "(empty)"


def _err(e: BaseException) -> str:
    ra = getattr(e, "retry_after", None)
    return f"{type(e).__name__}: {e}"[:300] + (f" retry-after={ra}" if ra else "")


class Wire:
    """The probes' way to the endpoint: metro's client's transport, a request built and sent as
    `AnthropicProvider` builds and sends one, the answer read raw — the frames as they came, a one-shot's
    JSON as it came. A refusal comes back as `ProviderError` (the client's own classification)."""

    def __init__(self, provider: AnthropicProvider) -> None:
        self.p = provider

    def _request(self, body: dict[str, Any], *, stream: bool) -> httpx2.Request:
        return transport.build_request(
            "POST",
            self.p._url("/v1/messages"),
            key=self.p.key,
            auth=self.p.auth,
            api_version=self.p.api_version,
            json_body=body,
            accept="text/event-stream" if stream else "application/json",
        )

    async def one(self, body: dict[str, Any]) -> dict[str, Any]:
        """A one-shot's message object, as the endpoint sent it."""
        resp = await transport.send(self.p.client, self._request(body, stream=False))
        try:
            return json.loads(await resp.aread())  # type: ignore[no-any-return]
        finally:
            await resp.aclose()

    async def frames(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        """A stream's frames, each parsed, in order — `ping`s included: the report names them."""
        resp = await transport.send(self.p.client, self._request({**body, "stream": True}, stream=True))
        out: list[dict[str, Any]] = []
        try:
            async for sse in httpx2.EventSource(resp):
                if sse.data:
                    try:
                        out.append(json.loads(sse.data))  # type: ignore[arg-type]
                    except ValueError:
                        out.append({"type": "unreadable", "raw": sse.data[:200]})
        finally:
            await resp.aclose()
        return out


def _assemble(frames: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str | None, dict[str, Any]]:
    """The frames' message: its blocks (as the API's dicts), its stop reason, its usage — the report's
    material, not metro's `Message` (that is `AnthropicProvider`'s, probed apart)."""
    blocks: list[dict[str, Any]] = []
    stop: str | None = None
    usage: dict[str, Any] = {}
    for f in frames:
        kind = f.get("type")
        if kind == "message_start":
            usage = {**((f.get("message") or {}).get("usage") or {})}
        elif kind == "content_block_start":
            while len(blocks) <= int(f.get("index") or 0):
                blocks.append({"type": "text", "text": ""})
            blocks[int(f.get("index") or 0)] = dict(f.get("content_block") or {})
        elif kind == "content_block_delta":
            b = blocks[int(f.get("index") or 0)] if blocks else {}
            d = f.get("delta") or {}
            if d.get("type") == "text_delta":
                b["text"] = b.get("text", "") + (d.get("text") or "")
            elif d.get("type") == "thinking_delta":
                b["thinking"] = b.get("thinking", "") + (d.get("thinking") or "")
            elif d.get("type") == "signature_delta":
                b["signature"] = b.get("signature", "") + (d.get("signature") or "")
            elif d.get("type") == "input_json_delta":
                b["_json"] = b.get("_json", "") + (d.get("partial_json") or "")
        elif kind == "message_delta":
            if (f.get("delta") or {}).get("stop_reason") is not None:
                stop = str(f["delta"]["stop_reason"])
            usage = {**usage, **{k: v for k, v in (f.get("usage") or {}).items() if v}}
        elif kind == "error":
            raise transport.ApiError(200, f)
    for b in blocks:
        if b.get("type") == "tool_use" and b.get("_json"):
            try:
                b["input"] = json.loads(b.pop("_json"))
            except ValueError:
                pass
        b.pop("_json", None)
    return blocks, stop, usage


async def probe_text(wire: Wire, model: str, verbose: bool) -> list[Row]:
    rows: list[Row] = []
    seen: list[str] = []
    start_usage = None
    ttfb = 0.0
    try:
        t0 = time.monotonic()
        frames: list[dict[str, Any]] = []
        resp = await transport.send(
            wire.p.client,
            wire._request(
                {
                    "model": model,
                    "max_tokens": 64,
                    "system": [{"type": "text", "text": "You are terse."}],
                    "messages": [{"role": "user", "content": "Reply with exactly: hi"}],
                    "stream": True,
                },
                stream=True,
            ),
        )
        try:
            async for sse in httpx2.EventSource(resp):
                if not seen:
                    ttfb = time.monotonic() - t0
                if sse.event == "ping" or not sse.data:
                    seen.append(sse.event or "ping")
                    continue
                f = json.loads(sse.data)
                seen.append(str(f.get("type")))
                if f.get("type") == "message_start":
                    start_usage = (f.get("message") or {}).get("usage")
                frames.append(f)
        finally:
            await resp.aclose()
        blocks, stop, usage = _assemble(frames)
        rows.append(
            Row(
                "text stream",
                "ok",
                f"ttfb {ttfb * 1000:.0f} ms, stop={stop}, events={', '.join(dict.fromkeys(seen))}",
            )
        )
        rows.append(Row("usage fields", "ok", f"message_start: {_keys(start_usage)} | final: {_keys(usage)}"))
        if verbose:
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            rows.append(Row("text", "info", text or "(none)"))
    except Exception as e:
        rows.append(Row("text stream", "fail", _err(e)))
    return rows


async def probe_tool_use(provider: AnthropicProvider, wire: Wire, model: str) -> list[Row]:
    rows: list[Row] = []
    tools = [
        {
            "name": "echo",
            "description": "Echo the text back.",
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        }
    ]
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Call the echo tool with text 'ping'."}]
    deltas = 0
    start_input: Any = None
    try:
        frames = await wire.frames({"model": model, "max_tokens": 512, "tools": tools, "messages": messages})
        deltas = sum(
            1 for f in frames if f.get("type") == "content_block_delta" and (f.get("delta") or {}).get("type") == "input_json_delta"
        )
        starts = [f for f in frames if f.get("type") == "content_block_start" and (f.get("content_block") or {}).get("type") == "tool_use"]
        start_input = starts[0]["content_block"].get("input") if starts else None
        blocks, stop, _ = _assemble(frames)
        uses = [b for b in blocks if b.get("type") == "tool_use"]
        rows.append(
            Row(
                "tool_use",
                "ok" if uses and stop == "tool_use" else "warn",
                f"stop={stop}, "
                + (f"name={uses[0]['name']} input={uses[0].get('input')}, " if uses else "")
                + (f"input streamed in {deltas} input_json_delta(s)" if deltas else "input buffered at content_block_start")
                + ("" if start_input in (None, {}) else f" (start input={start_input})"),
            )
        )
        messages.append({"role": "assistant", "content": blocks})
        messages.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": uses[0]["id"], "content": "pong"}],
            }
            if uses
            else {"role": "user", "content": "thanks"}
        )
        reply = await wire.one({"model": model, "max_tokens": 64, "tools": tools, "messages": messages})
        text = "".join(b.get("text", "") for b in reply.get("content") or [])
        rows.append(Row("tool_result accepted", "ok", f"reply: {text[:80]!r}"))
        try:  # a picture the model can see (2026-12-08): a generated red disc on white
            picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": disc_png()}}
            seen = await wire.one(
                {
                    "model": model,
                    "max_tokens": 64,
                    "messages": [
                        {
                            "role": "user",
                            "content": [picture, {"type": "text", "text": "One short line: what shape and colour is in this picture?"}],
                        }
                    ],
                }
            )
            said = "".join(b.get("text", "") for b in seen.get("content") or [])
            rows.append(Row("image in the prompt", "ok" if "red" in said.lower() else "warn", f"reply: {said[:80]!r}"))
        except Exception as e:
            rows.append(Row("image in the prompt", "warn", _err(e)))  # not carried: the endpoint names no picture
    except Exception as e:
        rows.append(Row("tool_use", "fail", _err(e)))
    # the same round trip through metro's own provider (conversion + pairing)
    try:
        spec = ToolSpec(tools[0]["name"], tools[0]["description"], tools[0]["input_schema"])
        final = None
        async for ev in provider.stream(
            model=model,
            system="Use the tool when asked.",
            messages=[user_message("Call the echo tool with text 'ping'.")],
            tools=[spec],
            max_tokens=512,
        ):
            if type(ev).__name__ == "MessageDone":
                final = ev.message
        ok = final is not None and bool(final.tool_uses())
        rows.append(
            Row(
                "metro provider round-trip",
                "ok" if ok else "warn",
                f"stop={final.stop_reason if final else None}, blocks={[block_to_dict(b)['type'] for b in final.content] if final else []}",
            )
        )
    except Exception as e:
        rows.append(Row("metro provider round-trip", "fail", _err(e)))
    return rows


CACHE_REPEATS = 5  # one prompt sent this many times, seconds apart: z.ai's cache is automatic but intermittent from a small probe
CACHE_GAP_S = 3.0


async def probe_cache(wire: Wire, model: str) -> list[Row]:
    """Whether the endpoint serves a repeat of one prompt from cache, and whether the marker has anything to
    do with it — counted over repeats, never concluded from one call. The two probes before this were both
    wrong in opposite directions. The first (2026-11-29) sent two one-shots a second apart, read 0 and
    warned that `cache_control` was "ignored" for ten days. The second waited 12 s, read 0 once and said
    "no prompt cache". A twelve-call sequence on one identical prompt (`cache_probe2.py`, 2026-12-09) read:
    hit, miss, hit, miss — same bytes each time — while a live session read 15 of 15 requests from cache.
    z.ai's cache is automatic (no marker needed: hits and misses alike with and without it) and intermittent
    for a prompt seen a handful of times. So: the prompt repeated, the marker on alternating calls, and
    the row says how many repeats were served, with that caveat — a miss is not evidence of anything."""
    filler = FILLER + f" Session {time.monotonic_ns()}."
    msgs = [{"role": "user", "content": "Reply with one word: ready"}]

    async def once(marker: bool) -> Usage:
        system: dict[str, Any] = {"type": "text", "text": filler}
        if marker:
            system["cache_control"] = {"type": "ephemeral"}
        return Usage.from_dict(
            (await wire.one({"model": model, "max_tokens": 16, "system": [system], "messages": msgs})).get("usage") or {}
        )

    reads: list[tuple[bool, int]] = []  # (the marker was sent, tokens read from cache), a call
    total = 0
    try:
        for i in range(CACHE_REPEATS):
            u = await once(marker=i % 2 == 0)
            total = max(total, u.input_tokens + u.cache_read_input_tokens)
            reads.append((i % 2 == 0, u.cache_read_input_tokens))
            if i + 1 < CACHE_REPEATS:
                await asyncio.sleep(CACHE_GAP_S)
    except Exception as e:
        return [Row("cache", "warn", "rejected: " + _err(e))]
    served = [n for _, n in reads if n > 0]
    marks = "".join("M" if m else "-" for m, _ in reads)
    hits = "".join("#" if n > 0 else "." for _, n in reads)
    shape = f"{len(served)} of {CACHE_REPEATS} repeats of a {total}-token prompt read from cache (marker {marks}, hits {hits}"
    if not served:
        return [
            Row(
                "cache",
                "info",
                shape + ") — a small probe misses z.ai's cache by nature: a live session is the evidence that counts",
            )
        ]
    only_marker = all(n > 0 for m, n in reads if m) and not any(n > 0 for m, n in reads if not m)
    note = (
        shape
        + f", up to {max(served)} tokens)"
        + (" — only with the marker" if only_marker else " — with or without the marker: automatic")
    )
    return [Row("cache", "ok" if len(served) * 2 >= CACHE_REPEATS else "info", note)]


async def probe_thinking(wire: Wire, model: str) -> list[Row]:
    for label, cfg in (
        ("adaptive", {"type": "adaptive"}),
        ("enabled/budget", {"type": "enabled", "budget_tokens": 1024}),
    ):
        try:
            m = await wire.one(
                {
                    "model": model,
                    "max_tokens": 2048,
                    "thinking": cfg,
                    "messages": [{"role": "user", "content": "What is 17 * 23? Answer with the number only."}],
                }
            )
            blocks = m.get("content") or []
            thinking = [b for b in blocks if b.get("type") in ("thinking", "redacted_thinking")]
            signed = sum(1 for b in thinking if b.get("signature") or b.get("data"))
            out_tokens = (m.get("usage") or {}).get("output_tokens")
            return [
                Row(
                    f"thinking ({label})",
                    "ok",
                    f"accepted; {len(thinking)} thinking block(s), {signed} signed; output_tokens={out_tokens}",
                )
            ]
        except Exception as e:
            last = _err(e)
    return [Row("thinking", "warn", "both shapes rejected: " + last[:300])]


async def _send(provider: AnthropicProvider, model: str, messages: list[Message], tools: list[ToolSpec]) -> Message | None:
    """One streamed request through metro's provider: the message it assembled, None if the stream gave none."""
    final = None
    async for ev in provider.stream(model=model, system="Use the tool when asked.", messages=messages, tools=tools, max_tokens=1024):
        if type(ev).__name__ == "MessageDone":
            final = ev.message
    return final


def _accepted(check: str, final: Message | None) -> Row:
    reply = (final.text if final else "")[:40]
    return Row(check, "ok" if final is not None else "warn", f"accepted, stop={final.stop_reason if final else None}, reply={reply!r}")


async def probe_pruned_wire(provider: AnthropicProvider, model: str) -> list[Row]:
    """The shapes `prune.wire_messages` sends once a session has a third turn, through the rule itself: an
    earlier turn's assistant tool_use without its thinking block (the provider's thinking is on), and the
    same with a big call input cut to its head (2026-12-12). Anthropic strips older thinking itself and bills
    nothing for it; an endpoint that insists on the block or on the whole input fails its row, and the keep
    it names is then 0."""
    echo = ToolSpec(
        "echo",
        "Echo the text back.",
        {"type": "object", "properties": {"text": {"type": "string"}, "padding": {"type": "string"}}, "required": ["text"]},
    )
    whole = [
        user_message("Call the echo tool with text 'ping'."),
        Message(
            role=Role.ASSISTANT,
            content=[ToolUseBlock("toolu_pruned", "echo", {"text": "ping", "padding": "p" * 5000})],
            stop_reason=StopReason.TOOL_USE,
        ),
        user_message(blocks=[ToolResultBlock("toolu_pruned", "pong")]),
        Message(role=Role.ASSISTANT, content=[TextBlock("pong")], stop_reason=StopReason.END_TURN),
        user_message("Reply with exactly: done"),
    ]
    rows: list[Row] = []
    for check, keep, hint in (
        ("pruned wire (older thinking left out)", 0, "keep_thinking_turns = 0"),
        ("pruned wire (an old big input cut)", DEFAULT_KEEP_INPUT_TURNS, "keep_input_turns = 0"),
    ):
        try:
            rows.append(_accepted(check, await _send(provider, model, wire_messages(whole, keep_input_turns=keep), [echo])))
        except Exception as e:
            rows.append(Row(check, "warn", "rejected: " + _err(e)[:220] + " — set " + hint))
    return rows


async def probe_earlier_thinking(provider: AnthropicProvider, model: str) -> list[Row]:
    """Whether the endpoint takes the current turn's earlier thinking left out (2026-12-12: 8 % of what a
    session re-sent): a real two-step tool loop — each step's thinking signed by the endpoint — sent on with
    the first step's thinking removed and the last step's kept, beside the same conversation whole. The API's
    contract asks for the last assistant message's; an endpoint that insists on the turn's whole thinking
    fails the second row. Tokens are not the whole choice — a block removed from a message already sent
    costs the cache its prefix (`Config.thinking_last_step`)."""
    echo = ToolSpec(
        "echo",
        "Echo the text back.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    )
    check = "pruned wire (earlier thinking)"

    def answered(step: Message) -> Message:
        return user_message(blocks=[ToolResultBlock(u.id, str(u.input.get("text", ""))) for u in step.tool_uses()])

    try:
        prompt = user_message("Call the echo tool with text 'one'. When its result is back, call it again with text 'two'.")
        first = await _send(provider, model, [prompt], [echo])
        if first is None or not first.tool_uses():
            return [Row(check, "info", "not probed: the model's first step made no tool call")]
        history = [prompt, first, answered(first)]
        second = await _send(provider, model, history, [echo])
        if second is None or not second.tool_uses():
            return [Row(check, "info", "not probed: the model ended its turn at the second step")]
        if not any(isinstance(b, ThinkingBlock) for b in first.content):
            return [Row(check, "info", "not probed: the first step came back without a thinking block")]
        history += [second, answered(second)]
        bare = replace(first, content=[b for b in first.content if not isinstance(b, ThinkingBlock)])
        shapes = [
            ("pruned wire (control)", history, ""),
            ("pruned wire (earlier thinking left out)", [history[0], bare, *history[2:]], " — thinking_last_step stays false"),
        ]
        rows: list[Row] = []
        for name, messages, hint in shapes:
            try:
                rows.append(_accepted(name, await _send(provider, model, messages, [echo])))
            except Exception as e:
                rows.append(Row(name, "warn", "rejected: " + _err(e)[:220] + hint))
        return rows
    except Exception as e:
        return [Row(check, "warn", _err(e))]


async def probe_limits(wire: Wire, model: str) -> list[Row]:
    rows: list[Row] = []
    try:
        m = await wire.one({"model": model, "max_tokens": 128000, "messages": [{"role": "user", "content": "Reply with: ok"}]})
        rows.append(Row("max_tokens=128000", "ok", f"accepted (output_tokens={(m.get('usage') or {}).get('output_tokens')})"))
    except Exception as e:
        rows.append(Row("max_tokens=128000", "warn", _err(e)))
    try:
        await wire.one({"model": model, "max_tokens": 16, "messages": []})
        rows.append(Row("error shape (400)", "warn", "empty messages accepted?!"))
    except transport.ApiError as e:
        rows.append(Row("error shape (400)", "ok", f"{type(e).__name__} status={e.status} {_err(transport.to_provider_error(e))[:160]}"))
    except Exception as e:
        rows.append(Row("error shape (400)", "warn", _err(e)))
    try:
        await wire.one({"model": "metro-no-such-model", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]})
        rows.append(Row("unknown model", "warn", "accepted?!"))
    except transport.ApiError as e:
        rows.append(Row("unknown model", "ok", f"{type(e).__name__} status={e.status}"))
    except Exception as e:
        rows.append(Row("unknown model", "warn", _err(e)))
    try:
        t0 = time.monotonic()
        results = await asyncio.gather(
            *[
                wire.one(
                    {
                        "model": model,
                        "max_tokens": 16,
                        "messages": [{"role": "user", "content": f"Reply with: {i}"}],
                    }
                )
                for i in range(2)
            ],
            return_exceptions=True,
        )
        errs = [r for r in results if isinstance(r, BaseException)]
        detail = f"{len(results) - len(errs)}/{len(results)} ok in {time.monotonic() - t0:.1f}s"
        if errs:
            detail += " — " + "; ".join(_err(e)[:120] for e in errs)
        rows.append(Row("2 concurrent requests", "ok" if not errs else "warn", detail))
    except Exception as e:
        rows.append(Row("2 concurrent requests", "fail", _err(e)))
    return rows


class OpenAIWire:
    """The probes' way to an OpenAI-compatible endpoint (`ProviderConfig.wire = "openai"`): metro's client's
    transport, a request built and sent as `OpenAIProvider` sends one, the answer read raw — the chunks as they
    came, a one-shot's JSON as it came. The rows are this wire's own: its text stream, a tool call, its usage
    fields, its error shape, its models list (the Messages API's probes — cache markers, signed thinking, the
    pruned wire — have no meaning here)."""

    def __init__(self, provider: BaseProvider) -> None:
        self.p = provider

    def _request(self, body: dict[str, Any], *, stream: bool) -> httpx2.Request:
        return self.p._request("POST", self.p.messages_path, json_body=body, accept="text/event-stream" if stream else "application/json")

    async def one(self, body: dict[str, Any]) -> dict[str, Any]:
        resp = await transport.send(self.p.client, self._request(body, stream=False))
        try:
            return json.loads(await resp.aread())  # type: ignore[no-any-return]
        finally:
            await resp.aclose()

    async def chunks(self, body: dict[str, Any]) -> list[Any]:
        """A stream's chunks, each parsed, in order — `[DONE]` as itself, an unreadable line kept as text."""
        resp = await transport.send(self.p.client, self._request({**body, "stream": True}, stream=True))
        out: list[Any] = []
        try:
            async for sse in httpx2.EventSource(resp):
                if not sse.data:
                    continue
                if sse.data.strip() == "[DONE]":
                    out.append("[DONE]")
                    continue
                try:
                    out.append(json.loads(sse.data))  # type: ignore[arg-type]
                except ValueError:
                    out.append({"unreadable": sse.data[:200]})
        finally:
            await resp.aclose()
        return out


async def probe_openai(provider: BaseProvider, wire: OpenAIWire, model: str) -> list[Row]:
    """This wire's five rows: the text stream's shape (its chunks, `[DONE]`, the usage chunk), a tool call in
    pieces, the usage fields a request reports, the error shape of an unknown model, the models list."""
    rows: list[Row] = []
    body = {
        "model": model,
        "messages": [{"role": "system", "content": "Reply with one word."}, {"role": "user", "content": "Say ok."}],
        "max_completion_tokens": 64,
        "stream_options": {"include_usage": True},
    }
    try:
        chunks = await wire.chunks(body)
        picked = [((c.get("choices") or [{}])[0]) for c in chunks if isinstance(c, dict)]
        texts = "".join(str((p.get("delta") or {}).get("content") or "") for p in picked)
        done = chunks[-1] == "[DONE]" if chunks else False
        usage = next((c.get("usage") for c in chunks if isinstance(c, dict) and c.get("usage")), None)
        detail = f"{len(chunks)} chunks, {sum(bool(c.get('choices')) for c in chunks if isinstance(c, dict))} with choices"
        rows.append(Row("text stream", "ok" if texts.strip() and done else "fail", f"{detail} · {texts.strip()[:40]!r} · [DONE]: {done}"))
        rows.append(
            Row("usage fields", "ok" if usage else "info", f"{usage or 'none in the stream (ask with stream_options.include_usage)'}")
        )
    except ProviderError as e:
        rows.append(Row("text stream", "fail", _err(e)))
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_time",
                "description": "The current time in a city.",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
            },
        }
    ]
    tool_body = {
        "model": model,
        "messages": [{"role": "user", "content": "What time is it in Tokyo? Use the tool."}],
        "tools": tools,
        "max_completion_tokens": 256,
    }
    try:
        doc = await wire.one(tool_body)
        choice = (doc.get("choices") or [{}])[0]
        calls = (choice.get("message") or {}).get("tool_calls") or []
        rows.append(Row("tool_use", "ok" if calls else "fail", f"finish={choice.get('finish_reason')!r}, tool_calls={len(calls)}"))
    except ProviderError as e:
        rows.append(Row("tool_use", "fail", _err(e)))
    try:
        m = await wire.one({"model": model, "messages": [{"role": "user", "content": "Reply with: ok"}], "max_completion_tokens": 16})
        rows.append(Row("usage", "ok", f"{m.get('usage') or 'none'}"))
    except ProviderError as e:
        rows.append(Row("usage", "fail", _err(e)))
    try:
        await wire.one({"model": "metro-no-such-model", "messages": [{"role": "user", "content": "hi"}], "max_completion_tokens": 16})
        rows.append(Row("error shape (404)", "info", "an unknown model was accepted — or answered"))
    except ProviderError as e:
        rows.append(Row("error shape (404)", "ok", _err(e)[:200]))
    try:
        models = await provider.list_models()
        rows.append(Row("models", "ok", f"{len(models)}: {', '.join(m.id for m in models[:6])}{'…' if len(models) > 6 else ''}"))
    except ProviderError as e:
        rows.append(Row("models", "fail", _err(e)))
    return rows


def local_rows(cfg: Config, cwd: Path) -> list[Row]:
    docs = load_instructions(cwd)
    total = sum(len(d.text) for d in docs)
    rows = [
        Row(
            "instructions",
            "ok" if docs else "info",
            f"{len(docs)} file(s), {total} chars (~{total // 4} tokens): " + ", ".join(str(d.path) for d in docs),
        )
    ]
    idx = load_memory_index(cwd)
    rows.append(
        Row(
            "memory",
            "ok" if idx else "info",
            f"project {memory_dir(cwd)} · global {global_memory_dir()}" + ("" if idx else " (no index in either)"),
        )
    )
    pc = cfg.active_provider()
    rows.append(
        Row(
            "prices",
            "ok" if pc.model in cfg.prices else "info",
            f"{pc.model}: " + ("configured" if pc.model in cfg.prices else "no price — the cost segment stays hidden"),
        )
    )
    try:
        prompt = compose_prompt(cfg, cwd)
        rows.append(
            Row(
                "system prompt",
                "ok",
                f"{len(prompt)} chars (~{len(prompt) // 4} tokens), frozen per session",
            )
        )
    except Exception as e:
        rows.append(Row("system prompt", "fail", str(e)))

    def on_off(n: int) -> str:
        return "everything" if n <= 0 else f"the last {n} turn(s)"

    rows.append(
        Row(
            "wire pruning",
            "info",
            f"thinking kept for {on_off(cfg.keep_thinking_turns)}"
            + (", the last assistant message's alone" if cfg.thinking_last_step else "")
            + f", tool results in full for {on_off(cfg.keep_results_turns)}, "
            f"call inputs in full for {on_off(cfg.keep_input_turns)}",
        )
    )
    return rows


async def mcp_rows(cfg: Config, cwd: Path, log_dir: Path) -> list[Row]:
    """One row per MCP server, connected as the REPL connects it (`MCPManager`): the tool, resource and
    prompt counts and what it talked to"""
    if cfg.no_mcp:
        return [Row("mcp", "info", "--no-mcp")]
    from metro.mcp_client import MCPManager, load_server_specs

    notes: list[str] = []
    specs = load_server_specs(
        cfg, cwd, notes=notes, trusted=cwd_trusted(cwd)
    )  # a project's .mcp.json, only in a trusted directory, as the REPL reads it
    if not specs:
        return []
    manager = MCPManager(specs, log_dir=log_dir, warn=notes.append, call_timeout=20)
    try:
        await manager.connect_all()
    finally:
        await manager.aclose()
    rows = []
    for s in manager.status.values():
        what = f"{s.tools} tool(s)"
        if s.resources:
            what += f" · {s.resources} resource(s)"
        if s.prompts:
            what += f" · {s.prompts} prompt(s)"
        rows.append(
            Row(
                f"mcp {s.name}",
                "ok" if s.state == "ok" else "fail",
                (
                    f"{what} · {s.connect_ms:.0f} ms · {next(x.target for x in specs if x.name == s.name)}"
                    if s.state == "ok"
                    else f"{s.error}"
                ),
            )
        )
    rows += [Row("mcp", "info", note) for note in notes if "disabled" in note or "skipped" in note]
    return rows


def _print(rows: list[Row]) -> None:
    table = Table(title="metro doctor", show_lines=False, pad_edge=False)
    table.add_column("check", style="bold", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("detail", overflow="fold")
    style = {"ok": "green", "warn": "yellow", "fail": "red", "info": "dim"}
    for r in rows:
        table.add_row(r.check, f"[{style.get(r.status, 'white')}]{r.status}[/]", r.detail)
    Console().print(table)


async def run(cfg: Config, *, verbose: bool = False, cwd: Path | None = None) -> int:
    cwd = (cwd or Path.cwd()).resolve()
    pc = cfg.active_provider()
    rows: list[Row] = [
        Row(
            "provider",
            "info",
            f"{pc.name} -> {pc.base_url or 'api.anthropic.com'} model={pc.model}",
        )
    ]
    try:
        provider = build_provider(cfg, pc)
    except ConfigError as e:
        _print([*rows, Row("credentials", "fail", str(e))])
        return 1
    key = pc.resolve_key()
    rows.append(Row("credentials", "ok", f"key {_mask(key)} via {pc.auth}"))
    try:
        if isinstance(provider, OpenAIProvider):
            rows += await probe_openai(provider, OpenAIWire(provider), pc.model)
        else:
            wire = Wire(provider)  # type: ignore[arg-type]  # the Messages API's probes: the Anthropic wire alone
            rows += await probe_text(wire, pc.model, verbose)
            rows += await probe_tool_use(provider, wire, pc.model)  # type: ignore[arg-type]
            rows += await probe_cache(wire, pc.model)
            rows += await probe_thinking(wire, pc.model)
            rows += await probe_pruned_wire(provider, pc.model)  # type: ignore[arg-type]
            rows += await probe_earlier_thinking(provider, pc.model)  # type: ignore[arg-type]
            rows += await probe_limits(wire, pc.model)
    finally:
        await provider.close()
    rows += local_rows(cfg, cwd)
    rows += await mcp_rows(cfg, cwd, metro_dir() / "logs")  # the same logs the REPL writes a server's stderr to
    _print(rows)
    failed = [r for r in rows if r.status == "fail"]
    if failed:
        print(f"\n{len(failed)} failed check(s). `metro doctor` only reports: fix config or credentials, then re-run.")
    return 1 if failed else 0
