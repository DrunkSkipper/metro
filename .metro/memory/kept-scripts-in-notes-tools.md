---
name: kept-scripts-in-notes-tools
description: The scripts worth keeping live tracked in notes/tools/ (not the gitignored notes/scratch/): session dumps, the loop-corpus analysis, the commit-splitting tools, the test-hang probe plugin — a memory may rely on one, so delete from scratch only after checking no memory names the path
metadata:
  type: reference
---

`notes/tools/` — tracked, beside `archmap.py` and `turn-stats.py` (2026-12-07, the user: "delete scratch
files, if not useful, if useful — memorize"). What is there and which memory relies on it:

- `session_tail.py [N|marks] [id-prefix]` — a session's last records or its turn boundaries (each
  `compaction` / `turn_error`, the context of each turn's last step). `tg-inbox-live-state.md`: did a
  Telegram command reach the REPL, and in what order.
- `dump_session.py <path-or-id-prefix> [--all] [--grep RE] [--width N]` — a compact transcript dump.
  `paraphrased-errors-find-the-real-row.md`.
- `loop_analysis.py`, `loop_analysis2.py` … `loop_analysis5.py` — over `~/.metro/sessions`: repetition
  in the assistant texts, the degenerate guard's corpus and false positives.
  `degenerate-guard-text-runaway.md`.
- `probe_model_list.py` — the Models API through metro's own config (the key resolved in-process,
  never named in a shell). `zai-models-endpoint.md`.
- `revert_hunks.py`, `stage.py`, `verify_index.sh` — splitting a tree into per-content commits;
  `verify_index.sh` still writes its export tree and logs into `notes/scratch/` (its outputs are
  throwaways). `splitting-commits-by-content.md`.
- `qprobe_plugin.py` — a pytest `-p` plugin printing every task's awaited-coroutine chain for a hung
  test; a starting point to rewrite per case. `hung-test-print-task-chains.md`.
- `docker_gate_probe.py` (on the host: `!host uv run python …`; `--record` logs each request line) — the
  sandbox's docker gate against the real daemon: what the read-only commands send (the allowlist's sample),
  every change refused at its first request, the raw socket unreachable, the wrapper's caps and its cost.
  Cited by `docker/sandbox/relay.py` and `tests/test_docker_relay.py`.
- `live_census.py` (`PYTHONPATH=src python notes/tools/live_census.py [YYYYMMDD] [--since ISO] [--watch…]`,
  sandboxed) — what has run live, from the sessions' records: turns by kind and origin, which tools each
  origin's turns called (turns and calls), the record kinds since a moment. README's "the tree as it
  stands" is written off it; run it before changing a "seen live" line.
- `client_failover.py` (sandboxed: `UV_NO_SYNC=1 PYTHONPATH=src uv run python notes/tools/client_failover.py`) —
  the client's failure paths in a real `metro` one-shot against a local endpoint that misbehaves: a retry, a
  `StreamInterrupted`, a `max_tokens` cut. No network, no key.
- `sandbox_settings_proof.py` (on the host) — `[sandbox] extra_volumes` and `packages` against the daemon, on
  a throwaway image (`metro-sandbox:proof`, removed after).
- `rate_limit_headers.py` (on the host) — the response headers of two small real requests through metro's own
  client and key path; the record of z.ai sending nothing of limits on a 200 (2026-12-10).

All self-contained: the Python ones import `metro` (run with `uv run python notes/tools/<name>.py`)
or nothing but the standard library; none reads a neighbour in scratch.

**`notes/scratch/` is for throwaways and is swept**: about 280 one-shot probes, captured logs and dumps
were deleted the same day. A scratch script that a number in the README or the code still cites gets
its *recipe* into `measurement-recipes.md`, and the citation reworded to name the measurement, not the
file (four code comments were). Before a sweep: `grep -rlF "notes/scratch/<file>"` over the memory,
the README, `METRO.md`, `src/` and `tests/` — a memory that names a path promises it to a future
session. `prompts.py`'s own-source rule names `notes/scratch/` as *the* place for throwaways; that
stays.
