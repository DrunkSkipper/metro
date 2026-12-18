"""File tools: Read, Write, Update, List_dir.

Writes are confined to the write roots (cwd + the memory dir + /tmp + metro's own checkout); reads are
unrestricted. Write and Update answer with a one-line summary and where the change landed (the hunks'
line ranges): the model wrote the new text and checks where it went, the REPL shows the summary line,
Ctrl-O the diff — the output carries the hunks apart (`diff`) for the frontends, and `seed_read_files`
lets a resumed session edit what its transcript shows it read.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import os
import re
import stat
import subprocess
from collections.abc import Sequence
from itertools import pairwise, zip_longest
from pathlib import Path
from typing import Any

from metro.config import repo_root
from metro.tools import Probe, ToolContext, ToolOutput, denied_path, probe, schema, truncate
from metro.types import IMAGE_TYPES, MAX_IMAGE_B64, ImageBlock, Message, ToolResultBlock, ToolUseBlock

MAX_READ_CHARS = 50_000
MAX_READ_LINES = 2000
MAX_LINE_CHARS = 2000  # a line is cut here, `…` where it was cut (`width` asks for less)
MAX_HEX_BYTES = 4096  # the `bytes` view shows the first so many; the sha256 is of the whole file
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_DIR_ENTRIES = 2000
MAX_DIFF_LINES = 100  # the hunks the frontends show; the summary line carries the totals
DIFF_CONTEXT = 3
_NUMBERED = re.compile(r"^\s*(\d+)\t(.*)$")  # Read's line: `cat -n` style, a tab after the number
_TOTAL = re.compile(
    r"^\[(?:Read: )?showing lines \d+-\d+ of (\d+)"
)  # a partial read's note names the file's line count (the prefix is new; old transcripts parse)

_PATH = {
    "type": "string",
    "description": "absolute or working-directory-relative path",
}


def _clip(line: str, width: int) -> str:
    """A line cut at `width` characters, `…` where it was cut — the `cut -c1-150` a quarter of the
    shell's range prints went on to (2026-12-05): a 600-character line is a wall of `x` in a
    140-column file. A cut line is marked, never silently shortened: an anchor must be copied whole."""
    return line if len(line) <= width else line[:width] + "…"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hex_view(data: bytes) -> str:
    """The first `MAX_HEX_BYTES` as `od -c` shows them — the offset in hex, 16 bytes a row in hex,
    the printable to the right — the exact bytes where whitespace or an encoding is the question."""
    shown = data[:MAX_HEX_BYTES]
    rows = []
    for at in range(0, len(shown), 16):
        row = shown[at : at + 16]
        hexes = " ".join(f"{b:02x}" for b in row)
        printable = "".join(chr(b) if 32 <= b < 127 else "·" for b in row)
        rows.append(f"{at:08x}  {hexes:<47}  |{printable}|")
    if len(data) > MAX_HEX_BYTES:
        rows.append(f"[{len(data) - MAX_HEX_BYTES} more bytes; the sha256 is of the whole file]")
    return "\n".join(rows) if rows else "(no bytes)"


def _int_arg(args: dict[str, Any], key: str, default: int) -> int | str:
    value = args.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return f"argument '{key}' must be an integer >= 1"
    return value


class ReadFile:
    name = "Read"
    is_read_only = True
    description = (
        "Read a text file or a range of it — `offset` the first line, `limit` how many (1-based). "
        "The file a change will touch is read whole the first time; a range is for a large file, "
        "for a known line, and for the text a failed edit's error pointed at. Lines are numbered "
        "`cat -n` style: the numbers are the next edit's line references. `grep` keeps only the lines "
        "of the range matching a regular expression (a search within one file, in place); `width` "
        "cuts each line at that many characters, `…` where it was cut (long lines, wide tables); "
        "`bytes` returns the file's bytes as hex with their offsets and a sha256, the exact bytes "
        "where whitespace or an encoding is the question. Read-only, so it runs beside its siblings "
        "— several `Read`s and `Grep`s go in one step — and asks nothing: a shell command that "
        "prints a file (`sed -n`, `head`, `cat -A`, `md5`) does neither. Reads outside the working "
        "directory are allowed. A picture file (png, jpg, gif, webp) comes back as an image you can see, not as text."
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
            "grep": {
                "type": "string",
                "description": "keep only the lines of the range matching this regular expression (ripgrep syntax)",
            },
            "width": {
                "type": "integer",
                "description": f"cut each line at this many characters, … where it was cut (default {MAX_LINE_CHARS})",
            },
            "bytes": {
                "type": "boolean",
                "description": "return the bytes as hex with their offsets and a sha256, not the text (default false)",
            },
        },
        ["path"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        path = ctx.resolve_read(str(args["path"]))
        offset = _int_arg(args, "offset", 1)
        limit = _int_arg(args, "limit", MAX_READ_LINES)
        width = _int_arg(args, "width", MAX_LINE_CHARS)
        if isinstance(offset, str):
            return ToolOutput(offset, True)
        if isinstance(limit, str):
            return ToolOutput(limit, True)
        if isinstance(width, str) or width < 8:
            return ToolOutput(width if isinstance(width, str) else "width must be at least 8", True)
        info = await probe(path)
        if not info.exists:
            return ToolOutput(f"File does not exist: {path} (use List_dir or Glob)", True)
        if info.is_dir:
            return ToolOutput(f"{path} is a directory (use List_dir)", True)
        if not info.is_file:
            return ToolOutput(f"{path} is not a regular file", True)
        media = IMAGE_TYPES.get(path.suffix.lower())
        if media and not args.get("bytes"):
            # a picture is sent as one — the model sees it (the endpoint describes a picture in a tool result,
            # probed 2026-12-08); too large a one is named. Before the size cap: a screenshot is no text file
            data = await asyncio.to_thread(path.read_bytes)
            encoded = base64.b64encode(data).decode()
            size = f"{len(data):,} bytes"
            if len(encoded) > MAX_IMAGE_B64:
                return ToolOutput(f"{path.name}: an image ({media}, {size}) too large to look at — over 3.7 MB", True)
            return ToolOutput(
                f"{path.name}: an image ({media}, {size}) — attached to this result: you see it",
                summary=f"{path.name}: image {media.removeprefix('image/')}, {size}",
                images=[ImageBlock(media, encoded, bytes=len(data))],
            )
        if info.size > MAX_FILE_BYTES:
            return ToolOutput(
                f"File is too large ({info.size} bytes > {MAX_FILE_BYTES}); read a part with a shell command",
                True,
            )
        data = await asyncio.to_thread(path.read_bytes)
        if b"\0" in data[:8192] and not args.get("bytes"):
            return ToolOutput(f"{path} looks like a binary file (not displayed)", True)
        if args.get("bytes"):
            # the exact bytes: what `od -c` / `md5` / `cat -A` were reached for — 19 % of the shell's
            # file prints (2026-12-05). Offsets in hex, 16 to a row, the printable to the right.
            return ToolOutput(_hex_view(data), summary=f"{path.name}: {len(data)} bytes, sha256 {_sha(data)[:16]}…")
        text = data.decode("utf-8", errors="replace")
        _mark_read(path.resolve(), ctx, info.mtime, text)
        if not text:
            return ToolOutput("(empty file)")
        lines = text.split("\n")
        if lines[-1] == "":
            lines.pop()
        total = len(lines)
        if offset > total:
            return ToolOutput(f"offset {offset} is beyond the end of the file ({total} lines)", True)
        window = lines[offset - 1 : offset - 1 + limit]  # the range asked for
        selected = window
        pattern = str(args.get("grep") or "")
        if pattern:
            # a search within one file, in place: `sed -n 400,460p f.py | rg -n x` was a shell call
            try:
                rx = re.compile(pattern)
            except re.error as e:
                return ToolOutput(f"Invalid regular expression {pattern!r}: {e}", True)
            selected = [(i, line) for i, line in enumerate(window, start=offset) if rx.search(line)]
            if not selected:
                return ToolOutput(f"No lines {offset}-{offset + len(window) - 1} of {path.name} match {pattern!r}")
            numbered = "".join(f"{i:>6}\t{_clip(line, width)}\n" for i, line in selected)
        else:
            numbered = "".join(f"{i:>6}\t{_clip(line, width)}\n" for i, line in enumerate(window, start=offset))
        content, truncated = truncate(numbered, MAX_READ_CHARS)
        last = offset - 1 + len(window)  # the range's end — after a grep, the matches are fewer than it
        if last < total:
            # the note names its tool: drawn as the last `⎿` row of a result, a bare `[showing lines…]`
            # read as the header of the block under it (the user, 2026-12-04)
            verb = "searched" if pattern else "showing"
            content += f"\n[Read: {verb} lines {offset}-{last} of {total}; continue with offset={last + 1}]"
        elif truncated:
            content += f"\n[Read: output truncated; continue with offset={offset + len(window) // 2}]"
        return ToolOutput(content, truncated)


class WriteFile:
    name = "Write"
    is_read_only = False
    description = (
        "Write a whole file (creating parent directories as needed), replacing its content if it "
        "exists. An existing file must have been read in this session first. The result is a "
        "summary line and, when replacing a file, where the change landed (the hunks' line ranges). Only paths inside "
        "the working directory, the memory directory, /tmp and metro's own source can be written."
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
        _mark_read(target, ctx, (await probe(target)).mtime, content)
        if old is None:
            created = f"Created {_display(target, ctx)} ({_plural(_count_lines(content), 'line')})"
            out = ToolOutput(created, summary=created)
        else:
            out = await _changed(target, ctx, old, content)
        return _scratch_note(out, await asyncio.to_thread(keep_scratch_untracked, target, ctx.root))


class UpdateFile:
    name = "Update"
    is_read_only = False
    description = (
        "Exact string replacement in an existing file: one old_string/new_string pair, or `edits`, "
        "a list of pairs applied in one pass — every change you can see now in this file goes in "
        "one call, and the answer is one diff. Each old_string must match the file text exactly "
        "(whitespace included) and be unique unless replace_all is true; a pair whose two strings "
        "are identical changes nothing — it is skipped and said. The file must have been "
        "read in this session and unchanged since. The result is the summary line and the hunks' "
        "line ranges; an anchor that is not found comes back with the nearest lines, so the retry needs no Read."
    )
    input_schema = schema(
        {
            "path": _PATH,
            "old_string": {"type": "string", "description": "exact text to replace (the single-pair form)"},
            "new_string": {"type": "string", "description": "replacement text"},
            "edits": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "old_string": {"type": "string", "description": "exact text to replace"},
                        "new_string": {"type": "string", "description": "replacement text"},
                        "replace_all": {"type": "boolean", "description": "replace every occurrence (default false)"},
                    },
                    "required": ["old_string", "new_string"],
                    "additionalProperties": False,
                },
                "description": "several replacements in this file, applied in one pass",
            },
            "replace_all": {
                "type": "boolean",
                "description": "replace every occurrence (default false; the single-pair form)",
            },
        },
        ["path"],
    )

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        try:
            target, _ = await _writable(str(args["path"]), ctx, "update", must_exist=True)
        except _Refused as e:
            return ToolOutput(str(e), True)
        parsed = _edits(args)
        if isinstance(parsed, str):
            return ToolOutput(parsed, True)
        edits, skipped = parsed
        text = await asyncio.to_thread(target.read_text, encoding="utf-8")
        name = _display(target, ctx)
        spans, problem = _locate(text, edits, name)
        if problem:
            return ToolOutput(problem, True)
        updated = _splice(text, spans)
        await asyncio.to_thread(target.write_text, updated, encoding="utf-8")
        _mark_read(target, ctx, (await probe(target)).mtime, updated)
        note = f"{_plural(len(edits), 'edit')}, " if len(edits) > 1 else f"{_plural(len(spans), 'replacement')}, "
        out = await _changed(target, ctx, text, updated, note)
        if skipped:
            # the model is told which of its pairs changed nothing: the summary (one line, the frontends')
            # short, the content's sentence for the model
            named = ", ".join(f"edits[{i}]" for i in skipped)
            out.summary += f" · {named} skipped (identical strings)"
            out.content += f"\n({named} not applied: old_string and new_string are identical)"
        return _scratch_note(out, await asyncio.to_thread(keep_scratch_untracked, target, ctx.root))


class _Refused(Exception):
    """A write the context refuses; the message is the tool's error output."""


