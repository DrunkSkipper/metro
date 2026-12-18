"""MCP client: stdio and streamable-HTTP servers from metro's config, ~/.metro/mcp.json and <cwd>/.mcp.json.

Uses the mcp 2.x `Client(...)` API. The `mcp` package is imported lazily (`--no-mcp` and `--version`
stay fast). Server stderr goes to ~/.metro/logs/mcp-<name>.log, never the terminal. A server that
fails to start is one warning line; the others are unaffected. The servers are owned by one task
(`_owned`): an anyio cancel scope must be exited by the task that entered it, while connect and
close may be requested from different tasks. An HTTP server (`type: "http"`, `url`, `headers`) is
the same `Client` over the SDK's `streamable_http_client`; its headers ride the SDK's own httpx
client, and `terminate_on_close` ends the session server-side when the manager closes.

Beside its tools, a server's resources (`read_resource`) and prompts (`get_prompt`) are listed at
connect — a list the server cannot answer is an absent capability, never a failed server.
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
from metro.config import Config, expand_vars, metro_dir, project_mcp_disabled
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
    resources: int = 0
    prompts: int = 0
    error: str | None = None
    connect_ms: float = 0.0


@dataclass
class McpResource:
    """A resource a server hands over by URI, or a template — its `{placeholders}` filled first."""

    server: str
    uri: str
    name: str
    description: str
    mime_type: str | None = None
    template: bool = False


@dataclass
class McpPrompt:
    """A prompt a server offers the user: `/server:name arg=value` asks for its messages — in Telegram
    `/server_name` (`flat`: its bot commands are lowercase letters, digits and underscores)."""

    server: str
    name: str
    description: str = ""
    arguments: list[tuple[str, bool]] = field(default_factory=list)  # (name, required), as declared

    @property
    def command(self) -> str:
        return f"{self.server}:{self.name}"

    @property
    def flat(self) -> str:
        return f"{self.server}_{self.name}"

    @property
    def signature(self) -> str:
        """The arguments as a command line names them: `name` for a required one, `[name]` for the rest."""
        return " ".join(n if req else f"[{n}]" for n, req in self.arguments)


@dataclass
class PromptReply:
    """What `prompts/get` came back with: the messages as one prompt and their pictures — or `error`, said
    to the user, and no turn."""

    text: str = ""
    images: list[ImageBlock] = field(default_factory=list)
    error: str | None = None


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


async def _pages(list_one: Callable[..., Awaitable[Any]], attr: str) -> tuple[list[Any], str | None]:
    """Every page of a list call, as `_list_all` walks the tools': (items, None), or what came and why
    the rest did not. A cancelled caller is left to propagate."""
    items: list[Any] = []
    cursor = None
    try:
        while True:
            page = await list_one(cursor=cursor)
            items.extend(getattr(page, attr, None) or [])
            cursor = getattr(page, "next_cursor", None)
            if not cursor:
                return items, None
    except Exception as e:
        return items, _describe(e)


def _cut(text: str, width: int) -> str:
    """One line, its runs of whitespace folded, cut to `width` with an ellipsis."""
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def _resource_text(res: Any, images: list[ImageBlock]) -> list[str]:
    """One resource's contents: its text; a picture to `images`; other bytes named."""
    text = getattr(res, "text", None)
    if isinstance(text, str):
        return [text]
    blob, mime = getattr(res, "blob", None) or "", getattr(res, "mime_type", None)
    if str(mime or "").startswith("image/") and blob and len(blob) <= MAX_IMAGE_B64:
        images.append(ImageBlock(mime, blob, bytes=len(blob) * 3 // 4))
        return [f"[image {mime}]"]
    return [f"[binary resource {mime or '?'}, {len(blob) * 3 // 4} bytes]"]


def _prompt_text(messages: list[Any], images: list[ImageBlock]) -> str:
    """A prompt's messages as one text: their text in order, a message that is not the user's tagged with
    its role; the pictures go to `images`, and everything else is named."""
    parts: list[str] = []
    for message in messages:
        role = getattr(message, "role", None) or "user"
        content = getattr(message, "content", None)
        said: list[str] = []
        for block in content if isinstance(content, list) else [content]:
            kind = getattr(block, "type", type(block).__name__)
            text = getattr(block, "text", None)
            if isinstance(text, str):
                said.append(text)
            elif kind == "image":
                data, mime = getattr(block, "data", None) or "", getattr(block, "mime_type", None)
                if isinstance(mime, str) and len(data) <= MAX_IMAGE_B64:
                    images.append(ImageBlock(mime, data, bytes=len(data) * 3 // 4))
                    said.append(f"[image {mime}]")
                else:
                    said.append(f"[image {mime or '?'} — too large to attach]")
            elif kind == "audio":
                said.append(f"[audio {getattr(block, 'mime_type', '?')}]")
            elif hasattr(block, "resource"):
                said.extend(_resource_text(block.resource, images))
            elif hasattr(block, "uri"):  # a resource_link: where it is, for ReadMcpResource
                desc = getattr(block, "description", None)
                said.append(f"[resource {getattr(block, 'uri', '')}" + (f": {desc}" if desc else "") + "]")
            else:
                try:
                    said.append(json.dumps(block.model_dump(), ensure_ascii=False, default=str)[:4000])
                except Exception:
                    said.append(str(block)[:4000])
        body = "\n".join(s for s in said if s)
        if body:
            parts.append(body if role == "user" else f'<message role="{role}">\n{body}\n</message>')
    return "\n\n".join(parts)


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
        self.deferred = False  # on the wire without its arguments (`app.Runtime._register_mcp` marks it; LoadArguments brings them)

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
        self.decorate: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None  # a front-end's last word on a call's arguments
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
        # a server that said its tool list changed (`notifications/tools/list_changed`, the handler on its
        # `Client`): named here, and the runtime reads the list again between two requests — never inside the
        # SDK's read loop, which that handler runs on
        self._changed: set[str] = set()
        # what each connected server offers beyond its tools, listed at connect (resources with their
        # templates, prompts); and a list that failed for another reason than `Method not found`, by server
        self.resources: dict[str, list[McpResource]] = {}
        self.prompts: dict[str, list[McpPrompt]] = {}
        self.unavailable: dict[tuple[str, str], str] = {}

    @property
    def connected(self) -> bool:
        return self._stack is not None and not self._dead

    @property
    def dead(self) -> list[str]:
        """The servers whose transport died and wait for the next `connect_all`."""
        return sorted(self._dead)

    def is_connected(self, server: str) -> bool:
        """The server's client is there to call (`_request` answers `is not connected` without one): the inbox
        reopens a manager that is neither dead nor connected — a reopen that failed (2026-12-18)."""
        return server in self._clients

    def mark_dead(self, server: str, why: str = "no answer — reconnecting") -> None:
        """A server is gone for good, on the caller's word: the next `connect_all` drops the stack and
        reconnects everything (`_request` does it itself when the transport says `Connection closed`). For
        a transport that says nothing: the daemon rebuilt under an idle poll, the poll held by a read
        timeout of `call_timeout` minutes, and the inbox deaf for the rest of the process (2026-12-09)."""
        if server in self._clients or server in {s.name for s in self.specs}:
            self._dead.add(server)
            self.status[server] = ServerStatus(server, "failed", error=why)

    async def _owned(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Run `fn` in the owner task and return its result (its exception is re-raised here). An owner
        that died — anyio's `Attempted to exit cancel scope in a different task` when a dead HTTP
        transport's generator is swept, 2026-12-06 — is replaced: a fresh owner for a fresh stack, never a
        queue onto a corpse (`connect_all` waited on one for good: the inbox hung, the chat went deaf).
        An owner let go on a hung close (`_drop_dead`) is left with the queue it had: a fresh owner gets a
        fresh one, so what is queued next never lands in the task that is still closing the old stack —
        which would enter the new stack from the wrong task (anyio's same error, 2026-12-18)."""
        loop = asyncio.get_running_loop()
        if self._owner is None or self._owner.done():
            self._calls = asyncio.Queue()
            self._owner = loop.create_task(self._owner_loop(self._calls))
        fut: asyncio.Future[Any] = loop.create_future()
        self._calls.put_nowait((fn, fut))
        return await fut

    async def _owner_loop(self, calls: asyncio.Queue[tuple[Callable[[], Awaitable[Any]] | None, asyncio.Future[Any] | None]]) -> None:
        while True:
            fn, fut = await calls.get()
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
        a daemon restart needs (its call in flight came back `Connection closed`, 2026-12-05). A close
        that outlives its bound leaves the owner to it and reconnects on a fresh one (`_drop_dead`)."""
        if self._dead:
            await self._drop_dead()
        return await self._owned(self._connect_all)

    async def tools_of(self, server: str) -> list[MCPTool]:
        """One connected server's tools, listed again from its live client (`/mcp on` after an `off`: the
        wrappers come back without a reconnect — the stack is one scope, a single server cannot be connected
        alone). Empty for a server that is not connected."""
        client = self._clients.get(server)
        if client is None:
            return []
        listed = await self._list_all(client)
        self.status[server].tools = len(listed)
        return [MCPTool(self, server, t) for t in listed]

    DEAD_CLOSE_S = 3.0  # a dead transport's close may hang in the SDK's terminate_session: bounded per attempt

    async def _drop_dead(self) -> None:
        """The stack with a dead server in it, closed in the owner task, bounded: the SDK's `__aexit__`
        awaits `terminate_session` (a DELETE the server that died never answers) before it cancels the
        transport's scope, and a dead manager's `aclose()` hung for good (measured, 2026-12-05: 20 s and
        still waiting). The owner is never abandoned — anyio insists the scope is exited by the task that
        entered it — so the owner stays on the hung close, and what is queued next must not be made
        to wait for it: past the deadline the owner is let go and the reconnect goes to a fresh one
        (2026-12-18: queued behind the hung close, `connect_all` never returned — the inbox answered
        `is not connected` every 60 s for good).
        When the close is done (`_stack` is None, `_dead` cleared), `connect_all` connects afresh.

        An owner that died on the close — a dead *HTTP* transport's generator, swept after the server
        went, raises `Attempted to exit cancel scope in a different task` inside the owner (2026-12-06:
        the inbox's `connect_all` then waited on the dead owner for good) — is let go: the next
        `_owned` starts a fresh one. The dead stack is not closed twice."""
        if self._owner is None or self._stack is None:
            return
        owner, stack = self._owner, self._stack
        hung = False
        try:
            await asyncio.wait_for(asyncio.shield(self._owned(self._aclose)), self.DEAD_CLOSE_S)
        except TimeoutError:
            hung = True  # the close outlived its bound: the owner is on it still, the stack already detached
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
        elif hung and self._owner is owner and not owner.done():
            # alive, on a close that did not end, with the stack detached before it hung (`_aclose` clears
            # it first): nothing this owner still holds is needed — its close lands on a stack nobody
            # references. Let go, and `_owned` starts a fresh owner for the reconnect; `_dead` stays set
            # until that reconnect clears it, so a caller that gives up meanwhile asks again
            self._clients.clear()
            self._owner = None

    async def _connect_all(self) -> list[MCPTool]:
        self.resources.clear()  # listed anew below: a server that fails this time offers nothing
        self.prompts.clear()
        self.unavailable.clear()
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
            for spec in self.specs:
                if spec.name in self._clients:
                    await self._list_rest(spec.name, self._clients[spec.name])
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
            client.message_handler = self._on_message(spec.name)  # the server's own word that its tools changed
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

    def _on_message(self, server: str) -> Callable[[Any], Awaitable[None]]:
        """The server's notifications. Its `tools/list_changed` names it here and nothing more: the handler
        runs on the SDK's read loop, which a `list_tools` from inside it would park (the SDK's own warning) —
        `refresh` reads the list again, between two requests."""

        async def on_message(message: Any) -> None:
            from mcp.types import ToolListChangedNotification  # lazy: the SDK is imported where it is used

            if isinstance(message, ToolListChangedNotification):
                self._changed.add(server)

        return on_message

    def take_changed(self) -> list[str]:
        """The servers that said their tools changed, the list emptied."""
        out = sorted(self._changed)
        self._changed.clear()
        return out

    async def refresh(self, server: str) -> list[MCPTool] | None:
        """One server's tools, read again as `connect_all` reads them. `None`: the server is not connected."""
        client = self._clients.get(server)
        if client is None:
            return None
        listed = await self._list_all(client)
        self.status[server].tools = len(listed)
        return [MCPTool(self, server, t) for t in listed]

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

    async def _list_rest(self, name: str, client: Any) -> None:
        """A connected server's resources and prompts, listed after its tools. Unlike a failed tool listing
        these never fail the server: most servers offer neither, and one that cannot answer a list — the
        plain `Method not found`, or a shape the SDK rejects (youtrack's `resources/list`, 2026-12-09) —
        has the capability absent, that is all. Only a failure that is not the plain one is kept
        (`unavailable`): `/mcp` says it, or a server's resources would have vanished without a word."""
        static, err = await _pages(client.list_resources, "resources")
        templates, terr = await _pages(client.list_resource_templates, "resource_templates")
        prompts, perr = await _pages(client.list_prompts, "prompts")
        for what, why in (("resources", err), ("templates", terr), ("prompts", perr)):
            if why and "Method not found" not in why:
                self.unavailable[(name, what)] = why
        self.resources[name] = [
            McpResource(name, r.uri, getattr(r, "name", None) or r.uri, r.description or "", r.mime_type) for r in static
        ]
        self.resources[name] += [
            McpResource(name, t.uri_template, getattr(t, "name", None) or t.uri_template, t.description or "", t.mime_type, True)
            for t in templates
        ]
        self.prompts[name] = [
            McpPrompt(name, p.name, p.description or "", [(a.name, bool(a.required)) for a in (p.arguments or [])]) for p in prompts
        ]
        self.status[name].resources = len(self.resources[name])
        self.status[name].prompts = len(self.prompts[name])

    async def _request(self, server: str, what: str, send: Callable[[Any], Awaitable[Any]]) -> Any | ToolOutput:
        """One request to a server with `call`'s failure handling: the exception comes back as the error
        output and a dead transport marks the server — nothing reaches the loop as a raise. `send` gets the
        client; a read or a prompt is bounded by the call timeout where it is called (the SDK's own bound
        is the connect's)."""
        client = self._clients.get(server)
        if client is None:
            return ToolOutput(f"MCP server '{server}' is not connected", True)
        from mcp import MCPError
        from mcp_types import CONNECTION_CLOSED

        try:
            return await send(client)
        except MCPError as e:
            if getattr(e, "code", None) == CONNECTION_CLOSED:  # the SDK's constant lives in mcp_types, not mcp
                # the transport died under a call in flight (the daemon restarted): every later call would
                # answer the same in 0 ms against a server that is back — mark it, the next connect_all
                # reopens the stack (the inbox's loop calls it on a failed poll)
                self._dead.add(server)
                self.status[server] = ServerStatus(server, "failed", error="connection lost — reconnecting on the next call")
            return ToolOutput(f"MCP error from {server}/{what}: {getattr(e, 'message', e)}", True)
        except TimeoutError:
            return ToolOutput(f"MCP call timed out after {self.call_timeout:.0f}s: {server}/{what}", True)
        except Exception as e:
            return ToolOutput(f"{type(e).__name__} calling {server}/{what}: {e}", True)

    async def call(self, server: str, name: str, args: dict[str, Any]) -> ToolOutput:
        if self.decorate is not None:
            args = self.decorate(server, name, args)
        result = await self._request(server, name, lambda c: c.call_tool(name, args, read_timeout_seconds=self.call_timeout))
        if isinstance(result, ToolOutput):
            return result
        content, truncated = truncate(format_content(list(result.content or []), result.structured_content), MAX_RESULT_CHARS)
        return ToolOutput(content, bool(result.is_error), truncated, images=images_of(list(result.content or [])))

    async def read_resource(self, server: str, uri: str) -> ToolOutput:
        """`resources/read` as a tool result (`_resource_text`): the text as it is, a picture as a picture.
        Never the SDK's response cache (`bypass`): a read answers the server as it is now, as a call does."""
        result = await self._request(server, uri, lambda c: asyncio.wait_for(c.read_resource(uri, cache_mode="bypass"), self.call_timeout))
        if isinstance(result, ToolOutput):
            return result
        images: list[ImageBlock] = []
        parts: list[str] = []
        for part in result.contents or []:
            parts.extend(_resource_text(part, images))
        content, truncated = truncate("\n".join(p for p in parts if p), MAX_RESULT_CHARS)
        return ToolOutput(content, False, truncated, images=images)

    async def get_prompt(self, server: str, name: str, arguments: dict[str, str]) -> PromptReply:
        """`prompts/get`: the server's messages as one prompt (`_prompt_text`) and their pictures — or
        `PromptReply.error`, said to the user, and no turn."""
        result = await self._request(server, name, lambda c: asyncio.wait_for(c.get_prompt(name, arguments), self.call_timeout))
        if isinstance(result, ToolOutput):
            return PromptReply(error=result.content)
        images: list[ImageBlock] = []
        return PromptReply(_prompt_text(list(result.messages or []), images), images)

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
        self.resources.clear()  # and closed servers offer nothing
        self.prompts.clear()

    @property
    def has_resources(self) -> bool:
        """Whether the resource tools are worth the model's while (`app.Runtime._register_mcp`)."""
        return any(self.resources.values())

    def all_resources(self) -> list[McpResource]:
        return [r for name in sorted(self.resources) for r in self.resources[name]]

    def all_prompts(self) -> list[McpPrompt]:
        return [p for name in sorted(self.prompts) for p in self.prompts[name]]

    def find_prompt(self, server: str, name: str) -> McpPrompt | None:
        return next((p for p in self.prompts.get(server, []) if p.name == name), None)

    def by_command(self, name: str) -> list[McpPrompt]:
        """The prompts a `/name` names: `server:prompt` names one; `server_prompt` (Telegram's spelling,
        `McpPrompt.flat`) every one whose server and name compose it — more than one where a server's name
        ends inside another's (`gitlab` + `review_merge_request`, `gitlab_review` + `merge_request`), for
        the caller to say so. Empty: no such prompt, or no such server."""
        if ":" in name:
            server, _, prompt = name.partition(":")
            found = self.find_prompt(server, prompt)
            return [found] if found is not None else []
        return [p for p in self.all_prompts() if p.flat == name]

    def offerings(self, server: str) -> list[str]:
        """`/mcp`'s rows under a server's line: its prompts as commands with their arguments, its resources
        by URI, and a list of its that failed for another reason than the plain `Method not found`."""
        rows: list[str] = []
        for p in self.prompts.get(server, []):
            row = f"  prompt /{p.command} {p.signature}".rstrip()
            rows.append(row + (f" — {_cut(p.description, 90)}" if p.description else ""))
        for r in self.resources.get(server, []):
            row = f"  {'template' if r.template else 'resource'} {r.uri}"
            rows.append(row + (f" — {_cut(r.description, 90)}" if r.description else ""))
        rows += [f"  {what}: not available — {_cut(why, 100)}" for (name, what), why in self.unavailable.items() if name == server]
        return rows

    def _line(self, s: ServerStatus) -> str:
        if s.state == "failed":
            line = f"{s.name}: failed — {s.error}"
        elif s.state == "ok":
            line = f"{s.name}: ok · {s.tools} tool(s)"
            line += f" · {s.resources} resource(s)" if s.resources else ""
            line += f" · {s.prompts} prompt(s)" if s.prompts else ""
            line += f" · {s.connect_ms:.0f} ms"
        else:
            line = f"{s.name}: not connected"
        specs = {x.name: x for x in self.specs}
        target = specs.get(s.name)
        if target is not None and target.is_http:
            line += f" · {target.url}"  # an endpoint, not a process: what it talked to
        return line

    def summary(self) -> list[str]:
        return [self._line(s) for s in self.status.values()]

    def report(self) -> list[str]:
        """`/mcp`'s rows: a server a line (`summary`), and under a connected one what it offers beyond its
        tools (`offerings`)."""
        lines: list[str] = []
        for s in self.status.values():
            lines.append(self._line(s))
            if s.state == "ok":
                lines.extend(self.offerings(s.name))
        return lines


# --- server specs: the JSON files + metro's config -----------------------------------


def load_server_specs(
    cfg: Config, cwd: Path, home: Path | None = None, notes: list[str] | None = None, *, trusted: bool = False
) -> list[ServerSpec]:
    """metro `[mcp.servers.*]` wins by name; otherwise the JSON files: `~/.metro/mcp.json` — user
    scope `mcpServers`, and `projects/<cwd>.mcpServers` (Claude Code's local scope, same shape) —
    then `<cwd>/.mcp.json`, only in a trusted directory (`config.cwd_trusted`): a cloned repo can
    carry one, and a server is a process metro starts before any permission check). `[mcp] disabled`
    is the user's; a project's `mcp.disabled` (`config.project_mcp_disabled`, trusted) adds to it."""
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
    disabled = set(cfg.mcp_disabled) | set(project_mcp_disabled(cwd, trusted=trusted))
    specs: dict[str, ServerSpec] = {}
    for name, (s, scope) in raw.items():
        if name in disabled:
            notes.append(f"{name}: disabled")
            continue
        if name in cfg.mcp_servers:
            continue
        specs[name] = _spec(name, s, scope)
    for name, s in cfg.mcp_servers.items():
        if name in disabled:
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
