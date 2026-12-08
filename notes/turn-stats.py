#!/usr/bin/env -S uv run python
"""Turn economy over the recorded sessions — `metro stats` since 2026-12-08 (`metro.stats`, over `metro.records`).

    notes/turn-stats.py [--verbose] [--since YYYYMMDD]     # the same report as `metro stats`

Kept so the invocation the README's recipes name still runs; the logic is the package's. Read-only.
"""

import sys

from metro.stats import summary

if __name__ == "__main__":
    since = sys.argv[sys.argv.index("--since") + 1] if "--since" in sys.argv else ""
    sys.stdout.write(summary(since, verbose="--verbose" in sys.argv))