def _edits(args: dict[str, Any]) -> tuple[list[tuple[str, str, bool]], list[int]] | str:
    """The replacements asked for — the single pair, or `edits`, never both — as (edits, skipped): the
    (old, new, every) triples, and the indices of an `edits` list whose two strings are identical, left
    out — a pair that changes nothing is named in the answer, never a reason to refuse the rest (it was
    until 2026-12-09, and the batch retyped by hand was where an edit went missing). A message instead
    when the arguments are neither, or nothing would change."""
    single = "old_string" in args or "new_string" in args
    if single and "edits" in args:
        return "give old_string/new_string or edits, not both"
    if single:
        items = [{"old_string": args.get("old_string"), "new_string": args.get("new_string"), "replace_all": args.get("replace_all")}]
    else:
        items = args.get("edits") or []
        if not items:
            return "give old_string/new_string, or edits: a list of {old_string, new_string} pairs"
    edits, skipped = [], []
    for i, item in enumerate(items):
        label = "" if single else f"edits[{i}]: "
        if not isinstance(item, dict):
            return f"edits[{i}]: each edit is an object with old_string and new_string"
        every = item.get("replace_all")
        if every is None:
            every = False  # absent, or null: the default
        if not isinstance(every, bool):
            return f"{label}replace_all must be true or false"
        old, new = item.get("old_string"), item.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            return f"{label}old_string and new_string must be strings"
        if old == new:
            if single:
                return "old_string and new_string are identical"
            skipped.append(i)
            continue
        edits.append((old, new, every))
    if not edits:
        named = ", ".join(f"edits[{i}]" for i in skipped)
        return f"{named}: old_string and new_string are identical — nothing to update"
    return edits, skipped


