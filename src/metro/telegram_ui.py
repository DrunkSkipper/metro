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

from metro.app import Runtime, build_runtime, expand_slash, resume_runtime
from metro.config import Config, cwd_trusted, expand_path, metro_dir, session_label
from metro.mcp_client import MCPManager, ServerSpec, load_server_specs
from metro.permissions import PermissionPolicy
from metro.prompts import status_question
from metro.recap import UNCHECKED, count_line, unchecked_edit
from metro.session import SessionError, find_session, format_usage, list_sessions
from metro.status import StatusModel, human_tokens, metro_status, render_telegram, retry_row, spend_row, status_facts
from metro.telegram_api import TelegramError, code_span, read_chat_id, resolve_token
from metro.telegram_mcp import CLOSED_NOTE
from metro.text import display_tool_name
from metro.types import (
    HookNotice,
    ImageBlock,
    ModeChanged,
    PermissionRequest,
    QuestionRequest,
    QuestionSpec,
    RetryScheduled,
    SpendNotice,
    TextDelta,
    TurnFacts,
)

PERMISSION_MODES = ("auto", "ask", "yolo", "read-only", "plan")

HELP = (
    "commands: /start (bind this chat to a session) · /new · /cd <dir> · /mode [auto|ask|yolo|read-only] · "
    "/stop (cancel the running turn) · /status (the session's own answer) · /metro_status (the turn, model and cost) · "
    "/usage · /sessions (the saved ones of this directory) · "
    "/resume <id>\n"
    "/oneshot <question> (answered outside the session, nothing kept) · /help\n"
    "anything else is a prompt; `/skill args` loads a skill, `/server_prompt args` runs an MCP server's prompt "
    "(`/server:prompt` at a terminal)"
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

    async def ask(self, text: str, buttons: list[tuple[str, str]], *, one_a_row: bool = False, force_reply: bool = False) -> int:
        """A message with an inline keyboard — the buttons one row's columns, or (`one_a_row`) a menu,
        each its own row — and its id. `force_reply`: no keyboard; the message awaits a typed reply
        (Telegram opens the reply bar over it), and the id is the one a reply to it names."""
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
        # the instance's name, the first line of every message (the daemon's job): the working directory's last
        # part until a front-end names it — two REPLs in different trees were both "metro" (the user, 2026-12-18)
        self.name = Path.cwd().resolve().name or "metro"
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

    async def ask(self, text: str, buttons: list[tuple[str, str]], *, one_a_row: bool = False, force_reply: bool = False) -> int:
        args: dict[str, Any] = {"text": text, "buttons": [list(b) for b in buttons]}
        if one_a_row:
            args["one_a_row"] = True
        if force_reply:
            args["force_reply"] = True  # a daemon from before the flag drops it: a plain message then, replied to by hand
        return int(await self._call("ask_permission", args))

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        args: dict[str, Any] = {"callback_id": callback_id}
        if text:
            args["text"] = text
        try:
            await self._call("answer_callback", args)
        except BusError:
            pass  # the spinner may already have timed out client-side


def _picture(upd: dict[str, Any]) -> ImageBlock | None:
    """The photo a record carries (`Daemon._photo`: base64 from the Bot API's file server) as a prompt's picture."""
    image = upd.get("image")
    data = str(image.get("data") or "") if isinstance(image, dict) else ""
    return ImageBlock(str(image.get("media_type") or "image/jpeg"), data, bytes=len(data) * 3 // 4) if data else None


@dataclass
class ChatState:
    chat_id: str
    cwd: Path
    mode: str
    queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    worker: asyncio.Task | None = None
    turn_task: asyncio.Task | None = None
    side_tasks: set[asyncio.Task[None]] = field(default_factory=set)  # `/status` answered beside a turn
    runtime: Runtime | None = None
    model: StatusModel | None = None
    pending: dict[str, tuple[asyncio.Future[str], int]] = field(default_factory=dict)  # call id -> (future, msg)
    menus: dict[str, dict[str, str]] = field(default_factory=dict)  # a question's keyboard: call id -> a tap's row -> its button's text
    typing: dict[int, asyncio.Future[str]] = field(default_factory=dict)  # the message awaiting a typed answer -> the answer's future
    photos: dict[str, list[ImageBlock]] = field(
        default_factory=dict
    )  # a queued prompt's pictures, by its words: a photo from the chat, carried into its turn (2026-12-08)
    closed: dict[int, None] = field(
        default_factory=dict
    )  # the `Type something` messages whose question is over: a reply to one is said, never a prompt
    session_id: str | None = None


MODE_LABELS = (
    ("auto", "auto — a classifier approves safe calls"),
    ("ask", "ask — every risky call asks"),
    ("yolo", "yolo — nothing asks but !host, fetch, pull and push"),
    ("read-only", "read-only — only read-only tools run"),
    ("plan", "plan — read and think; the plan is approved before anything changes"),
)


def unwrap_quote(text: str) -> str:
    """A prompt written as one `> ` quote block (the Claude-to-Claude convention) → plain text."""
    lines = text.split("\n")
    nonempty = [ln for ln in lines if ln.strip()]
    if nonempty and all(ln.startswith(">") for ln in nonempty):
        return "\n".join(ln[1:].lstrip() for ln in lines).strip()
    return text


def question_post(spec: QuestionSpec, call_id: str) -> tuple[str, list[tuple[str, str]]]:
    """The Question tool's menu in the chat (`TelegramFrontend._question`, the REPL's inbox): the
    sentence, the options under it (`●` the recommended one), and the keyboard — a button an option,
    then `⌨ Type something` and `✕ Skip`. `spec.context`, when there is one, comes first in the same
    message (2026-12-09: it used to be a separate message sent before the menu, and at the phone the menu
    sat on top, answerable before its explanation was read). A tap's data is `<row>:<call id>`, the
    permission ask's convention, so `_callback` finds the question by the same table."""
    body = "\n".join(
        f"{'●' if o.label == spec.default else '○'} {o.label}" + (f" — {o.description}" if o.description else "") for o in spec.options
    )
    buttons = [("● " + o.label if o.label == spec.default else o.label, f"{n}:{call_id}") for n, o in enumerate(spec.options)]
    head = (spec.context.strip() + "\n\n") if spec.context else ""
    return f"{head}❓ {spec.question}\n{body}", [*buttons, ("⌨ Type something", f"type:{call_id}"), ("✕ Skip", f"skip:{call_id}")]


def question_answer(spec: QuestionSpec, decision: str) -> str | None:
    """What a tap's data means: an option's label by its row; `skip` — or a row that names no option (a
    keyboard that outlived its message) — a dismissal."""
    return {str(n): o.label for n, o in enumerate(spec.options)}.get(decision)


def question_reply(spec: QuestionSpec) -> str:
    """The message that awaits a typed answer (`force_reply`): the sentence again — the phone shows it
    quoted above the reply bar."""
    return f"❓ {spec.question}\n⌨ Type your answer:"


def question_done(spec: QuestionSpec, answer: str | None) -> str:
    """The question's message once it is answered: the sentence, then what was chosen — an option's
    label, or the typed text, its first line verbatim in a code span (arbitrary text, Markdown and
    all); `skipped`, or that nobody could be asked."""
    if answer is None:
        chosen = "skipped"
    elif answer == "":
        chosen = "not answered — nobody could be asked"
    elif answer in {o.label for o in spec.options}:
        chosen = answer
    else:
        first, _, more = answer.partition("\n")
        chosen = code_span(first) + (" …" if more else "")
    return f"❓ {spec.question}\n→ {chosen}"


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
            for note in (
                await state.runtime.session_start()
            ):  # the SessionStart hooks and the start's notes — as the terminal and the one-shot run them (2026-12-12: never here before)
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
        running = [t for s in self.chats.values() for t in (s.turn_task, s.worker, *s.side_tasks) if t and not t.done()]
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
        photo = _picture(upd)  # a photo from the chat: carried into its turn as a picture (2026-12-08)
        if not text and not photo:
            return
        text = text or "(a photo)"  # words for the prompt: the picture rides beside them
        state = self._state(chat_id)
        if photo:
            state.photos.setdefault(text, []).append(photo)
        if text.startswith("/"):
            self._spawn(self._command(state, text))  # in reply to a question too: `/stop` is /stop
            return
        if upd.get("reply_to") in state.closed:
            self._spawn(self._closed_answer())  # the loser's answer of a both-sides menu: said, never a prompt (2026-12-08)
            return
        if self._typed_answer(state, upd, text):
            return  # the answer to a question's `Type something`: never a prompt
        self._enqueue(state, unwrap_quote(text))

    async def _closed_answer(self) -> None:
        """A typed reply to a question that is already answered (from the other side): said once, nothing run."""
        await self._swallow(lambda: self.bus.post_status(CLOSED_NOTE))

    def _enqueue(self, state: ChatState, text: str) -> None:
        if state.worker is None or state.worker.done():
            state.worker = asyncio.create_task(self._worker(state))
        state.queue.put_nowait(text)

    async def _worker(self, state: ChatState) -> None:
        while True:
            text = await state.queue.get()
            state.turn_task = asyncio.create_task(self._turn(state, text, state.photos.pop(text, [])))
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
                    await self._stop_side(state)
                    await state.runtime.aclose(reason="/new")  # the record and the SessionEnd hooks: the one way
                self._reset_runtime(state)
                rt = await self._ensure_runtime(state)
                await self.bus.send(f"new session {rt.session.id} · cwd `{state.cwd}`")
            elif name == "cd":
                target = expand_path(args or ".").resolve()
                if any(target.is_relative_to(d) for d in self.allowed_dirs):
                    if state.runtime is not None and state.runtime.hooks is not None:  # CwdChanged (metro's own)
                        await state.runtime.hooks.run("CwdChanged", {"old_cwd": str(state.cwd), "new_cwd": str(target)})
                    state.cwd = target
                    if state.runtime is not None:
                        await self._stop_side(state)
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
            elif name == "metro_status":
                # the harness's one line — the chat's `/status` until 2026-12-19, when that became the session's answer
                await self.bus.send(metro_status(state.model, cwd=state.cwd, mode=state.mode))
            elif name == "status":
                rt = await self._ensure_runtime(state)
                model = state.model
                facts = status_facts(
                    rt.loop,
                    rt.tasks.rows(),
                    activity=model.activity if model else "",
                    plan=model.plan if model else "",
                    queued=state.queue.qsize(),
                )
                question = status_question(facts, args.strip())
                if state.turn_task and not state.turn_task.done():
                    # out-of-band (2026-12-19, the user: "make /status be sent out-of-band"): beside the turn, in a
                    # task of its own — never `turn_task`, which is the turn's and `/stop`'s to cancel
                    task = asyncio.create_task(self._status_beside(state, rt, question))
                    state.side_tasks.add(task)
                    task.add_done_callback(state.side_tasks.discard)
                    return
                # on `turn_task` like a turn: `/stop` cancels it, and the worker's next prompt waits
                state.turn_task = asyncio.current_task()
                try:
                    await self._oneshot(state, rt, question, kind="status", transcript=True)
                finally:
                    if state.turn_task is asyncio.current_task():
                        state.turn_task = None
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
                    await self._stop_side(state)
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
                expanded = await expand_slash(rt, f"/{name} {args}".strip())
                if expanded is None:
                    await self.bus.send(f"unknown command or skill: /{name} — /help")
                    return
                if expanded.error is not None:
                    await self.bus.send(expanded.error)
                    return
                if expanded.images:
                    state.photos.setdefault(expanded.text, []).extend(expanded.images)  # as a photo's: the turn finds them by the text
                self._enqueue(state, expanded.text)
        except (SessionError, BusError, TelegramError) as e:
            msg = str(e)
            await self._swallow(lambda: self.bus.send(f"error: {msg}"))

    # -- a turn ------------------------------------------------------------------------------

    async def _turn(self, state: ChatState, text: str, images: list[ImageBlock] | None = None) -> None:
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
        model.turn = loop.turn + 1
        model.api_turn = 0
        model.set_activity("thinking…")
        status_id = await self._swallow(lambda: self.bus.post_status("⏳ " + render_telegram(model)))
        ticker = asyncio.create_task(self._ticker(state, status_id))
        pulse = asyncio.create_task(self._pulse_loop(state))  # busy for the daemon: typing in the chat, the TTL held
        pieces: list[str] = []
        facts = TurnFacts()  # the ✗ line and the cancel, read once for every front-end (`types.TurnFacts`)
        try:
            async for ev in loop.run_turn(text, images=images or []):
                model.observe(ev, chars=loop.streamed_chars)  # the counts every front-end keeps
                facts.see(ev)
                if isinstance(ev, TextDelta):
                    pieces.append(ev.text)
                elif isinstance(ev, PermissionRequest):
                    await self._lead(state, pieces)
                    await self._permission(state, ev)
                elif isinstance(ev, QuestionRequest):
                    await self._lead(state, pieces)
                    await self._question(state, ev)
                elif isinstance(ev, ModeChanged):
                    state.mode = ev.mode  # a plan approved: the mode it was entered from is back
                elif isinstance(ev, RetryScheduled):
                    await self._swallow(lambda ev=ev: self.bus.send(retry_row(ev)))
                elif isinstance(ev, SpendNotice):  # `[spend] warn_tokens`, off by default (H31)
                    await self._swallow(lambda ev=ev: self.bus.send(spend_row(ev)))
                elif isinstance(ev, HookNotice):
                    await self._swallow(lambda ev=ev: self.bus.send(f"⚠ {ev.text}"))
        finally:
            ticker.cancel()
            pulse.cancel()
            model.end_turn()
            model.set_activity(None)
        answer = "".join(pieces).strip()
        error = facts.failure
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
            count = count_line(loop.messages[loop.turn_first :])
            if count:
                summary += f"\n  ↳ {count}"
            if unchecked_edit(
                loop.messages[loop.turn_first :], loop.check
            ):  # the turn's last edit, never checked: the terminal's closing row
                summary += f"\n  ↳ {UNCHECKED}"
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
                elif rec.get("kind") == "message":
                    self._dispatch(rec)  # a reply the heartbeat brought: a typed answer, else it queues like any message
            await _real_sleep(PULSE_EVERY_S)

    async def _oneshot(self, state: ChatState, rt: Runtime, question: str, *, kind: str = "oneshot", transcript: bool = False) -> None:
        """A side question outside the session: `loop.ask`, drained by `collect_ask` — no tools, no
        transcript, nothing recorded; `/status` rides here with the session as its context (`transcript`,
        2026-12-19). Rendered like a turn (the status post, the answer, the closing
        line), through the same cancel path: a `/stop` during it cancels `turn_task` — and the cancel is
        caught inside `ask`, which ends as a turn does, `TurnFinished(cancelled)` — so a stopped
        question posts its partial answer marked `⏹ cancelled`, never as a whole one."""
        model = state.model
        assert model is not None
        loop = rt.loop
        model.set_activity("answering")
        status_id = await self._swallow(lambda: self.bus.post_status(f"⏳ {kind} · thinking…"))
        try:
            result = await loop.collect_ask(question, lambda ev: model.observe(ev, chars=loop.streamed_chars), transcript=transcript)
        finally:
            model.set_activity(None)
        answer = result.text.strip()
        if answer:
            await self._swallow(lambda: self.bus.send(answer))
        if result.failure:
            await self._swallow(lambda: self.bus.send(f"✗ {result.failure}"))
        if status_id:
            await self._swallow(lambda: self.bus.edit(status_id, f"✅ {kind}{' · ⏹ ' + result.failure if result.failure else ''}"))

    async def _status_beside(self, state: ChatState, rt: Runtime, question: str) -> None:
        """`/status` beside a running turn: its own status post and answer, in a task of its own. The turn's
        status model is not touched — no `observe`, no `set_activity`: its counts and its row are the
        turn's — and `/stop` is not its canceller (`_stop_side` is, when the session is left). A fault in
        it is the chat's `✗` row: a task of its own has nobody else to say it."""
        status_id = await self._swallow(lambda: self.bus.post_status("⏳ status · thinking…"))
        answer, failure = "", ""
        try:
            result = await rt.loop.collect_ask(question, None, transcript=True)
            answer, failure = result.text.strip(), result.failure or ""
        except Exception as e:
            failure = f"{type(e).__name__}: {e}"
        if answer:
            await self._swallow(lambda: self.bus.send(answer))
        if failure:
            await self._swallow(lambda: self.bus.send(f"✗ {failure}"))
        if status_id:
            await self._swallow(lambda: self.bus.edit(status_id, f"✅ status{' · ⏹ ' + failure if failure else ''}"))

    async def _stop_side(self, state: ChatState) -> None:
        """The `/status` answered beside the chat's turn, stopped before the session is left: its answer
        would read a transcript that is being closed."""
        side = [t for t in state.side_tasks if not t.done()]
        for task in side:
            task.cancel()
        if side:
            await asyncio.gather(*side, return_exceptions=True)

    async def _lead(self, state: ChatState, pieces: list[str]) -> None:
        """The text shown before an ask goes to the chat before it: the answer is one message at the turn's
        end (`_turn`), an ask goes out the moment it is raised — a lead-in sent with the answer landed after
        the question it led into (the REPL's inbox had it too, 2026-12-10). What is sent is taken: the
        answer holds what came after."""
        text = "".join(pieces).strip()
        pieces.clear()
        if text:
            await self._swallow(lambda: self.bus.send(text))

    async def _permission(self, state: ChatState, req: PermissionRequest) -> None:
        """An ask is posted whatever the mode. Yolo is the policy's to apply: under it an ask is one no
        grant may cover (`!host`, a push — decided before the mode) or a hook's, so the chat never answers
        for the user (it did until 2026-12-12)."""
        assert state.runtime is not None
        policy: PermissionPolicy = state.runtime.loop.permissions
        if state.mode == "read-only":
            req.future.set_result(False)  # the policy denies the rest; an ask is never posted in this mode
        hint = policy.always_hint(req.call)
        buttons = [
            ("Allow", f"allow:{req.call.id}"),
            ("Deny", f"deny:{req.call.id}"),
        ]
        if req.always:  # no "always" for a call that asks whatever the grants say (`!host`, a push): it would cover nothing
            buttons.append((f"Always {hint}… (session)" if hint else "Always (session)", f"always:{req.call.id}"))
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

    async def _question(self, state: ChatState, req: QuestionRequest) -> None:
        """The Question tool's menu in the chat (`question_post`): a tap answers it (`_callback`, the
        permission ask's table); `⌨ Type something` goes on to `_typed`. No timeout, as the terminal's
        menu: `/stop` cancels the turn, and the question with it. The message ends as the record of
        what was asked and chosen, its keyboard gone."""
        spec, cid = req.spec, req.call.id
        tap: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        text, buttons = question_post(spec, cid)
        msg_id = await self._swallow(lambda: self.bus.ask(text, buttons, one_a_row=True))
        if msg_id is None:
            req.future.set_result("")  # no chat we can reach: nobody could be asked
            return
        state.pending[cid] = (tap, msg_id)
        state.menus[cid] = {data.partition(":")[0]: label for label, data in buttons}
        posted: list[int] = []  # the messages that awaited a typed reply: edited to the choice with the question's
        try:
            decision = await tap
            answer = await self._typed(state, spec, cid, text, msg_id, posted) if decision == "type" else question_answer(spec, decision)
        finally:
            state.pending.pop(cid, None)
            state.menus.pop(cid, None)
        done = question_done(spec, answer)
        await self._swallow(lambda: self.bus.edit(msg_id, done, clear_keyboard=True))
        for extra in posted:
            await self._swallow(lambda extra=extra: self.bus.edit(extra, done, clear_keyboard=True))
        if not req.future.done():
            req.future.set_result(answer)

    async def _typed(self, state: ChatState, spec: QuestionSpec, cid: str, text: str, msg_id: int, posted: list[int]) -> str | None:
        """`Type something` was tapped: a message that awaits a typed reply goes out (`force_reply` —
        the phone opens its reply bar), and the reply to it is the answer, verbatim (`_typed_answer`).
        The keyboard stays meanwhile: an option or Skip tapped instead is the answer, and `Type
        something` again posts the reply message anew (the bar was closed). A daemon that cannot post
        it: the question's own message is the one to reply to. Every reply message posted goes into
        `posted`: `_question` edits each to the choice with the question's own — none is left asking."""
        loop = asyncio.get_running_loop()
        while True:
            typed: asyncio.Future[str] = loop.create_future()
            reply_to = await self._swallow(lambda: self.bus.ask(question_reply(spec), [], force_reply=True))
            if reply_to is None:
                reply_to = msg_id
                await self._swallow(lambda: self.bus.edit(msg_id, f"{text}\n⌨ Type your answer — reply to this message with it."))
            else:
                posted.append(reply_to)
            tap: asyncio.Future[str] = loop.create_future()
            state.pending[cid] = (tap, msg_id)
            state.typing[reply_to] = typed
            try:
                done, _ = await asyncio.wait({typed, tap}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                state.typing.pop(reply_to, None)
                state.closed[reply_to] = None  # the question is over: a reply to this message from now on is said, never a prompt
                for old in list(state.closed)[:-200]:
                    state.closed.pop(old, None)
            if typed in done:
                return typed.result()
            decision = tap.result()
            if decision != "type":
                return question_answer(spec, decision)

    def _typed_answer(self, state: ChatState, upd: dict[str, Any], text: str) -> bool:
        """A message replying to one that awaits a typed answer (`_typed`): it is the answer — never a
        prompt — through whichever poll it came (`run`'s, the busy heartbeat's)."""
        fut = state.typing.get(upd.get("reply_to"))
        if fut is None or fut.done():
            return False
        fut.set_result(unwrap_quote(text))
        return True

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
        shown = state.menus.get(call_id, {}).get(action, action.title())  # a question's tap: the button's own text
        self._spawn(self._swallow(lambda: self.bus.answer(str(upd["callback_id"]), shown)))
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
    tap on the turn's own ask, which resolves it (the ask waits on that tap), and the reply to a message
    that awaits one (a question's `Type something`): `on_message` takes it, or it is the next input.
    Over the REPL's own MCP
    client (`rt.mcp`): the daemon is already connected for `send_telegram`; this adds no connection.
    """

    def __init__(
        self,
        mcp: Any,
        session: str,
        *,
        on_input: Callable[[str], None],
        on_callback: Callable[[dict[str, Any]], None],
        on_record: Callable[[dict[str, Any]], None] | None = None,
        on_message: Callable[[dict[str, Any]], bool] | None = None,
        busy: Callable[[], bool] = lambda: False,
        pulse_seconds: int = 30,
        commands: Callable[[], list[tuple[str, str]]] | None = None,
        on_error: Callable[[str], None] | None = None,
        name: str | None = None,
    ) -> None:
        self.mcp = mcp  # the REPL's MCPManager
        self.session = session
        # what the chat knows the session as (`session_label`), said with every poll: the daemon names a row
        # from its first touch, and a poll that carried none left a terminal session in `/sessions` as its
        # raw id (the user, 2026-12-21: a frr session was "metro"). None: nothing is said — the daemon's own
        self.name = (name or "").strip() or None
        self.on_input = on_input
        self.on_record = on_record  # a message whole, when the REPL keeps its id beside the words (`Repl._telegram_record`)
        self.photos: dict[str, list[ImageBlock]] = {}  # a taken message's picture, by its words: the turn it starts carries it (2026-12-08)
        self.on_callback = on_callback
        self.on_message = on_message  # a message under a turn: the question's typed answer when it returns True, else the next input
        self.busy = busy  # a turn runs under the REPL, or a taken message is not run yet: the inbox must not take what nothing is reading
        # the session's commands for the chat's `/` menu (`[[name, description], …]`: its MCP prompts as
        # `server_prompt`), read on every poll and sent with it — the daemon sets the chat's list when they
        # change, so a `/mcp reload` reaches the menu at the next beat. None: nothing is said, and the
        # last ones the daemon heard stand.
        self.commands = commands
        # a failed poll is said through here, and only printed when nobody listens: the REPL keeps it as a
        # row (`Repl._say_now`) — a bare print on stderr from this task was drawn above the prompt, raw,
        # every 60 s for as long as the daemon was gone (2026-12-18)
        self.on_error = on_error or (lambda s: print(s, file=sys.stderr, flush=True))
        self.pulse_seconds = pulse_seconds  # the busy heartbeat's period: a quarter of the daemon's TTL
        self.poll_seconds = 40
        # a poll the daemon may hold at most this long past what it is asked for (`poll_seconds`, its own
        # cap `daemon_poll_cap_s`) before it is gone for good: rebuilt under an idle poll, the transport says
        # nothing and the read would wait out the manager's call timeout — minutes — with the chat deaf
        # (2026-12-09: sixteen minutes and no connection). Past it the daemon is marked dead and the stack reopened.
        self.daemon_poll_cap_s = 50  # the daemon clamps `poll_seconds` to this (`poll_telegram`)
        self.poll_grace_s = 15.0
        # one id per connection, told to the daemon with every poll: what this process took is kept
        # until it asks again, and a restart's successor — a new id — is handed what was taken and
        # not run ("you did not get last tg message because of restart", 2026-12-05)
        self.client = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._task: asyncio.Task[None] | None = None
        self._poll: asyncio.Task[Any] | None = None  # the heartbeat in flight
        self._wake = asyncio.Event()
        self.polls = 0  # for the tests: polls made
        self.last_poll: float | None = None  # the loop's clock at its last poll that went through (`status`)

    def status(self) -> str:
        """One line for `/tg`: under which key it polls, whether its loop runs, and when it last polled — the
        question asked whenever the chat seems deaf (2026-12-18: nothing on this side could answer it)."""
        task = self._task
        state = "stopped" if task is None or task.done() else "polling"
        last = "never polled"
        if self.last_poll is not None:
            with contextlib.suppress(RuntimeError):
                last = f"last poll {asyncio.get_running_loop().time() - self.last_poll:.0f} s ago"
        return f"telegram: inbox {state} under {self.session} · {self.polls} polls · {last}"

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="telegram-inbox")
            self._task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task[None]) -> None:
        """The loop's task ended: a stop clears `_task` before it cancels, and an exit is silent; an end by
        itself is said. Until 2026-12-18 it could die so with no row — a handler's fault outside the loop's
        guard — and the chat went deaf: four taps sat in the daemon's queue for ten minutes while the REPL's
        own posts went out (its client is another connection)."""
        if self._task is not task or task.cancelled():
            return
        self._task = None
        error: BaseException | None = None
        with contextlib.suppress(Exception):
            error = task.exception()
        self.on_error(f"telegram: the inbox stopped — {type(error).__name__}: {error}" if error else "telegram: the inbox stopped")

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._poll is not None:
            self._poll.cancel()

    def kick(self) -> None:
        """A turn started or ended under the REPL: leave the parked idle wait and ask the loop again. A start
        finds `busy` true and heartbeats at once — until 2026-12-11 only the end kicked, so a prompt typed while
        the inbox sat in the park after an empty poll ran with no poll out for up to a pulse, and the tap on its
        ask waited (a green test carried it: 30 s, then 0.3 s). An end, from the turn task's done callback (`busy`
        is false by then), goes to the idle poll; a heartbeat in flight is raced against this event and its taps
        handed over when it returns."""
        self._wake.set()

    def _cut(self) -> bool:
        """The client is dead (`MCPManager.dead`: the daemon restarted under a call in flight) or gone — a
        reopen that failed leaves the manager neither: `_connect_all` clears the dead mark with the server
        still missing, and the loop that looked for the mark alone answered `is not connected` once a minute
        for the rest of the process (2026-12-18: the reopen landed in the daemon's start-up window)."""
        if getattr(self.mcp, "dead", None):
            return True
        has = getattr(self.mcp, "is_connected", None)
        return callable(has) and not has("telegram")

    async def _run(self) -> None:
        backoff, fails, down_since = 1.0, 0, 0.0  # consecutive failed polls; the rows' cadence reads them
        clock = asyncio.get_running_loop().time

        def back() -> None:
            """A poll went through after failures: said once — two or more; a blip is not news."""
            nonlocal fails
            if fails >= 2:
                self.on_error(f"telegram: the inbox is back — {fails} failed polls over {(clock() - down_since) / 60:.0f} min")
            fails = 0

        while True:
            self._wake.clear()
            try:
                if self._cut():  # the daemon restarted under a poll in flight, or the reopen that followed failed
                    if not getattr(self.mcp, "dead", None) and hasattr(self.mcp, "mark_dead"):
                        self.mcp.mark_dead(
                            "telegram", "not connected — reconnecting"
                        )  # the old stack dropped first, as after a dead transport
                    await self.mcp.connect_all()
                    backoff = 1.0
                if self.busy():
                    # a turn runs: its messages stay queued (the turn is not reading); the heartbeat keeps
                    # the session in `/sessions` and the typing indicator going — and brings back a tap on
                    # the turn's own ask, which resolves it. Nothing came back until 2026-12-04, so the
                    # REPL's own ask waited for a tap that could not arrive before the turn ended
                    await self._heartbeat()
                    back()
                    continue
                out = await self._poll_call(
                    {
                        "session": self.session,
                        "poll_seconds": self.poll_seconds,
                        "client": self.client,
                        **self._name_arg(),
                        **self._commands_arg(),
                    }
                )
                if out is None:  # the daemon did not answer in time: it went under the poll — reopen, then ask again
                    self.mcp.mark_dead("telegram", "no answer — reconnecting")
                    await self.mcp.connect_all()
                    backoff = 1.0
                    continue
                if out.is_error:
                    raise RuntimeError(out.content)
                records = json.loads(out.content)
                self.polls += 1
                self.last_poll = clock()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the daemon down, a bad payload: said at its backoff's milestones, never fatal to the REPL
                # said, because it was silent: a turn whose every beat failed aged its session out of the
                # daemon's table, and a message sent mid-turn was answered "no session" (2026-12-05) —
                # the inbox went on retrying and nothing on this side said so
                fails, down_since = fails + 1, down_since or clock()
                # at the first failure, at 8 s and at 60 s, then once in ten failures — a row at every 60 s
                # filled the screen while the daemon was gone (the user, 2026-12-18)
                if fails in (1, 4, 7) or fails % 10 == 0:
                    self.on_error(
                        f"telegram: the inbox's poll failed — {type(e).__name__}: {e} (retrying in {backoff:.0f}s)"
                        + (f" · {fails} failed polls" if fails >= 7 else "")
                    )
                if fails >= 2 and hasattr(self.mcp, "connect_all"):
                    # the first retry stays on the client it has; the next ones reopen it — a poll can fail on a
                    # session the transport never calls dead, and `_cut` would not see it (2026-12-18)
                    with contextlib.suppress(Exception):
                        if hasattr(self.mcp, "mark_dead"):
                            self.mcp.mark_dead("telegram", f"{fails} failed polls — reconnecting")
                        await self.mcp.connect_all()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            back()
            for rec in records:
                try:
                    self._give(rec)
                except Exception as e:  # one record's handling: said, the rest are handed, the loop goes on
                    self.on_error(f"telegram: a record could not be handed over — {type(e).__name__}: {e}")
            if not records and not self.busy():
                # nothing came: wait for a kick (the prompt went idle) — never past the moment a turn
                # starts under the wait. `kick` had no caller: the inbox parked for the rest of the
                # process, no heartbeat went out while the turn ran, the daemon forgot the session
                # after its TTL and swept the tap on the turn's own ask — "No metro instance took a
                # button press" (2026-12-05; the routing fix of 12-04 held: nothing was polling)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self.pulse_seconds)

    def _hand(self, rec: dict[str, Any]) -> None:
        """A record a busy heartbeat brought: a tap goes to the REPL; a message is what the daemon hands a
        busy session only as the reply to a message that awaits one — `on_message` takes it (the open
        question's typed answer), and what it leaves is the next input, as any Telegram message is (a
        `/command`, a reply whose question is gone)."""
        if rec.get("kind") == "message" and self.on_message is not None and self.on_message(rec):
            return
        self._give(rec)

    def _give(self, rec: dict[str, Any]) -> None:
        """One record to the REPL: a tap goes to the pending ask; a message is handed whole when the REPL
        takes records (`on_record`: it keeps the message's id beside the words), else its words alone."""
        if rec.get("kind") == "callback":
            self.on_callback(rec)
        elif rec.get("kind") == "message":
            text = (rec.get("text") or "").strip()
            if text:
                self._photo_of(rec, text)
                if self.on_record is not None:
                    self.on_record(rec)
                else:
                    self.on_input(text)

    def _photo_of(self, rec: dict[str, Any], text: str) -> None:
        """A photo the record carries waits with its words for the turn they start (`Repl` takes it at the pop)."""
        if (photo := _picture(rec)) is not None:
            self.photos.setdefault(text, []).append(photo)

    def _commands_arg(self) -> dict[str, list[list[str]]]:
        """The poll's `commands`: the session's as its callable gives them now — a list even when empty
        (the daemon forgets the last ones), nothing when no callable was given."""
        if self.commands is None:
            return {}
        try:
            return {"commands": [[str(n), str(d)] for n, d in self.commands()]}
        except Exception:
            return {}  # the menu is a convenience: a lookup that failed costs one beat, never the poll

    async def _poll_call(self, args: dict[str, Any]) -> Any | None:
        """One idle poll, bounded: `poll_seconds` and the daemon's own cap, plus `poll_grace_s`. None past
        that — the daemon is gone, not slow: its call is left to end on its own (the stack is dropped with
        it), and the caller marks it dead. A cancel is the inbox stopping: re-raised."""
        limit = max(self.poll_seconds, self.daemon_poll_cap_s) + self.poll_grace_s
        call = asyncio.ensure_future(self.mcp.call("telegram", "poll_telegram", args))
        try:
            return await asyncio.wait_for(asyncio.shield(call), limit)
        except TimeoutError:
            return None

    def _name_arg(self) -> dict[str, Any]:
        """The session's name on a poll, when it has one: left out, as `commands` is, so a client that says
        nothing sends what it always did."""
        return {"name": self.name} if self.name else {}

    async def _heartbeat(self) -> None:
        """One busy heartbeat: a long poll for a tap on the turn's own ask — the call keeps the session in
        `/sessions` and the typing indicator going — raced against `kick`: a turn that ends under it sends
        the loop to the idle poll at once, and the call in flight finishes on its own, its taps still handed
        over. Until 2026-12-05 the heartbeat returned at once and the inbox slept a pulse (30 s) between
        them: a tap on the turn's ask waited up to 30 s.
        Bounded too, as the idle poll is (2026-12-09): a call whose transport died silently never returned,
        the beat stopped, the daemon aged the session out and answered the chat "its session is no longer
        live" while the turn ran on."""
        started = asyncio.get_running_loop().time()
        poll = asyncio.ensure_future(
            self.mcp.call(
                "telegram",
                "poll_telegram",
                {
                    "session": self.session,
                    "poll_seconds": self.pulse_seconds,
                    "busy": True,
                    "client": self.client,
                    **self._name_arg(),
                    **self._commands_arg(),
                },
            )
        )
        self._poll = poll
        woken = asyncio.ensure_future(self._wake.wait())
        # bounded as the idle poll is (2026-12-09, 23:50:26: a turn's heartbeat whose transport died
        # silently never returned, the session's last beat aged past the daemon's TTL, the sweep answered
        # the chat "its session is no longer live" in 3 ms — all while the turn ran on)
        deadline = asyncio.get_running_loop().time() + max(self.pulse_seconds, self.daemon_poll_cap_s) + self.poll_grace_s
        try:
            await asyncio.wait(
                {poll, woken}, return_when=asyncio.FIRST_COMPLETED, timeout=max(0.0, deadline - asyncio.get_running_loop().time())
            )
        except asyncio.CancelledError:
            poll.cancel()  # the inbox is stopped: the call goes with it
            raise
        finally:
            woken.cancel()
        if not poll.done():
            if woken.done() and self._wake.is_set():
                poll.add_done_callback(self._deliver_later)  # the turn ended under it: its taps handed over when it returns
            else:
                # past the deadline: the daemon went under the call and said nothing — marked dead, and
                # the stack reopened here, before the next beat (the loop's `continue` would race ahead of
                # its own dead-check at the top: 2026-12-09, the test caught it — two beats, zero reconnects)
                poll.cancel()
                self.mcp.mark_dead("telegram", "no answer to the heartbeat — reconnecting")
                await self.mcp.connect_all()
            self._poll = None
            return
        self._poll = None
        out = poll.result()
        if out.is_error:
            raise RuntimeError(out.content)
        taps = json.loads(out.content)
        for rec in taps:
            self._hand(rec)  # a tap, or the reply a question awaits: both heartbeat paths dropped messages until 2026-12-07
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
            self._hand(rec)


def telegram_daemon_url(cfg: Config, cwd: Path) -> str:
    """The daemon's http url when one is configured for this REPL — `[telegram] url`,
    `TELEGRAM_MCP_URL`, or an `http` server named telegram in `mcp.json` (the way the REPL's own
    client reaches it); "" when the REPL has no daemon to receive through."""
    url = str(cfg.telegram.get("url") or os.environ.get("TELEGRAM_MCP_URL") or "").strip()
    if not url:
        registered = [s for s in load_server_specs(cfg, cwd) if s.name == "telegram" and s.is_http]
        url = registered[0].url if registered else ""
    return url
