"""Search tools: Glob and Grep (rg when available, pure-Python fallback)."""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from metro.tools import ToolContext, ToolOutput, denied_path, glob_head, probe, schema, truncate

MAX_GLOB = 200
MAX_GREP_RESULTS = 200
MAX_GREP_CHARS = 30_000
MAX_TEXT_BYTES = 1024 * 1024
RG_TIMEOUT = 30
SKIP_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    ".mypy_cache",
}

Match = tuple[str, int, str]


def _under_skipped(rel: Path) -> bool:
    return any(part in SKIP_DIRS for part in rel.parts[:-1])


def _absolute_split(pattern: str, ctx: ToolContext) -> tuple[bool, Path, str]:
    """An absolute pattern, searched from where its literal head points — a directory (`/a/b/*.py`), or the
    one a partial name sits in (`/a/b*.py`) — as `Read` and `List_dir` take an absolute path (until
    2026-12-11 pathlib's "Non-relative patterns are unsupported" was the whole answer). A relative one
    comes back as it came: the root is then `path`."""
    if not Path(pattern).expanduser().is_absolute():
        return False, ctx.root, pattern
    head = glob_head(pattern)
    base = ctx.resolve_read(head)
    if head.endswith("/") or base.is_dir():
        return True, base, pattern[len(head) :].lstrip("/")
    return True, base.parent, base.name + pattern[len(head) :]


