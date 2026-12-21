"""Wiring: config -> provider, skills, instructions/memory -> frozen system prompt, tools,
permissions, session, loop. Everything a frontend (one-shot, REPL, Telegram) needs to run a loop.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from metro import __version__
from metro.agents import discover as discover_agents
from metro.auto_mode import CLASSIFIER_PROMPT, VERDICT_SCHEMA, AutoModeClassifier, ShadowVerdict
from metro.catalog import ModelCatalog
from metro.commands import fill_arguments
from metro.compact import Compactor
from metro.config import (
    SCRATCH,
    Config,
    ConfigError,
    ProviderConfig,
    cwd_trusted,
    metro_config_paths,
    metro_dir,
    project_check,
    project_deny_paths,
    project_diagnostics,
    project_sandbox,
    repo_root,
)
from metro.hooks import Hooks
from metro.instructions import (
    global_memory_dir,
    load_instructions,
    load_memory_index,
    memory_dir,
    migrate_memory,
    prompt_memory_dir,
    render_instructions,
)
from metro.loop import AgentLoop
from metro.mcp_client import MCPManager, MCPTool, ServerSpec, load_server_specs
from metro.permissions import PermissionPolicy
from metro.prompts import own_checkout, system_prompt_parts
from metro.provider import BaseProvider
from metro.redact import known_secrets
from metro.restart import CarriedTask
from metro.sandbox import SandboxSettings, settings_of
from metro.session import SessionMeta, SessionStore, load_session
from metro.skills import SkillRegistry
from metro.tools import Tool, ToolContext, ToolRegistry, schema_chars
from metro.tools.agent import Agent, AgentDef, AgentRegistry
from metro.tools.bash import Bash
from metro.tools.deferred import NAME as LOADER
from metro.tools.deferred import LoadArguments
from metro.tools.diagnostics import Diagnostics
from metro.tools.fetch import Fetch
from metro.tools.files import builtin_tools, keep_scratch_untracked, seed_read_files
from metro.tools.git import Git
from metro.tools.mcp_resources import ListMcpResources, ReadMcpResource
from metro.tools.plan import ExitPlanMode
from metro.tools.progress import Progress
from metro.tools.question import Question
from metro.tools.search import search_tools
from metro.tools.skill import SkillTool
from metro.tools.tasks import LOG_DIR as TASK_LOG_DIR
from metro.tools.tasks import TaskRegistry, TaskTool
from metro.types import ImageBlock, Message, Usage


@dataclass
class Runtime:
    cfg: Config
    cwd: Path
    provider: BaseProvider
    session: SessionStore
    loop: AgentLoop
    system_prompt: str
    skills: SkillRegistry
    mcp: MCPManager | None = None
    mcp_notes: list[str] = field(default_factory=list)
    agents: AgentRegistry = field(default_factory=AgentRegistry)  # sub-agents in flight, for the UI
    tasks: TaskRegistry = field(
        default_factory=lambda: TaskRegistry(log_root=Path.cwd() / TASK_LOG_DIR)
    )  # the background tasks (`Bash(background: true)`)
    hooks: Hooks | None = None  # Claude Code's lifecycle hooks; None with --no-hooks
    trusted: bool = True  # the project's executable config loads (cwd_trusted): the gate `reload_mcp` keeps
    hook_notes: list[str] = field(default_factory=list)  # malformed settings entries, start notes
    frontend: str = "terminal"  # what the prompt's environment names: a prompt composed again in place says the same
    catalog: ModelCatalog | None = None  # the provider's models for /model: kept five minutes, one fetch at a time
    mcp_off: set[str] = field(
        default_factory=set
    )  # the servers `/mcp off` switched off for this session: connected, their tools off the list
    _closed: bool = False  # aclose() ran: a second call is a no-op (a frontend's second finally, a test)
    _weighed: bool = False  # the `tool_weight` record is written once
    last_task_rows: list[str] = field(default_factory=list)
    # the shadow classifier's provider (`attach_shadow`): the runtime's to close, as the main one is (2026-12-19)
    shadow: BaseProvider | None = None
    # what `aclose` stopped: the frontends' rows on the way out (the REPL's `_swap` and exit say them, 2026-12-12)
    carried_tasks: list[CarriedTask] = field(default_factory=list)
    # a restart's way out alone (`aclose(reason="restart")`): the sandboxed tasks handed to the successor

    def __post_init__(self) -> None:
        self.loop.before_step = self._apply_tool_changes  # bound once both exist, as the Agent tool is (`attach_agent`)

    async def connect_mcp(self) -> list[str]:
        """Start the MCP servers (once) and register their tools; returns notes/warnings to show."""
        if self.mcp is None or self.mcp.connected:
            return list(self.mcp_notes)
        self._register_mcp(await self.mcp.connect_all())
        deferred = self.loop.tools.deferred()
        return list(self.mcp_notes) + (
            [f"mcp: {len(deferred)} tool(s) deferred — LoadArguments brings their arguments"] if deferred else []
        )

    async def _apply_tool_changes(self) -> list[str]:
        """What changed while the loop was away — a server that said its tool list changed
        (`notifications/tools/list_changed`, `MCPManager._on_message`): the list is read again and its wrappers
        re-registered here, between two requests (`AgentLoop.before_step`), for the tool list is the head of the
        cache. Back: a word for the model, one a server."""
        notes: list[str] = []
        take = getattr(self.mcp, "take_changed", None)  # a manager that cannot say what changed (a test's) says nothing
        if take is None:
            return notes
        for server in take():
            prefix = f"mcp__{server}__"
            old = {n for n in self.loop.tools.names() if n.startswith(prefix)}
            try:
                tools = await self.mcp.refresh(server)
            except Exception as e:  # a list that cannot be read now is said; the server's next word retries it
                notes.append(f"[{server}] said its tool list changed, but it could not be read again: {e}")
                continue
            if tools is None:
                continue
            self.loop.tools.discard_prefix(prefix)
            self._register_mcp(tools)
            for name in self.mcp_off:  # a server switched off this session stays off over the fresh registration
                self.loop.tools.discard_prefix(f"mcp__{name}__")
            new = {n for n in self.loop.tools.names() if n.startswith(prefix)}
            added, gone = sorted(new - old), sorted(old - new)
            said = f"[{server}] its tool list changed on the server's word: {len(new)} now"
            if added:
                said += f" — {', '.join(added)} added"
            if gone:
                said += f" — {', '.join(gone)} gone"
            notes.append(said)
        return notes

    def _register_mcp(self, tools: Sequence[Tool]) -> None:
        """What a connect or a reload hands back: the servers' tool wrappers, and the resource tools with
        them — there while some server has resources, gone when none does (a reload can take the last one
        away). The wrappers hold the manager and read its clients per call, so they survive a reconnect."""
        for tool in tools:
            if isinstance(tool, MCPTool):
                tool.deferred = self._defer(tool)
            self.loop.tools.add(tool)
        if self.mcp is not None and self.mcp.has_resources:
            for tool in (ListMcpResources(self.mcp), ReadMcpResource(self.mcp)):
                self.loop.tools.add(tool)
        else:
            for name in (ListMcpResources.name, ReadMcpResource.name):
                self.loop.tools.discard(name)
        self._sync_loader()

    def _defer(self, tool: MCPTool) -> bool:
        """`[mcp] defer_tools`, on by default: an MCP tool's schema is the weight of the list (2026-12-10, measured: 75 % of
        150k chars), so a heavy one waits for `LoadArguments` — unless its server is named `full`."""
        return self.cfg.mcp_defer and tool.server not in self.cfg.mcp_full and schema_chars(tool) > self.cfg.mcp_defer_floor

    def _sync_loader(self) -> None:
        """`LoadArguments` is offered while some tool on the wire is deferred, and only then — as the resource
        tools are: a session with nothing deferred says nothing of it to the model."""
        if self.loop.tools.deferred():
            if self.loop.tools.get(LOADER) is None:
                self.loop.tools.add(LoadArguments(self.loop.tools))
        else:
            self.loop.tools.discard(LOADER)

    async def reload_mcp(self) -> list[str]:
        """`/mcp reload`: the config files as they are now. The specs re-read (`mcp.json`, metro's
        table), the manager reloaded — every server reconnected with its new spec, the tools
        re-registered, the policy's trust re-seeded from the specs. Between prompts: the Agent tool's
        sub-agents and any call in flight hold the old wrappers; a turn running is `/mcp`'s caller's
        to refuse (`_cmd_mcp`)."""
        if self.mcp is None:
            return ["mcp: --no-mcp"]
        notes: list[str] = []
        try:
            specs = load_server_specs(self.cfg, self.cwd, notes=notes, trusted=self.trusted)
        except ValueError as e:
            return [f"mcp: {e}"]
        changed, tools = await self.mcp.reload(specs)
        self.loop.tools.discard_prefix("mcp__")  # the old wrappers hold the closed clients
        self._register_mcp(tools)
        self.mcp_off &= {s.name for s in specs}  # a server the config dropped takes its switch with it
        for name in self.mcp_off:  # the session's switches stand over the fresh registration
            self.loop.tools.discard_prefix(f"mcp__{name}__")
        self._sync_loader()
        self.loop.permissions.trust = trust_of(specs)  # the specs are the truth, mcp.json's trust included
        return notes + changed

    async def mcp_switch(self, name: str, *, on: bool) -> str:
        """`/mcp off|on <server>`, between prompts: a server's tools leave the list or rejoin it. The tool list
        is the largest part of a request (2026-12-10, measured: ≈45k tokens here, three of four servers never
        called), and one nobody calls in this directory need not ride every step. `off` discards its wrappers —
        the connection stays, the stack being one scope; `on` lists them again from the live client. The wire's
        list changes once, so the cached prefix is read afresh once. A server the config disables was never
        connected: `on` says where to change it. Returns what to say."""
        mcp = self.mcp
        if mcp is None:
            return "MCP is disabled (--no-mcp)"
        if not on:
            if name not in mcp.status and name not in self.mcp_off:
                return f"no such server: {name}"
            gone = self.loop.tools.discard_prefix(f"mcp__{name}__")
            self._sync_loader()
            self.mcp_off.add(name)
            return f"{name} is off for this session · {gone} tool(s) off the list" if gone else f"{name} is off for this session"
        self.mcp_off.discard(name)
        if name not in {s.name for s in mcp.specs}:
            return (
                f"{name} is not a server here: disabled in the config (the [mcp] table, or this "
                "project's settings) — edit it, then /mcp reload"
            )
        tools = await mcp.tools_of(name)
        if not tools:
            return f"{name} is on · it lists nothing: not connected (/mcp says why)"
        self._register_mcp(tools)
        return f"{name} is on · {len(tools)} tool(s) on the list"

    async def reconnect_mcp(self) -> None:
        """A dead manager, reconnected with its list re-registered. Until 2026-12-10 the REPL ran the bare
        `connect_all()`: the old wrappers kept working (they read the clients per call), but a tool the server
        had dropped stayed offered and a new one was never offered until `/mcp reload`. Between prompts, as a
        reload is; a dead manager only — `connect_all` on a live one opens a second stack under the first."""
        mcp = self.mcp
        if mcp is None or not mcp.dead:
            return
        tools = await mcp.connect_all()
        self.loop.tools.discard_prefix("mcp__")
        self._register_mcp(tools)
        for name in self.mcp_off:
            self.loop.tools.discard_prefix(f"mcp__{name}__")
        self._sync_loader()

    def recompose_prompt(self) -> str | None:
        """The system prompt again, as `build_runtime` composes it — instructions, memory index, skills and
        the declared check as they are now — and the Bash tool's `check` with it; returns the check. In
        place: the next request carries it, so the cache prefix breaks once (`/reload`, `load_project_config`).
        A resume comes back on it too: the last `prompt` record (`session.scan_session`)."""
        check = project_check(self.cfg, self.cwd, trusted=self.trusted)
        self.system_prompt = self.loop.system = compose_prompt(self.cfg, self.cwd, skills=self.skills, frontend=self.frontend, check=check)
        bash = self.loop.tools.get("Bash")
        if isinstance(bash, Bash):
            bash.check = check
            bash.sandbox = sandbox_settings(self.cfg, self.cwd, trusted=self.trusted)  # a project's `[sandbox]` table loads with its check
        self.loop.check = check  # the closing row's `⚠ last edit unchecked` reads it (`recap.unchecked_edit`)
        # said in the transcript, as a `/model` is: a resume — a restart's successor too — comes back on
        # this prompt, with its check (until 2026-12-09 it came back on the header's, the one as the session began)
        self.session.append("prompt", system_prompt=self.system_prompt, check=check)
        return check

    async def load_project_config(self, *, trusted: bool = True) -> list[str]:
        """What trust allows, into this runtime — `/trust` in place, and `/untrust` out of it (`trusted=False`,
        2026-12-12): the servers of `<cwd>/.mcp.json` (every server reconnected, as `/mcp reload` does; nothing
        to reconnect without the file), the project's settings hooks, the declared `check` and the `[sandbox]`
        table with it. The transcript, the context and the id stay: the command swapped in a new session until
        2026-12-08, and the conversation left the screen (the user: "trust command should not clear the
        session"). Returns what changed, to say; between prompts, as the caller is."""
        said: list[str] = []
        was = self.trusted
        self.trusted = trusted
        if self.mcp is not None and (self.cwd / ".mcp.json").is_file():
            said += [line if line.startswith("mcp:") else f"mcp: {line}" for line in await self.reload_mcp()]
            self.mcp_notes = [n for n in self.mcp_notes if "is not trusted" not in n]  # said at the start, true no more
        hooks = self.hooks
        if hooks is not None:
            held = list(hooks.skipped)  # the project's files that carried hooks, held back until now
            loaded = Hooks.load(self.cwd, self.session.id, self.session.path, trusted=trusted)
            loaded._background.update(hooks._background)  # the ones still running end with the session
            self.hooks = self.loop.hooks = loaded
            self.hook_notes = list(loaded.problems)
            if trusted:
                said += [f"hooks: loaded {path}" for path in held]
            elif loaded.skipped:
                said.append(f"hooks: not loaded, the directory is not trusted (/trust): {', '.join(loaded.skipped)}")
        had = project_check(self.cfg, self.cwd, trusted=was)
        check = self.recompose_prompt()
        if check != had:
            said.append(f"check: {check or 'none'}")
        return said

    async def session_start(self) -> list[str]:
        """The SessionStart hooks, once: their stdout becomes the first turn's context, their
        troubles notes. The malformed settings entries are notes too."""
        notes = list(self.hook_notes)
        if not self._weighed:  # the list as this start offers it: what a session carried, for `metro stats`
            self._weighed = True
            self.session.stage("tool_weight", **self.loop.tools.weight())
        if self.hooks is None:
            return notes
        outcome = await self.hooks.run("SessionStart", {"source": "startup"})
        self.loop.hook_context = outcome.context
        return notes + [f"SessionStart hook: {e}" for e in outcome.errors]

    async def session_end(self, reason: str = "exit") -> None:
        """The SessionEnd hooks (bounded by their timeouts), then the fire-and-forget ones."""
        if self.hooks is None:
            return
        await self.hooks.run("SessionEnd", {"reason": reason})
        await self.hooks.close()

    async def aclose(self, reason: str | None = None) -> None:
        """The one way a runtime ends. With a `reason` the `session_end` record and the SessionEnd
        hooks come first — exit, a restart, a `/clear` or `/resume` that leaves this transcript, the
        Telegram front-end's `/new`, `/cd` and shutdown — then MCP, the provider (and the shadow
        classifier's), and the session file. Without one, only the closes. The background tasks are
        stopped first of all: a runtime that ends leaves no child behind (`tasks.aclose`, each stop
        bounded) — but a restart's: its sandboxed tasks are handed to the successor instead
        (`carried_tasks`, 2026-12-12). **Each stage runs whatever the one before did** (2026-12-19, the
        architecture review's A1): a raising SessionEnd hook or a dead transport's close never leaves
        the provider and the session file open — the failure is a row in `last_task_rows`, said by the
        front-ends — and `_closed` is set at the end, so a close that raised is retried by the next call."""
        if self._closed:
            return
        try:
            if reason == "restart":
                self.carried_tasks, self.last_task_rows = await self.tasks.hand_over()
            else:
                self.last_task_rows = await self.tasks.aclose()
            if reason is not None:
                self.session.append("session_end", reason=reason)
                await self._stage("session_end hooks", lambda: self.session_end(reason))
            if self.mcp is not None:
                await self._stage("mcp", self.mcp.aclose)
            await self._stage("provider", self.provider.close)
            if self.shadow is not None:
                await self._stage("shadow provider", self.shadow.close)
            self._stage_sync("session file", self.session.close)
        finally:
            self._closed = True  # a stage that raised is not run again: its failure is said, the rest ran

    async def _stage(self, name: str, close: Callable[[], Awaitable[None]]) -> None:
        """One close of `aclose`: its failure is a row (`last_task_rows`), never the end of the others."""
        try:
            await close()
        except Exception as e:  # a close's failure is said and the next close runs
            self.last_task_rows.append(f"{name} did not close: {type(e).__name__}: {e}")

    def _stage_sync(self, name: str, close: Callable[[], None]) -> None:
        try:
            close()
        except Exception as e:
            self.last_task_rows.append(f"{name} did not close: {type(e).__name__}: {e}")


def attach_shadow(
    cfg: Config, permissions: PermissionPolicy, session: SessionStore | None, *, loop: Any = None, notes: list[str]
) -> BaseProvider | None:
    """The shadow classifier (`auto_mode_shadow`: a provider's name): a second `AutoModeClassifier` on that
    provider's own endpoint and model, attached to the deciding one — every call is sent to both, the remote
    verdict stands, the local one is learning data (`ShadowVerdict`, the record and `~/.metro/shadow/<id>.jsonl`).
    The provider it returns is the runtime's to close. A name metro does not know is a note and no shadow."""
    auto = permissions.auto if permissions is not None else None
    name = cfg.auto_mode_shadow
    if auto is None or not name:
        return None
    if name not in cfg.providers:
        notes.append(f"auto-mode shadow: unknown provider '{name}' — no shadow")
        return None
    pc = cfg.providers[name]
    try:
        provider = build_provider(cfg, pc)
    except ConfigError as e:
        notes.append(f"auto-mode shadow: {e} — no shadow")
        return None
    model = pc.auto_mode_model or pc.fast_model or pc.model
    if cfg.auto_mode_shadow_json:
        if pc.wire == "openai":
            # the answer forced (`response_format`) and no thinking before it: `complete()` reads `utility_effort`
            provider.json_schema = VERDICT_SCHEMA
            provider.utility_effort = "none"
            # pinned: at ollama's default the shadow held the same verdict on 62% of repeats of one prompt, 50%
            # on the ones that disagreed with the decision — two re-judges of the same rows differed on half
            # (2026-12-21, `notes/tools/shadow_stability.py`); at 0 it held every one, 120 of 120, same latency
            provider.temperature = 0.0
        else:
            notes.append(f"auto-mode shadow: {name} is not on the openai wire — auto_mode_shadow_json does nothing there")
    auto.attach_shadow(provider, model)
    auto.on_shadow.append(loop._record_shadow)  # the session's record: the audit log holds both verdicts
    directory = metro_dir() / "shadow"
    path = directory / f"{session.id}.jsonl" if session is not None and session.path is not None else None
    if path is not None:
        auto.on_shadow.append(_shadow_sink(path, system=CLASSIFIER_PROMPT, directory=directory))
    return provider


def _shadow_sink(path: Path, *, system: str, directory: Path) -> Callable[[ShadowVerdict], None]:
    """The samples' sink: one JSON line a verdict — the prompt as both classifiers saw it, with the system
    prompt beside it, and the two verdicts: what a local classifier is trained to agree with. Written as each
    lands; a failure to write is the sample's loss, never the turn's."""

    def write(row: ShadowVerdict) -> None:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            sample = dataclasses.asdict(row) | {"system": system, "ts": dt.datetime.now().isoformat(timespec="seconds")}
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(sample, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    return write


def build_provider(cfg: Config, pc: ProviderConfig | None = None) -> BaseProvider:
    """The provider as the config names it, its key resolved; with `--debug`, a wire log beside it
    (`provider/debug.py`). The wire picks the class (`ProviderConfig.wire`): Anthropic's own knobs go to the
    Messages API alone, the OpenAI-compatible one gets its effort as `reasoning_effort`."""
    pc = pc or cfg.active_provider()
    key = pc.resolve_key()
    log = None
    if cfg.debug:
        from metro.provider.debug import WireLog

        log = WireLog(
            path=metro_dir() / "logs" / "wire.log", redact=known_secrets(cfg)
        )  # what is declared secret is named in it, never shown
    if pc.wire == "openai":
        from metro.provider.openai_provider import OpenAIProvider

        return OpenAIProvider(base_url=pc.base_url, api_key=key, effort=pc.effort, max_tokens_name=pc.max_tokens_name, wire_log=log)
    auth = {"auth_token": key} if pc.auth == "bearer" else {"api_key": key}
    from metro.provider.anthropic_provider import AnthropicProvider

    return AnthropicProvider(
        base_url=pc.base_url,
        wire_log=log,
        api_version=pc.api_version,
        cache_control=pc.cache_control,
        thinking=pc.thinking,
        effort=pc.effort,
        server_tools=pc.server_tools,
        **auth,
    )


def project_roots(cfg: Config, cwd: Path) -> list[Path]:
    """Where the write tools may write: the working directory, the memory directory, `/tmp`
    (scratch files), metro's own config under its home and its own checkout when it runs from one
    (`config.METRO_CONFIG`, `prompts.own_checkout`) — so it can change its setup and itself from
    any directory; `allow_paths` (`config.default_permissions`) lets the memory dir, `/tmp`, the
    config entries and the sources through without the ask, a cwd write and anything else in the
    checkout still ask."""
    roots = [
        cwd.resolve(),
        memory_dir(cwd).resolve(),
        global_memory_dir().resolve(),
        SCRATCH.resolve(),
        *[p.resolve() for p in cfg.write_roots],
        *[p.resolve() for p in metro_config_paths()],
    ]
    own = own_checkout()
    if own is not None and own not in roots:
        roots.append(own)
    return roots


def build_context(cfg: Config, cwd: Path) -> ToolContext:
    ctx = ToolContext(root=cwd.resolve(), write_roots=project_roots(cfg, cwd))
    ctx.env["shell"] = cfg.shell
    return ctx


def build_skills(cfg: Config, cwd: Path) -> SkillRegistry:
    return SkillRegistry.discover(cwd)


def build_agents(cwd: Path) -> dict[str, AgentDef]:
    """The named sub-agents, once a runtime (`metro.agents`): the user's and the project's definitions."""
    return discover_agents(cwd, metro_dir())


def sandbox_settings(cfg: Config, cwd: Path, *, trusted: bool) -> SandboxSettings | None:
    """The sandbox's settings in force, or None when there is none: `--no-sandbox` / `[sandbox] enabled =
    false`, else the user's table with the project's over it (a project's settings are read only in a
    trusted directory: the table names volumes and the network). `METRO_NO_SANDBOX=1` is the tests' switch
    (conftest's autouse fixture, inherited by the pty child): no test starts a container — the suite's
    world is smaller than the machine's."""
    if cfg.no_sandbox or os.environ.get("METRO_NO_SANDBOX") == "1" or not cfg.sandbox.get("enabled", True):
        return None
    return settings_of(cfg.sandbox, project_sandbox(cfg, cwd, trusted=trusted))


def build_tools(
    cfg: Config,
    cwd: Path,
    ctx: ToolContext,
    skills: SkillRegistry,
    agents: AgentRegistry | None = None,
    defs: dict[str, AgentDef] | None = None,
    check: str | None = None,
    diagnostics: str | None = None,  # the project's diagnostics command (`config.project_diagnostics`): the Diagnostics tool's
    trusted: bool = True,
    tasks: TaskRegistry | None = None,
) -> ToolRegistry:
    ctx.skills = skills
    bash = Bash(check=check, sandbox=sandbox_settings(cfg, cwd, trusted=trusted), tasks=tasks)  # the session's one runner
    agent = (
        Agent(cfg.max_agents, registry=agents, max_turns_cap=cfg.max_agent_turns, defs=defs) if cfg.max_agents > 0 else None
    )  # 0 = none at all
    return ToolRegistry(
        [
            *builtin_tools(),
            *search_tools(),
            Fetch(),  # N15 (2026-12-19): a read of the public web, on the host — the sandbox has no network
            bash,
            # N8 (2026-12-19): where the project declares one — the check's twin, a cheaper look than the check,
            # through the session's own Bash (its sandbox question, its cut, its cancel)
            *([Diagnostics(diagnostics, bash=bash)] if diagnostics else []),
            *([TaskTool(tasks)] if tasks is not None else []),
            Git(),
            ExitPlanMode(),
            Progress(),
            Question(),
            SkillTool(skills),
            *([agent] if agent else []),
        ]
    )


def attach_agent(tools: ToolRegistry, loop: AgentLoop) -> None:
    """The Agent tool spawns its sub-agents from the loop it runs in (`tools.agent`): the loop
    needs the tool, the tool needs the loop — bound here, once both exist."""
    agent = tools.get("Agent")
    if agent is None:  # max_agents = 0
        return
    if not isinstance(agent, Agent):
        raise RuntimeError(f"the Agent tool is a {type(agent).__name__}, not an Agent")
    agent.attach(loop)


def trust_of(specs: Sequence[ServerSpec]) -> dict[str, str]:
    """The policy's trust table from the specs as loaded — metro's `[mcp.servers.*]` and Claude's
    `mcp.json` alike (`load_server_specs` merges both into one `ServerSpec.trust`). The policy used
    to read metro's table alone, so a `trust` in `mcp.json` was ignored even after a restart (the
    user: "I've added telegram mcp to trusted, why it still asks permission?", 2026-12-04)."""
    return {s.name: str(s.trust) for s in specs if s.trust}


def build_permissions(cfg: Config, cwd: Path, *, trusted: bool = False) -> PermissionPolicy:
    rules = {k: v for k, v in cfg.permissions.items() if k != "mode"}
    # the user's kept paths and a trusted project's (it can only add), a relative one taken from the root
    rules["deny_paths"] = [
        named if os.path.isabs(named := os.path.expanduser(str(p))) else str(cwd / named)
        for p in [*rules.get("deny_paths", []), *project_deny_paths(cwd, trusted=trusted)]
    ]
    trust = {name: str(spec["trust"]) for name, spec in cfg.mcp_servers.items() if isinstance(spec, dict) and spec.get("trust")}
    # the project's own ground, per session: its memory and its scratch under `.metro/` — a write there
    # never asks (as the old memory under the home never did), and an `rm`/`mv` in scratch never does
    project = repo_root(cwd) / ".metro"
    rules["allow_paths"] = [*rules.get("allow_paths", []), f"{project}/memory/*", f"{project}/scratch/*"]
    rules["scratch_paths"] = [*rules.get("scratch_paths", []), str(project / "scratch")]
    return PermissionPolicy(mode=cfg.permission_mode, trust=trust, **rules)


def compose_prompt(
    cfg: Config,
    cwd: Path,
    *,
    skills: SkillRegistry | None = None,
    frontend: str = "terminal",
    now: dt.datetime | None = None,
    check: str | None = None,
) -> str:
    return "\n".join(text for _, text in prompt_parts(cfg, cwd, skills=skills, frontend=frontend, now=now, check=check))


def prompt_parts(
    cfg: Config,
    cwd: Path,
    *,
    skills: SkillRegistry | None = None,
    frontend: str = "terminal",
    now: dt.datetime | None = None,
    check: str | None = None,
) -> list[tuple[str, str]]:
    """The system prompt's named parts as composed now (`prompts.system_prompt_parts`) — `/context` sizes
    them. `compose_prompt` is their join; a resumed session's frozen prompt is compared against their sum
    and the command says when the two differ (a `/reload` since)."""
    docs = load_instructions(cwd)
    return system_prompt_parts(
        cwd=cwd,
        instructions=render_instructions(docs),
        memory_dir=memory_dir(cwd),
        memory_index=load_memory_index(cwd),
        global_memory_dir=global_memory_dir(),
        skills=(skills or SkillRegistry([])).model_listing(),
        frontend=frontend,
        now=now,
        check=check,
    )


def build_runtime(
    cfg: Config,
    cwd: Path,
    *,
    frontend: str = "terminal",
    chat_id: str | None = None,
    messages: list | None = None,
    session: SessionStore | None = None,
    system_prompt: str | None = None,
    provider: BaseProvider | None = None,
    on_activity: Callable[[str | None], None] | None = None,
    checkpoints: dict[str, list[Message]] | None = None,
    trusted: bool | None = None,
    meta_check: str | None = None,
) -> Runtime:
    """Build the session around an existing transcript and its frozen prompt: `messages` replayed, `session`
    appended to, `system_prompt` as it was composed (a resume's: `meta_check` names the check it was
    composed with — the prompt carries it and the Bash tool is given the same, whatever this directory's
    trust says now)."""
    cwd = cwd.resolve()
    pc = cfg.active_provider()
    provider = provider or build_provider(cfg, pc)
    skills = build_skills(cfg, cwd)
    # the project's own executable config — .mcp.json servers, settings hooks, the declared check — loads
    # only in a trusted dir; `trusted=` says so from outside (the Telegram front-end: an allowed dir is one)
    trusted = cwd_trusted(cwd) if trusted is None else trusted
    check = project_check(cfg, cwd, trusted=trusted)
    if meta_check is not None and "- Check:" in (system_prompt or ""):
        check = meta_check
    system_prompt = system_prompt or compose_prompt(cfg, cwd, skills=skills, frontend=frontend, check=check)
    session = session or SessionStore.create(
        cwd=cwd,
        model=pc.model,
        provider=pc.name,
        system_prompt=system_prompt,
        frontend=frontend,
        chat_id=chat_id,
    )
    ctx = build_context(cfg, cwd)
    agents = AgentRegistry()  # before the tools: the Agent tool registers its sub-agents here
    # the background tasks, before the loop too: `Bash` starts them, `Task` reads them, and a task's end is
    # injected into a running turn — the hook is bound once the loop exists
    tasks = TaskRegistry(log_root=repo_root(cwd) / TASK_LOG_DIR)
    memory_notes: list[str] = []
    moved = migrate_memory(cwd, notes=memory_notes)  # what lived under the home until 2026-12-11: moved once
    if moved:  # said at the start, with the notes: whole, one line — a starred string among them was its characters (2026-12-21)
        memory_notes.append(f"memory: {len(moved)} file(s) moved into {memory_dir(cwd)}")
    permissions = build_permissions(cfg, cwd, trusted=trusted)
    ctx.deny_paths = tuple(permissions.deny_paths)  # a sweep leaves out what the policy refuses: one list
    permissions.auto = AutoModeClassifier(provider, pc.auto_mode_model)  # resolved by `active_provider`
    mcp: MCPManager | None = None
    specs: list[ServerSpec] = []
    notes: list[str] = []
    if not cfg.no_mcp:
        try:
            specs = load_server_specs(cfg, cwd, notes=notes, trusted=trusted)
        except ValueError as e:
            specs, notes = [], [f"mcp: {e}"]
        mcp = MCPManager(specs, log_dir=metro_dir() / "logs", warn=notes.append)
        permissions.trust.update(trust_of(specs))  # the specs are the truth: mcp.json's trust included
    hooks = None if cfg.no_hooks else Hooks.load(cwd, session.id, session.path, trusted=trusted)
    hook_notes = list(hooks.problems) if hooks is not None else []
    if hooks is not None and hooks.skipped:  # said at the start, with the MCP notes
        hook_notes.append(f"hooks: not loaded, the directory is not trusted (/trust): {', '.join(hooks.skipped)}")
    # a scratch that exists already: the first write under one does the same
    if note := keep_scratch_untracked(memory_dir(cwd).parent / "scratch", cwd):
        hook_notes.append(note)
    redactor = known_secrets(cfg, specs=specs)  # the declared secrets: named in a result, never shown
    loop = AgentLoop(
        provider=provider,
        model=pc.model,
        fast_model=pc.fast_model,
        system=system_prompt,
        session=session,
        tools=build_tools(
            cfg,
            cwd,
            ctx,
            skills,
            agents,
            defs=build_agents(cwd),
            check=check,
            diagnostics=project_diagnostics(cfg, cwd, trusted=trusted),
            trusted=trusted,
            tasks=tasks,
        ),
        permissions=permissions,
        compactor=Compactor(
            limit=pc.context_limit,
            compact_at=cfg.compact_at,
            turn_end_floor=cfg.compact_turn_end,
            keep_turns=cfg.keep_turns,
            fast_model=pc.fast_model,
        ),
        context=ctx,
        max_turns=cfg.max_turns,
        degenerate_guard=cfg.degenerate_guard,
        max_tokens=pc.max_tokens,
        prices=cfg.prices,
        spend_warn_tokens=cfg.spend_warn_tokens,
        messages=messages,
        on_activity=on_activity,
        hooks=hooks,
        check=check,
        redact=redactor,
        checkpoints=checkpoints,
        keep_thinking_turns=cfg.keep_thinking_turns,
        keep_results_turns=cfg.keep_results_turns,
        keep_input_turns=cfg.keep_input_turns,
        thinking_last_step=cfg.thinking_last_step,
        max_tool_calls=cfg.max_tool_calls,
    )
    attach_agent(loop.tools, loop)
    shadow = attach_shadow(cfg, permissions, session, loop=loop, notes=notes)  # the runtime's to close (`aclose`)
    tasks.on_finish = lambda task: loop.notify(
        _task_finished_note(task)
    )  # a finished task: with the next tool results while a turn runs, else a row between prompts — never a turn of its own
    list_models = getattr(provider, "list_models", None)  # a provider that lists none leaves /model its configured names
    return Runtime(
        cfg=cfg,
        catalog=ModelCatalog(list_models) if callable(list_models) else None,
        trusted=trusted,
        frontend=frontend,
        cwd=cwd,
        provider=provider,
        shadow=shadow,
        session=session,
        loop=loop,
        system_prompt=system_prompt,
        skills=skills,
        mcp=mcp,
        mcp_notes=notes,
        agents=agents,
        tasks=tasks,
        hooks=hooks,
        hook_notes=[*memory_notes, *hook_notes],
    )


def _task_finished_note(task) -> str:
    """What a finished task says when it is injected (`AgentLoop.inject`): its row, and where its whole log is."""
    return "background " + task.row() + (f" · log: {task.log}" if getattr(task, "log", None) else "")


def resume_runtime(
    cfg: Config,
    meta: SessionMeta,
    *,
    provider: BaseProvider | None = None,
    cwd: Path | None = None,
    reload_prompt: bool = False,
    frontend: str = "terminal",
    on_activity: Callable[[str | None], None] | None = None,
    trusted: bool | None = None,
) -> Runtime:
    """Continue an existing transcript: same file (append), the prompt it ended on — the last one composed
    (`prompt` record: `/trust`, `/reload`), else the header's — a repaired transcript
    (`session.repair_pairing`), and the read-before-write guard seeded from the transcript
    (`tools.files.seed_read_files`)."""
    cwd = (cwd or Path(meta.cwd)).resolve()
    saved: dict[str, list[Message]] = {}  # the transcript's checkpoints, for /resume <name>
    messages = load_session(meta, saved)
    system_prompt = None if reload_prompt else meta.system_prompt
    session = SessionStore(meta.path)
    session.append("session_resume", metro_version=__version__)
    try:
        rt = build_runtime(
            cfg,
            cwd,
            frontend=frontend,
            messages=messages,
            session=session,
            system_prompt=system_prompt,
            provider=provider,
            on_activity=on_activity,
            checkpoints=saved,
            trusted=trusted,
            meta_check=None if reload_prompt else meta.check,
        )
    except BaseException as e:
        # the store was opened and `session_resume` written above: a build that fails leaves the file shut and
        # the transcript saying why it ended (2026-12-19, the review's A9) — the exception goes on to the caller
        session.append("session_end", reason=f"resume failed: {type(e).__name__}")
        session.close()
        raise
    # a prompt composed before the memory moved into the project (2026-12-11) names the old place: a write
    # there is refused, and until now only that refusal said where the memory is now
    was = None if system_prompt is None else prompt_memory_dir(system_prompt)
    if was is not None and was != memory_dir(cwd):
        rt.hook_notes.append(
            f"memory: this session's prompt was composed when it was at {was}; it is {memory_dir(cwd)} now — "
            "/reload composes the prompt again"
        )
    # what the next prompt will carry, and the session totals so far, from the transcript
    last = next((m for m in reversed(messages) if m.context_count is not None), None)
    if last is not None:
        rt.loop.context_used = last.context_count  # a server-tool step's usage is not the prompt's
    rt.loop.turn = meta.turns
    if meta.model and meta.model != rt.loop.model:
        rt.loop.model = meta.model  # the session's last `/model <id>`: `--resume` — a restart's successor too — comes back on it
    rt.loop.usage = Usage(
        input_tokens=max(0, meta.tokens_in - meta.cache_read),
        cache_read_input_tokens=meta.cache_read,
        output_tokens=meta.tokens_out,
    )
    rt.loop.cost_usd = meta.cost_usd
    seed_read_files(rt.loop.ctx, messages)
    return rt


def expand_slash_skill(runtime: Runtime, prompt: str) -> str:
    """/name args -> skill body + args: a one-shot prompt can start with a skill like the REPL."""
    if not prompt.startswith("/"):
        return prompt
    head, _, rest = prompt.partition("\n")
    name, _, args = head[1:].strip().partition(" ")
    skill = runtime.skills.for_user(name)
    if skill is None:
        return prompt
    return runtime.skills.load(skill, args.strip()) + ("\n\n" + rest.strip() if rest.strip() else "")


@dataclass
class Expanded:
    """What a `/name args` input becomes (`expand_slash`): a skill's text, an MCP prompt's messages — their
    pictures ride the turn — or, `error` set, a row for the user and no turn."""

    text: str = ""
    images: list[ImageBlock] = field(default_factory=list)
    error: str | None = None


async def expand_slash(runtime: Runtime, text: str) -> Expanded | None:
    """`/name args` as what to send: a skill's body (`expand_slash_skill`), else an MCP prompt's messages
    (`/server:prompt`, or Telegram's `/server_prompt`: the rest of the line fills its declared arguments, the
    lines after the first are added after what the server returns, as a skill's are), else the input itself;
    None for an unknown command or skill. The one resolver the REPL, a one-shot and headless Telegram go
    through, so a prompt runs the same from each (a skill keeps its head start: `plugin:name` is one)."""
    if not text.startswith("/"):
        return Expanded(text)
    head, _, rest = text.partition("\n")
    name, _, args = head[1:].strip().partition(" ")
    if runtime.skills.for_user(name) is not None:
        return Expanded(expand_slash_skill(runtime, text))
    mcp = runtime.mcp
    if mcp is None or not (":" in name or "_" in name):
        return None  # a prompt's name has a colon or an underscore: nothing else is asked of the servers
    found = mcp.by_command(name)
    server, _, prompt = name.partition(":")
    if not found:
        state = mcp.status.get(server) if prompt else None
        if state is not None and state.state != "ok":
            return Expanded(error=f"MCP server '{server}' is not connected — /mcp")
        if state is not None:
            return Expanded(error=f"MCP server '{server}' has no prompt '{prompt}' — /mcp lists them")
        return None
    if len(found) > 1:
        return Expanded(error=f"/{name} names more than one prompt: " + ", ".join(f"/{p.command}" for p in found))
    target = found[0]
    arguments, problem = fill_arguments(args, target.arguments)
    if problem is not None:
        return Expanded(error=f"/{name} {target.signature}: {problem}")
    reply = await mcp.get_prompt(target.server, target.name, arguments)
    if reply.error is not None:
        return Expanded(error=f"/{name}: {reply.error}")
    return Expanded(reply.text + ("\n\n" + rest.strip() if rest.strip() else ""), reply.images)
