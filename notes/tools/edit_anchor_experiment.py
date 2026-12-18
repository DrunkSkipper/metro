"""N4's experiments on the recorded sample: why an Update's anchor misses, and what a tolerant match
would have caught (2026-12-18).

    PYTHONPATH=src .venv/bin/python notes/tools/edit_anchor_experiment.py

A near-miss is an Update whose result says `old_string not found`. Three readings of the sample, each over
the real sessions (`harness_gaps_1218`'s rule):

  [excerpt]  the anchor's first line against the five lines `_nearest` showed (`tools/files.py`) — all the
             old transcript holds of the file;
  [replay]   the file rebuilt from the transcript as `seed_read_files` rebuilds it (a Read's lines, a
             Write's content, each recorded edit spliced in) and the WHOLE anchor tried against it: exact,
             then the leading whitespace ignored per line (c), then all whitespace removed (a). A rebuild
             is trusted only where it holds the anchor of the retry that then succeeded — a Bash call may
             have changed the file off the transcript's books;
  [context]  how old the model's last whole sight of the file was: turns and compactions since (the wire
             prunes a result older than two turns to its first lines).

Read-only: nothing is written.
"""

from __future__ import annotations

import collections
import posixpath
import re
from pathlib import Path

from harness_gaps_1218 import RESIDUE, ROOT, SHOWN, cwd_of, records, text_of
from metro.tools.files import _apply, _file_lines, _read_view

NEAR = re.compile(r"^(?:(?P<label>edits\[\d+\]) )?old_string not found in .*?; the closest line is (?P<n>\d+)[^\n]*\n")
NONE_WS = re.compile(r"\s+")


