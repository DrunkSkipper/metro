"""Permission policy: deny rules > allow rules > session grants > class default.

Pure and testable — the frontend injects the interactive ask. "The model proposes, code decides
the risk": a bash allow-prefix must cover *every* shell segment, a deny prefix any one (including
the inside of `$(...)`/backticks), and a command using constructs a prefix cannot reason about
(command substitution, backticks, redirection, background jobs, newlines) is never auto-allowed —
by a configured prefix or by one `a` granted for the session alike; an exact grant is the one
way around it. Two path rules sit under the prefixes, each on a command whose whole effect is an `rm` /
`mv`: a plain one on files the session read inside `allow_paths`, and any shape of it — the recursion
and the globs included — whole inside a `scratch_paths` tree. `deny_paths` comes before all of them and
before the mode: a path the user keeps from the model is refused in yolo too.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from metro.auto_mode import AutoModeClassifier
from metro.tools import Tool, ToolContext, always_asks, denied_path, glob_head, local_call, read_only_call
from metro.types import Allow, Ask, Decision, Deny, ToolCall, preview_of

_SEPARATORS = re.compile(r"&&|\|\||;|\n|\r|&|\|")
_QUOTES = "'\""
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S*)\s+")


def _escaped(text: str, i: int) -> bool:
    backslashes = 0
    j = i - 1
    while j >= 0 and text[j] == "\\":
        backslashes += 1
        j -= 1
    return backslashes % 2 == 1


def _split_outside_quotes(text: str) -> list[tuple[str, bool]]:
    """(token, is_separator) pairs; separators inside quotes are plain text."""
    out: list[tuple[str, bool]] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote and not _escaped(text, i):
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch in _QUOTES and not _escaped(text, i):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < len(text):
            buf.append(text[i : i + 2])
            i += 2
            continue
        m = _SEPARATORS.match(text, i)
        if m:
            if buf:
                out.append(("".join(buf), False))
            out.append((m.group(0), True))
            buf = []
            i = m.end()
            continue
        buf.append(ch)
        i += 1
    if buf:
        out.append(("".join(buf), False))
    return out


def _outside_quotes(text: str, opaque: str = _QUOTES) -> str:
    """The command with quoted text removed; `opaque` = quote chars that suppress expansion."""
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote and not _escaped(text, i):
                quote = None
        elif ch in opaque and not _escaped(text, i):
            quote = ch
        elif ch == "\\" and i + 1 < len(text) and text[i + 1] in "&<>|;":
            i += 2  # an escaped operator is a literal character
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def segments(command: str) -> list[str]:
    """Shell segments an allow/deny prefix is checked against (quote-aware; newlines separate)."""
    out: list[str] = []
    for token, is_sep in _split_outside_quotes(command):
        if is_sep:
            continue
        seg = " ".join(token.strip().strip("({)}").strip().split())
        while True:
            m = _ASSIGN_RE.match(seg)
            if not m:
                break
            seg = seg[m.end() :]
        if seg:
            out.append(seg)
    return out


def substitution_bodies(command: str) -> list[str]:
    """Text inside $(...) and backticks — deny prefixes are checked against it too.

    Only single quotes suppress expansion, so double-quoted text is scanned as well.
    """
    bodies: list[str] = []
    depth = 0
    start = -1
    in_single = False
    i = 0
    while i < len(command):
        ch = command[i]
        if in_single:
            if ch == "'" and not _escaped(command, i):
                in_single = False
            i += 1
            continue
        if ch == "'" and not _escaped(command, i):
            in_single = True
        elif command.startswith("$(", i):
            if depth == 0:
                start = i + 2
            depth += 1
            i += 2
            continue
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0:
                bodies.append(command[start:i])
        elif ch == "`":
            end = command.find("`", i + 1)
            if end > 0:
                bodies.append(command[i + 1 : end])
                i = end + 1
                continue
        i += 1
    return bodies


def complexities(command: str) -> list[str]:
    """Shell constructs a prefix rule cannot reason about; any of them forbids auto-allow."""
    found: list[str] = []
    if "$(" in _outside_quotes(command, opaque="'"):
        found.append("command substitution")
    if "`" in _outside_quotes(command, opaque="'"):
        found.append("backticks")
    bare = _outside_quotes(command)
    if "<" in bare or ">" in bare:
        found.append("redirection")
    if "&" in bare.replace("&&", ""):
        found.append("background job")
    if "\n" in command or "\r" in command:
        found.append("newline")
    return found


def _prefix_match(segment: str, prefix: str) -> bool:
    p = prefix.strip()
    return bool(p) and (segment == p or segment.startswith(p + " "))


def _compile_all(patterns: Sequence[str], table: str) -> list[re.Pattern[str]]:
    """`allow_bash_re` / `deny_bash_re` as compiled patterns: a broken one is a `ValueError` naming its table
    and itself (N16, 2026-12-19 — the user: "permits that allow regexes — like clab/ssh calls"). A pattern is
    matched whole against a shell segment (`re.fullmatch`), so `^` and `$` in one are redundant, not wrong."""
    out: list[re.Pattern[str]] = []
    for pat in patterns:
        try:
            out.append(re.compile(pat))
        except re.error as e:
            raise ValueError(f"[{table}] not a regex: {pat!r} — {e}") from e
    return out


def _re_match(segment: str, patterns: Iterable[re.Pattern[str]]) -> bool:
    return any(p.fullmatch(segment) for p in patterns)


def _name_match(name: str, patterns: Iterable[str]) -> bool:
    return any(name == pat or fnmatch.fnmatchcase(name, pat) for pat in patterns)


# wrappers whose subcommand is the decision: `git push` is not `git status`, `uv add` is not `uv run`
_WRAPPERS = frozenset("git uv pip pip3 npm pnpm yarn bun cargo docker docker-compose kubectl brew go poetry gh apt systemctl".split())
# a directory change or a shell keyword: a segment that starts with one is not a program to grant
_NOT_A_PROGRAM = frozenset("cd pushd popd for while until if then else do done fi { ( [ [[ true false :".split())
_PROGRAM = re.compile(r"[A-Za-z_][\w.+-]*")


def always_prefix(command: str) -> str:
    """What `a` (always) grants for a bash command — Claude Code's "don't ask again for commands
    that start with …": the first word of its first segment that is a plain command (`rm tests/x
    && git status` → `rm`), or two when the first is a wrapper whose subcommand is the decision
    (`git push`, `uv add`). A directory change, a shell keyword or a `VAR=$(…)` line is skipped:
    there is nothing to grant in them. "" when no segment qualifies (the exact command is)."""
    for seg in segments(command):
        words = seg.split()
        if not words or not _PROGRAM.fullmatch(words[0]) or words[0] in _NOT_A_PROGRAM:
            continue
        return f"{words[0]} {words[1]}" if words[0] in _WRAPPERS and len(words) > 1 else words[0]
    return ""


_RM_MV_FLAGS = {
    "-f",
    "-i",
    "-v",
    "-n",
    "--force",
    "--interactive",
    "--verbose",
    "--",
}  # what changes the prompting or the overwrite only: nothing that reaches past the named files
_GLOB_OR_QUOTE = re.compile(r"""[*?\["'`\\]""")


def plain_write_targets(command: str) -> tuple[list[str], bool] | None:
    """The paths a plain `rm` or `mv` names — `(paths, is_move)`, every shell segment one of the two — or
    None for any other shape: another command, a flag that reaches past the named files (`-r`, `-rf`), a
    glob, a quote, anything `complexities` names. What is left is a command whose whole effect is on the
    files it names, each by its own name; `_plain_writes_allowed` says whether those are the project's."""
    if complexities(command) or _GLOB_OR_QUOTE.search(command):
        return None
    paths: list[str] = []
    move = False
    for seg in segments(command):
        tokens = seg.split()
        if not tokens or tokens[0] not in ("rm", "mv"):
            return None
        move = move or tokens[0] == "mv"
        named = False
        for token in tokens[1:]:
            if not named and token.startswith("-"):
                if token not in _RM_MV_FLAGS:
                    return None
                continue
            named = True  # the first path — or past `--`: every token is one
            paths.append(token)
    return (paths, move) if paths else None