def _locate(text: str, edits: list[tuple[str, str, bool]], name: str) -> tuple[list[tuple[int, int, str]], str]:
    """Where every edit lands in the text — all found first, so one miss writes nothing — as
    (start, end, new) spans in file order; or the error naming the edit that missed."""
    spans = []
    for i, (old, new, every) in enumerate(edits):
        count = text.count(old)
        label = f"edits[{i}] " if len(edits) > 1 else ""
        if count == 0:
            return [], f"{label}old_string not found in {name}{_nearest(text, old)}"
        if count > 1 and not every:
            where = _at_lines(text, old, count)
            hint = "include more surrounding lines to make it unique, or set replace_all"
            return [], f"{label}found {count} matches of old_string ({where}); {hint}"
        start = 0
        for _ in range(count if every else 1):
            at = text.find(old, start)
            spans.append((at, at + len(old), new))
            start = at + len(old)
    spans.sort()
    for (_, end, _), (start, _, _) in pairwise(spans):
        if start < end:
            return [], "edits overlap; merge them into one"
    return spans, ""


def _at_lines(text: str, old: str, count: int) -> str:
    """`lines 12, 340` for the first matches — a larger anchor can be chosen without a Read."""
    lines, start = [], 0
    for _ in range(min(count, 5)):
        start = text.find(old, start)
        lines.append(str(text.count("\n", 0, start) + 1))
        start += len(old)
    return f"lines {', '.join(lines)}" + (f", … {count - 5} more" if count > 5 else "")


