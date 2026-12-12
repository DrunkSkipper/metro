"""The classifier's verdicts on one session's recorded calls, re-judged offline: each `auto_verdict` with
its call's command (the record's), as the classifier was shown it. Prints the non-allow ones whole and the
counts by decision. Read-only.

    uv run python notes/tools/verdicts_of.py <session.jsonl> [decision=ask,deny]
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path


def main(argv: list[str]) -> None:
    path = Path(argv[1])
    wanted = set((argv[2] if len(argv) > 2 else "ask,deny").split(","))
    uses: dict[str, dict] = {}
    rows: list[tuple[dict, dict]] = []
    counts: Counter[str] = Counter()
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
            counts[str(r.get("decision"))] += 1
            if str(r.get("decision")) in wanted:
                rows.append((r, uses.get(r.get("tool_use_id"), {})))
    print("by decision:", dict(counts))
    for r, b in rows:
        args = b.get("input") or {}
        cmd = str(args.get("command") or args.get("path") or json.dumps(args, ensure_ascii=False))
        cmd = " ".join(cmd.split())
        print(f"\n[{r.get('decision')}] {b.get('name')} · {r.get('reason')}")
        print("   ", cmd[:520])


if __name__ == "__main__":
    main(sys.argv)
