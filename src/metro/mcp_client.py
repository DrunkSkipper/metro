"""MCP client: stdio and streamable-HTTP servers from metro's config, ~/.metro/mcp.json and <cwd>/.mcp.json.

Uses the mcp 2.x `Client(...)` API. The `mcp` package is imported lazily (`--no-mcp` and `--version`
stay fast). Server stderr goes to ~/.metro/logs/mcp-<name>.log, never the terminal. A server that
fails to start is one warning line; the others are unaffected. The servers are owned by one task
(`_owned`): an anyio cancel scope must be exited by the task that entered it, while connect and
close may be requested from different tasks. An HTTP server (`type: "http"`, `url`, `headers`) is
the same `Client` over the SDK's `streamable_http_client`; its headers ride the SDK's own httpx
client, and `terminate_on_close` ends the session server-side when the manager closes.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from metro import __version__
from metro.config import Config, expand_vars, metro_dir
from metro.tools import ToolContext, ToolOutput, truncate
from metro.types import MAX_IMAGE_B64, ImageBlock

MAX_RESULT_CHARS = 30_000


@dataclass
class ServerSpec:
    """One MCP server as metro starts it: a stdio command (the process, its env, its cwd) or a
    streamable-HTTP endpoint (`url`, `headers`; the spec shape Claude Code's `mcp.json` uses:
    `type: "http"`). `is_http` says which; the manager connects the one that is set."""

    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    startup_timeout: float = 30.0
    trust: str | None = None  # read_only | all | none
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def is_http(self) -> bool:
        return bool(self.url)

    @property
    def target(self) -> str:
        """What it connects to, for a status line: the URL, or the command."""
        return self.url if self.is_http else " ".join([self.command, *self.args])


@dataclass
class ServerStatus:
    name: str
    state: str = "pending"  # pending | ok | failed
    tools: int = 0
    error: str | None = None
    connect_ms: float = 0.0


def _strip_refs(node: Any) -> Any:
    """Drop $ref/$defs and friends: the Messages API rejects them and MCP tools rarely need them."""
    if isinstance(node, dict):
        return {k: _strip_refs(v) for k, v in node.items() if not k.startswith("$")}
    if isinstance(node, list):
        return [_strip_refs(v) for v in node]
    return node


def sanitize_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}, "required": []}
    out = _strip_refs(dict(schema))
    out["type"] = "object"
    props = out.get("properties")
    out["properties"] = props if isinstance(props, dict) else {}
    required = out.get("required")
    out["required"] = [r for r in required if isinstance(r, str)] if isinstance(required, list) else []
    return out


def images_of(content: list[Any]) -> list[ImageBlock]:
    """The pictures in an MCP result: an image content block, or an embedded resource whose blob is one (a browser
    server's screenshot) — carried to the model as images (until 2026-12-08 they were dropped: "images arrive in a
    later phase"); one past `MAX_IMAGE_B64` is left out, and `format_content` names it."""
    out: list[ImageBlock] = []
    for block in content:
        kind = getattr(block, "type", type(block).__name__)
        data = mime = None
        if kind == "image":
            data, mime = getattr(block, "data", None), getattr(block, "mime_type", None)
        elif hasattr(block, "resource"):
            res = getattr(block, "resource", None)
            mime = getattr(res, "mimeType", None) or getattr(res, "mime_type", None)
            if str(mime or "").startswith("image/"):
                data = getattr(res, "blob", None)
        if isinstance(data, (str, bytes)) and isinstance(mime, str) and data:
            text = data.decode() if isinstance(data, bytes) else data
            if len(text) <= MAX_IMAGE_B64:
                out.append(ImageBlock(mime, text, bytes=len(text) * 3 // 4))
    return out


def format_content(content: list[Any], structured: Any) -> str:
    parts: list[str] = []
    for block in content:
        kind = getattr(block, "type", type(block).__name__)
        if kind == "text" or hasattr(block, "text"):
            parts.append(str(getattr(block, "text", "")))
        elif kind == "image":
            size = len(getattr(block, "data", "") or "")
            how = "too large to attach" if size > MAX_IMAGE_B64 else "attached to this result"
            parts.append(f"[image {getattr(block, 'mime_type', '?')}, {size} bytes base64 — {how}]")
        elif kind == "audio":
            parts.append(f"[audio {getattr(block, 'mime_type', '?')}; audio arrives in a later phase]")
        elif kind in ("resource", "embedded_resource") or hasattr(block, "resource"):
            res = getattr(block, "resource", None)
            text = getattr(res, "text", None) if res is not None else None
            parts.append(text if isinstance(text, str) else f"[resource {getattr(res, 'mime_type', getattr(res, 'uri', '?'))}]")
        else:
            try:
                parts.append(json.dumps(block.model_dump(), ensure_ascii=False, default=str)[:4000])
            except Exception:
                parts.append(str(block)[:4000])
    if structured and not (isinstance(structured, dict) and list(structured) == ["result"] and str(structured["result"]) in parts):
        # the SDK wraps plain return values as {"result": <text>} — that is the text again, not data
        parts.append(json.dumps(structured, ensure_ascii=False, default=str))
    return "\n".join(p for p in parts if p)


class MCPTool:
    def __init__(self, manager: MCPManager, server: str, tool: Any) -> None:
        self.manager = manager
        self.server = server
        self.tool_name = tool.name
        self.name = f"mcp__{server}__{tool.name}"
        self.description = (getattr(tool, "description", None) or f"MCP tool {tool.name} (server {server})").strip()
        self.input_schema = sanitize_schema(getattr(tool, "input_schema", None))
        ann = getattr(tool, "annotations", None)
        self.is_read_only = bool(ann is not None and getattr(ann, "read_only_hint", False))

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        return await self.manager.call(self.server, self.tool_name, args)


def _describe(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:300]


class MCPManager:
    def __init__(
        self,
        specs: list[ServerSpec],
        *,
        log_dir: Path,
        call_timeout: float = 120.0,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        self.specs = specs
        self.log_dir = log_dir
        self.call_timeout = call_timeout
        self._warn = warn
        self.status: dict[str, ServerStatus] = {s.name: ServerStatus(s.name) for s in specs}
        self._clients: dict[str, Any] = {}
        self._stack: AsyncExitStack | None = None
        # the servers' anyio cancel scopes must be exited by the task that entered them, and the
        # caller differs (the prompt task connects, a queued /clear closes): one task owns them all
        self._owner: asyncio.Task[None] | None = None
        self._calls: asyncio.Queue[tuple[Callable[[], Awaitable[Any]] | None, asyncio.Future[Any] | None]] = asyncio.Queue()
        # a server whose transport died (the daemon restarted under a call in flight): its client
        # answers `Connection closed` forever, so the stack is reopened by the next connect_all
        self._dead: set[str] = set()

    @property
    def connected(self) -> bool:
        return self._stack is not None and not self._dead

    @property
    def dead(self) -> list[str]:
        """The servers whose transport died and wait for the next `connect_all`."""
        return sorted(self._dead)

    async def _owned(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Run `fn` in the owner task and return its result (its exception is re-raised here). An owner
        that died — anyio's `Attempted to exit cancel scope in a different task` when a dead HTTP
        transport's generator is swept, 2026-12-06 — is replaced: a fresh owner for a fresh stack, never a
        queue onto a corpse (`connect_all` waited on one for good: the inbox hung, the chat went deaf)."""
        loop = asyncio.get_running_loop()
        if self._owner is None or self._owner.done():
            self._owner = loop.create_task(self._owner_loop())
        fut: asyncio.Future[Any] = loop.create_future()
        self._calls.put_nowait((fn, fut))
        return await fut

    async def _owner_loop(self) -> None:
        while True:
            fn, fut = await self._calls.get()
            if fn is None:
                return
            try:
                result = await fn()
            except asyncio.CancelledError:
                if fut is not None and not fut.done():
                    fut.cancel()
                raise  # the loop itself is being torn down
            except BaseException as e:
                if fut is not None and not fut.done():
                    fut.set_exception(e)
            else:
                if fut is not None and not fut.done():
                    fut.set_result(result)

    async def connect_all(self) -> list[MCPTool]:
        """Start every server, hand-shake, list tools; returns the metro tool wrappers. A stack with a
        dead server in it (`_dead`) is dropped first and every server connected again — the recovery
        a daemon restart needs (its call in flight came back `Connection closed`, 2026-12-05)."""
        if self._dead:
            await self._drop_dead()
        return await self._owned(self._connect_all)

    DEAD_CLOSE_S = 3.0  # a dead transport's close may hang in the SDK's terminate_session: bounded per attempt

    async def _drop_dead(self) -> None:
        """The stack with a dead server in it, closed in the owner task, bounded: the SDK's `__aexit__`
        awaits `terminate_session` (a DELETE the server that died never answers) before it cancels the
        transport's scope, and a dead manager's `aclose()` hung for good (measured, 2026-12-05: 20 s and
        still waiting). The owner is never abandoned — anyio insists the scope is exited by the task that
        entered it — so the owner stays on the hung close and whatever is queued next runs there after it
        (the transport's own httpx timeout ends the DELETE); the caller gets its answer at the deadline.
        When the close is done (`_stack` is None, `_dead` cleared), `connect_all` connects afresh.

        An owner that died on the close — a dead *HTTP* transport's generator, swept after the server
        went, raises `Attempted to exit cancel scope in a different task` inside the owner (2026-12-06:
        the inbox's `connect_all` then waited on the dead owner for good) — is let go: the next
        `_owned` starts a fresh one. The dead stack is not closed twice."""
        if self._owner is None or self._stack is None:
            return
        owner, stack = self._owner, self._stack
        try:
            await asyncio.wait_for(asyncio.shield(self._owned(self._aclose)), self.DEAD_CLOSE_S)
        except TimeoutError:
            if self._warn is not None:
                self._warn("an MCP server's dead connection took too long to close — it closes in the background")
        except RuntimeError:  # anyio's: the close was already running in the owner when the owner died
            pass
        if stack is not None and stack is self._stack and owner.done():
            # the owner died with the stack still open: the scope belongs to a task that is gone, so the
            # stack can never be closed properly — dropped, and a fresh owner opens a fresh stack
            self._stack = None
            self._clients.clear()
            self._dead.clear()
            self._owner = None

    async def _connect_all(self) -> list[MCPTool]:
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()
        try:
            # sequential on purpose: one server's failure must not take the others down
            for spec in self.specs:
                await self._connect(spec)
            tools: list[MCPTool] = []
            for spec in self.specs:
                client = self._clients.get(spec.name)
                if client is None:
                    continue
                try:
                    listed = await self._list_all(client)
                except Exception as e:
                    self._fail(spec.name, e)
                    continue
                self.status[spec.name].tools = len(listed)
                tools.extend(MCPTool(self, spec.name, t) for t in listed)
            self._dead.clear()
            return tools
        except BaseException:
            await self._aclose()
            raise

    async def _connect(self, spec: ServerSpec) -> None:
        t0 = time.monotonic()
        try:
            assert self._stack is not None
            if spec.is_http:
                client = await asyncio.to_thread(self._http_client, spec)
            else:
                client = self._stdio_client(spec)
            await self._stack.enter_async_context(client)
            self._clients[spec.name] = client
            self.status[spec.name] = ServerStatus(spec.name, "ok", connect_ms=(time.monotonic() - t0) * 1000)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._fail(spec.name, e)

    def _stdio_client(self, spec: ServerSpec) -> Any:
        from mcp import Client, Implementation, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.log_dir.mkdir(parents=True, exist_ok=True)
        log = open(self.log_dir / f"mcp-{spec.name}.log", "a", encoding="utf-8")  # closed by the stack
        assert self._stack is not None
        self._stack.callback(log.close)
        params = StdioServerParameters(
            command=spec.command,
            args=list(spec.args),
            env={**os.environ, **spec.env},
            cwd=spec.cwd,
        )
        return Client(
            stdio_client(params, errlog=log),
            read_timeout_seconds=spec.startup_timeout,
            client_info=Implementation(name="metro", version=__version__),
        )

    @staticmethod
    def _http_client(spec: ServerSpec) -> Any:
        """A streamable-HTTP server (the MCP spec's one HTTP transport, 2025-03-30 on; the SDK's
        `streamable_http_client` falls back to SSE against an older endpoint). The headers ride the
        SDK's own httpx client (`create_mcp_http_client`): its defaults — the timeouts, the
        redirects-off policy — are the protocol's, not ours. `terminate_on_close` ends the session
        server-side on `/clear` and exit, as the spec means a DELETE to."""
        from mcp import Client, Implementation
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        http = create_mcp_http_client(headers=dict(spec.headers))
        return Client(
            streamable_http_client(spec.url, http_client=http, terminate_on_close=True),
            read_timeout_seconds=spec.startup_timeout,
            client_info=Implementation(name="metro", version=__version__),
        )

    def _fail(self, name: str, e: BaseException) -> None:
        self.status[name] = ServerStatus(name, "failed", error=_describe(e))
        self._clients.pop(name, None)
        if self._warn is not None:
            self._warn(f"mcp: server '{name}' failed: {_describe(e)}")

    @staticmethod
    async def _list_all(client: Any) -> list[Any]:
        tools: list[Any] = []
        cursor = None
        while True:
            page = await client.list_tools(cursor=cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                return tools

    async def call(self, server: str, name: str, args: dict[str, Any]) -> ToolOutput:
        client = self._clients.get(server)
        if client is None:
            return ToolOutput(f"MCP server '{server}' is not connected", True)
        from mcp import MCPError
        from mcp_types import CONNECTION_CLOSED

        try:
            result = await client.call_tool(name, args, read_timeout_seconds=self.call_timeout)
        except MCPError as e:
            if getattr(e, "code", None) == CONNECTION_CLOSED:  # the SDK's constant lives in mcp_types, not mcp
                # the transport died under a call in flight (the daemon restarted): every later call would
                # answer the same in 0 ms against a server that is back — mark it, the next connect_all
                # reopens the stack (the inbox's loop calls it on a failed poll)
                self._dead.add(server)
                self.status[server] = ServerStatus(server, "failed", error="connection lost — reconnecting on the next call")
            return ToolOutput(f"MCP error from {server}/{name}: {getattr(e, 'message', e)}", True)
        except TimeoutError:
            return ToolOutput(f"MCP call timed out after {self.call_timeout:.0f}s: {server}/{name}", True)
        except Exception as e:
            return ToolOutput(f"{type(e).__name__} calling {server}/{name}: {e}", True)
        content, truncated = truncate(format_content(list(result.content or []), result.structured_content), MAX_RESULT_CHARS)
        return ToolOutput(content, bool(result.is_error), truncated, images=images_of(list(result.content or [])))

    async def reload(self, specs: list[ServerSpec]) -> tuple[list[str], list[MCPTool]]:
        """The specs as the config files have them now: the old stack closed, every server connected
        again with its new spec — all of them, the stack is one anyio scope (a single server's
        context cannot be exited alone) — and the tools re-listed. What changed is said by name
        (`reconnected telegram`, `added wiki`, `removed x`); an unchanged server reconnects silently.
        The trust level is per spec, so a `trust` edit in `mcp.json` is live after this (the user:
        "I've added telegram mcp to trusted, why it still asks permission?" — the specs were read
        once at build, 2026-12-04)."""
        old = {s.name: s for s in self.specs}
        new = {s.name: s for s in specs}
        notes = [f"reconnected {n}" for n, s in new.items() if n in old and old[n] != s]
        notes += [f"added {n}" for n in new if n not in old]
        notes += [f"removed {n}" for n in old if n not in new]
        self.specs = list(specs)
        return notes, await self._owned(self._reload)

    async def _reload(self) -> list[MCPTool]:
        await self._aclose()
        self.status.clear()
        return await self._connect_all()

    async def aclose(self) -> None:
        """The servers closed in the owner task, then the owner let go. A dead stack (`_dead`) is
        closed under the bounded attempt first (`_drop_dead`): a REPL whose daemon died under a poll
        must exit, not wait on a DELETE nobody answers."""
        if self._owner is None:
            return
        if self._dead:
            await self._drop_dead()  # bounded; a hung close goes on in its own task and is not waited for
            if self._owner is None:  # the owner died on it: nothing is left to close
                return
        await self._owned(self._aclose)
        owner, self._owner = self._owner, None
        self._calls.put_nowait((None, None))  # the owner exits after this
        await owner

    async def _aclose(self) -> None:
        if self._stack is not None:
            stack, self._stack = self._stack, None
            await stack.aclose()
        self._clients.clear()
        self._dead.clear()  # the stack is gone, dead or not; a manager with no stack is not dead

    def summary(self) -> list[str]:
        lines = []
        specs = {s.name: s for s in self.specs}
        for s in self.status.values():
            if s.state == "failed":
                lines.append(f"{s.name}: failed — {s.error}")
            elif s.state == "ok":
                lines.append(f"{s.name}: ok · {s.tools} tool(s) · {s.connect_ms:.0f} ms")
            else:
                lines.append(f"{s.name}: not connected")
            target = specs.get(s.name)
            if target is not None and target.is_http:
                lines[-1] += f" · {target.url}"  # an endpoint, not a process: what it talked to
        return lines


# --- server specs: the JSON files + metro's config -----------------------------------


def load_server_specs(
    cfg: Config, cwd: Path, home: Path | None = None, notes: list[str] | None = None, *, trusted: bool = False
) -> list[ServerSpec]:
    """metro `[mcp.servers.*]` wins by name; otherwise the JSON files: `~/.metro/mcp.json` — user
    scope `mcpServers`, and `projects/<cwd>.mcpServers` (Claude Code's local scope, same shape) —
    then `<cwd>/.mcp.json`, only in a trusted directory (`config.cwd_trusted`): a cloned repo can
    carry one, and a server is a process metro starts before any permission check."""
    notes = notes if notes is not None else []
    raw: dict[str, tuple[dict[str, Any], str]] = {}
    config_file = (home or metro_dir()) / "mcp.json"
    if config_file.is_file():
        data = _read_object(config_file, notes)
        _absorb(raw, notes, _object(data.get("mcpServers"), notes, f"{config_file}: mcpServers"), "user")
        # the local scope lives under projects/<cwd>.mcpServers
        project = _object(data.get("projects"), notes, f"{config_file}: projects").get(str(cwd.resolve()))
        if isinstance(project, dict):
            _absorb(raw, notes, _object(project.get("mcpServers"), notes, f"{config_file}: projects.mcpServers"), "local")
    project_file = cwd / ".mcp.json"
    if project_file.is_file():
        servers = _object(_read_object(project_file, notes).get("mcpServers"), notes, f"{project_file}: mcpServers")
        if trusted:
            _absorb(raw, notes, servers, "project")
        elif servers:
            notes.append(f"{project_file}: skipped, the directory is not trusted (/trust)")
    specs: dict[str, ServerSpec] = {}
    for name, (s, scope) in raw.items():
        if name in cfg.mcp_disabled:
            notes.append(f"{name}: disabled")
            continue
        if name in cfg.mcp_servers:
            continue
        specs[name] = _spec(name, s, scope)
    for name, s in cfg.mcp_servers.items():
        if name in cfg.mcp_disabled:
            notes.append(f"{name}: disabled")
            continue
        specs[name] = _spec(name, s, "metro")
    return list(specs.values())


def _read_object(path: Path, notes: list[str]) -> dict[str, Any]:
    """A JSON file that must hold an object (`mcp.json`, `.mcp.json`): anything else — unreadable,
    or valid JSON of another shape, `null` included — is no servers and a note, never a crash."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        notes.append(f"{path}: unreadable")
        return {}
    if not isinstance(data, dict):
        notes.append(f"{path}: not an object")
        return {}
    return data


def _object(value: Any, notes: list[str], where: str) -> dict[str, Any]:
    """A member that must be an object (`mcpServers`, `projects`): {} and a note when it is not;
    absent ({}) is nothing said."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        notes.append(f"{where}: not an object")
        return {}
    return value


HTTP_TYPES = ("http", "streamable-http", "streamable_http")  # Claude Code's spelling first


def _absorb(
    raw: dict[str, tuple[dict[str, Any], str]],
    notes: list[str],
    servers: dict[str, Any],
    scope: str,
) -> None:
    for name, s in servers.items():
        if not isinstance(s, dict):
            continue
        kind = str(s.get("type") or ("http" if s.get("url") else "stdio")).lower()
        if kind in HTTP_TYPES or (kind == "stdio" and s.get("url") and not s.get("command")):
            raw[name] = ({**s, "type": "http"}, scope)  # a URL without a type is an HTTP server
            continue
        if kind != "stdio":
            notes.append(f"{name} ({scope}): {kind} transport is not supported (stdio, http)")
            continue
        raw[name] = (s, scope)


def _spec(name: str, s: dict[str, Any], scope: str) -> ServerSpec:
    s = expand_vars(dict(s))
    common = dict(
        name=name,
        startup_timeout=float(s.get("startup_timeout") or 30.0),
        trust=str(s["trust"]) if s.get("trust") else None,
    )
    if str(s.get("type") or "").lower() == "http":
        url = str(s.get("url") or "")
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"MCP server '{name}' ({scope}) has no http(s) url")
        headers = s.get("headers") or {}
        if not isinstance(headers, dict):
            raise ValueError(f"MCP server '{name}' ({scope}): headers must be an object")
        return ServerSpec(url=url, headers={str(k): str(v) for k, v in headers.items()}, **common)
    command = str(s.get("command") or "")
    if not command:
        raise ValueError(f"MCP server '{name}' ({scope}) has no command")
    return ServerSpec(
        command=command,
        args=[str(a) for a in (s.get("args") or [])],
        env={str(k): str(v) for k, v in (s.get("env") or {}).items()},
        cwd=str(s["cwd"]) if s.get("cwd") else None,
        **common,
    )
