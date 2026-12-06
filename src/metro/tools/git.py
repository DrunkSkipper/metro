"""Git tool: the repository through vetted operations, never a shell line from the model.

One tool, a fixed list of operations, each a known argv — the model picks an operation and named
arguments; it cannot pass a flag string, a shell metacharacter, or an argument that starts a new
option. The point of it is the read side: `git status --short` was the single most frequent shell
command in a week of sessions (4,346 calls — 46 % of the 9,487 Bash calls that held git; 48 % of
those read-only by subcommand, and every one asked, or spent a classifier call). Those are
read-only *per call* (`is_read_only_call`) and run unasked, beside their siblings.

The risk classes (`is_read_only_call` — the one the policy, the loop's grouping and the sub-agent's
view share):
  read     status, diff, log, show, branch (the list)  — free
  write    add, commit, checkout, stash, fetch, pull    — ask as a write does
  remote   push                                          — asks always, whatever the mode (the user's rule)
A sub-agent gets the read operations alone (`ReadOnlyView`).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
from typing import Any

from metro.tools import ToolContext, ToolOutput, schema, summary_of, truncate
from metro.tools.bash import MAX_CAPTURE, _read_capped, _settle, kill_and_drain

MAX_OUTPUT_CHARS = 10_000
_REF = re.compile(r"^(?!-)[A-Za-z0-9._/^@~:\-]{1,160}$")  # a revision, a branch, a path: no option-injection
_NAME = re.compile(r"^(?!-)[A-Za-z0-9._\-]{1,80}$")  # a remote's name

READ = frozenset({"status", "diff", "log", "show", "branch"})
WRITE = frozenset({"add", "commit", "checkout", "stash", "fetch", "pull"})
OPERATIONS = READ | WRITE | {"push"}


def _ref(value: Any, what: str) -> str | None:
    """A revision, a branch or a path as git takes it: the pattern is the whole guard — no shell
    (there is none: this is argv), no leading `-` (an option-injection), nothing outside it."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _REF.match(value):
        raise ValueError(f"Git: {what} {value!r} is not a revision, a branch or a path")
    return value


def _paths(value: Any) -> list[str]:
    if value is None or value == []:
        return []
    if not isinstance(value, list):
        raise ValueError("Git: `paths` must be a list of strings")
    return [_ref(p, "path") for p in value]  # type: ignore[misc]


