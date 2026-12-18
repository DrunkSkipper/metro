"""The numbers behind the 12-18 gap pass — read off ~/.metro/sessions, read-only.

    PYTHONPATH=src .venv/bin/python notes/tools/harness_gaps_1218.py

One block a question. Residue sessions (a temp dir, metro-live, a scratch probe) are left out, as
notes/tools/harness_gaps.py leaves them. No secret is read or printed. Runs in the sandbox: the sessions are
mounted read-only.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import re
from pathlib import Path

ROOT = Path.home() / ".metro" / "sessions"
RESIDUE = ("/var/folders/", "/private/var/folders/", "/private/tmp/", "metro-live", "notes/scratch/_")
CHECK = re.compile(r"^\s*(?:!host\s+)?(?:make\s+(?:check|test|lint|fast)|(?:uv\s+run\s+)?(?:python\s+-m\s+)?(?:pytest|ruff|py\.test))(?:\s|$)")
EDITS = ("Update", "Write")
CYR = re.compile(r"[\u0400-\u04ff]")
ENGLISH_ASK = re.compile(r"english|russian|по-английски|на английском", re.I)
WRAP = {"git", "uv", "make", "docker", "metro", "cd", "python", "python3", ".venv/bin/python"}
DIGITS = re.compile(r"\d+")
SHOWN = re.compile(r"^\s*\d+\t(.*)$")
PHANTOM = "tool input truncated at max_tokens"  # a cut response's calls: answered with errors, never run
SLEEP_S = 600.0  # a gap longer than this is a sleep, a resume or a user away: not a step's time


def records(path: Path):
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                yield json.loads(line)
            except ValueError:
                continue


def cwd_of(path: Path) -> str:
    with path.open(encoding="utf-8") as fh:
        first = fh.readline()
    try:
        return str(json.loads(first).get("cwd") or "")
    except ValueError:
        return ""


def moment(ts: str) -> tuple[str, str]:
    """(the calendar day, `MM-DD HH:MM`) of a record's `ts`: ISO in new records, epoch seconds in old ones."""
    if "T" in ts:
        return ts[:10], ts[5:16]
    try:
        t = dt.datetime.fromtimestamp(float(ts))
    except ValueError:
        return "", ts[:16]
    return t.strftime("%Y-%m-%d"), t.strftime("%m-%d %H:%M")


def secs(ts: str) -> float | None:
    if "T" in ts:
        try:
            return dt.datetime.fromisoformat(ts).timestamp()
        except ValueError:
            return None
    try:
        return float(ts)
    except ValueError:
        return None


def text_of(block: dict) -> str:
    c = block.get("content")
    return c if isinstance(c, str) else " ".join(x.get("text", "") for x in (c or []) if isinstance(x, dict))


def head(cmd: str) -> str:
    words = cmd.strip().split()
    if not words:
        return "-"
    if words[0] in WRAP and len(words) > 1:
        return f"{words[0]} {words[1]}"
    return words[0]


def edit_failure(text: str) -> str:
    if "old_string not found" in text:
        return "not found — a near line shown" if "the closest line is" in text else "not found — nothing near"
    if "matches of old_string" in text:
        return "ambiguous (N matches)"
    if "modified since it was read" in text:
        return "stale read — whitespace only (a formatter?)" if "whitespace only" in text else "stale read (modified since Read)"
    if "has not been read" in text:
        return "not read first"
    if "identical" in text:
        return "identical pair"
    return "other: " + text[:50]


def near_kind(args: dict, text: str) -> str:
    """Of a not-found anchor with a near line: is its first line one of the lines shown, modulo whitespace?"""
    label = text.split("old_string not found", 1)[0]
    old = args.get("old_string")
    m = re.match(r"edits\[(\d+)\]", label)
    if m and isinstance(args.get("edits"), list):
        old = (args["edits"][int(m.group(1))] or {}).get("old_string")
    first = next((line.strip() for line in str(old or "").splitlines() if line.strip()), "")
    shown = [mm.group(1).strip() for mm in (SHOWN.match(line) for line in text.splitlines()) if mm]
    if not shown:
        return "near line — the lines not parsed"
    return "first line equal modulo whitespace" if first in shown else "the first line itself differs"


