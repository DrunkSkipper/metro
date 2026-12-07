"""Stage a file as the working tree has it, minus the diff hunks that carry a marker — or, with
`--keep-marked`, minus every hunk that does not. By content, on the working file's own lines: a
hunk's new lines are located where `git diff -U0 HEAD` says they are and swapped for its old ones.
No patch is handed to `git apply`: a hand-filtered zero-context patch misplaced a hunk by 15 lines
(2026-12-06, caught on the exported index tree before any commit).

usage: uv run python notes/tools/revert_hunks.py <path> <marker> [<marker> ...] [--keep-marked]
"""

import re
import subprocess
import sys

args = [a for a in sys.argv[1:] if not a.startswith("--")]
path, markers = args[0], args[1:]
keep_marked = "--keep-marked" in sys.argv

diff = subprocess.run(["git", "diff", "-U0", "HEAD", "--", path], capture_output=True, text=True, check=True).stdout
worktree = open(path, encoding="utf-8").read()
lines = worktree.splitlines(keepends=True)
hunks: list[dict] = []
cur: dict | None = None
for line in diff.splitlines(keepends=True):
    if line.startswith("@@"):
        m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
        assert m is not None
        cur = {"start": int(m.group(2)), "count": int(m.group(3) or 1), "old": [], "new": []}
        hunks.append(cur)
    elif cur is not None and line[:1] in "-+" and not line.startswith(("--- a/", "+++ b/")):
        (cur["old"] if line[0] == "-" else cur["new"]).append(line[1:])


def marked(h: dict) -> bool:
    return any(mk in "".join(h["old"] + h["new"]) for mk in markers)


revert = [h for h in hunks if marked(h) != keep_marked]
for h in sorted(revert, key=lambda h: h["start"], reverse=True):  # bottom-up: the positions above hold
    s, n = h["start"], h["count"]
    if n:
        assert lines[s - 1 : s - 1 + n] == h["new"], f"{path}: the diff's new lines are not at +{s}"
        lines[s - 1 : s - 1 + n] = h["old"]
    else:
        lines[s:s] = h["old"]  # a pure deletion: its lines come back after line `s`
sha = subprocess.run(["git", "hash-object", "-w", "--stdin"], input="".join(lines), text=True, capture_output=True, check=True).stdout.strip()
subprocess.run(["git", "update-index", "--cacheinfo", f"100644,{sha},{path}"], check=True)
print(f"{path}: {len(revert)} of {len(hunks)} hunks {'kept' if keep_marked else 'reverted'} → the index ({sha[:10]})")
