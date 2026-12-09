"""`metro doctor`: live probe of the configured provider.

The compatibility report that drives the `[providers.*]` flags (thinking, cache_control,
max_tokens): SSE shapes, tool-input streaming, stop reasons, cache behaviour, limits,
error shapes, concurrency.
Never raises on provider failures — every check becomes a row.
"""

from __future__ import annotations

import asyncio
import base64
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anthropic
from rich.console import Console
from rich.table import Table

from metro.app import build_provider, compose_prompt
from metro.config import Config, ConfigError, cwd_trusted, metro_dir
from metro.instructions import load_instructions, load_memory_index, memory_dir
from metro.provider import AnthropicProvider
from metro.provider.anthropic_provider import describe
from metro.types import Message, Role, StopReason, ToolResultBlock, ToolSpec, ToolUseBlock, Usage, block_to_dict, user_message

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
    return f"{key[:6]}…{key[-4:]} ({len(key)} chars)" if len(key) > 14 else "***"


def _keys(u: Any) -> str:
    d = u.model_dump() if hasattr(u, "model_dump") else dict(u)
    return ", ".join(f"{k}={v}" for k, v in d.items() if v) or "(empty)"


def _err(e: BaseException) -> str:
    headers = getattr(e, "response", None)
    ra = headers.headers.get("retry-after") if headers is not None else None
    return describe(e)[:300] + (f" retry-after={ra}" if ra else "")


async def probe_text(client: anthropic.AsyncAnthropic, model: str, verbose: bool) -> list[Row]:
    rows: list[Row] = []
    seen: list[str] = []
    start_usage = None
    ttfb = 0.0
    try:
        t0 = time.monotonic()
        async with client.messages.stream(
            model=model,
            max_tokens=64,
            system=[{"type": "text", "text": "You are terse."}],
            messages=[{"role": "user", "content": "Reply with exactly: hi"}],
        ) as s:
            async for ev in s:
                if not seen:
                    ttfb = time.monotonic() - t0
                seen.append(ev.type)
                if ev.type == "message_start":
                    start_usage = ev.message.usage
            final = await s.get_final_message()
        rows.append(
            Row(
                "text stream",
                "ok",
                f"ttfb {ttfb * 1000:.0f} ms, stop={final.stop_reason}, events={', '.join(dict.fromkeys(seen))}",
            )
        )
        rows.append(
            Row(
                "usage fields",
                "ok",
                f"message_start: {_keys(start_usage)} | final: {_keys(final.usage)}",
            )
        )
        if verbose:
            rows.append(Row("text", "info", final.content[0].text if final.content else "(none)"))
    except Exception as e:
        rows.append(Row("text stream", "fail", _err(e)))
    return rows


async def probe_tool_use(provider: AnthropicProvider, client: anthropic.AsyncAnthropic, model: str) -> list[Row]:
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
        async with client.messages.stream(model=model, max_tokens=512, tools=tools, messages=messages) as s:
            async for ev in s:
                if ev.type == "raw_content_block_start" and getattr(ev.content_block, "type", "") == "tool_use":
                    start_input = ev.content_block.input
                elif ev.type == "content_block_delta" and ev.delta.type == "input_json_delta":
                    deltas += 1
            final = await s.get_final_message()
        uses = [b for b in final.content if getattr(b, "type", "") == "tool_use"]
        rows.append(
            Row(
                "tool_use",
                "ok" if uses and final.stop_reason == "tool_use" else "warn",
                f"stop={final.stop_reason}, "
                + (f"name={uses[0].name} input={uses[0].input}, " if uses else "")
                + (f"input streamed in {deltas} input_json_delta(s)" if deltas else "input buffered at content_block_start")
                + ("" if start_input in (None, {}) else f" (start input={start_input})"),
            )
        )
        messages.append({"role": "assistant", "content": [b.model_dump() for b in final.content]})
        messages.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": uses[0].id, "content": "pong"}],
            }
            if uses
            else {"role": "user", "content": "thanks"}
        )
        reply = await client.messages.create(model=model, max_tokens=64, tools=tools, messages=messages)
        text = "".join(getattr(b, "text", "") for b in reply.content)
        rows.append(Row("tool_result accepted", "ok", f"reply: {text[:80]!r}"))
        try:  # a picture the model can see (2026-12-08): a generated red disc on white
            picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": disc_png()}}
            seen = await client.messages.create(
                model=model,
                max_tokens=64,
                messages=[
                    {
                        "role": "user",
                        "content": [picture, {"type": "text", "text": "One short line: what shape and colour is in this picture?"}],
                    }
                ],
            )
            said = "".join(getattr(b, "text", "") for b in seen.content)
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


async def probe_cache(client: anthropic.AsyncAnthropic, model: str) -> list[Row]:
    system = [{"type": "text", "text": FILLER, "cache_control": {"type": "ephemeral"}}]
    msgs = [{"role": "user", "content": "Reply with one word: ready"}]
    try:
        first = await client.messages.create(model=model, max_tokens=16, system=system, messages=msgs)
        second = await client.messages.create(model=model, max_tokens=16, system=system, messages=msgs)
        u1, u2 = (
            Usage.from_dict(first.usage.model_dump()),
            Usage.from_dict(second.usage.model_dump()),
        )
        if u2.cache_read_input_tokens > 0:
            status, note = (
                "ok",
                f"cache_read={u2.cache_read_input_tokens} on the 2nd call (created {u1.cache_creation_input_tokens} on the 1st)",
            )
        else:
            status, note = (
                "warn",
                "accepted, but cache_read_input_tokens stays 0 (ignored by the endpoint?)",
            )
        return [Row("cache_control", status, note)]
    except Exception as e:
        return [Row("cache_control", "warn", "rejected: " + _err(e))]