def main() -> None:
    files = sorted(ROOT.glob("*.jsonl"))
    real = [f for f in files if not any(m in cwd_of(f) for m in RESIDUE)]
    tree_sessions = collections.Counter()
    tree_turns = collections.Counter()
    edit_kinds = collections.Counter()
    by_era = collections.Counter()
    near_ws = collections.Counter()
    asks = collections.Counter()
    ask_denied = collections.Counter()
    bash_errors = collections.Counter()
    tool_errors = collections.Counter()
    tool_calls = collections.Counter()
    turns_with_code_edit = turns_checked_after = turns_with_edit = turns_any_checked = 0
    edit_calls = edit_failed = 0
    multi_day_sessions = later_day_turns = total_turns = 0
    russian = []
    others = []
    lat: dict[int, list[float]] = collections.defaultdict(list)  # context bucket → the model's seconds a step
    t_model = t_tools = 0.0
    slept = 0

    for f in real:
        cwd = cwd_of(f)
        tree = "/".join(cwd.rstrip("/").split("/")[-2:]) or "?"
        era = "to 12-07" if f.stem < "20261208" else "since 12-08"
        tree_sessions[tree] += 1
        calls: dict[str, tuple[str, dict]] = {}
        asked_ids: dict[str, str] = {}
        denied: set[str] = set()
        first_day = last_day = ""
        edits_at: list[tuple[int, bool]] = []  # (order, is_code)
        checks_at: list[tuple[int, bool]] = []  # (order, ok)
        s = collections.Counter()
        s_first = ""
        s_calls: collections.Counter = collections.Counter()
        s_errors: collections.Counter = collections.Counter()
        s_bash_errors: collections.Counter = collections.Counter()
        rus = {"blocks": 0, "letters": 0, "user": 0, "first": "", "last": "", "en_ask": "", "after": 0, "asks": []}
        order = 0
        prev_kind, prev_t = "", None

        def close_turn() -> None:
            nonlocal turns_with_code_edit, turns_checked_after, turns_with_edit, turns_any_checked
            if edits_at:
                turns_with_edit += 1
                if checks_at:
                    turns_any_checked += 1
            code = [o for o, is_code in edits_at if is_code]
            if code:
                turns_with_code_edit += 1
                last = max(code)
                if any(o > last and ok for o, ok in checks_at):
                    turns_checked_after += 1
            edits_at.clear()
            checks_at.clear()

        for r in records(f):
            k = r.get("type")
            ts = str(r.get("ts") or "")
            now = secs(ts)
            day, stamp = moment(ts)
            if day:
                first_day = first_day or day
                last_day = day
            if k == "turn_start":
                prev_kind, prev_t = "turn_start", now
                close_turn()
                tree_turns[tree] += 1
                s["turns"] += 1
                if day and first_day and day != first_day:
                    later_day_turns += 1
            elif k == "check":
                checks_at.append((order, bool(r.get("ok"))))
            elif k == "message":
                role = str(r.get("role") or "")
                if role == "user" and now is not None and prev_t is not None:
                    gap = now - prev_t
                    if 0 <= gap <= SLEEP_S:
                        t_tools += gap
                    else:
                        slept += 1
                for b in r.get("content") or []:
                    t = b.get("type")
                    if t == "tool_use":
                        order += 1
                        name = str(b.get("name") or "?")
                        args = dict(b.get("input") or {})
                        calls[str(b.get("id"))] = (name, args)
                        tool_calls[name] += 1
                        s_calls[name] += 1
                        if name == "Bash" and (args.get("host") or str(args.get("command") or "").lstrip().startswith("!host")):
                            s["host"] += 1
                        if name in EDITS:
                            p = str(args.get("path") or "")
                            edits_at.append((order, "/src/" in p or "/tests/" in p or p.startswith(("src/", "tests/"))))
                    elif t == "tool_result":
                        text = text_of(b)
                        if text.startswith("Permission denied"):
                            denied.add(str(b.get("tool_use_id")))
                        name, args = calls.get(str(b.get("tool_use_id")), ("?", {}))
                        if b.get("is_error") and PHANTOM not in text:
                            tool_errors[name] += 1
                            s_errors[name] += 1
                            if name == "Bash":
                                first = text.strip().splitlines()[0] if text.strip() else "-"
                                bash_errors[DIGITS.sub("N", first)[:90]] += 1
                                s_bash_errors[DIGITS.sub("N", first)[:70]] += 1
                        if name in EDITS:
                            edit_calls += 1
                            if b.get("is_error"):
                                edit_failed += 1
                                kind = edit_failure(text)
                                edit_kinds[kind] += 1
                                if kind != "other: " + text[:50]:
                                    by_era[(era, kind)] += 1
                                if kind == "not found — a near line shown":
                                    near_ws[near_kind(args, text)] += 1
                        elif name == "Bash" and not b.get("is_error") and CHECK.match(str(args.get("command") or "")):
                            checks_at.append((order, True))
                if role == "assistant":
                    if now is not None and prev_t is not None and prev_kind in ("user", "turn_start"):
                        gap = now - prev_t
                        usage = r.get("usage") or {}
                        ctx = sum(int(usage.get(x) or 0) for x in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                        if 0 <= gap <= SLEEP_S and ctx:
                            lat[ctx // 100_000 if ctx < 500_000 else 5].append(gap)
                            t_model += gap
                        else:
                            slept += 1
                    s["steps"] += 1
                    for b in r.get("content") or []:
                        if b.get("type") == "text":
                            n = len(CYR.findall(str(b.get("text") or "")))
                            if n >= 30:
                                rus["blocks"] += 1
                                rus["letters"] += n
                                rus["first"] = rus["first"] or stamp
                                rus["last"] = stamp
                                if rus["en_ask"]:
                                    rus["after"] += 1
                elif r.get("role") == "user":
                    for b in r.get("content") or []:
                        if b.get("type") != "text":
                            continue
                        txt = str(b.get("text") or "")
                        if not s_first and txt.strip():
                            s_first = txt.strip().splitlines()[0][:90]
                        if len(CYR.findall(txt)) >= 30:
                            rus["user"] += 1
                        if ENGLISH_ASK.search(txt):
                            rus["en_ask"] = stamp
                            rus["asks"].append(f"{stamp}  {txt.strip().splitlines()[0][:60]}")
                prev_kind, prev_t = role or prev_kind, now if now is not None else prev_t
            elif k == "tool_result":
                name, args = calls.get(str(r.get("tool_use_id")), ("?", {}))
                if r.get("permission") == "asked":
                    key = name if name != "Bash" else f"Bash {head(str(args.get('command') or ''))}"
                    asks[key] += 1
                    s["asks"] += 1
                    asked_ids[str(r.get("tool_use_id"))] = key
        close_turn()
        for call_id, key in asked_ids.items():
            if call_id in denied:
                ask_denied[key] += 1
        if first_day and last_day and first_day != last_day:
            multi_day_sessions += 1
        if rus["blocks"] >= 3:
            russian.append((f.stem, dict(rus)))
        if tree != "ml/metro":
            others.append((f.stem, tree, last_day, s_first, dict(s), s_calls, s_errors, s_bash_errors))

    total_turns = sum(tree_turns.values())
    print(f"[sessions] {len(files)} transcripts, {len(real)} real")
    print("[trees] real sessions / turns by the directory they ran in:")
    for tree, n in tree_sessions.most_common():
        print(f"  {n:>3} sessions · {tree_turns[tree]:>4} turns   {tree}")
    for stem, tree, last, first, s, s_calls, s_errors, s_bash_errors in others:
        print(
            f"\n[other tree] {stem} · {tree} · last record {last} · {s.get('turns', 0)} turns · {s.get('steps', 0)} steps · "
            f"asks {s.get('asks', 0)} · host {s.get('host', 0)}"
        )
        print(f"    first prompt: {first}")
        print("    calls: " + " · ".join(f"{k} {v}" for k, v in s_calls.most_common(12)))
        print("    errors: " + (" · ".join(f"{k} {v}" for k, v in s_errors.most_common(6)) or "none"))
        for line, n in s_bash_errors.most_common(8):
            print(f"    {n:>3}  {line}")
    print(f"\n[days] sessions whose records span more than one calendar day: {multi_day_sessions} of {len(real)}")
    print(f"       turns that started on a day other than their session's first: {later_day_turns} of {total_turns}")
    print(f"\n[edits] {edit_calls:,} Update/Write calls, {edit_failed:,} failed ({100 * edit_failed / max(edit_calls, 1):.0f} %):")
    for kind, n in edit_kinds.most_common(9):
        print(f"  {n:>5}  {kind}")
    print("  the main ones by era:")
    for (era, kind), n in sorted(by_era.items()):
        print(f"  {n:>5}  {era:12} {kind}")
    print("  the near-line misses:")
    for kind, n in near_ws.most_common():
        print(f"  {n:>5}  {kind}")
    print(f"\n[verified] turns with an edit: {turns_with_edit} · with any check in the turn: {turns_any_checked}")
    print(f"           turns that edited src/ or tests/: {turns_with_code_edit} · a check ran (and passed) after the last one: {turns_checked_after}")
    print("\n[asks] what the user was asked about (the `asked` permission), by tool / command head — and how many were denied:")
    for key, n in asks.most_common(18):
        print(f"  {n:>5} asked · {ask_denied[key]:>3} denied   {key}")
    print(f"       in all: {sum(asks.values())} asks · denied {sum(ask_denied.values())}")
    print(f"\n[errors] by tool, a cut response's phantom calls left out: " + " · ".join(f"{k} {v:,} of {tool_calls[k]:,}" for k, v in tool_errors.most_common(8)))
    print("  Bash — the first lines of what failed, most common:")
    for line, n in bash_errors.most_common(24):
        print(f"  {n:>5}  {line}")
    labels = ("<100k", "100-200k", "200-300k", "300-400k", "400-500k", "500k+")
    print("\n[latency] the model's seconds a step, by the context the step carried (steps · median · p90 · hours):")
    for i, label in enumerate(labels):
        v = sorted(lat[i])
        if v:
            print(f"  {label:9} {len(v):>6,} · {v[len(v) // 2]:>6.1f} · {v[int(len(v) * 0.9)]:>6.1f} · {sum(v) / 3600:>6.1f}")
    print(f"  model {t_model / 3600:.1f} h · tools, asks and questions {t_tools / 3600:.1f} h · gaps over {SLEEP_S:.0f} s left out: {slept}")
    print("\n[language] real sessions with 3+ assistant text blocks of 30+ Cyrillic letters:")
    for stem, rus in sorted(russian):
        print(
            f"  {stem}  {rus['blocks']} blocks · {rus['letters']:,} letters · Russian prompts {rus['user']} · "
            f"first {rus['first']} · last {rus['last']} · after the last ask for English ({rus['en_ask'] or 'none'}): {rus['after']}"
        )
        for ask in rus["asks"]:
            print(f"      asked for English: {ask}")
    if not russian:
        print("  none")


if __name__ == "__main__":
    main()
