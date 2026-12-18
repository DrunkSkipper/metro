"""The classifier's verdicts, live, on recorded calls: each command sent as the classifier sees it (the same
`_prompt`), with the prompt as it is now. Prints the recorded decision, the new one, the reason and the
command's head, then a tally. Costs one fast-model request a call.

    uv run python notes/tools/verdicts_live.py <session.jsonl> [--all] [--only=REGEX] [--local=PROVIDER]
    # on the host: the provider is the network

`--only` keeps the calls whose command matches (2026-12-18: the rsync and ssh ones); the rest are skipped uncounted.
`--local=PROVIDER` sends each call to a classifier on that provider too (ollama: a local Qwen), in the shadow's
own way — after the remote's verdict, never deciding — and prints the two side by side: the agreement tally is
the measurement a shadow is kept or dropped on. The remote's verdict is still spent; with `--only` the sample
is the calls that were asked about or denied, where a disagreement would have changed something.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from metro.app import build_provider, build_runtime
from metro.auto_mode import AutoModeClassifier
from metro.config import Config
from metro.tools import ToolContext
from metro.types import ToolCall


def recorded_calls(path: Path, *, every: bool = False, only: str | None = None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The session's classified calls, in order: each `auto_verdict` record with the tool call it judged. Without
    `every`, the asked and denied alone; `only` keeps the commands a regex matches (the call's `command`, else its
    whole input). `ollama_speed_probe.py` reads the same calls through here, in the same order."""
    uses: dict[str, dict[str, Any]] = {}
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        content = r.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    uses[b.get("id")] = b
        if r.get("type") != "auto_verdict":
            continue
        b = uses.get(r.get("tool_use_id"), {})
        if not every and str(r.get("decision")) not in ("ask", "deny"):
            continue
        cmd = " ".join(str((b.get("input") or {}).get("command") or json.dumps(b.get("input") or {})).split())
        if only and not re.search(only, cmd):
            continue
        rows.append((r, b))
    return rows


async def main(argv: list[str]) -> None:
    path = Path(argv[1])
    every = "--all" in argv
    only = next((a[len("--only=") :] for a in argv if a.startswith("--only=")), None)
    local_name = next((a[len("--local=") :] for a in argv if a.startswith("--local=")), None)
    cfg = Config(no_mcp=True, no_hooks=True, no_sandbox=True)
    rt = build_runtime(cfg, Path.cwd(), trusted=True)
    policy = rt.loop.permissions
    classifier = policy.auto if policy is not None else None
    if classifier is None:
        print("no classifier on this runtime (mode?)")
        await rt.aclose("probe")
        return
    local: AutoModeClassifier | None = None
    local_provider = None
    if local_name:
        pc = cfg.providers[local_name]
        local_provider = build_provider(cfg, pc)
        model = pc.auto_mode_model or pc.fast_model or pc.model
        local = AutoModeClassifier(local_provider, model, timeout=300.0)
    tools = {t.name: t for t in rt.loop.tools}
    rows = recorded_calls(path, every=every, only=only)
    ctx = ToolContext(root=Path.home() / "git" / "pt-ngfw")  # the recorded session's directory
    tally: Counter[str] = Counter()
    local_tally: Counter[str] = Counter()
    pairs: Counter[tuple[str, str]] = Counter()
    changed = 0
    latencies: list[int] = []
    try:
        for r, b in rows:
            cmd = " ".join(str((b.get("input") or {}).get("command") or json.dumps(b.get("input") or {})).split())
            call = ToolCall(b.get("id") or "x", b.get("name") or "Bash", b.get("input") or {})
            tool = tools.get(call.name)
            if tool is None:
                continue
            classifier.cache.clear()  # judged anew: the record's calls may repeat
            verdict = await classifier.classify(call, tool, ctx, "the session's request")
            tally[verdict.decision] += 1
            changed += verdict.decision != str(r.get("decision"))
            line = f"[{r.get('decision')} → {verdict.decision}] {verdict.reason}"
            if local is not None:
                local.cache.clear()
                t0 = time.perf_counter()
                mine = await local.classify(call, tool, ctx, "the session's request")
                ms = int((time.perf_counter() - t0) * 1000)
                latencies.append(ms)
                local_tally[mine.decision] += 1
                pairs[(verdict.decision, mine.decision)] += 1
                line += f"  ‖ local {mine.decision} ({ms / 1000:.0f}s): {mine.reason}"
            print(line)
            print(f"    {cmd[:230]}")
    finally:
        if local_provider is not None:
            await local_provider.close()
        await rt.aclose("probe")
    print(f"\nre-judged: {sum(tally.values())} · now {dict(tally)} · changed {changed}")
    if local is not None:
        agree = sum(n for (a, b), n in pairs.items() if a == b)
        n = sum(pairs.values())
        lat = sorted(latencies)
        print(f"local: {dict(local_tally)} · agree {agree}/{n} · disagree {dict(pairs)}")
        if lat:
            mid, p90, top = lat[len(lat) // 2], lat[int(len(lat) * 0.9)], lat[-1]
            print(f"local latency: median {mid / 1000:.0f}s · p90 {p90 / 1000:.0f}s · max {top / 1000:.0f}s")


if __name__ == "__main__":
    asyncio.run(main(sys.argv))
