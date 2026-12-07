"""Would a line-vocabulary rule have separated today's runaway from healthy text, and when would it have
fired? The fewest distinct lines among any N consecutive non-blank lines (N = 40, 80, 200, 400) over the
recorded blocks and over the runaway; then the first place in the runaway where the last 200 lines draw
on fewer than 40 distinct lines."""

import json

from metro.config import metro_dir

files = sorted((p for p in (metro_dir() / "sessions").iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)[-5:]
blocks = []
for p in files:
    for raw in p.read_text().splitlines():
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        msg = r.get("message") if isinstance(r.get("message"), dict) else r
        if r.get("type") != "message" or msg.get("role") != "assistant":
            continue
        for b in msg.get("content", []):
            if b.get("type") in ("text", "thinking") and b.get(b["type"]):
                blocks.append((b["type"], b[b["type"]]))
runaway = max((t for k, t in blocks if k == "text"), key=len)
healthy = [t for _, t in blocks if t != runaway]


def lines_of(text):
    return [ln.strip() for ln in text.split("\n") if ln.strip()]


def fewest(lines, n):
    return min((len(set(lines[i : i + n])) for i in range(len(lines) - n + 1)), default=None)


rl = lines_of(runaway)
for n in (40, 80, 200, 400):
    floor = sorted(v for v in (fewest(lines_of(t), n) for t in healthy) if v is not None)
    print(f"N={n}: runaway {fewest(rl, n)} · {len(floor)} recorded blocks with that many lines · five lowest {floor[:5]} · median {floor[len(floor) // 2] if floor else None}")

N, LIMIT, LOOP_START, SECONDS, TOKENS = 200, 40, 60177, 680, 64000
pos, rows = 0, []
for ln in runaway.split("\n"):
    if ln.strip():
        rows.append((pos, ln.strip()))
    pos += len(ln) + 1
hit = next((off for i in range(N - 1, len(rows)) if len({x for _, x in rows[i - N + 1 : i + 1]}) < LIMIT), None)
if hit is not None:
    print(f"'the last {N} lines: fewer than {LIMIT} distinct' fires at char {hit} · {hit - LOOP_START} into the loop · ~{hit * SECONDS // len(runaway)} s in · would have left {len(runaway) - hit} chars ~{(len(runaway) - hit) * TOKENS // len(runaway)} tokens unwritten")
else:
    print("the rule would not fire on the runaway")