def _nearest(text: str, old: str) -> str:
    """Where a missing anchor stops matching the file, so the retry copies the exact text without a Read
    (turn-stats: 75 of phase 1's 156 tool errors were failed anchors). Its first line is looked for by exact
    text, then with the indentation ignored; from there, the first line where the anchor and the file differ
    is shown with its neighbours, and the anchor's own quoted — on the recorded near-misses
    (`notes/tools/edit_anchor_experiment.py`, 2026-12-18: 172) the first line was in the file for 106, only
    its indentation differed in 17, and 43 diverged within the three lines an excerpt could show: a long
    anchor's tail. The excerpt used to centre on the first line, the differing one out of sight. No first
    line to go by: the file's closest line to it, as before. Whole lines, indentation kept."""
    lines = text.split("\n")
    anchor = old.split("\n")
    first = next((ln.strip() for ln in anchor if ln.strip()), "")
    if not first or len(lines) > 5000:
        return "; re-read the file and copy the exact text"
    stripped = [ln.strip() for ln in lines]

    def excerpt(n: int) -> str:  # the lines around the file's n-th
        return "".join(f"{j:>6}\t{lines[j - 1]}\n" for j in range(max(1, n - 2), min(len(lines), n + 2) + 1))

    starts = [i for i, s in enumerate(stripped) if s == first]
    if not starts:
        match = difflib.get_close_matches(first, stripped, n=1, cutoff=0.5)
        if not match:
            return "; re-read the file and copy the exact text"
        n = stripped.index(match[0]) + 1
        return f"; the closest line is {n} — copy the exact text (as Read shows it, whole lines):\n{excerpt(n)}"
    k0 = next(j for j, ln in enumerate(anchor) if ln.strip())

    def prefix(i: int) -> int:  # how many of the anchor's lines from its first non-blank one equal the file's from line i
        k = 0
        while k0 + k < len(anchor) and i + k < len(lines) and anchor[k0 + k] == lines[i + k]:
            k += 1
        return k

    i = max(starts, key=prefix)
    k = prefix(i)
    n = i + k + 1  # the file's line the anchor's next one should be
    tail = " — copy the exact text (as Read shows it, whole lines):\n"
    if k0 + k == len(anchor):  # every line matched: only the blank lines the anchor starts with are not the file's
        return (
            f"; the anchor's lines are at {i + 1}-{i + k}; only the {k0} blank line(s) it starts with are not the file's, "
            f"drop them:\n{excerpt(i + 1)}"
        )
    said = anchor[k0 + k].strip()
    if k == 0:
        head = f"; the anchor's first line is line {n} with another indentation"
    else:
        where = f"the anchor's first {k} lines are at {i + 1}-{i + k}" if k > 1 else f"the anchor's first line is at {i + 1}"
        head = f"; {where}; its next line differs from the file's {n}" + (
            f" — the anchor says {said[:80]!r}" if said else " — the anchor's is blank"
        )
    return head + tail + excerpt(n)


