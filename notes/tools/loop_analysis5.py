"""When would 'the last 200 non-blank lines draw on fewer than 40 distinct lines' have fired on today's
runaway, and how much it would have saved (loop_analysis4.py's last line, its variable fixed)."""

import json

from metro.config import metro_dir

files = sorted((p for p in (metro_dir() / "sessions").iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)[-5:]
texts = []
for p in files:
    for raw in p.read_text().splitlines():
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        msg = r.get("message") if isinstance(r.get("message"), dict) else r
        if r.get("type") == "message" and msg.get("role") == "assistant":
            texts += [b["text"] for b in msg.get("content", []) if b.get("type") == "text" and b.get("text")]
runaway = max(texts, key=len)

N, LOOP_START, SECONDS, TOKENS = 200, 60177, 680, 64000
pos, rows = 0, []
for ln in runaway.split("\n"):
    if ln.strip():
        rows.append((pos, ln.strip()))
    pos += len(ln) + 1
for limit in (40, 60, 80, 100):
    hit = next((rows[i][0] for i in range(N - 1, len(rows)) if len({x for _, x in rows[i - N + 1 : i + 1]}) < limit), None)
    if hit is None:
        print(f"limit {limit}: would not fire")
        continue
    print(
        f"limit {limit}: fires at char {hit} · {hit - LOOP_START} into the loop · ~{hit * SECONDS // len(runaway)} s in "
        f"· leaves {len(runaway) - hit} chars ~{(len(runaway) - hit) * TOKENS // len(runaway)} of {TOKENS} tokens unwritten"
    )
