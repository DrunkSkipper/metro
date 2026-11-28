"""The REPL: prompt_toolkit input (patch_stdout), status line, slash commands, SIGINT semantics.

One `asyncio.run`: prompt_toolkit owns the terminal only while the prompt is active; during a
turn the Printer talks to the terminal directly and the StatusBar keeps the last line.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from prompt_toolkit import PromptSession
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
from metro.status import StatusBar, StatusModel, render_toolbar
from metro.types import (
    LoopError,
    PermissionRequest,
    TurnFinished,
    TurnStep,
)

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
        f"commands: {names}; /<skill-name> args loads a skill; "
        "Ctrl-C cancels the turn (twice = no grace), Ctrl-D exits"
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


def build_key_bindings() -> KeyBindings:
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
        buf = event.app.current_buffer
        if buf.text:
            buf.reset()
        else:
            event.app.exit(result=_EXIT)

    return kb


KEY_BINDINGS = build_key_bindings()


def make_prompt_ask(policy: Any) -> Callable[[PermissionRequest], Any]:
    """Single-key y / n / a through prompt_toolkit; deny without a terminal."""

    async def ask(req: PermissionRequest) -> bool:
        if not sys.stdin.isatty():
            return False
        kb = KeyBindings()
        for key, value in (("y", "y"), ("n", "n"), ("a", "a"), ("escape", "n")):

            @kb.add(key)
            def choose(event: Any, value: str = value) -> None:
                event.app.exit(result=value)

        has_always = policy is not None
        label = "Allow? (y/n/a) " if has_always else "Allow? (y/n) "
        session = PromptSession(label, key_bindings=kb)
        try:
            answer = str(await session.prompt_async() or "").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"  # a closed terminal or Ctrl-C at the prompt is a denial, never a crash
        if answer in ("a", "always") and has_always:
            policy.grant(req.call)
            return True
        return answer in ("y", "yes")

    return ask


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
        self.out = out or sys.stdout
        self._on_activity_hook: Callable[[str | None], None] | None = None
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

        def write(text: str) -> None:
            self.out.write(text)
            self.out.flush()

        self.status = StatusBar(
            self.model, write, enabled=self.out.isatty() and not cfg.no_status, color=self._color()
        )
        self.asker = make_prompt_ask(self.rt.loop.permissions)
        self.printer = Printer(
            self.out, ask=self._ask, context_limit=pc.context_limit, status=self.status
        )
        self.pt = PromptSession(
            "› ",  # noqa: RUF001 — the prompt glyph is intentional
            multiline=True,
            history=history or file_history(str(metro_dir() / "history")),
            key_bindings=KEY_BINDINGS,
            bottom_toolbar=lambda: render_toolbar(self.model),
            enable_open_in_editor=False,
        )
        self.last_prompt: str | None = None
        self.exit_code = 0

    def _color(self) -> bool:
        import os

        return self.out.isatty() and not os.environ.get("NO_COLOR")

    def _on_activity(self, text: str | None) -> None:
        self.model.set_activity(text)
        self.status.update()

    async def _ask(self, req: PermissionRequest) -> bool:
        self.status.suspend()  # the prompt owns the terminal; the ticker must not overwrite it
        try:
            return await self.asker(req)
        finally:
            self.status.resume()

    # -- lifecycle -------------------------------------------------------------------

    async def run(self) -> int:
        self._banner()
        try:
            for note in await self.rt.connect_mcp():
                self.printer.message(self.printer.colorize("\x1b[2m", note))
            self._refresh_mcp_status()
            while True:
                self.model.refresh_git()
                self.model.set_activity(None)
                self.status.set_title()
                try:
                    text = await self._prompt()
                except _ExitSignal:
                    break
                if not text or not text.strip():
                    continue
                text = text.strip()
                cmd = parse_slash(text)
                if cmd is not None:
                    if await self._command(cmd):
                        break
                    continue
                if text.startswith("/"):
                    loaded = expand_slash_skill(self.rt, text)
                    if loaded == text:
                        self.printer.message(
                            f"unknown command or skill: {text.split()[0]} — /help lists commands"
                        )
                        continue
                    text = loaded
                await self._turn(text)
        finally:
            await self.rt.aclose()
        return self.exit_code

    async def _prompt(self) -> str | None:
        try:
            with patch_stdout():
                result = await self.pt.prompt_async()
        except (EOFError, KeyboardInterrupt):
            raise _ExitSignal from None
        if result is _EXIT:
            raise _ExitSignal
        return result

    async def _turn(self, text: str) -> None:
        self.last_prompt = text
        self.model.turn = self.rt.loop.turn + 1
        self.model.api_turn = 0
        self.status.begin_turn()
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(self._consume(text))
        ticker = asyncio.create_task(self._ticker())

        def on_sigint() -> None:
            task.cancel()  # a second Ctrl-C cancels again and skips the bash grace wait

        self._set_sigint(loop, on_sigint)
        try:
            await task
        finally:
            self._set_sigint(loop, None)
            ticker.cancel()
            self.status.end_turn()

    @staticmethod
    def _set_sigint(loop: asyncio.AbstractEventLoop, handler: Callable[[], None] | None) -> None:
        try:
            if handler is None:
                loop.remove_signal_handler(signal.SIGINT)
            else:
                loop.add_signal_handler(signal.SIGINT, handler)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    async def _ticker(self) -> None:
        while True:
            self.status.update()
            await asyncio.sleep(0.1)

    async def _consume(self, text: str) -> None:
        async for ev in self.rt.loop.run_turn(text):
            if isinstance(ev, TurnStep):
                self.model.api_turn = ev.api_turn
            elif isinstance(ev, TurnFinished):
                u = ev.usage
                self.model.ctx_used = self.rt.loop.context_used
                self.model.tokens_in += u.total_input
                self.model.tokens_out += u.output_tokens
                self.model.cache_read += u.cache_read_input_tokens
                self.model.cost_usd += ev.cost_usd
                if ev.cancelled:
                    self.exit_code = 130
            elif isinstance(ev, LoopError):
                self.exit_code = 1
            await self.printer.handle(ev)

    # -- output helpers ----------------------------------------------------------------

    async def _rebuild(self, runtime: Runtime) -> None:
        """Swap in a fresh runtime: close the old one (MCP servers included), reconnect, rebind."""
        await self.rt.aclose()
        self.rt = runtime
        self.asker = make_prompt_ask(self.rt.loop.permissions)
        self.last_prompt = None
        self.model.session_id = self.rt.session.id
        self.model.tokens_in = self.model.tokens_out = self.model.cache_read = 0
        self.model.cost_usd = 0.0
        self.model.ctx_used = self.rt.loop.context_used
        self.model.turn = self.rt.loop.turn
        self.model.api_turn = 0
        for note in await self.rt.connect_mcp():
            self.printer.message(self.printer.colorize("\x1b[2m", note))
        self._refresh_mcp_status()

    async def _compact(self, compactor: Any, focus: str) -> None:
        async for ev in compactor.compact(self.rt.loop, focus=focus):
            await self.printer.handle(ev)

    def _refresh_mcp_status(self) -> None:
        mcp = self.rt.mcp
        if mcp is None:
            self.model.mcp_ok = self.model.mcp_total = 0
            return
        self.model.mcp_total = len(mcp.status)
        self.model.mcp_ok = sum(1 for s in mcp.status.values() if s.state == "ok")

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
            self.printer.message(
                self.printer.colorize("\x1b[2m", f"{loaded} skill(s) loaded (/skills)")
            )

    # -- commands ----------------------------------------------------------------------

    async def _command(self, cmd: Command) -> bool:
        p = self.printer
        if cmd.name in ("exit", "quit"):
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
                flag = "" if not skill.disable_model_invocation else "  (slash only)"
                p.message(
                    f"{skill.qualified_name} [{skill.source}] — {skill.description[:100]}{flag}"
                )
            if not len(self.rt.skills):
                p.message("no skills found")
        elif cmd.name == "permissions":
            info = self.rt.loop.permissions.describe()
            grants = ", ".join(info["session_grants"]) or "(none)"
            p.message(f"mode {info['mode']} · session grants: {grants}")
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
                await self._turn(self.last_prompt)
            else:
                p.message("nothing to retry")
        elif cmd.name == "compact":
            compactor = self.rt.loop.compactor
            if compactor is None:
                p.message("compaction is disabled (context limit 0)")
            elif compactor.split_index(self.rt.loop.messages) is None:
                p.message("nothing to compact yet")
            else:
                self.status.begin_turn()
                loop = asyncio.get_running_loop()
                task = asyncio.create_task(self._compact(compactor, cmd.args))
                self._set_sigint(loop, task.cancel)  # Ctrl-C cancels the summary, not the REPL
                try:
                    await task
                except asyncio.CancelledError:
                    p.message("compaction cancelled")
                except Exception as e:
                    p.message(f"compaction failed: {e}")
                finally:
                    self._set_sigint(loop, None)
                    self.model.ctx_used = self.rt.loop.context_used
                    self.status.end_turn()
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


class _ExitSignal(Exception):
    pass


def file_history(path: str) -> Any:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return FileHistory(path)
