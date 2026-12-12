---
name: hung-test-print-task-chains
description: When a test hangs or times out under pytest and the traceback does not say where — print every task's awaited-coroutine chain and the live objects' state from a timer thread, instead of reading the traceback's shape or guessing
metadata:
  type: feedback
---

A hung or timing-out async test is located by a probe plugin run beside it, not by reasoning from an
abbreviated traceback: `PYTHONPATH=notes/tools uv run python -m pytest <file> -k <name> -n 0 -p
qprobe_plugin -s`, where the plugin (`notes/tools/qprobe_plugin.py`, tracked: a starting point to rewrite per case)
starts `threading.Timer`s that find the live objects with `gc.get_objects()`, print their state, and for
each `asyncio.all_tasks(loop)` task walk `task.get_coro()` down `cr_await`, printing
`co_name:f_lineno` per coroutine — the exact awaited line of every task.

**Why:** 2026-12-07, stage 5 of the Question tool: two new tests timed out and one abbreviated traceback
was read three ways (the actor, the first prompt, the prompt loop) before a line number was checked; a
scratch probe piped through `tail` printed nothing for two whole timeouts because it never ended; about
twelve steps went to guesses. The plugin's first run printed `run:1779 > _prompt:3987` and the turn
already finished — a harness race, not the product. `task.get_stack()` is not enough: a suspended task
shows its outer frame alone.

**How to apply:** on the second unreadable failure of the same test, go to the plugin. Read a traceback
by its line numbers against the file as it is now. Run a probe unbuffered and unpiped, and make it end
on its own (`asyncio.wait_for` around the call, `os._exit(0)` after the last print). A scripted `Prompt`
stub in a REPL test must not wait for `self._telegram_taken` alone: the loop may run the taken message
before the prompt is first called — wait on the turn's result or on a poll count.

Two more from 2026-12-09 (two 7-minute hangs in one turn): **the probe needs `-s`** — pytest captures a
thread's stderr otherwise and the output file stays empty — and its output goes to a file that is then
`Read` (a probe piped through `rg` prints nothing: ripgrep block-buffers into a pipe). **Before the
plugin, one cheap check**: is the driver's method `async`? An un-awaited `d.answer("y")` is a coroutine
nobody runs, and the test hangs in `wait_idle` with the turn waiting on the ask. **And when the chain
says the product waits on something the test sent**: run the same flow in a scratch script with the state
printed after each step — it cleared the fix and indicted the test in one run.