def _splice(text: str, spans: list[tuple[int, int, str]]) -> str:
    """The spans replaced, last first, so the earlier ones keep their offsets."""
    for start, end, new in reversed(spans):
        text = text[:start] + new + text[end:]
    return text


async def _writable(path_arg: str, ctx: ToolContext, verb: str, *, must_exist: bool) -> tuple[Path, Probe]:
    """The checks every write shares: inside the write roots, not a directory, read first; an
    update also needs an existing regular file that has not changed since it was read."""
    target, err = ctx.resolve_write(path_arg)
    if target is None:
        raise _Refused(f"Cannot {verb}: {err}")
    info = await probe(target)
    if info.exists and info.is_dir:
        raise _Refused(f"{target} is a directory")
    if must_exist and not info.exists:
        raise _Refused(f"File does not exist: {target} (Write creates it)")
    if must_exist and not info.is_file:
        raise _Refused(f"{target} is not a regular file")
    if info.exists and target not in ctx.read_files:
        raise _Refused(f"{target} has not been read in this session; read it with Read first")
    if must_exist and info.mtime != ctx.read_files[target]:
        raise _Refused(f"{target} was modified since it was read{_since_read(target, ctx)}; Read it again")
    return target, info


def _since_read(target: Path, ctx: ToolContext) -> str:
    """What changed since the read, for the refusal: the mtime says when, not what — and the usual
    cause is a formatter run between the Read and the Update (the file's shape changed, its words
    did not). Whitespace only: said so, the anchor may still be there. Otherwise the first lines
    that differ, so the re-read can start there. Nothing when the text as read is not kept."""
    as_read = ctx.read_texts.get(target)
    if as_read is None:
        return ""
    try:
        now = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if _words(as_read) == _words(now):
        return " (whitespace only — a formatter? the edit may still apply after a Read)"
    old_lines, new_lines = as_read.split("\n"), now.split("\n")
    first = next(
        (i for i, (a, b) in enumerate(zip_longest(old_lines, new_lines, fillvalue="\x00")) if a != b),
        max(len(old_lines), len(new_lines)),
    )
    if first >= len(old_lines) or first >= len(new_lines):
        return f" ({len(new_lines) - len(old_lines):+d} lines)"
    return f" (line {first + 1}: {old_lines[first][:60]!r} → {new_lines[first][:60]!r})"


