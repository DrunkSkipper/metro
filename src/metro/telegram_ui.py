"""`metro telegram`: the headless Telegram front-end.

Prompts arrive as messages, turns run through the same AgentLoop, and every reply, status line and
permission button goes back through the Telegram MCP server (`metro mcp telegram --poll`) via
metro's own MCP client — MCP end to end, no tmux bridge, no Stop-hook pending markers.

Safety: only allowed chats are served (config + `--allow` + the shared chat-id file); `/cd` stays
inside `allowed_dirs`; a permission ask times out to Deny.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from metro.app import Runtime, build_runtime, expand_slash_skill, resume_runtime
from metro.config import Config, cwd_trusted, expand_path, metro_dir, session_label
from metro.mcp_client import MCPManager, ServerSpec, load_server_specs
from metro.permissions import PermissionPolicy
from metro.recap import count_line
from metro.session import SessionError, find_session, format_usage, list_sessions
from metro.status import StatusModel, human_tokens, render_telegram
from metro.telegram_api import TelegramError, code_span, read_chat_id, resolve_token
from metro.text import display_tool_name
from metro.types import (
    HookNotice,
    LoopError,
    PermissionRequest,
    RetryScheduled,
    TextDelta,
    TurnFinished,
)

PERMISSION_MODES = ("auto", "ask", "yolo", "read-only")

HELP = (
    "commands: /start (bind this chat to a session) · /new · /cd <dir> · /mode [auto|ask|yolo|read-only] · "
    "/stop (cancel the running turn) · /status · /usage · /sessions (the saved ones of this directory) · "
    "/resume <id>\n"
    "/oneshot <question> (answered outside the session, nothing kept) · /help\n"
    "anything else is a prompt; `/skill args` loads a skill"
)
POLL_SECONDS = 40
PULSE_EVERY_S = 30.0  # the busy heartbeat: a quarter of the daemon's 600 s TTL, often enough to type
_real_sleep = asyncio.sleep  # bound before any test patches `asyncio.sleep`: the pulse's pacing must be wall-clock


class BusError(Exception):
    pass


class Bus:
    """What the front-end needs from Telegram; the real one is the private MCP server."""

    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def poll(self, seconds: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def pulse(self, seconds: int) -> list[dict[str, Any]]:  # the busy heartbeat; only the daemon's bus has it
        return []

    async def send(self, text: str, header: str | None = None) -> None:
        raise NotImplementedError

    async def post_status(self, text: str) -> int:
        raise NotImplementedError

    async def edit(self, message_id: int, text: str, *, clear_keyboard: bool = False) -> bool:
        raise NotImplementedError

    async def ask(self, text: str, buttons: list[tuple[str, str]]) -> int:
        raise NotImplementedError

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        raise NotImplementedError


class MCPBus(Bus):
    """Telegram through metro's own MCP client. Two servers behind the same six calls: the private
    `metro mcp telegram --poll` child (stdio, `url` empty — the only poller then), or the dockerised
    daemon (`url` set — its poller is the only one; every call carries `session` so a reply to a
    message comes back to this instance, and the first line of every message is `name`)."""

    def __init__(
        self,
        token: str = "",
        *,
        url: str = "",
        allowed_chats: Sequence[str] = (),
        chat_id_file: Path | None = None,
        log_dir: Path | None = None,
        learn_first_chat: bool = False,
    ) -> None:
        if url:
            spec = ServerSpec("telegram", url=url, startup_timeout=30)
        else:
            # A frozen build (PyInstaller) is its own interpreter and has no `-m`: go through the verb.
            frozen = getattr(sys, "frozen", False)
            head = ["mcp", "telegram"] if frozen else ["-m", "metro.telegram_mcp"]
            args = [*head, "--poll"]
            if chat_id_file is not None:
                args += ["--chat-id-file", str(chat_id_file)]
            for chat in allowed_chats:
                args += ["--allow", str(chat)]
            if learn_first_chat:
                args.append("--learn")
            spec = ServerSpec("telegram", sys.executable, args, env={"METRO_BOT_TOKEN": token}, startup_timeout=60)
        self.url = url
        self.session = ""  # the daemon's routing key: set by the front-end once its runtime exists
        self.name = "metro"  # the instance's name, the first line of every message (the daemon's job)
        self.manager = MCPManager([spec], log_dir=log_dir or metro_dir() / "logs", call_timeout=POLL_SECONDS + 30)

    async def start(self) -> None:
        tools = await self.manager.connect_all()
        if not any(t.name == "mcp__telegram__poll_telegram" for t in tools):
            raise BusError("the telegram MCP server did not start: " + "; ".join(self.manager.summary()))

    async def stop(self) -> None:
        await self.manager.aclose()

    async def _call(self, tool: str, args: dict[str, Any]) -> str:
        if self.url and self.session and tool in ("send_telegram", "poll_telegram", "ask_permission"):
            args = {"session": self.session, **args}  # the daemon routes by it; the stdio server has no such argument
        out = await self.manager.call("telegram", tool, args)
        if out.is_error:
            raise BusError(out.content)
        return out.content

    async def poll(self, seconds: int) -> list[dict[str, Any]]:
        return json.loads(await self._call("poll_telegram", {"poll_seconds": seconds}))

    async def pulse(self, seconds: int) -> list[dict[str, Any]]:
        """A heartbeat while this instance's turn runs: the same call with `busy` — the daemon keeps the
        session live past its TTL and shows `typing` in the chat; the messages stay queued (the turn
        is not reading) and a tap on its own ask comes back (2026-12-04), handed to the caller."""
        if not self.url:
            return []
        out = await self._call("poll_telegram", {"poll_seconds": seconds, "busy": True})
        return json.loads(out) if out.strip().startswith("[") else []

    async def send(self, text: str, header: str | None = None) -> None:
        args: dict[str, Any] = {"text": text}
        if self.url:
            args["header"] = header or self.name  # the daemon stamps the instance's name: always the first line
        elif header:
            args["header"] = header
        await self._call("send_telegram", args)

    async def post_status(self, text: str) -> int:
        return int(await self._call("post_status", {"text": text}))

    async def edit(self, message_id: int, text: str, *, clear_keyboard: bool = False) -> bool:
        args: dict[str, Any] = {"message_id": message_id, "text": text}
        if clear_keyboard:
            args["clear_keyboard"] = True  # a decided permission ask: its buttons go with the answer
        return (await self._call("edit_telegram", args)) != "unchanged"

    async def ask(self, text: str, buttons: list[tuple[str, str]]) -> int:
        return int(await self._call("ask_permission", {"text": text, "buttons": [list(b) for b in buttons]}))

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        args: dict[str, Any] = {"callback_id": callback_id}
        if text:
            args["text"] = text
        try:
            await self._call("answer_callback", args)
        except BusError:
            pass  # the spinner may already have timed out client-side


@dataclass
class ChatState:
    chat_id: str
    cwd: Path
    mode: str
    queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    worker: asyncio.Task | None = None
    turn_task: asyncio.Task | None = None
    runtime: Runtime | None = None
    model: StatusModel | None = None
    pending: dict[str, tuple[asyncio.Future[str], int]] = field(default_factory=dict)  # call id -> (future, msg)
    session_id: str | None = None


MODE_LABELS = (
    ("auto", "auto — a classifier approves safe calls"),
    ("ask", "ask — every risky call asks"),
    ("yolo", "yolo — nothing asks"),
    ("read-only", "read-only — only read-only tools run"),
)


def unwrap_quote(text: str) -> str:
    """A prompt written as one `> ` quote block (the Claude-to-Claude convention) → plain text."""
    lines = text.split("\n")
    nonempty = [ln for ln in lines if ln.strip()]
    if nonempty and all(ln.startswith(">") for ln in nonempty):
        return "\n".join(ln[1:].lstrip() for ln in lines).strip()
    return text


class TelegramFrontend:
    def __init__(
        self,
        cfg: Config,
        cwd: Path,
        *,
        bus: Bus,
        allowed_chats: Sequence[str] = (),
        allowed_dirs: Sequence[Path] = (),
        status_interval: float = 2.0,
        permission_timeout: float = 300.0,
        state_file: Path | None = None,
        runtime_factory: Callable[..., Runtime] | None = None,
        out: Callable[[str], None] = lambda s: print(s, file=sys.stderr, flush=True),
    ) -> None:
        self.cfg = cfg
        self.cwd = cwd.resolve()
        self.bus = bus
        self.allowed_chats = {str(c).strip() for c in allowed_chats if str(c).strip()}
        self.allowed_dirs = [p.resolve() for p in allowed_dirs] or [self.cwd]
        self.status_interval = max(1.0, status_interval)
        self.permission_timeout = permission_timeout
        self.state_file = state_file or metro_dir() / "telegram.json"
        self._factory = runtime_factory or self._default_factory
        self._out = out
        self.chats: dict[str, ChatState] = {}
        self.bindings: dict[str, dict[str, Any]] = {}
        self.stopping = asyncio.Event()
        self.errors: list[str] = []
        self._tasks: set[asyncio.Task] = set()
        self._pulse: dict[str, asyncio.Task] = {}  # chat → the busy heartbeat while its turn runs

    # -- wiring ----------------------------------------------------------------------

    def _default_factory(self, cwd: Path, chat_id: str, session_id: str | None, mode: str) -> Runtime:
        from dataclasses import replace

        cfg = replace(self.cfg, permission_mode=mode)
        # an allowed dir is a trusted one: the project's .mcp.json servers and hooks load from a chat
        trusted = cwd_trusted(cwd) or any(cwd.resolve().is_relative_to(d) for d in self.allowed_dirs)
        rt: Runtime | None = None
        if session_id:
            try:
                meta = find_session(session_id)
                rt = resume_runtime(cfg, meta, cwd=cwd, frontend="telegram", trusted=trusted)
            except SessionError:
                pass
        rt = rt or build_runtime(cfg, cwd, frontend="telegram", chat_id=chat_id, trusted=trusted)
        if isinstance(self.bus, MCPBus) and self.bus.url:
            # the daemon routes by the session and names the instance: set as soon as the runtime is
            self.bus.session = rt.session.id
            self.bus.name = session_label(cwd, rt.session.id)
        return rt

    def _load(self) -> None:
        try:
            self.bindings = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            self.bindings = {}

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(self.bindings, indent=1))
        except OSError as e:
            self._out(f"telegram: cannot save bindings: {e}")

    def _allowed(self, chat_id: str) -> bool:
        return chat_id in self.allowed_chats

    def _state(self, chat_id: str) -> ChatState:
        if chat_id not in self.chats:
            bound = self.bindings.get(chat_id, {})
            self.chats[chat_id] = ChatState(
                chat_id=chat_id,
                cwd=Path(bound.get("cwd") or self.cwd),
                mode=bound.get("mode") or self.cfg.permission_mode,
                session_id=bound.get("session_id"),
            )
        return self.chats[chat_id]

    def _bind(self, state: ChatState) -> None:
        self.bindings[state.chat_id] = {
            "session_id": state.runtime.session.id if state.runtime else state.session_id,
            "cwd": str(state.cwd),
            "mode": state.mode,
        }
        self._save()

    async def _ensure_runtime(self, state: ChatState) -> Runtime:
        if state.runtime is None:
            state.model = StatusModel(cwd=state.cwd, mode=state.mode)
            state.runtime = self._factory(state.cwd, state.chat_id, state.session_id, state.mode)
            state.model.session_id = state.runtime.session.id
            state.model.model = state.runtime.loop.model
            state.model.resume_from(state.runtime.loop)  # a resumed chat keeps its ctx %, totals
            state.runtime.loop.on_activity = state.model.set_activity
            for note in await state.runtime.connect_mcp():
                await self.bus.send(f"metro: {note}")
            self._bind(state)
        return state.runtime

    def _reset_runtime(self, state: ChatState) -> None:
        state.session_id = None
        state.model = None
        state.runtime = None

    # -- main loop -----------------------------------------------------------------------

    async def run(self) -> int:
        await self.bus.start()
        self._load()
        chats = sorted(self.allowed_chats) or "(none)"
        self._out(f"metro telegram: listening · cwd {self.cwd} · allowed chats {chats}")
        backoff = 1.0
        try:
            while not self.stopping.is_set():
                try:
                    updates = await self.bus.poll(POLL_SECONDS)
                except BusError as e:
                    self._out(f"telegram: poll failed: {e} — retrying in {backoff:.0f}s")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                    continue
                backoff = 1.0
                for upd in updates:
                    self._dispatch(upd)
        finally:
            # in a task of its own, shielded: a cancelled `run` (Ctrl-C, `asyncio.run`'s shutdown,
            # a test's `stop()`) re-raises at its first await, and the runtimes were never closed —
            # their MCP owner task outlived the loop and every such test hung (2026-12-03)
            await asyncio.shield(asyncio.ensure_future(self._shutdown()))
        return 1 if self.errors else 0

    async def _shutdown(self) -> None:
        self.stopping.set()
        running = [(t) for s in self.chats.values() for t in (s.turn_task, s.worker) if t and not t.done()]
        for task in running:
            task.cancel()
        if running:  # the cancelled turns' `finally` ran before the close below: nothing is still streaming
            await asyncio.gather(*running, return_exceptions=True)
        for state in self.chats.values():
            if state.runtime is not None:
                await state.runtime.aclose(reason="telegram exit")
        await self.bus.stop()

    def _dispatch(self, upd: dict[str, Any]) -> None:
        chat_id = str(upd.get("chat_id") or "")
        if not self._allowed(chat_id):
            self._out(f"telegram: ignored {upd.get('kind')} from chat {chat_id!r} (not allowed)")
            return
        if upd.get("kind") == "callback":
            self._callback(upd)
            return
        text = str(upd.get("text") or "").strip()
        if not text:
            return
        if text.startswith("/"):
            self._spawn(self._command(self._state(chat_id), text))
            return
        self._enqueue(self._state(chat_id), unwrap_quote(text))

    def _enqueue(self, state: ChatState, text: str) -> None:
        if state.worker is None or state.worker.done():
            state.worker = asyncio.create_task(self._worker(state))
        state.queue.put_nowait(text)

    async def _worker(self, state: ChatState) -> None:
        while True:
            text = await state.queue.get()
            state.turn_task = asyncio.create_task(self._turn(state, text))
            try:
                await state.turn_task
            except asyncio.CancelledError:
                # a `/stop` cancelled the turn under us: it is this worker that goes on to the
                # next prompt. A cancel meant for *this* task must end it — swallowing that one
                # left a zombie the shutdown's `gather` waited on forever (2026-12-03).
                if asyncio.current_task().cancelling():
                    raise
                await asyncio.wait_for(state.turn_task, 5) if not state.turn_task.done() else None
            state.turn_task = None

    # -- commands --------------------------------------------------------------------------

    async def _command(self, state: ChatState, text: str) -> None:
        name, _, args = text[1:].strip().partition(" ")
        name, args = name.split("@")[0].lower(), args.strip()
        try:
            if name == "start":
                rt = await self._ensure_runtime(state)
                await self.bus.send(f"metro {rt.session.id} ready · cwd `{state.cwd}` · mode {state.mode}\n{HELP}")
            elif name == "new":
                if state.runtime is not None:
                    await state.runtime.aclose(reason="/new")  # the record and the SessionEnd hooks: the one way
                self._reset_runtime(state)
                rt = await self._ensure_runtime(state)
                await self.bus.send(f"new session {rt.session.id} · cwd `{state.cwd}`")
            elif name == "cd":
                target = expand_path(args or ".").resolve()
                if any(target.is_relative_to(d) for d in self.allowed_dirs):
                    state.cwd = target
                    if state.runtime is not None:
                        await state.runtime.aclose(reason="/cd")
                        self._reset_runtime(state)
                    await self.bus.send(f"cwd set to {target} (next prompt starts a new session there)")
                else:
                    await self.bus.send(f"not allowed: {target} is outside {', '.join(map(str, self.allowed_dirs))}")
                self._bind(state)
            elif name == "mode":
                if not args.strip():
                    rows = [[f"{'● ' if m == state.mode else ''}{label}", f"mode:{m}"] for m, label in MODE_LABELS]
                    await self.bus.ask("Permission mode:", rows)  # a tap: `_callback` reads `mode:<name>`
                else:
                    await self._set_mode(state, args)
            elif name == "stop":
                if state.turn_task and not state.turn_task.done():
                    state.turn_task.cancel()
                    while not state.queue.empty():
                        state.queue.get_nowait()
                    await self.bus.send("cancelling the running turn")
                else:
                    await self.bus.send("nothing is running")
            elif name == "status":
                if state.model and state.model.activity:
                    await self.bus.send(render_telegram(state.model))
                else:
                    await self.bus.send(f"idle · cwd `{state.cwd}` · mode {state.mode}")
            elif name == "usage":
                if state.runtime is None:
                    await self.bus.send("no session yet — /start")
                else:
                    loop = state.runtime.loop
                    await self.bus.send(
                        f"turns {loop.turn} · "
                        + format_usage(
                            loop.usage.total_input,
                            loop.usage.output_tokens,
                            loop.usage.cache_read_input_tokens,
                            loop.cost_usd,
                        )
                        + f" · ctx {state.model.ctx_pct:.0f}%"
                        if state.model
                        else ""
                    )
            elif name == "sessions":
                metas = list_sessions(cwd=state.cwd, limit=5)
                await self.bus.send("\n".join(f"{m.id} · {m.turns} turns · {m.first_prompt}" for m in metas) or "no sessions")
            elif name == "resume":
                meta = find_session(args or "latest", cwd=state.cwd)
                if state.runtime is not None:
                    await state.runtime.aclose(reason="/resume")  # this transcript is left: its record and hooks
                state.session_id = meta.id
                state.runtime = None
                state.model = None
                rt = await self._ensure_runtime(state)
                await self.bus.send(f"resumed {rt.session.id} ({len(rt.loop.messages)} messages)")
            elif name == "help":
                await self.bus.send(HELP)
            elif name == "oneshot":
                if not args:
                    await self.bus.send("usage: /oneshot <question> — answered outside the session, nothing kept")
                    return
                rt = await self._ensure_runtime(state)
                if state.turn_task and not state.turn_task.done():
                    await self.bus.send("a turn is running — /oneshot waits for it; /stop cancels it")
                    return
                # on `turn_task` like a turn: `/stop` cancels it, and the worker's next prompt waits
                state.turn_task = asyncio.current_task()
                try:
                    await self._oneshot(state, rt, args)
                finally:
                    if state.turn_task is asyncio.current_task():
                        state.turn_task = None
            else:
                rt = await self._ensure_runtime(state)
                expanded = expand_slash_skill(rt, f"/{name} {args}".strip())
                if expanded == f"/{name} {args}".strip():
                    await self.bus.send(f"unknown command or skill: /{name} — /help")
                    return
                self._enqueue(state, expanded)
        except (SessionError, BusError, TelegramError) as e:
            msg = str(e)
            await self._swallow(lambda: self.bus.send(f"error: {msg}"))

    # -- a turn ------------------------------------------------------------------------------

    async def _turn(self, state: ChatState, text: str) -> None:
        try:
            rt = await self._ensure_runtime(state)
        except Exception as e:
            self.errors.append(str(e))
            msg = f"cannot start a session: {e}"
            await self._swallow(lambda: self.bus.send(msg))
            return
        model = state.model
        assert model is not None
        loop = rt.loop
        first = len(loop.messages)  # the turn's messages: the recap's range
        model.turn = loop.turn + 1
        model.api_turn = 0
        model.set_activity("thinking…")
        status_id = await self._swallow(lambda: self.bus.post_status("⏳ " + render_telegram(model)))
        ticker = asyncio.create_task(self._ticker(state, status_id))
        pulse = asyncio.create_task(self._pulse_loop(state))  # busy for the daemon: typing in the chat, the TTL held
        pieces: list[str] = []
        error: str | None = None
        try:
            async for ev in loop.run_turn(text):
                model.observe(ev, chars=loop.streamed_chars)  # the counts every front-end keeps
                if isinstance(ev, TurnFinished) and ev.cancelled:
                    error = "cancelled"
                elif isinstance(ev, TextDelta):
                    pieces.append(ev.text)
                elif isinstance(ev, PermissionRequest):
                    await self._permission(state, ev)
                elif isinstance(ev, LoopError):
                    error = ev.message
                elif isinstance(ev, RetryScheduled):
                    await self._swallow(lambda ev=ev: self.bus.send(f"⟳ retry {ev.attempt} in {ev.delay_s:.0f}s — {ev.reason}"))
                elif isinstance(ev, HookNotice):
                    await self._swallow(lambda ev=ev: self.bus.send(f"⚠ {ev.text}"))
        finally:
            ticker.cancel()
            pulse.cancel()
            model.end_turn()
            model.set_activity(None)
        answer = "".join(pieces).strip()
        if answer:
            await self._swallow(lambda: self.bus.send(answer))
        if error:
            await self._swallow(lambda: self.bus.send(f"✗ {error}"))
        if status_id:
            tail = f" · ⏹ {error}" if error else ""
            summary = (
                f"✅ turn {model.turn} · {model.api_turn} api turn(s) · "
                f"in {human_tokens(model.tokens_in)} · out {human_tokens(model.tokens_out)}{tail}"
            )
            if model.cost_usd:
                summary += f" · ${model.cost_usd:.4f}"
            # the turn's count under the receipt: the answer was sent as its own message above, so the
            # receipt does not quote it again (the terminal's rows do — there the answer is the row above)
            count = count_line(loop.messages[first:])
            if count:
                summary += f"\n  ↳ {count}"
            await self._swallow(lambda: self.bus.edit(status_id, summary))

    async def _ticker(self, state: ChatState, status_id: int | None) -> None:
        assert state.model is not None
        while True:
            await asyncio.sleep(self.status_interval)
            if status_id:
                chars = state.runtime.loop.streamed_chars if state.runtime else 0
                text = "⏳ " + render_telegram(state.model, chars=chars)
                await self._swallow(lambda text=text: self.bus.edit(status_id, text))

    async def _pulse_loop(self, state: ChatState) -> None:
        """While the turn runs: the busy heartbeat every quarter of the daemon's TTL (the typing
        indicator and the session's liveness ride it); it ends with the turn. A tap the heartbeat
        brings back is dispatched here — never dropped. Its sleep is the real
        one (`_real_sleep`): a test that makes `sleep` instant would turn this into a hot loop that
        starves the turn it beats for (2026-12-03)."""
        while True:
            for rec in await self._swallow(lambda: self.bus.pulse(0)) or []:
                if rec.get("kind") == "callback":  # won from the worker's poll: the ask is waiting on it
                    self._callback(rec)
            await _real_sleep(PULSE_EVERY_S)

    async def _oneshot(self, state: ChatState, rt: Runtime, question: str) -> None:
        """A side question outside the session: `loop.ask` — no tools, no transcript, nothing recorded.
        Rendered like a turn (the status post, the answer, the closing line), through the same
        cancel path: a `/stop` during it cancels `turn_task`."""
        model = state.model
        assert model is not None
        loop = rt.loop
        model.set_activity("answering")
        status_id = await self._swallow(lambda: self.bus.post_status("⏳ oneshot · thinking…"))
        pieces: list[str] = []
        error: str | None = None
        try:
            async for ev in loop.ask(question):
                model.observe(ev, chars=loop.streamed_chars)
                if isinstance(ev, TextDelta):
                    pieces.append(ev.text)
                elif isinstance(ev, LoopError):
                    error = ev.message
        finally:
            model.set_activity(None)
        answer = "".join(pieces).strip()
        if answer:
            await self._swallow(lambda: self.bus.send(answer))
        if error:
            await self._swallow(lambda: self.bus.send(f"✗ {error}"))
        if status_id:
            await self._swallow(lambda: self.bus.edit(status_id, f"✅ oneshot{' · ⏹ ' + error if error else ''}"))

    async def _permission(self, state: ChatState, req: PermissionRequest) -> None:
        assert state.runtime is not None
        policy: PermissionPolicy = state.runtime.loop.permissions
        if state.mode == "yolo":
            req.future.set_result(True)
            return
        if state.mode == "read-only":
            req.future.set_result(False)  # the policy denies the rest; an ask is never posted in this mode
        hint = policy.always_hint(req.call)
        buttons = [
            ("Allow", f"allow:{req.call.id}"),
            ("Deny", f"deny:{req.call.id}"),
            (f"Always {hint}… (session)" if hint else "Always (session)", f"always:{req.call.id}"),
        ]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        why = f"\n*auto-check: {req.reason}*" if req.reason else ""  # Markdown: the server converts
        msg_id = await self._swallow(
            lambda: self.bus.ask(f"⚠ **{display_tool_name(req.call.name)}**\n{code_span(req.preview)}{why}\nAllow?", buttons)
        )
        if msg_id is None:
            req.future.set_result(False)  # no TTY equivalent here: a chat we cannot reach cannot allow
            return
        state.pending[req.call.id] = (fut, msg_id)
        decision = "timeout"
        try:
            decision = await asyncio.wait_for(fut, timeout=self.permission_timeout)
        except TimeoutError:
            pass
        finally:
            state.pending.pop(req.call.id, None)
        allowed = decision in ("allow", "always")
        if decision == "always":
            policy.grant(req.call)
        await self._swallow(
            lambda: self.bus.edit(
                msg_id,
                f"⚠ **{display_tool_name(req.call.name)}**: {code_span(req.preview[:200])}\n→ {decision.upper()}",
                clear_keyboard=True,
            )
        )
        if not req.future.done():
            req.future.set_result(allowed)

    def _callback(self, upd: dict[str, Any]) -> None:
        data = str(upd.get("data") or "")
        action, _, call_id = data.partition(":")
        state = self._state(str(upd["chat_id"]))
        if data.startswith("mode:"):  # a tap on `/mode`'s keyboard: no permission ask of this chat's is it
            mode = data[len("mode:") :]
            self._spawn(self._swallow(lambda: self.bus.answer(str(upd["callback_id"]), mode)))
            self._spawn(self._set_mode(state, mode))
            return
        entry = state.pending.get(call_id)
        if entry is None:
            self._spawn(self._swallow(lambda: self.bus.answer(str(upd["callback_id"]), "expired")))
            return
        fut, _ = entry
        self._spawn(self._swallow(lambda: self.bus.answer(str(upd["callback_id"]), action.title())))
        if not fut.done():
            fut.set_result(action)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        """Fire-and-forget with a kept reference (the loop may otherwise drop the task)."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _set_mode(self, state: ChatState, mode: str) -> None:
        """`/mode <name>`'s body, shared with the keyboard's callback: the live policy takes it at once
        (a turn that is asking right now is unaffected — its ask was decided under the old mode)."""
        if mode not in PERMISSION_MODES:
            await self.bus.send(f"usage: /mode {'|'.join(PERMISSION_MODES)}")
            return
        state.mode = mode
        if state.runtime is not None and state.runtime.loop.permissions is not None:
            state.runtime.loop.permissions.mode = mode
        await self.bus.send(f"mode set to {mode}")
        self._bind(state)

    async def _swallow(self, coro_factory: Callable[[], Awaitable[Any]]) -> Any:
        """Telegram delivery problems must never break a turn; None means 'not delivered'."""
        try:
            return await coro_factory()
        except (BusError, TelegramError) as e:
            self._out(f"telegram: {e}")
            return None


