"""Register whole files in the index as the working tree has them (`git update-index --add`: `git add`
for tracked files, as plumbing) — a commit's whole-file part; `revert_hunks.py` does the partial ones.

usage: uv run python notes/tools/stage.py <path> [<path> ...]
"""

import subprocess
import sys

subprocess.run(["git", "update-index", "--add", "--", *sys.argv[1:]], check=True)
print("staged:", " ".join(sys.argv[1:]))
