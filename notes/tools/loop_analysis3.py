"""Today's runaway, from the record: the last message of turn 4 (session 62f66774) is one text block of
~240k chars, cut by max_tokens. Where its loop begins, what the guard would have done, a line-vocabulary
measure against it, and the guard's hits over every recorded thought and answer in the newest 5 sessions.
"""

import json
from collections import Counter

from metro.config import metro_dir
from metro.loop import GUARD_EVERY_CHARS, GUARD_WINDOW, repeating_unit

files = sorted((p for p in (metro_dir() / "sessions").iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)[-5:]


def records(path):
    out = []
    for raw in path.read_text().splitlines():
        try:
            out.append(json.loads(raw))
        except ValueError:
            pass
    return out


def first_hit(text, step=4):
    """The guard as `_guard` runs it: the channel's tail, a look every GUARD_EVERY_CHARS."""
    tail, unchecked = "", 0
    for i in range(0, len(text), step):
        tail = (tail + text[i : i + step])[-GUARD_WINDOW:]
        unchecked += step
        if unchecked < GUARD_EVERY_CHARS:
            continue
        unchecked = 0
        unit = repeating_unit(tail)
        if unit:
            return i + step, unit
    return None, ""


def vocabulary(text, n=40):
    """The fewest distinct lines any n consecutive non-blank lines of `text` draw on."""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    return min((len(set(lines[i : i + n])) for i in range(len(lines) - n + 1)), default=None)


blocks = []  # (file, kind, text, message)
for p in files:
    for r in records(p):
        msg = r.get("message") if isinstance(r.get("message"), dict) else r
        if r.get("type") != "message" or msg.get("role") != "assistant":
            continue
        for b in msg.get("content", []):
            if b.get("type") in ("text", "thinking") and b.get(b["type"]):
                blocks.append((p.name, b["type"], b[b["type"]], msg))

name, _, text, msg = max((x for x in blocks if x[1] == "text"), key=lambda x: len(x[2]))
chars = len(text)
usage = msg.get("usage") or {}
out_tokens = usage.get("output_tokens") or 0
lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
counts = Counter(lines)
print(f"1. {name} · stop {msg.get('stop_reason')} · text {chars} chars · {len(lines)} lines · {len(counts)} distinct · output tokens {out_tokens}")
print("   head:", repr(text[:220]))
print("   most repeated lines:", [(c, ln[:24]) for ln, c in counts.most_common(8)])
print(f"   'last line' x{text.count('last line')} · 'EMIT' x{text.count('EMIT')} · 'Enough' x{text.count('Enough')} · '。' x{text.count('。')} (first at {text.find('。')})")
loop_lines = {ln for ln, c in counts.items() if c >= 100}
first = next((i for i, ln in enumerate(lines) if ln in loop_lines), len(lines))
head = len("\n".join(lines[:first]))
print(f"   loop from line {first} of {len(lines)} · before it ≈ {head} chars ({head * 100 // chars}%) · after it {chars - head} chars")
for ln in lines[max(0, first - 4) : first + 3]:
    print("     |", ln[:150])

at, unit = first_hit(text)
if at:
    print(f"2. guard on it: fires at char {at} ({at * 100 // chars}% in; {at - head} chars after the loop began) — unit {unit[:60]!r}")
else:
    print(f"2. guard on it: would NOT end it — all {chars} chars pass repeating_unit")
print("   fewest distinct lines among any 40 consecutive: the runaway", vocabulary(text), end=" ")
for kind in ("thinking", "text"):
    vals = sorted(v for v in (vocabulary(t) for _, k, t, _ in blocks if k == kind and len(t) < 200_000) if v is not None)
    print(f"· {len(vals)} recorded {kind} blocks {vals[:6]}", end=" ")
print()

for kind in ("thinking", "text"):
    group = [(n, t, *first_hit(t)) for n, k, t, _ in blocks if k == kind]
    hits = [g for g in group if g[2]]
    print(f"3. guard over {len(group)} recorded {kind} blocks: {len(hits)} hits")
    for n, t, at, unit in hits[:10]:
        print("   ", n, "at", at, "of", len(t), repr(unit[:20]), "·", repr(t[max(0, at - 110) : at]))
