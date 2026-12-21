"""The heredoc rows of the shadow's samples: how big their prompts are, and whether the shadow's view of one is
truncated (`AutoModeClassifier._prompt` cuts the arguments at MAX_ARGS_CHARS, 4000) — the cause, if so, of
every "script with unknown contents" on a heredoc whose body is in the command.
"""

from __future__ import annotations

import json
import statistics as st
import sys
from pathlib import Path

from metro.auto_mode import MAX_ARGS_CHARS

rows: list[dict] = []
for f in sorted((Path.home() / ".metro" / "shadow").glob("*.jsonl")):
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if "prompt" in r:
            rows.append(r)


def is_heredoc(r: dict) -> bool:
    c = r["args"].get("command") or ""
    return "<<'" in c or '<<"' in c or "<<EOF" in c or "<<-" in c


her = [r for r in rows if is_heredoc(r)]
non = [r for r in rows if not is_heredoc(r)]
agree = lambda rs: sum(r["remote"] == r["local"] for r in rs) / len(rs)  # noqa: E731
print(f"heredoc rows: {len(her):>4} · agreement {agree(her):.1%} · prompt chars median {st.median(len(r['prompt']) for r in her):.0f}, p90 {sorted(len(r['prompt']) for r in her)[int(len(her) * .9)]}, max {max(len(r['prompt']) for r in her)}")
print(f"other rows:   {len(non):>4} · agreement {agree(non):.1%} · prompt chars median {st.median(len(r['prompt']) for r in non):.0f}")
print(f"MAX_ARGS_CHARS = {MAX_ARGS_CHARS}")
trunc = [r for r in her if "(truncated)" in r["prompt"]]
print(f"heredoc prompts the shadow saw truncated: {len(trunc)} of {len(her)} ({len(trunc) / len(her):.0%})")
print(f"  ... and of those, the shadow disagreed with the decision on {sum(r['remote'] != r['local'] for r in trunc)} ({sum(r['remote'] != r['local'] for r in trunc) / max(1, len(trunc)):.0%})")
whole = [r for r in her if "(truncated)" not in r["prompt"]]
print(f"heredoc prompts seen whole: {len(whole)} · agreement {agree(whole) if whole else 0:.1%}")
# where the truncation mark falls: inside the heredoc body?
cut_mid = sum(1 for r in trunc if r["prompt"].rstrip().endswith("… (truncated)") and not r["prompt"].rstrip().endswith("REMOTE\n\n… (truncated)") and not r["prompt"].rstrip().endswith("EOF\n\n… (truncated)"))
print(f"truncated inside the body (the terminator never shown): {cut_mid} of {len(trunc)}")
if len(sys.argv) > 1:
    for r in trunc[:3]:
        print("\n---\n" + r["prompt"][-260:])