def lead(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def key_of(args: dict) -> str:
    return posixpath.normpath(str(args.get("path") or args.get("file_path") or ""))


def anchor_of(args: dict, label: str) -> str | None:
    """The failed edit's old_string — `_locate` numbers the pairs it kept (identical ones are left out)."""
    if "old_string" in args:
        return args["old_string"]
    kept = [e["old_string"] for e in args.get("edits") or [] if e.get("old_string") != e.get("new_string")]
    i = int(label[6:-1]) if label else 0
    return kept[i] if i < len(kept) else None


def eq(anchor_line: str, file_line: str, mode: str, head: bool) -> bool:
    """(c): the leading whitespace may differ; (a): no whitespace at all; the last line of an anchor that
    does not end its file's line may be the head of it."""
    if mode == "a":
        return NONE_WS.sub("", file_line).startswith(NONE_WS.sub("", anchor_line)) if head else NONE_WS.sub("", anchor_line) == NONE_WS.sub("", file_line)
    a, f = anchor_line.lstrip(), file_line.lstrip()
    return f.startswith(a) if head else a == f


def loose(state: list[str], old: str, mode: str) -> list[int]:
    """The file lines the whole anchor starts at under `mode`."""
    anc, open_end, found = old.split("\n"), not old.endswith("\n"), []
    for i in range(len(state) - len(anc) + 1):
        if all(eq(a, state[i + j], mode, open_end and j == len(anc) - 1) for j, a in enumerate(anc)):
            found.append(i)
    return found


def longest_prefix(state: list[str], old: str) -> int:
    """The most anchor lines that match consecutive file lines from one line, under (c)."""
    anc, open_end, best = old.split("\n"), not old.endswith("\n"), 0
    for i in range(len(state)):
        n = 0
        while n < len(anc) and i + n < len(state) and eq(anc[n], state[i + n], "c", open_end and n == len(anc) - 1):
            n += 1
        best = max(best, n)
    return best


def bucket(delta: int) -> str:
    if delta == 0:
        return "0"
    if abs(delta) <= 3:
        return "-1..-3" if delta < 0 else "+1..+3"
    return f"{delta:+d}" if abs(delta) in (4, 8, 12) else "other"


def texts(state: list[str]) -> tuple[str, str]:
    return "\n".join(state) + "\n", "\n".join(state)  # Read's rows cannot show a trailing newline: both ways


def session_calls(path: Path) -> tuple[list[tuple], dict[str, tuple[bool, str]]]:
    """The calls in order — (id, name, args, turns seen, compactions seen) — and each result by id."""
    calls, results = [], {}
    turns = compactions = 0
    for rec in records(path):
        kind = rec.get("type")
        if kind == "turn_start":
            turns += 1
        elif kind == "compaction":
            compactions += 1
        elif kind == "message":
            for b in rec.get("content") or []:
                if b.get("type") == "tool_use":
                    args = b.get("input") if isinstance(b.get("input"), dict) else {}
                    calls.append((str(b.get("id")), str(b.get("name")), args, turns, compactions))
                elif b.get("type") == "tool_result":
                    results[str(b.get("tool_use_id"))] = (bool(b.get("is_error")), text_of(b))
    return calls, results


def main() -> None:
    files = sorted(ROOT.glob("*.jsonl"))
    real = [f for f in files if not any(m in cwd_of(f) for m in RESIDUE)]
    near = 0
    first: collections.Counter[str] = collections.Counter()
    delta: collections.Counter[str] = collections.Counter()
    age: collections.Counter[str] = collections.Counter()
    compact: collections.Counter[str] = collections.Counter()
    replay: collections.Counter[str] = collections.Counter()
    deltas: collections.Counter[str] = collections.Counter()
    prefix: collections.Counter[str] = collections.Counter()
    retries: collections.Counter[str] = collections.Counter()
    for path in real:
        calls, results = session_calls(path)
        by_id = {c[0]: i for i, c in enumerate(calls)}
        known: dict[str, list[str] | None] = {}  # a file's lines as the transcript leaves them; None = cannot be followed
        seen: dict[str, tuple[int, int]] = {}  # a file -> (turns, compactions) when the model last saw it whole
        for cid, name, args, turns, compactions in calls:
            failed, text = results.get(cid, (True, ""))
            key = key_of(args)
            if name == "Update" and failed and "old_string not found" in text:
                near += 1
                m = NEAR.match(text)
                old = anchor_of(args, m["label"] or "") if m else None
                rows = [SHOWN.match(ln)[1] for ln in text[m.end() :].splitlines() if SHOWN.match(ln)] if m else []
                retry = next((c for c in calls[by_id[cid] + 1 : by_id[cid] + 4] if c[1] == "Update" and key_of(c[2]) == key), None)
                retry_old = None
                if retry is not None:
                    state, rtext = results.get(retry[0], (None, ""))
                    retries["no result" if state is None else "failed" if state else "succeeded"] += 1
                    retry_old = anchor_of(retry[2], "") if state is False else None
                if isinstance(old, str) and rows and old.strip():
                    lines = old.split("\n")
                    anchor = lines[next(i for i, ln in enumerate(lines) if ln.strip()) :]
                    first["with an excerpt and an anchor"] += 1
                    for tag, mode in (("(a) all whitespace removed", "a"), ("(c) the leading whitespace alone ignored", "c")):
                        hits = [row for row in rows if eq(anchor[0], row, mode, not old.endswith("\n") and len(anchor) == 1)]
                        first[tag] += bool(hits)
                        if mode == "c" and hits:
                            delta[bucket(len(lead(hits[0])) - len(lead(anchor[0])))] += 1
                if key not in seen:
                    age["the file never seen in this process"] += 1
                else:
                    age["0 (the same turn)" if turns == seen[key][0] else "1" if turns - seen[key][0] == 1 else "2" if turns - seen[key][0] == 2 else "3 or more (pruned on the wire)"] += 1
                compact["a compaction since" if key in seen and compactions != seen[key][1] else "none since" if key in seen else "never seen"] += 1
                state = known.get(key)
                if not isinstance(old, str) or state is None:
                    replay["not rebuildable: no whole Read or Write of the file before it"] += 1
                    continue
                if any(old in t for t in texts(state)):
                    replay["the anchor IS in the rebuilt text (the rebuild is stale)"] += 1
                    continue
                replay["rebuilt, the anchor missing as the tool said"] += 1
                if retry_old:
                    replay["  of them, fresh by the retry's own anchor" if any(retry_old in t for t in texts(state)) else "  of them, stale by the retry's own anchor"] += 1
                for tag, mode in (("(c) the leading whitespace ignored per line", "c"), ("(a) all whitespace removed", "a")):
                    hits = loose(state, old, mode)
                    replay[f"  {tag}: " + ("one place" if len(hits) == 1 else "several places" if hits else "nowhere")] += 1
                    if mode == "c" and len(hits) == 1:
                        amounts = {len(lead(state[hits[0] + j])) - len(lead(a)) for j, a in enumerate(old.split("\n")) if a.strip()}
                        deltas["every line by the same " + bucket(amounts.pop()) if len(amounts) == 1 else "lines by different amounts"] += 1
                    if mode == "c" and not hits:
                        prefix[f"{longest_prefix(state, old)} of {len(old.split(chr(10)))} anchor lines"] += 1
                continue
            if failed or not key:
                continue
            if name == "Read":
                view = _read_view(text)
                if view and view[0] == 1 and len(view[1]) == view[2]:
                    known[key], seen[key] = view[1], (turns, compactions)
            elif name == "Write":
                content = args.get("content")
                known[key], seen[key] = (_file_lines(content) if isinstance(content, str) else None), (turns, compactions)
            elif name == "Update" and key in known:
                known[key] = _apply(known[key], args, Path(key)) if known[key] is not None else None

    def out(label: str, counter: collections.Counter, order: tuple[str, ...] = ()) -> None:
        keys = [*order, *(k for k in counter if k not in order)]
        print(f"{label}")
        for k in keys:
            if counter[k]:
                print(f"    {k.strip() if k.startswith('  ') else k:<62}{counter[k]:>5}")

    print(f"near-misses {near} in {len(real)} real sessions of {len(files)}")
    out("[excerpt] the anchor's first line against the lines shown", first)
    out("        the first line's indentation, file minus anchor", delta, ("-12", "-8", "-4", "-1..-3", "0", "+1..+3", "+4", "+8", "+12", "other"))
    out("[context] turns since the model last saw the file whole", age, ("0 (the same turn)", "1", "2", "3 or more (pruned on the wire)", "the file never seen in this process"))
    out("        compactions since", compact)
    out("[replay] the whole anchor against the rebuilt file", replay)
    out("        the (c) single match: how the indentation differs", deltas)
    out("        the (c) misses: the longest anchor prefix in the file", prefix)
    out("[retries] an Update to the same file within the next 3 calls", retries)


if __name__ == "__main__":
    main()
