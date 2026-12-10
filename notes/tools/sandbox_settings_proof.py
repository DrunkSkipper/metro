"""`[sandbox] extra_volumes` and `packages`, live against the daemon. On the host:

    !host uv run python notes/tools/sandbox_settings_proof.py

A throwaway image (`metro-sandbox:proof`) built with one apt package through a project's `[sandbox]` table, and
a plan with one extra volume: both seen from inside a real call, the write into the read-only volume refused.
The image is removed afterwards; the user's own image and config are not touched."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from metro import sandbox as mod

IMAGE = "metro-sandbox:proof"
vol = Path(tempfile.mkdtemp(prefix="metro-vol-"))
(vol / "a-file").write_text("from the host\n")
# as a trusted project's `.metro/settings.json` would declare it: the project's table over the user's
settings = mod.settings_of({}, {"image": IMAGE, "packages": ["procps"], "extra_volumes": [f"{vol}:/mnt/proof:ro"]})
ok = True
try:
    if mod.build(settings, log=print) != 0:
        sys.exit("the build failed")
    plan = mod.plan(
        'ps --version 2>&1 | head -1; cat /mnt/proof/a-file; touch /mnt/proof/x 2>&1; echo "touch exit=$?"; ls /mnt/proof',
        Path.cwd(),
        settings,
        image_ready=True,
        image_gate=True,
    )
    if plan.why is not None:
        sys.exit(f"the plan fell back: {plan.why}")
    p = subprocess.run(plan.argv, capture_output=True, text=True, timeout=180)
    print(f"exit {p.returncode}\n{p.stdout}{p.stderr[-300:]}")
    checks = {
        "the apt package is in the image": "procps" in p.stdout,
        "the extra volume is mounted": "from the host" in p.stdout,
        "a write into the read-only volume is refused": "touch exit=1" in p.stdout and ("Read-only" in p.stdout or "denied" in p.stdout),
        "the image carries the gate": plan.docker,
    }
    for name, passed in checks.items():
        print(("ok   " if passed else "FAIL ") + name)
        ok &= passed
finally:
    subprocess.run(["docker", "rmi", IMAGE], capture_output=True)
    shutil.rmtree(vol, ignore_errors=True)
print("PROOF OK" if ok else "PROOF FAILED")
sys.exit(0 if ok else 1)