def _words(text: str) -> list[str]:
    return text.split()


def _mark_read(target: Path, ctx: ToolContext, mtime: float, text: str | None = None) -> None:
    """A file counts as read from here: its mtime (the guard) and its text as it is now (what a
    later refusal can describe) — `text` when the caller just wrote it, else read from disk."""
    ctx.read_files[target] = mtime
    try:
        ctx.read_texts[target] = text if text is not None else target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        ctx.read_texts.pop(target, None)


_excluded: set[Path] = set()  # the repositories whose scratch was looked at once (per process)


def keep_scratch_untracked(target: Path, root: Path) -> str | None:
    """`.metro/scratch/` is throwaway scripts — never a change to commit — where `.metro/memory/` is the
    project's to commit. Unless the project ignores the scratch itself, the first write under it puts
    `/.metro/scratch/` into the repository's `.git/info/exclude`: this checkout's own file, so nothing
    tracked changes and `git add -A` leaves the scripts alone. Returns the line to say, once, when the
    line was added (`app.build_runtime` asks for a scratch that exists already)."""
    top = repo_root(root)
    if top in _excluded or not (top / ".git").is_dir() or not target.is_relative_to(top / ".metro" / "scratch"):
        return None
    _excluded.add(top)
    try:
        ignored = subprocess.run(
            ["git", "-C", str(top), "check-ignore", "-q", ".metro/scratch/x"], capture_output=True, timeout=10
        ).returncode
        if ignored != 1:  # 0: ignored already; anything else: not a repository, or git's own trouble
            return None
        exclude = top / ".git" / "info" / "exclude"
        text = exclude.read_text() if exclude.is_file() else ""
        if any(line.strip() in ("/.metro/scratch/", ".metro/scratch/") for line in text.splitlines()):
            return None
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as f:
            f.write(("" if not text or text.endswith("\n") else "\n") + "/.metro/scratch/\n")
    except (OSError, subprocess.SubprocessError):
        return None  # never a write's trouble: the exclusion is a courtesy
    return "git: /.metro/scratch/ added to .git/info/exclude — scratch scripts stay out of commits"


