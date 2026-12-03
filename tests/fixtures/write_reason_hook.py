"""A SessionEnd hook for the tests: reads Claude's JSON off stdin, appends `reason` to the path in argv[1]."""

import json
import sys

with open(sys.argv[1], "a") as fh:
    fh.write(json.load(sys.stdin)["reason"] + "\n")
