"""File tools: read_file, write_file, edit_file, list_dir.

Writes are confined to the write roots (cwd + the memory dir); reads are unrestricted.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from metro.tools import ToolContext, ToolOutput, probe, schema, truncate

MAX_READ_CHARS = 50_000
MAX_READ_LINES = 2000
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_DIR_ENTRIES = 2000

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
        "Write text to a file (creating parent directories as needed), overwriting existing "
        "content. An existing file must have been read in this session first. Only paths inside "
        "the working directory (and the memory directory) can be written."
    )
    input_schema = schema(
        {"path": _PATH, "content": {"type": "string", "description": "full file content"}},
        ["path", "content"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        target, err = ctx.resolve_write(str(args["path"]))
        if target is None:
            return ToolOutput(f"Cannot write: {err}", True)
        info = await probe(target)
        if info.exists:
            if info.is_dir:
                return ToolOutput(f"{target} is a directory", True)
            if target not in ctx.read_files:
                return ToolOutput(
                    f"{target} exists but has not been read in this session; read_file it first",
                    True,
                )
        content = str(args["content"])
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_text, content, encoding="utf-8")
        ctx.read_files[target] = (await probe(target)).mtime
        lines = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
        return ToolOutput(f"Wrote {len(content)} chars ({lines} lines) to {target}")


class EditFile:
    name = "edit_file"
    is_read_only = False
    description = (
        "Exact string replacement in a file. old_string must match the file text exactly "
        "(whitespace included) and be unique unless replace_all is true. The file must have been "
        "read in this session and unchanged since."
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
        target, err = ctx.resolve_write(str(args["path"]))
        if target is None:
            return ToolOutput(f"Cannot edit: {err}", True)
        info = await probe(target)
        if not info.exists:
            return ToolOutput(f"File does not exist: {target}", True)
        if not info.is_file:
            return ToolOutput(f"{target} is not a regular file", True)
        if target not in ctx.read_files:
            return ToolOutput(
                f"{target} has not been read in this session; read_file it first", True
            )
        if info.mtime != ctx.read_files[target]:
            return ToolOutput(f"{target} was modified since it was read; read_file it again", True)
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
        replaced = count if replace_all else 1
        snippet = _snippet(updated, new)
        return ToolOutput(f"Edited {target}: replaced {replaced} occurrence(s)\n{snippet}")


def _snippet(text: str, needle: str, context: int = 1) -> str:
    """cat -n style lines around the first occurrence of needle."""
    pos = text.find(needle)
    if pos < 0:
        return ""
    lines = text.split("\n")
    line_no = text.count("\n", 0, pos)
    start, end = max(0, line_no - context), min(len(lines), line_no + context + 1)
    return "".join(f"{i + 1:>6}\t{lines[i]}\n" for i in range(start, end)).rstrip("\n")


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
    return [ReadFile(), WriteFile(), EditFile(), ListDir()]
