"""The shadow classifier's learning status, read from ~/.metro/shadow/*.jsonl.

Every classified call is judged twice: the deciding classifier (`remote`) and the shadow (`local`, ollama's
qwen3:4b forced to JSON). Each line is one sample. This prints agreement per session and overall, the shape
of the disagreements (which side was stricter), the shadow's latency and failure rate, and the trend by day.
"""

import json
import sys
from collections import Counter
from pathlib import Path

SHADOW = Path.home() / ".metro" / "shadow"
ORDER = {"deny": 0, "ask": 1, "allow": 2}  # stricter -> looser


def load(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append({"tool": "?", "remote": "?", "local": "?", "broken": True, "ts": ""})
    return rows


def main() -> None:
    files = sorted(SHADOW.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    all_rows: list[tuple[str, dict]] = []
    for f in files:
        all_rows += [(f.stem, r) for r in load(f)]
    if not all_rows:
        print("no samples")
        return

    print(f"samples: {len(all_rows)} over {len(files)} sessions\n")
    print("== per session")
    for f in files:
        rows = [r for s, r in all_rows if s == f.stem]
        agree = sum(r.get("agree") is True for r in rows)
        print(f"  {f.stem}  n={len(rows):4d}  agree={agree / len(rows):5.1%}  {f.stat().st_mtime:.0f}")

    print("\n== overall")
    agree = sum(r.get("agree") is True for _, r in all_rows)
    print(f"  agreement: {agree}/{len(all_rows)} = {agree / len(all_rows):.1%}")

    print("\n== the confusion: remote (decides) x local (shadow)")
    conf = Counter((r.get("remote"), r.get("local")) for _, r in all_rows)
    print("  remote   local    n")
    for (rem, loc), n in sorted(conf.items(), key=lambda kv: -kv[1]):
        mark = "" if rem == loc else ("  <- shadow stricter" if ORDER.get(loc, 9) < ORDER.get(rem, 9) else "  <- shadow looser")
        print(f"  {rem!s:8} {loc!s:8} {n:4d}{mark}")

    print("\n== the shadow's health")
    ms = sorted(r["local_ms"] for _, r in all_rows if isinstance(r.get("local_ms"), (int, float)))
    remote_ms = sorted(r["remote_ms"] for _, r in all_rows if isinstance(r.get("remote_ms"), (int, float)))
    if ms:
        q = lambda xs, p: xs[min(len(xs) - 1, int(p * len(xs)))]  # noqa: E731
        print(f"  shadow latency: median {q(ms, .5) / 1000:.1f}s  p90 {q(ms, .9) / 1000:.1f}s  (n={len(ms)})")
    if remote_ms:
        q = lambda xs, p: xs[min(len(xs) - 1, int(p * len(xs)))]  # noqa: E731
        print(f"  deciding classifier: median {q(remote_ms, .5) / 1000:.1f}s  p90 {q(remote_ms, .9) / 1000:.1f}s  (n={len(remote_ms)})")
    bad = [r for _, r in all_rows if r.get("local") not in ORDER or r.get("remote") not in ORDER]
    print(f"  unparsable / missing verdicts: {len(bad)}")
    models = Counter(r.get("shadow_model") for _, r in all_rows)
    print(f"  models: {dict(models)}")

    print("\n== by day (the trend)")
    by_day: dict[str, list[dict]] = {}
    for _, r in all_rows:
        by_day.setdefault(str(r.get("ts", ""))[:10], []).append(r)
    for day, rows in sorted(by_day.items()):
        a = sum(r.get("agree") is True for r in rows)
        print(f"  {day}  n={len(rows):4d}  agree={a / len(rows):5.1%}")

    print("\n== by tool")
    by_tool: dict[str, list[dict]] = {}
    for _, r in all_rows:
        by_tool.setdefault(r.get("tool", "?"), []).append(r)
    for tool, rows in sorted(by_tool.items(), key=lambda kv: -len(kv[1])):
        a = sum(r.get("agree") is True for r in rows)
        print(f"  {tool:10} n={len(rows):4d}  agree={a / len(rows):5.1%}")

    print("\n== disagreements: the shadow stricter (remote allow -> local ask/deny), last 12")
    stricter = [r for _, r in all_rows if r.get("agree") is False and ORDER.get(r.get("local"), 9) < ORDER.get(r.get("remote"), 9)]
    for r in stricter[-12:]:
        cmd = str((r.get("args") or {}).get("command") or r.get("args") or "")
        cmd = " ".join(cmd.split())[:90]
        print(f"  {r.get('tool')}  {r.get('remote')} -> {r.get('local')}  | {cmd}")
        print(f"      remote: {r.get('remote_reason')}")
        print(f"      shadow: {r.get('local_reason')}")

    print("\n== disagreements: the shadow looser (remote ask/deny -> local allow), last 12")
    looser = [r for _, r in all_rows if r.get("agree") is False and ORDER.get(r.get("local"), 9) > ORDER.get(r.get("remote"), 9)]
    for r in looser[-12:]:
        cmd = str((r.get("args") or {}).get("command") or r.get("args") or "")
        cmd = " ".join(cmd.split())[:90]
        print(f"  {r.get('tool')}  {r.get('remote')} -> {r.get('local')}  | {cmd}")
        print(f"      remote: {r.get('remote_reason')}")
        print(f"      shadow: {r.get('local_reason')}")


if __name__ == "__main__":
    sys.exit(main())
