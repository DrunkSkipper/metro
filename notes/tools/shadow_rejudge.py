"""Re-judge the shadow's recorded calls with the prompt as it is now, against the verdict it recorded.

Reads ~/.metro/shadow/*.jsonl: each row holds the exact `prompt` the shadow judged, the `system` it was
given and what it answered (`local`). Sends the same prompt, under the *current* `CLASSIFIER_PROMPT`, to the
local model again — on the shadow's own wire (`build_provider` + the forced verdict JSON, no thinking), as
`app.attach_shadow` builds it — and counts what moved. One variable changes, the system prompt: a verdict
that moves is the words'.

    uv run python notes/tools/shadow_rejudge.py [--agree=N] [--limit=N] [--out=FILE]

`--agree=N`: how many agreeing rows to re-judge too (a sample, for a regression); every disagreeing row is
re-judged. `--limit=N` caps each group (a quick look). Writes as it goes, so a kill keeps its rows.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections import Counter
from pathlib import Path

from metro.app import build_provider
from metro.auto_mode import VERDICT_SCHEMA, parse_verdict
from metro.config import Config
from metro.types import user_message

# the words each lesson replaced — the recorded `system` of a row before this change is one of these shapes
OLD_ALLOW_TAIL = "make, pytest, ruff, uv, python scripts inside the project) — local and reversible."


async def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agree", type=int, default=60)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default="notes/scratch/shadow_rejudge.jsonl")
    a = ap.parse_args(argv)

    from metro.auto_mode import CLASSIFIER_PROMPT

    rows: list[dict] = []
    for f in sorted((Path.home() / ".metro" / "shadow").glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if "prompt" in r and "system" in r and OLD_ALLOW_TAIL in r["system"]:
                rows.append(r)  # a row judged under the words being replaced: the only ones the change can move
    dis = [r for r in rows if r["remote"] != r["local"]]
    agree = [r for r in rows if r["remote"] == r["local"]]
    random.Random(7).shuffle(agree)
    if a.limit:
        dis, agree = dis[: a.limit], agree[: a.limit]
    sample = dis + agree[: a.agree]
    print(f"{len(rows)} recorded under the old words · {len(dis)} disagreeing (all) + {min(a.agree, len(agree))} agreeing (sample)")

    cfg = Config()
    pc = cfg.providers["ollama"]
    provider = build_provider(cfg, pc)
    provider.json_schema = VERDICT_SCHEMA  # the shadow's own wire: the verdict forced, no thinking before it
    provider.utility_effort = "none"
    provider.temperature = 0.0  # pinned, as `attach_shadow` does (2026-12-21): the verdict is the words', not the sample's
    model = pc.auto_mode_model or pc.fast_model or pc.model
    print(f"shadow: {model} on ollama · forced JSON")
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    sem = asyncio.Semaphore(3)

    async def one(r: dict, fh) -> None:
        async with sem:
            t0 = time.perf_counter()
            try:
                msg = await asyncio.wait_for(
                    provider.complete(
                        model=model,
                        system=CLASSIFIER_PROMPT,
                        messages=[user_message(r["prompt"])],
                        max_tokens=300,
                    ),
                    120.0,
                )
                v = parse_verdict(msg.text)
                d, reason, err = v.decision, v.reason, ""
            except Exception as e:
                d, reason, err = "error", "", f"{type(e).__name__}: {str(e)[:80]}"
        was = "agree" if r["remote"] == r["local"] else "dis"
        now = "agree" if r["remote"] == d else "dis"
        rec = {
            "was": was,
            "now": now,
            "remote": r["remote"],
            "old_local": r["local"],
            "new_local": d,
            "old_reason": r.get("local_reason", ""),
            "new_reason": reason,
            "ms": int((time.perf_counter() - t0) * 1000),
            "tool": r["tool"],
            "cmd": (r["args"].get("command") or json.dumps(r["args"]))[:400],
            "err": err,
        }
        with out.open("a", encoding="utf-8") as w:
            w.write(json.dumps(rec, ensure_ascii=False) + "\n")

    if out.exists():
        out.unlink()
    await asyncio.gather(*(one(r, None) for r in sample))
    await provider.close()

    got = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
    moved: Counter[str] = Counter(f"{g['was']}->{g['now']}" for g in got)
    print("moved:", dict(moved))
    lat = sorted(g["ms"] for g in got if not g["err"])
    if lat:
        print(f"latency median {lat[len(lat) // 2]} ms · p90 {lat[int(len(lat) * 0.9)]} ms")
    print("\n== fixed (disagreed, agrees now)")
    for g in got:
        if g["was"] == "dis" and g["now"] == "agree":
            print(f"  remote {g['remote']:>4} | {g['old_local']:>4} -> {g['new_local']:>4} | {g['cmd'][:100]}")
    print("\n== broken (agreed, disagrees now)")
    for g in got:
        if g["was"] == "agree" and g["now"] == "dis":
            print(f"  remote {g['remote']:>4} | {g['old_local']:>4} -> {g['new_local']:>4} | {g['new_reason'][:60]} | {g['cmd'][:80]}")
    print("\n== still disagreeing")
    for g in got:
        if g["was"] == "dis" and g["now"] == "dis":
            print(f"  remote {g['remote']:>4} | {g['old_local']:>4} -> {g['new_local']:>4} | {g['new_reason'][:55]:<55} | {g['cmd'][:70]}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