_QUOTE_OR_ESCAPE = re.compile(r"""["'`\\]""")
_RM_RECURSIVE = re.compile(r"-[rRfivn]+\Z")  # rm's short options together: under a scratch root the recursion is the point
_SCRATCH_TOKEN = re.compile(r"[\w.\-/+@:,*?\[\]]+\Z")  # a plain path or a glob: nothing the shell turns into another path


def scratch_write_targets(command: str) -> list[str] | None:
    """The paths of an `rm` / `mv` that could fall whole inside a scratch tree (`PermissionPolicy.scratch_paths`)
    — the recursion and the globs allowed there — or None for any other shape: another command, an option
    that is not rm's or mv's own, a quote or a backslash, a token outside letters, digits, `/`, `.`, `-`, `_`
    and the glob characters (`$`, `{`, `~` expand into a path the command does not spell), anything
    `complexities` names. `_scratch_writes_allowed` says whether every path does fall inside one."""
    if complexities(command) or _QUOTE_OR_ESCAPE.search(command):
        return None
    paths: list[str] = []
    for seg in segments(command):
        tokens = seg.split()
        if not tokens or tokens[0] not in ("rm", "mv"):
            return None
        named = False
        for token in tokens[1:]:
            if not named and token.startswith("-"):
                if token == "--":
                    named = True  # past it every token is a path
                elif token not in _RM_MV_FLAGS and not (tokens[0] == "rm" and _RM_RECURSIVE.match(token)):
                    return None
                continue
            named = True
            if not _SCRATCH_TOKEN.match(token):
                return None
            paths.append(token)
    return paths or None


