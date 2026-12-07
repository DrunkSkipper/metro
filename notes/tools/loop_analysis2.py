"""Follow-ups to loop_analysis.py: how the last turn ended (is today's runaway in the record at all?),
the context of the guard's hit on 2026-12-06's recorded thought (a true or a false positive?), and
today's cycle shape — copied from the transcript — against the guard and a line-vocabulary rule.
"""

import json
import time

from metro.config import metro_dir
from metro.loop import GUARD_EVERY_CHARS, GUARD_WINDOW, repeating_unit

files = sorted((p for p in (metro_dir() / "sessions").iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)


def records(path):
    out = []
    for raw in path.read_text().splitlines():
        try:
            out.append(json.loads(raw))
        except ValueError:
            pass
    return out


def clock(ts):
    return str(ts)[:19] if isinstance(ts, str) else time.strftime("%m-%d %H:%M:%S", time.localtime(ts or 0))


# 1. the newest session's tail
recs = records(files[-1])
starts = [i for i, r in enumerate(recs) if r.get("type") == "turn_start"]
print("1.", files[-1].name, "·", len(recs), "records ·", len(starts), "turns · the turn before this one:")
for r in recs[max(0, starts[-2] - 1) : starts[-1] + 1] if len(starts) >= 2 else recs[-9:]:
    msg = r.get("message") if isinstance(r.get("message"), dict) else r
    info = {k: r[k] for k in ("turn", "stop_reason", "cancelled") if k in r}
    if r.get("type") == "message":
        info["role"] = msg.get("role")
        info["blocks"] = [(b.get("type"), len(b.get("thinking") or b.get("text") or "")) for b in msg.get("content", [])]
    print("  ", clock(r.get("ts")), r.get("type"), info)

thoughts = []  # (file, thought) over the newest 5 sessions
for p in files[-5:]:
    for r in records(p):
        msg = r.get("message") if isinstance(r.get("message"), dict) else r
        if msg and msg.get("role") == "assistant":
            thoughts += [(p.name, b["thinking"]) for b in msg.get("content", []) if b.get("type") == "thinking" and b.get("thinking")]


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


print(f"2. {len(thoughts)} recorded thoughts in the newest 5 sessions · guard hits:")
for name, t in thoughts:
    at, unit = first_hit(t)
    if at:
        print("  ", name, "at", at, "of", len(t), repr(unit[:24]))
        print("   ", repr(t[max(0, at - 300) : at + 40]))

CYCLE = """Go.

End.

Final。

Output。

Emit。

Done.-Write.-Compose.-Go.-Emit.-Final.

...

Enough. The response:

Go.

End.

Final。

Output。

Emit。

Done.-Write.-Compose.-Go.-Emit.-Final.

...

[Response]

End.

Output.

Go.

Final.

Emit。

Done.

Write.

Compose。

...

Enough — writing. EMIT. Final. The end of thinking. The message is emitted now.

"""
sample = CYCLE * 8
at, unit = first_hit(sample)
print(f"3. today's cycle shape x8 ({len(sample)} chars, {len(CYCLE.split())} words a cycle) · guard:", f"hit at {at} {unit[:30]!r}" if at else "no hit")


def vocabulary(text, n=40):
    """The fewest distinct lines any n consecutive non-blank lines of `text` draw on."""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    return min((len(set(lines[i : i + n])) for i in range(len(lines) - n + 1)), default=None)


print("   fewest distinct lines among any 40 consecutive: the cycle", vocabulary(sample), "· recorded thoughts", sorted(vocabulary(t) for _, t in thoughts)[:8])
