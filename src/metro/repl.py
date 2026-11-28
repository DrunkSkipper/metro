"""The REPL: one live prompt_toolkit prompt whose bottom toolbar is the status line.

The prompt stays up while a turn runs. Turn output goes through `patch_stdout`, so text scrolls
*above* the prompt and the toolbar is always the last line — no ANSI cursor tricks of our own.
Enter during a turn queues the next prompt (FIFO); Ctrl-C cancels the running turn; permission
asks are answered with y / n / a at the same prompt. One `asyncio.run`.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout

from metro import __version__
from metro.app import (
    Runtime,
    build_runtime,
    build_skills,
    compose_prompt,
    expand_slash_skill,
    resume_runtime,
)
from metro.config import Config, metro_dir
from metro.render import Printer
from metro.session import SessionError, find_session, format_usage, list_sessions
from metro.status import StatusModel, render_toolbar
from metro.types import LoopError, PermissionRequest, TurnFinished, TurnStep

COMMANDS = (
    "help",
    "mcp",
    "exit",
    "quit",
    "clear",
    "usage",
    "skills",
    "permissions",
    "model",
    "reload",
    "retry",
    "sessions",
    "resume",
    "compact",
)
PHASE_NOTE: dict[str, int] = {}
_EXIT = object()
_ARG_HINTS = {"compact": " [focus]", "model": " <id>", "resume": " [id]"}


def help_text() -> str:
    """Built from COMMANDS so the help cannot drift from the dispatch again."""
    names = " ".join(f"/{c}{_ARG_HINTS.get(c, '')}" for c in COMMANDS)
    return (
        f"commands: {names}; /<skill-name> args loads a skill; Enter during a turn queues the "
        "next prompt; Ctrl-C cancels the turn (or exits on an empty prompt); Ctrl-D exits"
    )


@dataclass
class Command:
    name: str
    args: str


def parse_slash(text: str) -> Command | None:
    """`/name args` for a known command; None otherwise (maybe a skill, maybe a typo)."""
    if not text.startswith("/"):
        return None
    head, _, rest = text.partition("\n")
    name, _, args = head[1:].strip().partition(" ")
    if name in COMMANDS or name in PHASE_NOTE:
        return Command(name, (args + " " + rest).strip())
    return None


def file_history(path: str) -> Any:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return FileHistory(path)


class _ExitSignal(Exception):
    pass


class Repl:
    def __init__(
        self,
        cfg: Config,
        cwd: Path,
        *,
        runtime: Runtime | None = None,
        out: TextIO | None = None,
        history: Any = None,
    ) -> None:
        self.cfg = cfg
        self.cwd = cwd
        self.out = out
        self.rt = runtime or build_runtime(cfg, cwd, on_activity=self._on_activity)
        pc = cfg.active_provider()
        self.model = StatusModel(
            cwd=cwd,
            session_id=self.rt.session.id,
            provider=pc.name,
            model=pc.model,
            mode=cfg.permission_mode,
            ctx_limit=pc.context_limit,
        )
        # The prompt's bottom toolbar is the status line; output must reach patch_stdout, so the
        # printer writes to whatever sys.stdout is at call time.
        self.printer = Printer(out, ask=self._ask, context_limit=pc.context_limit)
        self.pending: PermissionRequest | None = None
        self.turn_task: asyncio.Task | None = None
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.last_prompt: str | None = None
        self.exit_code = 0
        self.exiting = False
        self.serialize_prompts = False  # tests: wait for a turn before returning the next input
        self._tasks: set[asyncio.Task] = set()
        self.pt = PromptSession(
            "› ",  # noqa: RUF001 — the prompt glyph is intentional
            multiline=True,
            history=history or file_history(str(metro_dir() / "history")),
            key_bindings=self._bindings(),
            bottom_toolbar=lambda: render_toolbar(self.model),
            enable_open_in_editor=False,
        )

    # -- bindings -----------------------------------------------------------------------

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("enter")
        def _enter(event: Any) -> None:
            buf = event.app.current_buffer
            if buf.text.rstrip().endswith("\\"):  # backslash continuation
                buf.delete_before_cursor(1)
                buf.insert_text("\n")
            else:
                buf.validate_and_handle()

        @kb.add("escape", "enter")
        @kb.add("c-j")
        def _newline(event: Any) -> None:
            event.app.current_buffer.insert_text("\n")

        @kb.add("c-d")
        def _ctrl_d(event: Any) -> None:
            buf = event.app.current_buffer
            if buf.text.strip():
                buf.delete(1)
            else:
                event.app.exit(result=_EXIT)

        @kb.add("c-c")
        def _ctrl_c(event: Any) -> None:
            if self._running():
                self._cancel()
            elif event.app.current_buffer.text:
                event.app.current_buffer.reset()
            else:
                event.app.exit(result=_EXIT)

        pending = Condition(lambda: self.pending is not None)
        for key, value in (("y", "allow"), ("n", "deny"), ("a", "always"), ("escape", "deny")):

            @kb.add(key, filter=pending)
            def _answer(event: Any, value: str = value) -> None:
                self._answer(value)

        return kb

    # -- plumbing -------------------------------------------------------------------------

    def _invalidate(self) -> None:
        app = getattr(self.pt, "app", None)
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    def _on_activity(self, text: str | None) -> None:
        self.model.set_activity(text)
        self._invalidate()

    def _color(self, text: str, code: str) -> str:
        return self.printer.colorize(code, text)

    def _running(self) -> bool:
        return self.turn_task is not None and not self.turn_task.done()

    def _cancel(self) -> None:
        if self._running():
            assert self.turn_task is not None
            self.turn_task.cancel()
            while not self.queue.empty():
                self.queue.get_nowait()
            self.printer.message(self._color("cancelled", "\x1b[2m"))

    async def _wait_idle(self) -> None:
        if self.turn_task is not None:
            await asyncio.gather(self.turn_task, return_exceptions=True)

    def _answer(self, value: str) -> None:
        req = self.pending
        if req is None:
            return
        if value == "always":
            policy = self.rt.loop.permissions
            if policy is not None:
                policy.grant(req.call)
        self.pending = None
        if not req.future.done():
            req.future.set_result(value != "deny")
        self._invalidate()

    async def _ask(self, req: PermissionRequest) -> bool:
        if not sys.stdin.isatty():
            return False  # the Printer has already explained; scripts never hang on a prompt
        self.printer.message(self._color("  Allow? [y]es [n]o [a]lways (this session)", "\x1b[2m"))
        self.pending = req
        self._invalidate()
        try:
            return await req.future
        finally:
            self.pending = None
            self._invalidate()

    # -- lifecycle ------------------------------------------------------------------------

    async def run(self) -> int:
        self._banner()
        try:
            for note in await self.rt.connect_mcp():
                self.printer.message(self._color(f"metro: {note}", "\x1b[2m"))
            self._refresh_mcp_status()
            while not self.exiting:
                if self.serialize_prompts:
                    await self._wait_idle()
                self.model.refresh_git()
                self.model.set_activity(None)
                self._invalidate()
                try:
                    text = await self._prompt()
                except _ExitSignal:
                    break
                if not text or not text.strip():
                    continue
                text = text.strip()
                if self._running():
                    self.queue.put_nowait(text)
                    self.printer.message(self._color("  (queued)", "\x1b[2m"))
                    continue
                cmd = parse_slash(text)
                if cmd is not None:
                    if await self._command(cmd):
                        break
                    continue
                if text.startswith("/"):
                    loaded = expand_slash_skill(self.rt, text)
                    if loaded == text:
                        self.printer.message(f"unknown command or skill: {text.split()[0]} — /help")
                        continue
                    text = loaded
                self._start_turn(text)
        finally:
            self.exiting = True
            if self._running():
                self._cancel()
            await self._wait_idle()
            await self.rt.aclose()
        return self.exit_code

    async def _prompt(self) -> str:
        try:
            with patch_stdout():
                result = await self.pt.prompt_async()
        except (EOFError, KeyboardInterrupt):
            raise _ExitSignal from None
        if result is _EXIT:
            raise _ExitSignal
        return str(result)

    def _start_turn(self, text: str) -> None:
        self.turn_task = asyncio.create_task(self._turn_queue(text))

    async def _turn_queue(self, text: str) -> None:
        await self._turn(text)
        while not self.queue.empty():
            await self._turn(self.queue.get_nowait())

    async def _turn(self, text: str) -> None:
        self.last_prompt = text
        loop = self.rt.loop
        self.model.turn = loop.turn + 1
        self.model.api_turn = 0
        self.model.set_activity("streaming…")
        self._invalidate()
        ticker = asyncio.create_task(self._ticker())
        try:
            async for ev in loop.run_turn(text):
                if isinstance(ev, TurnStep):
                    self.model.api_turn = ev.api_turn
                elif isinstance(ev, TurnFinished):
                    u = ev.usage
                    self.model.ctx_used = ev.context_used
                    self.model.tokens_in += u.total_input
                    self.model.tokens_out += u.output_tokens
                    self.model.cache_read += u.cache_read_input_tokens
                    self.model.cost_usd += ev.cost_usd
                    if ev.cancelled:
                        self.exit_code = 130
                elif isinstance(ev, LoopError):
                    self.exit_code = 1
                await self.printer.handle(ev)
                self._invalidate()
        finally:
            ticker.cancel()
            self.model.stream_chars = 0
            self.model.set_activity(None)
            self._invalidate()

    async def _ticker(self) -> None:
        """Toolbar: elapsed seconds and streaming size; prompt_toolkit redraws on invalidation."""
        while True:
            await asyncio.sleep(0.25)
            self.model.stream_chars = self.printer.buffered_chars
            self._invalidate()

    # -- output helpers --------------------------------------------------------------------

    def _refresh_mcp_status(self) -> None:
        mcp = self.rt.mcp
        if mcp is None:
            self.model.mcp_ok = self.model.mcp_total = 0
            return
        self.model.mcp_total = len(mcp.status)
        self.model.mcp_ok = sum(1 for s in mcp.status.values() if s.state == "ok")
        self._invalidate()

    def _banner(self) -> None:
        pc = self.cfg.active_provider()
        self.printer.message(f"metro {__version__} · {pc.model} via {pc.name} · {self.cwd} · /help")
        if self.cfg.permission_mode == "yolo":
            self.printer.message(
                self.printer.colorize("\x1b[41m\x1b[1m", " yolo mode ")
                + self.printer.colorize("\x1b[31m", " every tool call runs without asking")
            )
        loaded = len(self.rt.skills)
        if loaded:
            self.printer.message(self._color(f"{loaded} skill(s) loaded (/skills)", "\x1b[2m"))

    # -- commands --------------------------------------------------------------------------

    async def _command(self, cmd: Command) -> bool:
        p = self.printer
        if cmd.name in ("exit", "quit"):
            self.exiting = True
            return True
        if cmd.name == "help":
            p.message(help_text())
        elif cmd.name == "clear":
            self.rt.session.append("session_end", reason="clear")
            await self._rebuild(build_runtime(self.cfg, self.cwd, on_activity=self._on_activity))
            p.message("started a new session")
        elif cmd.name == "usage":
            loop = self.rt.loop
            p.message(
                f"turns {loop.turn} · in {loop.usage.total_input} · out {loop.usage.output_tokens} "
                f"· cache {loop.usage.cache_read_input_tokens}"
                + (f" · ${loop.cost_usd:.4f}" if loop.cost_usd else "")
                + f" · ctx {self.model.ctx_pct:.0f}% · session {self.rt.session.id}"
            )
        elif cmd.name == "skills":
            for skill in self.rt.skills.all():
                flag = "  (slash only)" if skill.disable_model_invocation else ""
                p.message(
                    f"{skill.qualified_name} [{skill.source}] — {skill.description[:100]}{flag}"
                )
            if not len(self.rt.skills):
                p.message("no skills found")
        elif cmd.name == "permissions":
            info = self.rt.loop.permissions.describe()
            grants = ", ".join(info["session_grants"]) or "(none)"
            auto = getattr(self.rt.loop.permissions, "auto", None)
            classifier = (
                f" · classifier {auto.model}" if auto is not None and info["mode"] == "auto" else ""
            )
            p.message(f"mode {info['mode']}{classifier} · session grants: {grants}")
        elif cmd.name == "model":
            if not cmd.args:
                p.message(f"model: {self.rt.loop.model} (fast: {self.rt.loop.fast_model})")
            else:
                self.rt.loop.model = cmd.args
                self.model.model = cmd.args
                p.message(f"model set to {cmd.args} (the prompt cache resets on a model change)")
        elif cmd.name == "reload":
            skills = build_skills(self.cfg, self.cwd)
            for tool in self.rt.loop.tools:
                if tool.name == "Skill":
                    tool.registry = skills  # type: ignore[attr-defined]
            self.rt.skills = skills
            self.rt.loop.system = compose_prompt(self.cfg, self.cwd, skills=skills)
            p.message("reloaded instructions, memory index and skills (the prompt cache resets)")
        elif cmd.name == "retry":
            if self.last_prompt:
                p.message("retrying the last prompt")
                self._start_turn(self.last_prompt)
            else:
                p.message("nothing to retry")
        elif cmd.name == "compact":
            compactor = self.rt.loop.compactor
            if compactor is None:
                p.message("compaction is disabled (context limit 0)")
            elif compactor.split_index(self.rt.loop.messages) is None:
                p.message("nothing to compact yet")
            else:
                self.turn_task = asyncio.create_task(self._compact(compactor, cmd.args))
        elif cmd.name == "mcp":
            mcp = self.rt.mcp
            if mcp is None:
                p.message("MCP is disabled (--no-mcp)")
            elif not mcp.connected:
                p.message("MCP servers are not connected")
            else:
                for line in mcp.summary():
                    p.message(line)
        elif cmd.name == "sessions":
            metas = list_sessions(cwd=self.cwd, limit=10)
            if not metas:
                p.message("no sessions for this directory")
            for m in metas:
                p.message(
                    f"{m.id} · {m.frontend} · {m.turns} turns · "
                    + format_usage(m.tokens_in, m.tokens_out, m.cache_read, m.cost_usd)
                    + (f" · {m.first_prompt}" if m.first_prompt else "")
                )
        elif cmd.name == "resume":
            try:
                meta = find_session(cmd.args or "latest", cwd=self.cwd if not cmd.args else None)
            except SessionError as e:
                p.message(f"cannot resume: {e}")
                return False
            await self._rebuild(
                resume_runtime(self.cfg, meta, cwd=self.cwd, on_activity=self._on_activity)
            )
            p.message(f"resumed {meta.id} ({len(self.rt.loop.messages)} messages)")
        else:
            p.message(f"/{cmd.name} arrives in phase {PHASE_NOTE[cmd.name]}")
        return False

    async def _compact(self, compactor: Any, focus: str) -> None:
        """Runs like a turn: the prompt stays up, Ctrl-C cancels through the same task."""
        self.model.set_activity("compacting")
        self._invalidate()
        try:
            async for ev in compactor.compact(self.rt.loop, focus=focus):
                await self.printer.handle(ev)
        except asyncio.CancelledError:
            self.printer.message(self._color("compaction cancelled", "\x1b[2m"))
        except Exception as e:
            self.printer.message(f"compaction failed: {e}")
        finally:
            self.model.ctx_used = self.rt.loop.context_used
            self.model.set_activity(None)
            self._invalidate()

    async def _rebuild(self, runtime: Runtime) -> None:
        """Swap in a fresh runtime: close the old one (MCP servers included), reconnect, rebind."""
        await self._wait_idle()
        await self.rt.aclose()
        self.rt = runtime
        self.last_prompt = None
        self.model.session_id = self.rt.session.id
        self.model.tokens_in = self.model.tokens_out = self.model.cache_read = 0
        self.model.cost_usd = 0.0
        self.model.ctx_used = self.rt.loop.context_used
        self.model.turn = self.rt.loop.turn
        self.model.api_turn = 0
        for note in await self.rt.connect_mcp():
            self.printer.message(self._color(f"metro: {note}", "\x1b[2m"))
        self._refresh_mcp_status()
