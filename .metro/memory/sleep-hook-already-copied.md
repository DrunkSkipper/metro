---
name: sleep-hook-already-copied
description: metro's sleep-prevention hook (caffeinate) is already in ~/.metro/settings.json and runs; a closed lid on battery sleeps anyway (Clamshell Sleep) — check `pmset -g log` before blaming a hang on a timeout
metadata:
  type: reference
---

The sleep hook is Claude Code's twin and already wired for metro: `~/.metro/settings.json` → `SessionStart` → `~/.metro/hooks/claude-caffeinate.sh` (byte-identical to `~/.claude/hooks/claude-caffeinate.sh`; copied 2026-12-02). It runs `caffeinate -w <metro pid>`; check with `pgrep -fl caffeinate` and `pmset -g` (`sleep prevented by caffeinate`).

**Why:** on 2026-12-05 the user asked to copy "the hook which prevents the MacBook from going to sleep while metro is active" after a turn died overnight. The hook was there and running; the sleep was *Clamshell Sleep* — the lid closed on battery — which no user-level assertion prevents (`caffeinate -s` only acts on AC power, and lid-close sleeps regardless). The only lever is `sudo pmset -a disablesleep 1` (global, sticky, the user's call — never set it myself).

**How to apply:** when a turn "hung" or "timed out" with no visible cause, run `pmset -g log | rg "Sleep  |Wake  |DarkWake"` against the session's timestamps first. Do not propose copying the hook again. The one Claude hook not copied to metro is `Stop → ~/.claude/hooks/send-to-telegram.sh` (a typed turn's report to the chat) — offered, not installed.