class Glob:
    name = "Glob"
    is_read_only = True
    description = (
        "Find files by glob pattern (e.g. '**/*.py', 'src/*.ts'), sorted, relative to `path`; an absolute "
        "pattern (`/abs/dir/*.md`, `~/notes/*.md`) is searched from the directory it names and its matches "
        "come back as absolute paths. "
        "Build and dependency directories (.git, .venv, node_modules, __pycache__) are skipped."
    )
    input_schema = schema(
        {
            "pattern": {"type": "string", "description": "glob pattern (** allowed)"},
            "path": {"type": "string", "description": "directory to search (default: cwd)"},
        },
        ["pattern"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        pattern = str(args["pattern"])
        root = ctx.resolve_read(str(args.get("path") or "."))
        absolute, base, pattern = await asyncio.to_thread(_absolute_split, pattern, ctx)
        if absolute:
            root = base
        if not (await probe(root)).is_dir:
            return ToolOutput(f"Not a directory: {root}", True)
        try:
            found = await asyncio.to_thread(lambda: list(root.glob(pattern)))
        except (ValueError, OSError, NotImplementedError) as e:
            return ToolOutput(f"Invalid glob pattern {pattern!r}: {e}", True)
        kept = ctx.deny_paths  # a sweep reads what a kept path holds: its files never leave the tool
        rels = sorted(
            str(m) if absolute else str(m.relative_to(root))
            for m in found
            if m.is_file() and not _under_skipped(m.relative_to(root)) and not (kept and denied_path(m, kept))
        )
        files, note = rels, ""
        if len(rels) > MAX_GLOB:
            files = rels[:MAX_GLOB]
            note = f"\n[… {len(rels) - MAX_GLOB} more; narrow the pattern]"
        if not files:
            return ToolOutput(f"No files match {pattern!r} in {root}")
        return ToolOutput("\n".join(files) + note)


MAX_CONTEXT = 20  # `context` lines before and after a match, at most


class Grep:
    name = "Grep"  # Claude Code's casing, so its hook matchers and habits apply
    is_read_only = True
    description = (
        "Search file contents with a regular expression — ripgrep syntax (rg is used when "
        "installed, else a Python fallback). Prefer this over shell grep. "
        "Returns 'path:line:text' matches, or just the file list in files_with_matches mode; "
        "`context` adds that many lines before and after each match, a '-' where the line breaks."
    )
    input_schema = schema(
        {
            "pattern": {"type": "string", "description": "regular expression to search for"},
            "path": {
                "type": "string",
                "description": "file or directory to search (default: cwd)",
            },
            "glob": {
                "type": "string",
                "description": "only files whose name matches this glob (default: all)",
            },
            "ignore_case": {"type": "boolean", "description": "case-insensitive (default false)"},
            "output_mode": {
                "type": "string",
                "enum": ["content", "files_with_matches"],
                "description": "'content' (default) or 'files_with_matches'",
            },
            "max_results": {
                "type": "integer",
                "description": f"stop after N matches (default {MAX_GREP_RESULTS})",
            },
            "context": {
                "type": "integer",
                "description": f"lines of context before and after each match (default 0, at most {MAX_CONTEXT})",
            },
        },
        ["pattern"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        target = ctx.resolve_read(str(args.get("path") or "."))
        info = await probe(target)
        if not info.exists:
            return ToolOutput(f"Path does not exist: {target}", True)
        pattern = str(args["pattern"])
        ignore_case = bool(args.get("ignore_case"))
        try:
            re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as e:
            return ToolOutput(f"Invalid regular expression {pattern!r}: {e}", True)
        mode = str(args.get("output_mode") or "content")
        max_results = args.get("max_results")
        if max_results is None:
            max_results = MAX_GREP_RESULTS
        if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1:
            return ToolOutput("max_results must be a positive integer", True)
        context = args.get("context") or 0
        if isinstance(context, bool) or not isinstance(context, int) or context < 0 or context > MAX_CONTEXT:
            return ToolOutput(f"context must be an integer from 0 to {MAX_CONTEXT}", True)
        file_glob = str(args.get("glob") or "*")
        rg = await asyncio.to_thread(shutil.which, "rg")
        if rg:
            matches = await self._rg(rg, target, pattern, file_glob, ignore_case, max_results, context)
        else:
            matches = await asyncio.to_thread(self._python, target, pattern, ignore_case, file_glob, max_results, context)
        if ctx.deny_paths:  # a sweep reads what a kept path holds: its matches never leave the tool
            base = target if info.is_dir else target.parent
            matches = [m for m in matches if denied_path(base / m[0], ctx.deny_paths) is None]
        if mode == "files_with_matches":
            seen: list[str] = []
            for path, _, _ in matches:
                if path not in seen:
                    seen.append(path)
            body = "\n".join(seen) if seen else f"No files match {pattern!r}"
            return ToolOutput(body)
        if not matches:
            return ToolOutput(f"No matches for {pattern!r} in {target}")
        body = "".join(f"{p}:{n}:{text}\n" for p, n, text in matches)
        content, truncated = truncate(body, MAX_GREP_CHARS)
        note = ""
        if len(matches) >= max_results:
            note = f"\n[showing {len(matches)} matches; narrow the pattern or path]"
        return ToolOutput(content + note, truncated)

    async def _rg(
        self,
        rg: str,
        target: Path,
        pattern: str,
        file_glob: str,
        ignore_case: bool,
        limit: int,
        context: int = 0,
    ) -> list[Match]:
        # rg: the last matching glob wins, so exclusions come after the include glob
        cmd = [rg, "--json", "--color", "never", "--no-messages", "-m", str(limit), "-g", file_glob]
        for skipped in sorted(SKIP_DIRS):
            cmd += ["-g", f"!**/{skipped}/**"]
        if ignore_case:
            cmd.append("-i")
        if context:
            cmd += ["-C", str(context)]  # context lines come as their own events, in file order
        is_file = (await probe(target)).is_file
        base = target.parent if is_file else target
        cmd += [pattern, target.name] if is_file else [pattern, "."]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=base,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=2**22,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), RG_TIMEOUT)
        except TimeoutError:
            proc.kill()
            await proc.communicate()
            raise RuntimeError(f"grep timed out after {RG_TIMEOUT}s") from None
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"rg exited with {proc.returncode}")
        matches: list[Match] = []
        found = 0  # the matches alone: the context lines around them do not count against the limit
        for line in out.decode("utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = event.get("type")
            if kind != "match" and not (context and kind == "context"):
                continue
            data = event["data"]
            rel = data["path"]["text"]
            rel = rel[2:] if rel.startswith("./") else rel
            text = data["lines"]["text"].rstrip("\n")
            matches.append((rel, int(data["line_number"]), f"-{text}" if kind == "context" else text))
            found += kind == "match"
            if found >= limit:
                break
        return matches

    @staticmethod
    def _python(
        target: Path,
        pattern: str,
        ignore_case: bool,
        file_glob: str,
        limit: int,
        context: int = 0,
    ) -> list[Match]:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        matches: list[Match] = []
        found = 0  # the matches alone: the context lines around them do not count against the limit
        if target.is_file():
            base, files = target.parent, [target]
        else:
            base, files = target, []
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
                files.extend(Path(dirpath) / name for name in sorted(filenames) if fnmatch.fnmatch(name, file_glob))
        for path in files:
            if found >= limit:
                break
            try:
                if path.stat().st_size > MAX_TEXT_BYTES:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:8192]:
                continue
            text = data.decode("utf-8", errors="replace")
            rel = os.path.relpath(path, base)
            if not context:
                for number, line in enumerate(text.split("\n"), start=1):
                    if rx.search(line):
                        matches.append((rel, number, line))
                        found += 1
                        if found >= limit:
                            break
                continue
            # the lines within `context` of a match, in order — as rg's events come: one row per line,
            # a context line marked '-', no gap marker between two runs that touch
            lines = text.split("\n")
            hits = [i for i, line in enumerate(lines) if rx.search(line)]
            shown = sorted({j for i in hits[:limit] for j in range(max(0, i - context), min(len(lines), i + context + 1))})
            for j in shown:
                matches.append((rel, j + 1, f"-{lines[j]}" if j not in hits else lines[j]))
            found += len(hits[:limit])
        return matches


def search_tools() -> list:
    return [Glob(), Grep()]