async def probe_thinking(client: anthropic.AsyncAnthropic, model: str) -> list[Row]:
    for label, cfg in (
        ("adaptive", {"type": "adaptive"}),
        ("enabled/budget", {"type": "enabled", "budget_tokens": 1024}),
    ):
        try:
            m = await client.messages.create(
                model=model,
                max_tokens=2048,
                thinking=cfg,
                messages=[{"role": "user", "content": "What is 17 * 23? Answer with the number only."}],
            )
            blocks = [b.model_dump() for b in m.content]
            thinking = [b for b in blocks if b.get("type") in ("thinking", "redacted_thinking")]
            signed = sum(1 for b in thinking if b.get("signature") or b.get("data"))
            return [
                Row(
                    f"thinking ({label})",
                    "ok",
                    f"accepted; {len(thinking)} thinking block(s), {signed} signed; output_tokens={m.usage.output_tokens}",
                )
            ]
        except Exception as e:
            last = _err(e)
    return [Row("thinking", "warn", "both shapes rejected: " + last[:300])]


async def probe_pruned_wire(provider: AnthropicProvider, model: str) -> list[Row]:
    """The shape `prune.wire_messages` sends once a session has a second turn: an earlier turn's
    assistant tool_use without its thinking block (the provider's thinking is on), its result, then a
    new user message. Anthropic strips older thinking itself and bills nothing for it; an endpoint
    that insists on the block fails here, and `keep_thinking_turns = 0` is then the setting."""
    echo = ToolSpec(
        "echo",
        "Echo the text back.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    )
    messages = [
        user_message("Call the echo tool with text 'ping'."),
        Message(role=Role.ASSISTANT, content=[ToolUseBlock("toolu_pruned", "echo", {"text": "ping"})], stop_reason=StopReason.TOOL_USE),
        user_message(blocks=[ToolResultBlock("toolu_pruned", "pong")]),
        user_message("Reply with exactly: done"),
    ]
    check = "pruned wire (older thinking left out)"
    try:
        final = None
        async for ev in provider.stream(model=model, system="Use the tool when asked.", messages=messages, tools=[echo], max_tokens=256):
            if type(ev).__name__ == "MessageDone":
                final = ev.message
        return [
            Row(
                check,
                "ok" if final is not None else "warn",
                f"accepted, stop={final.stop_reason if final else None}, reply={(final.text if final else '')[:40]!r}",
            )
        ]
    except Exception as e:
        return [Row(check, "warn", "rejected: " + _err(e)[:220] + " — set keep_thinking_turns = 0")]


async def probe_limits(client: anthropic.AsyncAnthropic, model: str) -> list[Row]:
    rows: list[Row] = []
    try:
        m = await client.messages.create(model=model, max_tokens=128000, messages=[{"role": "user", "content": "Reply with: ok"}])
        rows.append(Row("max_tokens=128000", "ok", f"accepted (output_tokens={m.usage.output_tokens})"))
    except Exception as e:
        rows.append(Row("max_tokens=128000", "warn", _err(e)))
    try:
        await client.messages.create(model=model, max_tokens=16, messages=[])
        rows.append(Row("error shape (400)", "warn", "empty messages accepted?!"))
    except anthropic.APIStatusError as e:
        rows.append(
            Row(
                "error shape (400)",
                "ok",
                f"{type(e).__name__} status={e.status_code} {_err(e)[:160]}",
            )
        )
    except Exception as e:
        rows.append(Row("error shape (400)", "warn", _err(e)))
    try:
        await client.messages.create(model="metro-no-such-model", max_tokens=16, messages=[{"role": "user", "content": "hi"}])
        rows.append(Row("unknown model", "warn", "accepted?!"))
    except anthropic.APIStatusError as e:
        rows.append(Row("unknown model", "ok", f"{type(e).__name__} status={e.status_code}"))
    except Exception as e:
        rows.append(Row("unknown model", "warn", _err(e)))
    try:
        t0 = time.monotonic()
        results = await asyncio.gather(
            *[
                client.messages.create(
                    model=model,
                    max_tokens=16,
                    messages=[{"role": "user", "content": f"Reply with: {i}"}],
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
            "memory index",
            "ok" if idx else "info",
            f"{memory_dir(cwd) / 'MEMORY.md'}" + (" (present)" if idx else " (absent)"),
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
            f"thinking kept for {on_off(cfg.keep_thinking_turns)}, tool results in full for {on_off(cfg.keep_results_turns)}",
        )
    )
    return rows


async def mcp_rows(cfg: Config, cwd: Path, log_dir: Path) -> list[Row]:
    """One row per MCP server, connected as the REPL connects it (`MCPManager`): the tool, resource and
    prompt counts and what it talked to — a process, or an http endpoint. The live probe is the only place an http
    server's handshake is seen before a turn needs it (the acceptance of the HTTP transport,
    2026-12-03). `--no-mcp`: one row saying so; no servers: none."""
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
    client = provider.client
    try:
        rows += await probe_text(client, pc.model, verbose)
        rows += await probe_tool_use(provider, client, pc.model)
        rows += await probe_cache(client, pc.model)
        rows += await probe_thinking(client, pc.model)
        rows += await probe_pruned_wire(provider, pc.model)
        rows += await probe_limits(client, pc.model)
    finally:
        await provider.close()
    rows += local_rows(cfg, cwd)
    rows += await mcp_rows(cfg, cwd, metro_dir() / "logs")  # the same logs the REPL writes a server's stderr to
    _print(rows)
    failed = [r for r in rows if r.status == "fail"]
    if failed:
        print(f"\n{len(failed)} failed check(s). `metro doctor` only reports: fix config or credentials, then re-run.")
    return 1 if failed else 0