class Git:
    name = "Git"
    is_read_only = False  # as a whole: `is_read_only_call` decides per operation

    description = (
        "Git operations on the working directory's repository — a fixed operation with named "
        "arguments, never a raw git command line. `status`, `diff`, `log`, `show` and `branch` are "
        "read-only and run without asking; `add`, `commit`, `checkout`, `stash`, `fetch` and `pull` "
        "ask as a write does; `push` always asks. For anything outside this list use the `Bash` "
        "tool with a `git …` command."
    )

    input_schema = schema(
        {
            "operation": {"type": "string", "enum": sorted(OPERATIONS), "description": "what to do"},
            "message": {"type": "string", "description": "commit: the message (its first line is the subject)"},
            "paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "add/diff: the paths to act on, relative to the working directory; empty = all",
            },
            "all": {"type": "boolean", "description": "commit: stage every tracked change first (-a)"},
            "branch": {"type": "string", "description": "branch (create), checkout, push, pull: the branch"},
            "rev": {"type": "string", "description": "show, diff, log: a commit, a tag or a branch"},
            "limit": {"type": "integer", "description": "log: how many commits (default 30, max 1000)"},
            "args": {
                "type": "object",
                "description": (
                    "operation extras as data: diff `staged`; log `stat`; stash `action` (list, pop, apply, drop); "
                    "push `remote`, `set_upstream`, `force_with_lease`"
                ),
            },
        },
        ["operation"],
    )

    def is_read_only_call(self, args: dict[str, Any]) -> bool:
        """`branch` is read-only when it lists and a write when it creates: the same operation, and the
        policy, the grouping and a sub-agent's view must all agree on which this call is."""
        op = str(args.get("operation") or "")
        return op in READ and (op != "branch" or not args.get("branch"))

    def always_asks(self, args: dict[str, Any]) -> bool:
        """`push` asks in every mode and under any session grant: publishing is the user's call every
        time (their rule, METRO.md 2026-12-06) — only an explicit `allow_tools` entry stands over it."""
        return str(args.get("operation") or "") == "push"

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        try:
            argv, line = self.build(str(args.get("operation") or ""), args)
        except ValueError as e:
            return ToolOutput(str(e), True, summary=str(e))
        if argv is None:
            return ToolOutput(f"Git: unknown operation {args.get('operation')!r}", True)
        return await self._git(argv, line, ctx)

    def build(self, op: str, args: dict[str, Any]) -> tuple[list[str] | None, str]:
        """The operation as argv, and the line the frontends' rows show. A ValueError is the model's
        mistake, said plainly; `None` is an operation this tool does not have. Every model-given value
        is vetted before it is an argument: a branch, a revision or a path matches `_REF`, a remote
        `_NAME`, and nothing may start with `-`."""
        extra: dict[str, Any] = args.get("args") or {}
        if not isinstance(extra, dict):
            raise ValueError("Git: `args` must be an object")
        known: dict[str, set[str]] = {
            "diff": {"staged"},
            "log": {"stat"},
            "stash": {"action"},
            "pull": {"remote"},
            "push": {"remote", "set_upstream", "force_with_lease"},
        }
        for key in extra:
            if key not in known.get(op, ()):
                raise ValueError(f"Git: unknown argument {key!r} for {op}")
        paths = _paths(args.get("paths"))
        branch = _ref(args.get("branch"), "branch")
        rev = _ref(args.get("rev"), "revision")
        limit = args.get("limit")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000):
            raise ValueError("Git: `limit` must be an integer from 1 to 1000")
        if op == "status":
            return ["status", "--porcelain=v1", "-b"], "git status"
        if op == "diff":
            return ["diff", *(["--staged"] if extra.get("staged") else []), *([rev] if rev else []), *paths], "git diff"
        if op == "log":
            form = ["--stat"] if extra.get("stat") else ["--format=%h %s"]
            return ["log", f"-{limit or 30}", *form, *([rev] if rev else [])], "git log"
        if op == "show":
            return ["show", "--stat", "--format=fuller", rev or "HEAD"], "git show"
        if op == "branch":
            return (["branch", branch], "git branch <name>") if branch else (["branch", "--list", "-vv"], "git branch")
        if op == "add":
            return ["add", *(paths or ["-A"])], "git add"
        if op == "commit":
            message = str(args.get("message") or "").strip()
            if not message:
                raise ValueError("Git: `commit` needs a `message`")
            return ["commit", *(["-a"] if args.get("all") else []), "-m", message], "git commit"
        if op == "checkout":
            if not branch:
                raise ValueError("Git: `checkout` needs a `branch`")
            return ["checkout", branch], "git checkout <branch>"
        if op == "stash":
            action = str(extra.get("action") or "list")
            if action not in ("list", "pop", "apply", "drop"):
                raise ValueError("Git: stash `action` must be list, pop, apply or drop")
            if action == "list" and paths:
                return ["stash", "push", "--", *paths], "git stash push <paths>"
            return ["stash", action], f"git stash {action}"
        if op == "fetch":
            return ["fetch", "--all", "--prune"], "git fetch"
        remote = str(extra.get("remote") or "origin")
        if not _NAME.match(remote):
            raise ValueError(f"Git: `remote` {remote!r} is not a remote's name")
        if op == "pull":
            return ["pull", "--ff-only", remote, *([branch] if branch else [])], "git pull"
        if op == "push":
            flags = [f for f, on in (("--set-upstream", "set_upstream"), ("--force-with-lease", "force_with_lease")) if extra.get(on)]
            return ["push", remote, *([branch] if branch else []), *flags], "git push"
        return None, op

    async def _git(self, argv: list[str], line: str, ctx: ToolContext) -> ToolOutput:
        start = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                *argv,
                cwd=ctx.root,
                env={**os.environ, "GIT_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0", "METRO": "1"},
                stdin=asyncio.subprocess.DEVNULL,  # never the terminal: no prompt, no editor, no key
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as e:
            return ToolOutput(f"cannot start git: {e}", True)
        readers = [asyncio.create_task(_read_capped(s, MAX_CAPTURE)) for s in (proc.stdout, proc.stderr)]
        watchers = [asyncio.create_task(proc.wait()), *readers]
        timed_out, died = False, True
        try:
            if not await _settle(watchers, 60):  # git is quick; a network `fetch`/`push` that hangs is cut here
                timed_out = True
                died = await kill_and_drain(proc, watchers)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(kill_and_drain(proc, watchers))
            raise
        kept = [t.result() if t.done() and not t.cancelled() else (b"[output unavailable]", 0) for t in readers]
        (out, dropped_out), (err, dropped_err) = kept
        text = out.decode("utf-8", errors="replace")
        err_text = err.decode("utf-8", errors="replace")
        if err_text.strip():
            text += ("\n" if text and not text.endswith("\n") else "") + "[stderr]\n" + err_text
        if timed_out:
            summary = f"{line} — timed out"
        elif proc.returncode:
            summary = f"{line} — exit {proc.returncode}"
        else:
            summary = summary_of(text)
        if dropped_out + dropped_err:
            text += f"\n[{dropped_out + dropped_err:,} bytes of output not captured]"
        text = text.rstrip("\n") + ("\n[timeout after 60s]" if timed_out else f"\n[exit {proc.returncode}]" if proc.returncode else "")
        text += f"\n[{time.monotonic() - start:.1f}s]"
        content, truncated = truncate(text, MAX_OUTPUT_CHARS)
        if truncated:
            content += "\n[Git: output truncated at 10k chars — `limit` on `log`, or `Bash` for a wider `git log --stat`]"
        return ToolOutput(
            content,
            is_error=bool(timed_out or proc.returncode),
            truncated=truncated or (dropped_out + dropped_err) > 0 or not died,
            summary=summary,
        )
