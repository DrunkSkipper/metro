---
name: no-codegraph-for-metro
description: Do not use CodeGraph (MCP tools or CLI) in the metro project; explore with grep/rg and file reads instead
metadata:
  type: feedback
---

Do not use CodeGraph for the metro project (`~/work/ml/metro`) — neither the `mcp__codegraph__*`
tools nor the `codegraph` CLI. Go straight to grep/rg and targeted file reads.

**Why:** the user said so explicitly (2026-11-29) right after a CodeGraph query on metro returned
an empty index ("no usable results at all", even for the main entry point) — the global
CLAUDE.md preference for CodeGraph does not apply here.

**How to apply:** skip CodeGraph entirely in this repo; don't try to (re)index it either.
