"""The last turn's runaway thinking, measured against `loop.repeating_unit`: where the loop began,
what it repeated, and whether the degenerate guard (off by default) would have ended the stream.

    uv run python notes/tools/loop_analysis.py
"""

import json
import sys
import time
from collections import Counter
from pathlib import Path

from metro.config import metro_dir
from metro.loop import GUARD_EVERY_CHARS, GUARD_WINDOW, repeating_unit

files = sorted((p for p in (metro_dir() / "sessions").iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)[-5:]


def records(path: Path):
    for raw in path.read_text().splitlines():
        try:
            yield json.loads(raw)
        except ValueError:
            pass


found = []  # (its most repeated line's count, the thought, the message, the file)
for p in files:
    for rec in records(p):
        if rec.get("type") != "message":
            continue
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else rec
        if msg.get("role") != "assistant":
            continue
        for b in msg.get("content", []):
            if b.get("type") == "thinking" and b.get("thinking"):
                top = Counter(ln.strip() for ln in b["thinking"].split("\n") if ln.strip()).most_common(1)
                found.append((top[0][1] if top else 0, b["thinking"], msg, p.name))
if not found:
    sys.exit(f"no assistant thinking among {[p.name for p in files]}")
_, text, msg, name = max(found, key=lambda f: (f[0], len(f[1])))

lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
counts = Counter(lines)
chars = len(text)
usage = msg.get("usage") or {}
print(f"{name} · {time.strftime('%H:%M:%S', time.localtime(msg.get('ts', 0)))} · stop {msg.get('stop_reason')} · output tokens {usage.get('output_tokens')}")
print(f"thinking: {chars} chars · {len(lines)} lines · {len(counts)} distinct")
print("most repeated:", [(c, ln[:28]) for ln, c in counts.most_common(6)])
print(f"'last line' x{text.count('last line')} · 'EMIT' x{text.count('EMIT')} · 'Enough' x{text.count('Enough')} · '。' x{text.count('。')} (first at {text.find('。')})")

loop = {ln for ln, c in counts.items() if c >= 10}
first = next((i for i, ln in enumerate(lines) if ln in loop), len(lines))
head = len("\n".join(lines[:first]))
print(f"loop from line {first} of {len(lines)} (≈ char {head}; the rest: {len(lines) - first} lines = {(len(lines) - first) * 100 // max(len(lines), 1)}% of them)")
for ln in lines[max(0, first - 3) : first + 3]:
    print("   |", ln[:120])

# the guard as `_guard` runs it: the channel's tail, a look every GUARD_EVERY_CHARS
tail, unchecked, fired = "", 0, None
for i in range(0, chars, 4):
    tail = (tail + text[i : i + 4])[-GUARD_WINDOW:]
    unchecked += 4
    if unchecked < GUARD_EVERY_CHARS:
        continue
    unchecked = 0
    unit = repeating_unit(tail)
    if unit:
        fired = (i + 4, unit)
        break
if fired:
    at, unit = fired
    print(f"guard: WOULD end the stream at char {at} ({at * 100 // chars}% in; {at * 100 // max(head, 1)}% into the loop) — unit {unit[:72]!r}")
else:
    print("guard: would NOT end it — the whole stream passes repeating_unit")
words = text.split()
cycle = next((k for k in range(1, 61) if len(words) >= 3 * k and words[-2 * k : -k] == words[-k:] and words[-3 * k : -2 * k] == words[-k:]), None)
print(f"cycle at the end: {cycle} words" + (" — beyond the guard's 12-word phrase cap" if cycle and cycle > 12 else ""))
