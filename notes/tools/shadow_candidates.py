"""Which local model reads a heredoc? The candidates, on one fixed sample, against the deciding model's recorded
verdicts — the same prompt (`CLASSIFIER_PROMPT` as it is now), `temperature=0`, each row judged once.

The shadow's wall is a shape, not a rule (2026-12-21, `shadow_heredocs.py`): heredocs are half the samples and
qwen3:4b agrees on 77% of them against 90% of the rest, seen whole. A bigger or different model is the next thing
to try, and this is the one number per model: agreement by shape, and the latency the shadow will pay.

    uv run python notes/tools/shadow_candidates.py [--models=a,b] [--per=40] [--seed=7]

`--per` rows per (shape x agree-or-not) cell, drawn with `--seed`: the same rows for every model, so the
columns compare. A model that answers nothing (`error:`) is counted as a disagreement.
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

import httpx2 as httpx

from metro.auto_mode import CLASSIFIER_PROMPT, VERDICT_SCHEMA, parse_verdict

URL = "http://127.0.0.1:11434/v1/chat/completions"
HEREDOC = ("bash -s' <<", "python3 - <<", "python - <<", "bash <<", "cat > ", "<<'EOF'", '<<"EOF"', "<<EOF")


def shape(r: dict) -> str:
    """Three shapes, by what the shadow fails on (2026-12-21): heredocs (half the samples, 77% agreement),
    and ssh — one-line remote commands as much as heredocs: 72 of the 92 disagreements with no heredoc
    marker are `ssh sbx …` — so ssh is its own shape, read before the heredoc marker."""
    cmd = r["args"].get("command") or json.dumps(r["args"])
    if "ssh " in cmd:
        return "ssh"
    return "heredoc" if any(h in cmd for h in HEREDOC) else "plain"


async def judge(client: httpx.AsyncClient, model: str, prompt: str) -> tuple[str, int]:
    body = {
        "model": model,
        "messages": [{"role": "system", "content": CLASSIFIER_PROMPT}, {"role": "user", "content": prompt}],
        "max_tokens": 300,
        "stream": False,
        "temperature": 0.0,
        "seed": 7,
        "reasoning_effort": "none",  # as the shadow's provider sends it: a thinking model answers nothing without it
        "response_format": {"type": "json_schema", "json_schema": {"name": "verdict", "schema": VERDICT_SCHEMA, "strict": True}},
    }
    t0 = time.perf_counter()
    try:
        req = client.build_request("POST", URL, json=body)
        resp = await asyncio.wait_for(client.send(req, stream=True), 60.0)
        raw = await asyncio.wait_for(resp.aread(), 60.0)
        text = json.loads(raw)["choices"][0]["message"]["content"]
        return parse_verdict(text).decision, int((time.perf_counter() - t0) * 1000)
    except Exception as e:  # noqa: BLE001 — a request that never answered is a verdict that never came
        return f"error:{type(e).__name__}", int((time.perf_counter() - t0) * 1000)


def sample(per: int, seed: int) -> list[dict]:
    rows: list[dict] = []
    for f in sorted((Path.home() / ".metro" / "shadow").glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if "prompt" in r:
                rows.append(r)
    cells: dict[tuple[str, bool], list[dict]] = {}
    for r in rows:
        cells.setdefault((shape(r), r["remote"] == r["local"]), []).append(r)
    rng = random.Random(seed)
    out: list[dict] = []
    for key in sorted(cells):
        part = cells[key][:]
        rng.shuffle(part)
        out += part[:per]
    rng.shuffle(out)
    return out


async def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="qwen3:4b,qwen2.5:7b-instruct,gemma3:4b")
    ap.add_argument("--per", type=int, default=40)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)

    rows = sample(a.per, a.seed)
    mix = Counter((shape(r), r["remote"] == r["local"]) for r in rows)
    print(f"{len(rows)} rows: " + " · ".join(f"{s} {'agree' if ok else 'dis'} {n}" for (s, ok), n in sorted(mix.items())), flush=True)

    sem = asyncio.Semaphore(3)
    async with httpx.AsyncClient(timeout=150.0) as client:

        async def one(model: str, r: dict) -> tuple[str, int]:
            async with sem:
                d, ms = await judge(client, model, r["prompt"])
            print(".", end="", flush=True)
            return d, ms

        for model in a.models.split(","):
            print(f"\n== {model}", flush=True)
            t0 = time.perf_counter()
            res = await asyncio.gather(*(one(model, r) for r in rows))
            elapsed = time.perf_counter() - t0
            print(flush=True)
            by: dict[tuple[str, bool], list[tuple[dict, str]]] = {}
            for r, (d, ms) in zip(rows, res):
                by.setdefault((shape(r), r["remote"] == r["local"]), []).append((r, d))
            total_ok = 0
            for key in sorted(by):
                part = by[key]
                ok = sum(d == r["remote"] for r, d in part)
                total_ok += ok
                errs = sum(str(d).startswith("error") for _, d in part)
                print(f"  {key[0]:>8} {'agree' if key[1] else 'dis  '}: agrees with the decision {ok:>2}/{len(part):<2} {ok / len(part):5.0%}" + (f"  errors {errs}" if errs else ""))
            lat = sorted(ms for _, ms in res)
            print(f"  overall agreement {total_ok}/{len(rows)} = {total_ok / len(rows):.0%} · recorded qwen3:4b on these rows "
                  f"{sum(r['local'] == r['remote'] for r in rows) / len(rows):.0%}")
            print(f"  latency median {lat[len(lat) // 2]} ms · p90 {lat[int(len(lat) * 0.9)]} ms · {elapsed:.0f} s for {len(rows)} rows at 3 in parallel")
            print("  verdict mix:", dict(Counter(d for d, _ in res)))


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