async def run_telegram(cfg: Config, cwd: Path, *, allow: Sequence[str] = (), bus: Bus | None = None) -> int:
    tg = cfg.telegram
    # the dockerised daemon, when configured: it polls (so this process starts no poller — a second
    # one is a 409 from Telegram), it holds the token, and its whitelist is the gate: nothing below
    # needs the token or the chat filter then
    url = telegram_daemon_url(cfg, cwd)
    token = ""
    if bus is None and not url:
        try:
            token = resolve_token(
                str(tg.get("token_env") or "METRO_BOT_TOKEN"),
                str(tg.get("fallback_token_env") or "TELEGRAM_BOT_TOKEN"),
            )
        except TelegramError as e:
            print(
                f"metro telegram: {e} (metro needs its own bot while the old bridge polls: Telegram answers a second poller with 409)",
                file=sys.stderr,
            )
            return 2
    # the default follows METRO_DIR, the same path `metro mcp telegram` falls back to
    chat_file = expand_path(str(tg.get("chat_id_file") or metro_dir() / "telegram_chat_id"))
    allowed = {str(c) for c in [*tg.get("allowed_chats", []), *allow] if str(c).strip()}
    if chat_file.exists():
        learned = read_chat_id(chat_file)
        if learned:
            allowed.add(learned)
    if tg.get("chat_id"):
        allowed.add(str(tg["chat_id"]))
    allowed_dirs = [expand_path(p) for p in tg.get("allowed_dirs", [])] or [cwd]
    if not bus:
        if url:
            bus = MCPBus(url=url, log_dir=metro_dir() / "logs")
        else:
            bus = MCPBus(
                token,
                allowed_chats=sorted(allowed),
                chat_id_file=chat_file,
                learn_first_chat=bool(tg.get("learn_first_chat", False)),
            )
    frontend = TelegramFrontend(
        cfg,
        cwd,
        bus=bus,
        allowed_chats=sorted(allowed),
        allowed_dirs=allowed_dirs,
        status_interval=float(tg.get("status_interval") or 2.0),
        permission_timeout=float(tg.get("permission_timeout") or 300.0),
    )
    return await frontend.run()


