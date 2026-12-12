"""The classifier's verdicts, live, on recorded calls: each command sent as the classifier sees it (the same
`_prompt`), with the prompt as it is now. Prints the recorded decision, the new one, the reason and the
command's head, then a tally. Costs one fast-model request a call.

    uv run python notes/tools/verdicts_live.py <session.jsonl> [--all]      # on the host: the provider is the network
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

from metro.app import build_runtime
from metro.config import Config
from metro.tools import ToolContext
from metro.types import ToolCall


async def main(argv: list[str]) -> None:
    path = Path(argv[1])
    every = "--all" in argv
    cfg = Config(no_mcp=True, no_hooks=True, no_sandbox=True)
    rt = build_runtime(cfg, Path.cwd(), trusted=True)
    policy = rt.loop.permissions
    classifier = policy.auto if policy is not None else None
    if classifier is None:
        print("no classifier on this runtime (mode?)")
        await rt.aclose("probe")
        return
    tools = {t.name: t for t in rt.loop.tools}
    uses: dict[str, dict] = {}
    rows: list[tuple[dict, dict]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        c = r.get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    uses[b.get("id")] = b
        if r.get("type") == "auto_verdict":
            rows.append((r, uses.get(r.get("tool_use_id"), {})))
    ctx = ToolContext(root=Path.home() / "git" / "pt-ngfw")  # the recorded session's directory
    tally: Counter[str] = Counter()
    changed = 0
    try:
        for r, b in rows:
            if not every and str(r.get("decision")) not in ("ask", "deny"):
                continue
            call = ToolCall(b.get("id") or "x", b.get("name") or "Bash", b.get("input") or {})
            tool = tools.get(call.name)
            if tool is None:
                continue
            classifier.cache.clear()  # judged anew: the record's calls may repeat
            verdict = await classifier.classify(call, tool, ctx, "the session's request")
            tally[verdict.decision] += 1
            changed += verdict.decision != str(r.get("decision"))
            cmd = " ".join(str((b.get("input") or {}).get("command") or json.dumps(b.get("input") or {})).split())
            print(f"[{r.get('decision')} → {verdict.decision}] {verdict.reason}\n    {cmd[:230]}")
    finally:
        await rt.aclose("probe")
    print(f"\nre-judged: {sum(tally.values())} · now {dict(tally)} · changed {changed}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv))
