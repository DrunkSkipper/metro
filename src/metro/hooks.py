"""Claude Code's hooks — the same format, the same semantics, metro's own files.

A hook is a shell command fired at a lifecycle event, read from the settings files in Claude Code's
format: `~/.metro/settings.json`, then the project's — `.metro/settings.json`,
`.metro/settings.local.json` (one event's lists are concatenated in that order;
`config.project_dirs`). The format is Claude Code's; the files are metro's own — another tool's
`.claude/` is not read (2026-12-05, the user). The command gets Claude Code's JSON on stdin
(`session_id`, `transcript_path`, `cwd`, `hook_event_name`
and the event's own fields), and answers with its exit code: 0 is success (stdout is context for
`UserPromptSubmit` and `SessionStart`; a JSON `hookSpecificOutput` may carry a decision), 2 blocks
— stderr goes to the model (`PreToolUse`, `PostToolUse`) or the user (`UserPromptSubmit`), or sends
the model on (`Stop`, `SubagentStop`) — anything else is a non-blocking error shown in the outcome.
`matcher` names a tool or a regex over its name, `timeout` seconds (60), `async: true` fires and
forgets. Events: PreToolUse, PostToolUse, UserPromptSubmit, Notification, PermissionRequest, Stop,
SubagentStop, PreCompact, SessionStart, SessionEnd. The hooks of one event all run, in order (as
Claude Code runs them all); the first block is what counts.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from metro.config import metro_dir, project_dirs

EVENTS = (
    "PreToolUse",
    "PostToolUse",
    "UserPromptSubmit",
    "Notification",
    "PermissionRequest",
    "Stop",
    "SubagentStart",
    "SubagentStop",
    "PreCompact",
    "SessionStart",
    "SessionEnd",
    "PostToolUseFailure",  # metro's own: a call that failed, its error to the hook (a denial is not a failure)
    "CwdChanged",  # metro's own: the session's directory changed (the chat's /cd, /worktree) — a project's hooks may want reloading
)
DEFAULT_TIMEOUT = 60.0
MAX_OUTPUT_CHARS = 10_000  # what a hook may say into the model or the terminal


@dataclass(frozen=True)
class Hook:
    command: str
    timeout: float = DEFAULT_TIMEOUT
    async_: bool = False  # fire and forget: its result is nobody's


@dataclass(frozen=True)
class HookGroup:
    matcher: str | None  # a tool name or a regex over it; "" / None = every tool
    hooks: tuple[Hook, ...]

    def matches(self, tool_name: str | None) -> bool:
        if not self.matcher:
            return True
        if tool_name is None:
            return False
        return tool_name == self.matcher or re.search(self.matcher, tool_name) is not None


@dataclass
class HookResult:
    exit_code: int | None  # None: it could not run
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def blocked(self) -> bool:
        return self.exit_code == 2

    def json_output(self) -> dict[str, Any]:
        """stdout as JSON when it is (Claude Code's `hookSpecificOutput` rides in it)."""
        try:
            data = json.loads(self.stdout)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


@dataclass
class HookOutcome:
    """What the matching hooks said, in order: the first block and its message, the context the
    successful ones printed, a structured decision, and what went wrong without blocking."""

    event: str
    blocked: bool = False
    message: str = ""  # a block's stderr: to the model, or the user for UserPromptSubmit
    context: str = ""  # stdout of the exits 0: context for the user prompt / the session start
    decision: str | None = None  # PreToolUse: deny | allow | ask; Stop / SubagentStop: block
    reason: str = ""  # the structured decision's reason
    updated_input: dict[str, Any] | None = None  # PreToolUse: the call's input as the hook rewrote it (`updatedInput`)
    errors: list[str] = field(default_factory=list)
    ran: int = 0


class Hooks:
    def __init__(
        self,
        groups: dict[str, tuple[HookGroup, ...]],
        *,
        cwd: Path,
        session_id: str,
        transcript_path: Path,
    ) -> None:
        self.groups = groups
        self.cwd = cwd
        self.session_id = session_id
        self.transcript_path = transcript_path
        self.problems: list[str] = []  # malformed entries skipped while loading, with their reasons
        self.skipped: list[str] = []  # project settings files with hooks, not loaded: the directory is not trusted
        self._background: set[asyncio.Task[None]] = set()

    # -- loading ---------------------------------------------------------------------------

    @classmethod
    def from_settings(cls, data: dict[str, Any], **where: Any) -> Hooks:
        """The `hooks` table of one settings file (already parsed); anything malformed is skipped
        with its reason in `problems`."""
        groups: dict[str, tuple[HookGroup, ...]] = {}
        problems: list[str] = []
        for event, entries in (data.get("hooks") or {}).items():
            if event not in EVENTS:
                continue  # Claude Code has events metro has no moment for (StopFailure, …)
            parsed: list[HookGroup] = []
            for i, entry in enumerate(entries if isinstance(entries, list) else []):
                try:
                    group, bad = _group(entry)
                except ValueError as e:
                    problems.append(f"{event}[{i}]: {e}")
                    continue
                parsed.append(group)
                problems += [f"{event}[{i}]: {e}" for e in bad]
            groups[event] = tuple(parsed)
        hooks = cls(groups, **where)
        hooks.problems = problems
        return hooks

    @classmethod
    def load(cls, cwd: Path, session_id: str, transcript_path: Path, *, trusted: bool = False) -> Hooks:
        """The user's settings (`~/.metro/settings.json`), then the project's — the shared
        `settings.json` of each config dir (metro's, Claude Code's), then each local one —
        concatenated per event. The project's files are hooks only in a trusted directory
        (`config.cwd_trusted`): a cloned repo can carry them, and a hook is a command metro would
        run; untrusted, the files that carry hooks are read and `skipped`, for the frontends to say."""
        project = project_dirs(cwd)
        user_file = metro_dir() / "settings.json"
        files = [user_file, *[d / "settings.json" for d in project], *[d / "settings.local.json" for d in project]]
        merged: dict[str, list[HookGroup]] = {}
        problems: list[str] = []
        skipped: list[str] = []
        for path in files:
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                continue  # absent, or not JSON: Claude Code would say so; nothing to run
            if not isinstance(data, dict):
                continue
            if path != user_file and not trusted:
                if data.get("hooks"):
                    skipped.append(str(path))
                continue
            loaded = cls.from_settings(data, cwd=cwd, session_id=session_id, transcript_path=transcript_path)
            for event, parsed in loaded.groups.items():
                merged.setdefault(event, []).extend(parsed)
            problems += [f"{path}: {p}" for p in loaded.problems]
        hooks = cls({e: tuple(g) for e, g in merged.items()}, cwd=cwd, session_id=session_id, transcript_path=transcript_path)
        hooks.problems = problems
        hooks.skipped = skipped
        return hooks

    # -- running ---------------------------------------------------------------------------

    def has(self, event: str) -> bool:
        return bool(self.groups.get(event))

    def matching(self, event: str, tool_name: str | None = None) -> list[Hook]:
        return [h for g in self.groups.get(event, ()) if g.matches(tool_name) for h in g.hooks]

    async def run(self, event: str, data: dict[str, Any], *, tool_name: str | None = None) -> HookOutcome:
        """Fire the event's matching hooks in order and collect what they said. All of them run, as
        Claude Code runs them all; the first block (exit 2) is the one kept. An `async` hook is
        started and left alone; a timeout or a crash is an error in the outcome, never an
        exception."""
        outcome = HookOutcome(event)
        hooks = self.matching(event, tool_name)
        if not hooks:
            return outcome
        payload = {
            "session_id": self.session_id,
            "transcript_path": str(self.transcript_path),
            "cwd": str(self.cwd),
            "hook_event_name": event,
            **data,
        }
        for hook in hooks:
            if hook.async_:
                self._spawn(hook, payload)
                continue
            result = await self._exec(hook, payload)
            outcome.ran += 1
            if result.timed_out:
                outcome.errors.append(f"{hook.command}: timed out after {hook.timeout:g}s")
                continue
            if result.exit_code is None:
                outcome.errors.append(f"{hook.command}: could not run")
                continue
            if result.blocked:
                if not outcome.blocked:  # the first block is the one that counts
                    outcome.blocked, outcome.message = True, result.stderr.strip() or result.stdout.strip()
                continue
            if result.exit_code != 0:
                outcome.errors.append(f"{hook.command}: exit {result.exit_code}: {result.stderr.strip()[:200]}")
                continue
            specific = result.json_output()
            if specific:
                _decide(outcome, event, specific)
            if result.stdout.strip():
                outcome.context = (outcome.context + "\n" if outcome.context else "") + result.stdout.strip()
        return outcome

    async def close(self) -> None:
        """Wait for the fire-and-forget hooks (bounded by their timeouts) — the session end."""
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)

    async def _exec(self, hook: Hook, payload: dict[str, Any]) -> HookResult:
        env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.cwd)}
        try:
            proc = await asyncio.create_subprocess_shell(
                hook.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                env=env,
                limit=MAX_OUTPUT_CHARS * 4,
                start_new_session=True,  # its own process group: a timeout kills what it started
            )
        except OSError as e:
            return HookResult(None, stderr=str(e))
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(json.dumps(payload).encode() + b"\n"), hook.timeout
            )  # the newline: a `read -r line` hook reads it as one line
        except TimeoutError:
            _kill_group(proc)
            return HookResult(None, timed_out=True)
        except asyncio.CancelledError:
            _kill_group(proc)
            raise
        return HookResult(
            proc.returncode,
            out.decode("utf-8", errors="replace")[:MAX_OUTPUT_CHARS],
            err.decode("utf-8", errors="replace")[:MAX_OUTPUT_CHARS],
        )

    def _spawn(self, hook: Hook, payload: dict[str, Any]) -> None:
        async def background() -> None:
            await self._exec(hook, payload)

        task = asyncio.create_task(background())
        self._background.add(task)
        task.add_done_callback(self._background.discard)