class TelegramInbox:
    """The REPL's Telegram ear: polls the daemon while the prompt is idle and hands each record to
    the REPL as an input — a message runs as the next turn (a prompt, a `/command`, a `!` line, as
    if typed; its `> ` echo says it came from Telegram), a callback resolves the pending permission
    ask. While a turn runs only the `busy` heartbeat goes out: the daemon keeps the messages (and
    holds the session in `/sessions`) and the inbox takes them when the prompt is idle again — so a
    message sent during a turn is the *next* turn, as a queued command is — and it brings back a
    tap on the turn's own ask, which resolves it (the ask waits on that tap). Over the REPL's own MCP
    client (`rt.mcp`): the daemon is already connected for `send_telegram`; this adds no connection.
    """

    def __init__(
        self,
        mcp: Any,
        session: str,
        *,
        on_input: Callable[[str], None],
        on_callback: Callable[[dict[str, Any]], None],
        busy: Callable[[], bool] = lambda: False,
        pulse_seconds: int = 30,
    ) -> None:
        self.mcp = mcp  # the REPL's MCPManager
        self.session = session
        self.on_input = on_input
        self.on_callback = on_callback
        self.busy = busy  # a turn runs under the REPL, or a taken message is not run yet: the inbox must not take what nothing is reading
        self.pulse_seconds = pulse_seconds  # the busy heartbeat's period: a quarter of the daemon's TTL
        self.poll_seconds = 40
        # one id per connection, told to the daemon with every poll: what this process took is kept
        # until it asks again, and a restart's successor — a new id — is handed what was taken and
        # not run ("you did not get last tg message because of restart", 2026-12-05)
        self.client = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._task: asyncio.Task[None] | None = None
        self._poll: asyncio.Task[Any] | None = None  # the heartbeat in flight
        self._wake = asyncio.Event()
        self.polls = 0  # for the tests: polls made

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="telegram-inbox")

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._poll is not None:
            self._poll.cancel()

    def kick(self) -> None:
        """The REPL's turn task ended — the prompt is idle again: leave the parked idle wait, or the
        heartbeat raced against this event, and poll as idle now. From the turn task's done callback:
        by then `busy` is false (a kick from inside the turn would find it still true)."""
        self._wake.set()

    async def _run(self) -> None:
        backoff = 1.0
        while True:
            self._wake.clear()
            try:
                if getattr(self.mcp, "dead", []):  # the daemon restarted under a poll in flight: the client is dead for good — reopen it
                    await self.mcp.connect_all()
                    backoff = 1.0
                if self.busy():
                    # a turn runs: its messages stay queued (the turn is not reading); the heartbeat keeps
                    # the session in `/sessions` and the typing indicator going — and brings back a tap on
                    # the turn's own ask, which resolves it. Nothing came back until 2026-12-04, so the
                    # REPL's own ask waited for a tap that could not arrive before the turn ended
                    await self._heartbeat()
                    continue
                out = await self.mcp.call(
                    "telegram",
                    "poll_telegram",
                    {"session": self.session, "poll_seconds": self.poll_seconds, "client": self.client},
                )
                if out.is_error:
                    raise RuntimeError(out.content)
                records = json.loads(out.content)
                self.polls += 1
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the daemon down, a bad payload: said once a backoff, never fatal to the REPL
                # said, because it was silent: a turn whose every beat failed aged its session out of the
                # daemon's table, and a message sent mid-turn was answered "no session" (2026-12-05) —
                # the inbox went on retrying and nothing on this side said so
                if backoff == 1.0 or int(backoff) in (8, 60):
                    print(
                        f"telegram: the inbox's poll failed — {type(e).__name__}: {e} (retrying in {backoff:.0f}s)",
                        file=sys.stderr,
                        flush=True,
                    )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            for rec in records:
                if rec.get("kind") == "callback":
                    self.on_callback(rec)
                elif rec.get("kind") == "message":
                    text = (rec.get("text") or "").strip()
                    if text:
                        self.on_input(text)
            if not records and not self.busy():
                # nothing came: wait for a kick (the prompt went idle) — never past the moment a turn
                # starts under the wait. `kick` had no caller: the inbox parked for the rest of the
                # process, no heartbeat went out while the turn ran, the daemon forgot the session
                # after its TTL and swept the tap on the turn's own ask — "No metro instance took a
                # button press" (2026-12-05; the routing fix of 12-04 held: nothing was polling)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self.pulse_seconds)

    async def _heartbeat(self) -> None:
        """One busy heartbeat: a long poll for a tap on the turn's own ask — the call keeps the session in
        `/sessions` and the typing indicator going — raced against `kick`: a turn that ends under it sends
        the loop to the idle poll at once, and the call in flight finishes on its own, its taps still handed
        over. Until 2026-12-05 the heartbeat returned at once and the inbox slept a pulse (30 s) between
        them: a tap on the turn's ask waited up to 30 s."""
        started = asyncio.get_running_loop().time()
        poll = asyncio.ensure_future(
            self.mcp.call(
                "telegram",
                "poll_telegram",
                {"session": self.session, "poll_seconds": self.pulse_seconds, "busy": True, "client": self.client},
            )
        )
        self._poll = poll
        woken = asyncio.ensure_future(self._wake.wait())
        try:
            await asyncio.wait({poll, woken}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            poll.cancel()  # the inbox is stopped: the call goes with it
            raise
        finally:
            woken.cancel()
            self._poll = None
        if not poll.done():
            poll.add_done_callback(self._deliver_later)  # its taps are the ask's: handed over when it returns
            return
        out = poll.result()
        if out.is_error:
            raise RuntimeError(out.content)
        taps = json.loads(out.content)
        for rec in taps:
            if rec.get("kind") == "callback":  # never a message: the turn is not reading it
                self.on_callback(rec)
        if not taps and asyncio.get_running_loop().time() - started < 0.5:
            await asyncio.sleep(0.25)  # a daemon that answers a heartbeat at once (one from before 2026-12-05): no hot loop

    def _deliver_later(self, poll: asyncio.Task[Any]) -> None:
        """The heartbeat a `kick` left in flight (the turn ended under it): its taps are handed over when
        it returns — an ask that outlived the turn still waits on them."""
        try:
            out = poll.result()
        except asyncio.CancelledError:
            return
        except Exception:  # the daemon's answer never came: the next poll takes what the daemon still holds
            return
        taps = json.loads(out.content) if not out.is_error else []
        for rec in taps:
            if rec.get("kind") == "callback":
                self.on_callback(rec)


def telegram_daemon_url(cfg: Config, cwd: Path) -> str:
    """The daemon's http url when one is configured for this REPL — `[telegram] url`,
    `TELEGRAM_MCP_URL`, or an `http` server named telegram in `mcp.json` (the way the REPL's own
    client reaches it); "" when the REPL has no daemon to receive through."""
    url = str(cfg.telegram.get("url") or os.environ.get("TELEGRAM_MCP_URL") or "").strip()
    if not url:
        registered = [s for s in load_server_specs(cfg, cwd) if s.name == "telegram" and s.is_http]
        url = registered[0].url if registered else ""
    return url
