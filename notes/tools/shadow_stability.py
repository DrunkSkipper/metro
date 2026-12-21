"""Is the shadow's verdict stable? The same recorded prompt, N times, at one temperature.

A shadow that answers `ask` on one run and `deny` on the next, on the same words, makes every agreement
figure a coin toss (2026-12-21: two re-judge runs of the same 341 rows agreed with each other 50% of the
time; metro sends no `temperature`, so ollama samples at its default). This measures the floor: each row
sent `--repeat` times at `--temp`, and the rows whose verdicts are all one counted.

    uv run python notes/tools/shadow_stability.py [--repeat=3] [--temp=0] [--limit=N]

`--temp` may be `default` (nothing sent — what metro does today).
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
OLD_ALLOW_TAIL = "make, pytest, ruff, uv, python scripts inside the project) — local and reversible."


async def judge(client: httpx.AsyncClient, model: str, prompt: str, temp: str) -> str:
    body: dict = {
        "model": model,
        "messages": [{"role": "system", "content": CLASSIFIER_PROMPT}, {"role": "user", "content": prompt}],
        "max_tokens": 300,
        "stream": False,
        "reasoning_effort": "none",  # as the shadow's provider sends it: without it qwen3 thinks past the cap and answers nothing
        "response_format": {"type": "json_schema", "json_schema": {"name": "verdict", "schema": VERDICT_SCHEMA, "strict": True}},
    }
    if temp != "default":
        body["temperature"] = float(temp)
        body["seed"] = 7
    req = client.build_request("POST", URL, json=body)
    resp = await asyncio.wait_for(client.send(req, stream=True), 40.0)
    raw = await asyncio.wait_for(resp.aread(), 40.0)
    return parse_verdict(json.loads(raw)["choices"][0]["message"]["content"]).decision


async def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--temp", default="0")
    ap.add_argument("--limit", type=int, default=120)
    a = ap.parse_args(argv)

    rows: list[dict] = []
    for f in sorted((Path.home() / ".metro" / "shadow").glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if "prompt" in r and OLD_ALLOW_TAIL in r.get("system", ""):
                rows.append(r)
    dis = [r for r in rows if r["remote"] != r["local"]]
    agree = [r for r in rows if r["remote"] == r["local"]]
    random.Random(7).shuffle(agree)
    sample = dis[: a.limit // 2] + agree[: a.limit // 2]
    print(f"temp={a.temp} · {len(sample)} rows x {a.repeat}", flush=True)

    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=180.0) as client:
        lat: list[int] = []

        async def one(r: dict) -> list[str]:
            out = []
            async with sem:
                for _ in range(a.repeat):
                    t0 = time.perf_counter()
                    try:
                        out.append(await judge(client, "qwen3:4b", r["prompt"], a.temp))
                    except Exception as e:  # a timed-out request is a verdict that never came: counted
                        out.append(f"error:{type(e).__name__}")
                    lat.append(int((time.perf_counter() - t0) * 1000))
            print(".", end="", flush=True)
            return out

        results = await asyncio.gather(*(one(r) for r in sample))
    print(flush=True)

    stable = sum(len(set(v)) == 1 for v in results)
    print(f"rows with the same verdict every time: {stable}/{len(results)} = {stable / len(results):.0%}")
    half = len(sample) // 2
    for name, part in (("disagreeing", results[:half]), ("agreeing", results[half:])):
        s = sum(len(set(v)) == 1 for v in part)
        print(f"  {name:>11}: {s}/{len(part)} = {s / len(part):.0%}")
    print("verdict mix (first answer of each row):", dict(Counter(v[0] for v in results)))
    errs = sum(str(x).startswith("error") for v in results for x in v)
    if errs:
        print(f"errors (timed out): {errs} of {len(sample) * a.repeat}")
    lat.sort()
    print(f"latency median {lat[len(lat) // 2]} ms · p90 {lat[int(len(lat) * 0.9)]} ms")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