def _decide(outcome: HookOutcome, event: str, output: dict[str, Any]) -> None:
    """Claude Code's structured answers: PreToolUse's `hookSpecificOutput.permissionDecision`
    (deny / allow / ask — ask is the user's question, read where the asks are made: the hooks run after the
    rules and before them, since 2026-12-10; `updatedInput` the call's input rewritten), PostToolUse's
    top-level `decision: block` with its reason and its `additionalContext`; Stop's and SubagentStop's
    top-level `decision: block` with its `reason`."""
    if event == "PreToolUse":
        specific = output.get("hookSpecificOutput")
        specific = specific if isinstance(specific, dict) else {}
        decision = specific.get("permissionDecision")
        if decision in ("deny", "ask"):
            outcome.blocked = True
            outcome.decision = decision
            outcome.reason = str(specific.get("permissionDecisionReason") or f"{decision} by a hook")
        elif decision == "allow":
            outcome.decision = "allow"
        updated = specific.get("updatedInput")
        if isinstance(updated, dict):
            outcome.updated_input = updated
    elif event == "PostToolUse":
        if output.get("decision") == "block":
            outcome.blocked = True
            outcome.decision = "block"
            outcome.reason = str(output.get("reason") or "blocked by a PostToolUse hook")
        extra = output.get("additionalContext")
        if isinstance(extra, str) and extra.strip():
            outcome.context = extra.strip()
    elif event in ("Stop", "SubagentStop") and output.get("decision") == "block":
        outcome.blocked = True
        outcome.decision = "block"
        outcome.reason = str(output.get("reason") or "a hook wants the turn to go on")


