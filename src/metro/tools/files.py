"""File tools: read_file, write_file, update_file, list_dir.

Writes are confined to the write roots (cwd + the memory dir + metro's own checkout); reads are
unrestricted. write_file and update_file answer with a one-line summary and a unified diff of
the change: the model checks where its edit landed, the REPL shows the summary line, Ctrl-O the
diff — the output carries both apart (`summary`, `diff`) for the frontends.
"""

from __future__ import annotations

import asyncio
import difflib
import os
from pathlib import Path
from typing import Any

from metro.tools import Probe, ToolContext, ToolOutput, probe, schema, truncate

MAX_READ_CHARS = 50_000
MAX_READ_LINES = 2000
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_DIR_ENTRIES = 2000
MAX_DIFF_LINES = 100  # the diff sent back to the model; the summary line carries the totals
DIFF_CONTEXT = 3

_PATH = {
    "type": "string",
    "description": "absolute or working-directory-relative path",
}


def _int_arg(args: dict[str, Any], key: str, default: int) -> int | str:
    value = args.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return f"argument '{key}' must be an integer >= 1"
    return value


class ReadFile:
    name = "read_file"
    is_read_only = True
    description = (
        "Read a text file from the local filesystem. Returns lines numbered `cat -n` style; "
        "offset and limit are 1-based line numbers for large files. Reads outside the working "
        "directory are allowed."
    )
    input_schema = schema(
        {
            "path": _PATH,
            "offset": {
                "type": "integer",
                "description": "first line to return (1-based, default 1)",
            },
            "limit": {
                "type": "integer",
                "description": f"maximum lines to return (default {MAX_READ_LINES})",
            },
        },
        ["path"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        path = ctx.resolve_read(str(args["path"]))
        offset = _int_arg(args, "offset", 1)
        limit = _int_arg(args, "limit", MAX_READ_LINES)
        if isinstance(offset, str):
            return ToolOutput(offset, True)
        if isinstance(limit, str):
            return ToolOutput(limit, True)
        info = await probe(path)
        if not info.exists:
            return ToolOutput(f"File does not exist: {path} (use list_dir or glob)", True)
        if info.is_dir:
            return ToolOutput(f"{path} is a directory (use list_dir)", True)
        if not info.is_file:
            return ToolOutput(f"{path} is not a regular file", True)
        if info.size > MAX_FILE_BYTES:
            return ToolOutput(
                f"File is too large ({info.size} bytes > {MAX_FILE_BYTES}); "
                "read a part with a shell command",
                True,
            )
        data = await asyncio.to_thread(path.read_bytes)
        if b"\0" in data[:8192]:
            return ToolOutput(f"{path} looks like a binary file (not displayed)", True)
        text = data.decode("utf-8", errors="replace")
        ctx.read_files[path.resolve()] = info.mtime
        if not text:
            return ToolOutput("(empty file)")
        lines = text.split("\n")
        if lines[-1] == "":
            lines.pop()
        total = len(lines)
        if offset > total:
            return ToolOutput(
                f"offset {offset} is beyond the end of the file ({total} lines)", True
            )
        selected = lines[offset - 1 : offset - 1 + limit]
        numbered = "".join(f"{i:>6}\t{line}\n" for i, line in enumerate(selected, start=offset))
        content, truncated = truncate(numbered, MAX_READ_CHARS)
        last = offset - 1 + len(selected)
        if last < total:
            content += (
                f"\n[showing lines {offset}-{last} of {total}; continue with offset={last + 1}]"
            )
        elif truncated:
            content += f"\n[output truncated; continue with offset={offset + len(selected) // 2}]"
        return ToolOutput(content, truncated)


class WriteFile:
    name = "write_file"
    is_read_only = False
    description = (
        "Write a whole file (creating parent directories as needed), replacing its content if it "
        "exists. An existing file must have been read in this session first. The result is a "
        "summary line and, when replacing a file, a unified diff of the change. Only paths inside "
        "the working directory, the memory directory and metro's own source can be written."
    )
    input_schema = schema(
        {"path": _PATH, "content": {"type": "string", "description": "full file content"}},
        ["path", "content"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        try:
            target, info = await _writable(str(args["path"]), ctx, "write", must_exist=False)
        except _Refused as e:
            return ToolOutput(str(e), True)
        content = str(args["content"])
        old = None
        if info.exists:  # only for the diff: a binary file is still replaced, decoded loosely
            old = (await asyncio.to_thread(target.read_bytes)).decode("utf-8", errors="replace")
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_text, content, encoding="utf-8")
        ctx.read_files[target] = (await probe(target)).mtime
        if old is None:
            created = f"Created {_display(target, ctx)} ({_plural(_count_lines(content), 'line')})"
            return ToolOutput(created, summary=created)
        return await _changed(target, ctx, old, content)


class UpdateFile:
    name = "update_file"
    is_read_only = False
    description = (
        "Exact string replacement in an existing file. old_string must match the file text "
        "exactly (whitespace included) and be unique unless replace_all is true. The file must "
        "have been read in this session and unchanged since. The result is a summary line and a "
        "unified diff of the change."
    )
    input_schema = schema(
        {
            "path": _PATH,
            "old_string": {"type": "string", "description": "exact text to replace"},
            "new_string": {"type": "string", "description": "replacement text"},
            "replace_all": {
                "type": "boolean",
                "description": "replace every occurrence (default false)",
            },
        },
        ["path", "old_string", "new_string"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        try:
            target, _ = await _writable(str(args["path"]), ctx, "update", must_exist=True)
        except _Refused as e:
            return ToolOutput(str(e), True)
        old, new = str(args["old_string"]), str(args["new_string"])
        if old == new:
            return ToolOutput("old_string and new_string are identical", True)
        text = await asyncio.to_thread(target.read_text, encoding="utf-8")
        count = text.count(old)
        if count == 0:
            return ToolOutput(
                f"old_string not found in {target}; re-read the file and copy the exact text", True
            )
        replace_all = bool(args.get("replace_all", False))
        if count > 1 and not replace_all:
            return ToolOutput(
                f"found {count} matches of old_string; include more surrounding lines to make it "
                "unique, or set replace_all",
                True,
            )
        updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        await asyncio.to_thread(target.write_text, updated, encoding="utf-8")
        ctx.read_files[target] = (await probe(target)).mtime
        n = _plural(count if replace_all else 1, "replacement")
        return await _changed(target, ctx, text, updated, f"{n}, ")


class _Refused(Exception):
    """A write the context refuses; the message is the tool's error output."""


async def _writable(
    path_arg: str, ctx: ToolContext, verb: str, *, must_exist: bool
) -> tuple[Path, Probe]:
    """The checks every write shares: inside the write roots, not a directory, read first; an
    update also needs an existing regular file that has not changed since it was read."""
    target, err = ctx.resolve_write(path_arg)
    if target is None:
        raise _Refused(f"Cannot {verb}: {err}")
    info = await probe(target)
    if info.exists and info.is_dir:
        raise _Refused(f"{target} is a directory")
    if must_exist and not info.exists:
        raise _Refused(f"File does not exist: {target} (write_file creates it)")
    if must_exist and not info.is_file:
        raise _Refused(f"{target} is not a regular file")
    if info.exists and target not in ctx.read_files:
        raise _Refused(f"{target} has not been read in this session; read_file it first")
    if must_exist and info.mtime != ctx.read_files[target]:
        raise _Refused(f"{target} was modified since it was read; read_file it again")
    return target, info


async def _changed(
    target: Path, ctx: ToolContext, old: str, new: str, note: str = ""
) -> ToolOutput:
    """The write tools' answer: a summary line, then the unified diff — together in the content
    for the model, apart (`summary`, `diff`) for the frontends. The diff is worked out in a
    thread: on a multi-megabyte file it is the one slow step, and the status line must not
    stall on it."""
    diff, added, removed, cut = await asyncio.to_thread(_diff, old, new)
    name = _display(target, ctx)
    if not (added or removed):
        return ToolOutput(f"Updated {name} (no changes)", summary=f"Updated {name} (no changes)")
    summary = f"Updated {name} ({note}+{added} -{removed})"
    return ToolOutput(f"{summary}\n{diff}", truncated=cut, summary=summary, diff=diff)


def _diff(old: str, new: str) -> tuple[str, int, int, bool]:
    """Unified diff hunks of old → new, without the ---/+++ headers (the summary names the file):
    the text, the added and removed line counts over the whole change, and whether the hunks were
    cut at MAX_DIFF_LINES."""
    hunks = difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True), n=DIFF_CONTEXT, lineterm=""
    )
    lines = [ln for hunk in hunks for ln in hunk.split("\n") if ln][2:]
    added = sum(1 for ln in lines if ln.startswith("+"))
    removed = sum(1 for ln in lines if ln.startswith("-"))
    cut = len(lines) > MAX_DIFF_LINES
    if cut:
        lines = [*lines[:MAX_DIFF_LINES], f"… ({len(lines) - MAX_DIFF_LINES} more lines)"]
    return "\n".join(lines), added, removed, cut


def _display(target: Path, ctx: ToolContext) -> str:
    """The path relative to the working directory when inside it (the REPL line is short)."""
    try:
        return str(target.relative_to(ctx.root.resolve()))
    except ValueError:
        return str(target)


def _count_lines(content: str) -> int:
    return content.count("\n") + (0 if content.endswith("\n") or not content else 1)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class ListDir:
    name = "list_dir"
    is_read_only = True
    description = "List a directory (sorted, directories marked with a trailing /, .git hidden)."
    input_schema = schema(
        {"path": {"type": "string", "description": "directory (default: working directory)"}}, []
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        path = ctx.resolve_read(str(args.get("path") or "."))
        info = await probe(path)
        if not info.exists:
            return ToolOutput(f"Directory does not exist: {path}", True)
        if not info.is_dir:
            return ToolOutput(f"{path} is not a directory", True)
        try:
            names = await asyncio.to_thread(lambda: sorted(os.listdir(path)))
        except OSError as e:
            return ToolOutput(f"Cannot list {path}: {e}", True)
        entries = []
        for name in names:
            if name == ".git":
                continue
            sub = await probe(path / name)
            entries.append(f"{name}/" if sub.is_dir else name)
        shown, note = entries, ""
        if len(entries) > MAX_DIR_ENTRIES:
            shown = entries[:MAX_DIR_ENTRIES]
            note = f"\n[… {len(entries) - MAX_DIR_ENTRIES} more]"
        return ToolOutput("\n".join(shown) + note)


def builtin_tools() -> list:
    return [ReadFile(), WriteFile(), UpdateFile(), ListDir()]