def _scratch_note(out: ToolOutput, note: str | None) -> ToolOutput:
    if note:  # the line the repository just gained, said with the write that made it necessary
        out.content += f"\n[{note}]"
    return out


async def _changed(target: Path, ctx: ToolContext, old: str, new: str, note: str = "") -> ToolOutput:
    """The write tools' answer: a summary line and the hunks' line ranges for the model — it wrote the
    new text — and the hunks apart (`diff`) for the frontends, cut at MAX_DIFF_LINES there. The diff
    is worked out in a thread: on a multi-megabyte file it is the one slow step, and the status line
    must not stall on it."""
    diff, added, removed, cut, headers = await asyncio.to_thread(_diff, old, new)
    name = _display(target, ctx)
    if not (added or removed):
        return ToolOutput(f"Updated {name} (no changes)", summary=f"Updated {name} (no changes)")
    summary = f"Updated {name} ({note}+{added} -{removed})"
    # the ranges were 1.7M chars of hunk bodies over the 44 sessions of 2026-11-28..12-03, each
    # carried for the rest of its turn
    return ToolOutput(f"{summary}\n{headers}", truncated=cut, summary=summary, diff=diff)


def _diff(old: str, new: str) -> tuple[str, int, int, bool, str]:
    """Unified diff hunks of old → new, without the ---/+++ headers (the summary names the file):
    the text, the added and removed line counts over the whole change, whether the hunks were
    cut at MAX_DIFF_LINES, and every hunk's `@@` line — read before the cut, so a change with more
    hunks than fit keeps all its ranges."""
    hunks = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), n=DIFF_CONTEXT, lineterm="")
    lines = [ln for hunk in hunks for ln in hunk.split("\n") if ln][2:]
    added = sum(1 for ln in lines if ln.startswith("+"))
    removed = sum(1 for ln in lines if ln.startswith("-"))
    headers = "\n".join(ln for ln in lines if ln.startswith("@@"))
    cut = len(lines) > MAX_DIFF_LINES
    if cut:
        lines = [*lines[:MAX_DIFF_LINES], f"… ({len(lines) - MAX_DIFF_LINES} more lines)"]
    return "\n".join(lines), added, removed, cut, headers


def _display(target: Path, ctx: ToolContext) -> str:
    """The path relative to the working directory when inside it (the REPL line is short)."""
    try:
        return str(target.relative_to(ctx.root.resolve()))
    except ValueError:
        return str(target)