def _group(entry: Any) -> tuple[HookGroup, list[str]]:
    """One settings entry: `{matcher?, hooks: [...]}`. A malformed hook is skipped on its own —
    its siblings run — and reported; only a malformed entry (no hooks list) is dropped whole."""
    if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
        raise ValueError(f"a hook entry is {{matcher?, hooks: [...]}}, not {str(entry)[:80]}")
    hooks: list[Hook] = []
    problems: list[str] = []
    for i, spec in enumerate(entry["hooks"]):
        try:
            hooks.append(_hook(spec))
        except ValueError as e:
            problems.append(f"hooks[{i}]: {e}")
    matcher = entry.get("matcher")
    if matcher is not None and not isinstance(matcher, str):
        raise ValueError("matcher must be a string")
    return HookGroup(matcher, tuple(hooks)), problems


def _hook(spec: Any) -> Hook:
    if not isinstance(spec, dict):
        raise ValueError("a hook is an object")
    kind = spec.get("type", "command")
    if kind != "command":
        raise ValueError(f'only "command" hooks exist, not {kind!r}')
    command = spec.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("a hook needs a command")
    timeout = spec.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")
    return Hook(command, float(timeout), bool(spec.get("async", False)))


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    """The hook's whole process group (`start_new_session`), so a pipeline dies with its shell."""
    try:
        os.killpg(proc.pid, 9)
    except (ProcessLookupError, PermissionError):
        pass
    if proc.returncode is None:
        proc.kill()