_GLOB_CHAR = re.compile(r"[*?\[]")


def _words(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:  # an unbalanced quote: the shell's own words are not ours to know — the plain split is
        return segment.split()


def _named(word: str, base: Path) -> Path:
    named = os.path.expandvars(os.path.expanduser(word))
    return Path(named) if os.path.isabs(named) else base / named


def denied_in_command(command: str, patterns: Sequence[str], *, root: Path) -> str | None:
    """The pattern a path a shell command names is kept by, or None: every word of every segment and of every
    substitution body, `~` and `$VAR` expanded, a `cd` followed as the shell would resolve what comes after
    it, a glob taken by its literal head — which counts too when a kept path's own head begins with it
    (`~/.ss*` reaches `~/.ssh`). What is seen is the named path: a script that opens the file itself is not
    — the sandbox is the boundary for what runs inside it (2026-12-10: the file tools read anything, and
    `cat` was a static allow)."""
    for text in [command, *substitution_bodies(command)]:
        base = root
        for segment in segments(text):
            words = _words(segment)
            for word in words:
                here = _named(word, base)
                if (kept := denied_path(here, patterns)) is not None:
                    return kept
                glob = _GLOB_CHAR.search(str(here))
                if glob is not None and glob.start():  # a glob names what its literal head holds
                    real = os.path.realpath(str(here)[: glob.start()])
                    if (kept := denied_path(real, patterns)) is not None:
                        return kept
                    overlap = next((p for p in patterns if glob_head(p).startswith(real)), None)
                    if overlap is not None:
                        return overlap
            if words[:1] == ["cd"] and len(words) > 1 and not _GLOB_CHAR.search(words[1]):
                base = Path(os.path.realpath(_named(words[1], base)))
    return None


def _resolved_pattern(pattern: str) -> str:
    """An `allow_paths` pattern is matched against resolved targets, so its literal prefix is
    resolved too: `/tmp/*` is `/private/tmp/*` on macOS, where /tmp is a symlink. A relative
    pattern is left as it is."""
    first = re.search(r"[*?\[]", pattern)
    head = pattern[: first.start() if first else len(pattern)].rstrip("/")
    return os.path.realpath(head) + pattern[len(head) :] if os.path.isabs(head) else pattern


PLAN_NOTE = (
    "plan mode: nothing changes until your plan is approved — present it with `ExitPlanMode`"  # what a refused call is told (2026-12-08)
)


class PermissionPolicy:
    def __init__(
        self,
        *,
        mode: str = "ask",
        allow_tools: Sequence[str] = (),
        ask_tools: Sequence[str] = (),
        deny_tools: Sequence[str] = (),
        allow_paths: Sequence[str] = (),
        deny_paths: Sequence[str] = (),
        scratch_paths: Sequence[str] = (),
        allow_bash: Sequence[str] = (),
        deny_bash: Sequence[str] = (),
        allow_bash_re: Sequence[str] = (),
        deny_bash_re: Sequence[str] = (),
        trust: dict[str, str] | None = None,
    ) -> None:
        self.mode = mode
        self.allow_tools = list(allow_tools)
        self.ask_tools = list(ask_tools)
        self.deny_tools = list(deny_tools)
        self.allow_paths = [_resolved_pattern(os.path.expanduser(p)) for p in allow_paths]
        self.deny_paths = [_resolved_pattern(os.path.expanduser(p)) for p in deny_paths]  # kept from the model: refused before the mode
        self.scratch_paths = list(scratch_paths)  # resolved per decision: a symlinked root is followed as its targets are
        self.allow_bash = list(allow_bash)
        self.deny_bash = list(deny_bash)
        self.allow_bash_re = list(allow_bash_re)  # the patterns as declared (`describe`'s rows); compiled below
        self.deny_bash_re = list(deny_bash_re)
        self._allow_re = _compile_all(allow_bash_re, "allow_bash_re")
        self._deny_re = _compile_all(deny_bash_re, "deny_bash_re")
        self.trust = dict(trust or {})
        self.session_grants: set[str] = set()
        self.session_allow_bash: list[str] = []  # what `a` granted as prefixes (`always_prefix`)
        self.auto: AutoModeClassifier | None = None  # attached by build_runtime; None = no classifier

    @property
    def mode(self) -> str:
        """ask | auto | yolo | read-only | plan. Set like an attribute: entering plan remembers the mode it came
        from (`plan_from`) — an approval returns to it."""
        return self._mode

    @mode.setter
    def mode(self, value: str) -> None:
        old = getattr(self, "_mode", "")
        self._mode = value
        self.plan_from = (old if old != "plan" else getattr(self, "plan_from", "")) if value == "plan" else ""

    async def decide_async(self, call: ToolCall, tool: Tool, ctx: ToolContext, request: str = "") -> Decision:
        """Static rules first; in auto mode the remaining "ask" goes to the classifier — whose own
        "ask" (unsure, or the classifier unreachable) carries its reason to the user. Its verdict
        passes as it is: an allow runs, a deny ends the call, an ask asks.

        **A deny is a deny, whatever its reason says.** A first cut read a deny whose reason deferred
        to the user as an ask; live, the fast model kept writing deny with "user's call" for a
        force-push, and the rule would have turned that refusal into a question (2026-12-07). The
        model's label is fixed in its prompt (`CLASSIFIER_PROMPT`: deny means "must not run", never
        "the user should decide"), not re-read from its prose.

        **An `always_asks` call is never classified** (the user, 2026-12-08: "git push never denied, but
        asks"). The static rule already made it a question — the user's call, every time — and to send
        that question on was to let a deny end what the rule had asked: a push the user had just
        requested came back `auto mode: Push publishes commits to a remote; publishing is the user's
        call every time`. The question goes to the user as it is, with no reason: `auto-check:` is the
        classifier's line, and this is the rule's."""
        d = self.decide(call, tool, ctx)
        if isinstance(d, Ask) and self.mode == "auto" and self.auto is not None and not always_asks(tool, call.input):
            verdict = await self.auto.classify(call, tool, ctx, request)
            if verdict.decision == "allow":
                return Allow("auto", verdict.reason, verdict.raw)
            if verdict.decision == "deny":
                return Deny(f"auto mode: {verdict.reason}" if verdict.reason else "auto mode denied", verdict.raw)
            return Ask(d.preview, verdict.reason, verdict.raw)
        return d

    def decide(self, call: ToolCall, tool: Tool, ctx: ToolContext) -> Decision:
        if always_asks(tool, call.input) and self.mode not in ("read-only", "plan") and not _name_match(tool.name, self.allow_tools):
            # `Git`'s `fetch`/`pull`/`push` and `Bash`'s `!host`: ask in every mode but read-only (which
            # denies without prompting), under any session grant — the upstream and the host are the
            # user's call every time (their rule); only their own explicit `allow_tools` entry stands
            # over it. Before the mode: yolo does not publish for them. In auto mode the question is not
            # the classifier's to answer (`decide_async`).
            return Ask(preview_of(tool.name, call.input))
        if self.deny_paths and (kept := self._kept_path(call, ctx)) is not None:
            # before the mode, as `always_asks` is: yolo does not read a key store the user kept from the model
            return Deny(f"denied by rule (path): {kept} — the user keeps this path from the model (permissions.deny_paths)")
        if self.mode == "yolo":
            return Allow("yolo")
        if self.mode == "read-only":
            return Allow("read-only") if read_only_call(tool, call.input) else Deny("read-only mode")
        if self.mode == "plan":
            # plan mode (2026-12-08): read and think, change nothing — the way out is `ExitPlanMode`, whose
            # question the user answers; an approval returns to the mode plan was entered from
            return Allow("plan") if read_only_call(tool, call.input) else Deny(PLAN_NOTE)
        name = tool.name
        if _name_match(name, self.deny_tools):
            return Deny("denied by rule (tool)")
        if name == "Bash":
            return self._decide_bash(call, ctx)
        if name in ("Write", "Update") and self._path_allowed(call, ctx):
            return Allow("rule")
        if _name_match(name, self.allow_tools):
            return Allow("rule")
        if name in self.session_grants:
            return Allow("session")
        if name.startswith("mcp__"):
            return self._decide_mcp(call, tool)
        if _name_match(name, self.ask_tools):
            return Ask(preview_of(name, call.input))
        if read_only_call(tool, call.input):
            return Allow("default")
        if local_call(tool, call.input):
            # a local change by the tool's own contract (`Git`'s `commit`, `checkout` — the user, 2026-12-09:
            # "Worktree can be changed w/o ask"): allowed as a class default, and not a read — read-only
            # and plan modes denied it above, a sub-agent's view refuses it, and never the classifier's
            return Allow("local")
        return Ask(preview_of(name, call.input))

    def _kept_path(self, call: ToolCall, ctx: ToolContext) -> str | None:
        """The pattern a call's own path is kept by: a word of a shell command, or the `path` a tool names —
        metro's file tools; an MCP server's `path` is its own to judge."""
        if not isinstance(call.input, dict):
            return None
        if call.name == "Bash":
            return denied_in_command(str(call.input.get("command", "")), self.deny_paths, root=ctx.root)
        path = call.input.get("path")
        if call.name.startswith("mcp__") or not isinstance(path, str) or not path:
            return None
        return denied_path(ctx.resolve_read(path), self.deny_paths)

    def _decide_bash(self, call: ToolCall, ctx: ToolContext) -> Decision:
        raw = str(call.input.get("command", ""))
        command = " ".join(raw.split())
        segs = segments(raw)
        inner = [s for body in substitution_bodies(raw) for s in segments(body)]
        if any(_prefix_match(s, d) for d in self.deny_bash for s in [*segs, *inner]) or any(
            _re_match(s, self._deny_re) for s in [*segs, *inner]
        ):
            return Deny("denied by rule (bash command matches a deny prefix or a deny regex)")
        plain = plain_write_targets(raw)
        if plain is not None and self._plain_writes_allowed(*plain, ctx):
            return Allow("rule")
        scratch = scratch_write_targets(raw)
        if scratch is not None and self._scratch_writes_allowed(scratch, ctx):
            return Allow("rule")
        simple = not complexities(raw)
        if simple and segs:
            # a segment is covered by an allow prefix or an allow regex; every segment still needs one of either
            by_rule = [any(_prefix_match(s, a) for a in self.allow_bash) or _re_match(s, self._allow_re) for s in segs]
            if all(by_rule):
                return Allow("rule")
            # a session prefix adds to the configured ones: every segment still needs one of either
            if self.session_allow_bash and all(
                ok or any(_prefix_match(s, a) for a in self.session_allow_bash) for ok, s in zip(by_rule, segs, strict=True)
            ):
                return Allow("session")
        if command in self.session_grants:
            return Allow("session")
        return Ask(command)

    def _path_allowed(self, call: ToolCall, ctx: ToolContext) -> bool:
        target, _ = ctx.resolve_write(str(call.input.get("path", "")))
        return target is not None and any(fnmatch.fnmatch(str(target), p) for p in self.allow_paths)

    def _plain_writes_allowed(self, paths: list[str], move: bool, ctx: ToolContext) -> bool:
        """Every path of a plain `rm` / `mv` is a write the rules let through unasked, as a `Write`'s is
        (2026-12-08: Bash had no path rule, so every deletion of a scratch file went to the classifier — and
        was denied): inside `allow_paths`; an existing file, one read this session (or written — the
        read-before-write guard's own ledger); never a directory or a symlink; a `mv`'s last path may be
        new, its parent an existing directory. One path outside them and the whole command asks."""
        resolved = []
        for path in paths:
            target, _ = ctx.resolve_write(path)
            if target is None or not any(fnmatch.fnmatch(str(target), p) for p in self.allow_paths):
                return False
            resolved.append(target)
        for i, target in enumerate(resolved):
            exists = target.exists() or target.is_symlink()
            if target.is_symlink() or (target.exists() and not target.is_file()):
                return False
            if move and i == len(resolved) - 1 and not exists:
                if not target.parent.is_dir():
                    return False
                continue
            if not exists or target not in ctx.read_texts:
                return False
        return True

    def _scratch_writes_allowed(self, paths: list[str], ctx: ToolContext) -> bool:
        """Every path of an `rm` / `mv` resolves inside a `scratch_paths` tree — thrown-away ground, where a
        directory, a recursion and a glob are nothing to ask about (2026-12-08: the plain-write rule covers a
        single read file, and auto mode went on refusing the `rm` of a scratch script as destructive, session
        after session; the user: "add explicit permission to modify notes/scratch w/o user permission").
        Resolved first, so `..`, a symlink leading out or a glob's parent outside asks; one path outside and
        the whole command asks. A relative entry is under the working directory."""
        if not self.scratch_paths or ctx is None:
            return False
        roots = []
        for entry in self.scratch_paths:
            root = Path(entry).expanduser()
            try:
                roots.append((root if root.is_absolute() else ctx.root / root).resolve())
            except OSError:
                continue  # a loop of symlinks names no tree
        for path in paths:
            target, _ = ctx.resolve_write(path)
            if target is None or not any(target == root or target.is_relative_to(root) for root in roots):
                return False
        return True

    def _decide_mcp(self, call: ToolCall, tool: Tool) -> Decision:
        # mcp__<server>__<tool>; trust = all -> allow, none -> deny, read_only/None -> by annotation
        parts = call.name.split("__")
        server = parts[1] if len(parts) >= 3 else ""
        level = self.trust.get(server)
        if level == "all":
            return Allow("rule")
        if level == "none":
            return Deny("MCP server is not trusted (trust = none)")
        if read_only_call(tool, call.input):
            return Allow("default")
        return Ask(preview_of(call.name, call.input))

    def grant(self, call: ToolCall) -> None:
        """`a` (always, this session). A bash command is granted exactly — and its `always_prefix`
        (`rm`, `git push`) becomes a session allow-prefix, so a later simple command made of it
        and other allowed segments runs unasked, while a compound with anything else or a
        substitution still asks. Any other tool is granted by name."""
        if call.name == "Bash":
            raw = str(call.input.get("command", ""))
            self.session_grants.add(" ".join(raw.split()))
            prefix = always_prefix(raw)
            if prefix and prefix not in self.session_allow_bash:
                self.session_allow_bash.append(prefix)
        else:
            self.session_grants.add(call.name)

    def always_hint(self, call: ToolCall) -> str:
        """What `a` will grant, for the question's wording: the Bash prefix (`rm`, `git push`) or
        "" — the exact command only, or the tool by name."""
        if call.name != "Bash":
            return ""
        return always_prefix(str(call.input.get("command", "")))

    def describe(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "session_grants": sorted(self.session_grants),
            "session_allow_bash": list(self.session_allow_bash),
            "allow_bash": self.allow_bash,
            "deny_bash": self.deny_bash,
            "allow_bash_re": self.allow_bash_re,
            "deny_bash_re": self.deny_bash_re,
            "allow_tools": self.allow_tools,
            "ask_tools": self.ask_tools,
            "deny_tools": self.deny_tools,
            "allow_paths": self.allow_paths,
            "deny_paths": self.deny_paths,
            "scratch_paths": self.scratch_paths,
        }