def _file_lines(text: str) -> list[str]:
    """A file's lines as Read numbers them: the trailing newline's empty split dropped."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _read_view(content: str) -> tuple[int, list[str], int] | None:
    """A Read result back as (first line, the lines it showed, the file's line count), or None when
    it is not the file's text: an error, a truncated read (the 50k cut leaves a marker among the
    lines), or anything unnumbered. The count is the `of N` of a partial read's note; a read without
    the note ran to the end, so its own rows say it."""
    first: int | None = None
    rows: list[str] = []
    total: int | None = None
    for line in content.split("\n"):
        if not line:
            continue  # the empty last split
        if m := _TOTAL.match(line):
            total = int(m.group(1))
            continue
        m = _NUMBERED.match(line)
        if not m:
            return None  # the truncation marker, or a line Read did not number
        n = int(m.group(1))
        if first is None:
            first = n
        if n != first + len(rows):
            return None
        rows.append(m.group(2))
    if first is None:
        return None
    return first, rows, total if total is not None else first + len(rows) - 1


def _apply(lines: list[str], args: dict[str, Any], target: Path) -> list[str] | None:
    """An Update's recorded edits on lines the transcript says the file had — the tool's own
    `_edits`/`_locate`/`_splice`, so the replay lands where the real edit did. None when the anchor
    misses (a trailing newline Read's rows cannot show is tried both ways)."""
    parsed = _edits(args)
    if isinstance(parsed, str):
        return None
    edits, _ = parsed
    for text in ("\n".join(lines) + "\n", "\n".join(lines)):
        spans, problem = _locate(text, edits, str(target))
        if not problem:
            return _file_lines(_splice(text, spans))
    return None


def _disk_lines(target: Path) -> tuple[list[str], float] | None:
    """A regular, not oversized, non-binary file's lines and its mtime as read; None for anything
    else (a FIFO included: reading one would block)."""
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return None
        data = target.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    return _file_lines(data.decode("utf-8", errors="replace")), st.st_mtime


def seed_read_files(ctx: ToolContext, messages: Sequence[Message]) -> int:
    """After a resume (`app.resume_runtime`): the files the transcript leaves the model knowing count
    as read here, when what it last saw is still what is on disk. The guard is per process
    (`ToolContext.read_files`), so a restarted session was refused with "has not been read" on its
    first Update of a file — 40 times over the 44 sessions of 2026-11-28..12-03 — each a failed step
    and a re-read of the whole file, its content already in the transcript; the auto-restart fires
    right after an Update, so the replay follows the edits: a whole Read sets the file's lines, a
    Write its content, an Update its recorded edits; a partial Read's region is kept apart. A file
    is registered when its final lines are the disk's (the region, when that is all the model saw,
    at the same line count). The mtime recorded is the file's now, so a change after this still
    trips the guard. Returns how many files were registered."""
    known: dict[Path, list[str] | None] = {}  # a file's lines as the transcript leaves them; None = cannot be followed
    regions: dict[Path, tuple[int, list[str], int] | None] = {}  # a partial read: (first line, its lines, the count then); None = stale
    uses: dict[str, tuple[str, dict[str, Any]]] = {}
    for m in messages:
        for b in m.content:
            if isinstance(b, ToolUseBlock):
                uses[b.id] = (b.name, b.input)
                continue
            if not isinstance(b, ToolResultBlock) or b.is_error:
                continue
            name, inp = uses.get(b.tool_use_id, ("", {}))
            arg = inp.get("path") or inp.get("file_path")
            if not isinstance(arg, str):
                continue
            target = ctx.resolve_read(arg).resolve()
            if name in ("Read", "read_file"):
                view = _read_view(b.content)
                if view is None:
                    continue  # nothing reliable shown: what the model had before stands
                if view[0] == 1 and len(view[1]) == view[2]:
                    known[target], regions[target] = view[1], None
                elif known.get(target) is None:  # a region, while no whole state supersedes it
                    regions[target] = view
            elif name in ("Write", "write_file"):
                content = inp.get("content")
                known[target], regions[target] = (_file_lines(content) if isinstance(content, str) else None), None
            elif name in ("Update", "update_file", "edit_file"):
                regions[target] = None
                if target in known:
                    known[target] = _apply(known[target], inp, target) if known[target] is not None else None
    candidates = [(t, s, len(s), 0) for t, s in known.items() if s is not None]
    candidates += [(t, region[1], region[2], region[0] - 1) for t, region in regions.items() if region is not None and known.get(t) is None]
    registered = 0
    for target, lines, total, offset in candidates:
        disk = _disk_lines(target)
        if disk is None:
            continue
        on_disk, mtime = disk
        if len(on_disk) != total or on_disk[offset : offset + len(lines)] != lines:
            continue
        _mark_read(target, ctx, mtime)
        registered += 1
    return registered


def _count_lines(content: str) -> int:
    return content.count("\n") + (0 if content.endswith("\n") or not content else 1)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class ListDir:
    name = "List_dir"
    is_read_only = True
    description = "List a directory (sorted, directories marked with a trailing /, .git hidden)."
    input_schema = schema({"path": {"type": "string", "description": "directory (default: working directory)"}}, [])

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
            if name == ".git" or (ctx.deny_paths and denied_path(path / name, ctx.deny_paths) is not None):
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
