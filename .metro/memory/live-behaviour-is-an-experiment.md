---
name: live-behaviour-is-an-experiment
description: A claim about how something behaves live (reconnect, a daemon restart, a client's recovery) is tested before it is stated or used as a reason to say "don't"
metadata:
  type: feedback
---

A claim about live behaviour — "the client can't reconnect", "a restart kills it", "this will hang" —
is an experiment, not a reading of the code. Before stating it, and always before using it as the
reason to tell the user a step is impossible, run the smallest real test of it.

**Why:** on 2026-12-04 I told the user three times that metro's MCP client could not survive the
Telegram daemon's restart, so deploying from the Telegram bridge would silence the chat. It was
read off the code's shape (nothing named "reconnect", one exit stack) and never tested. When
finally tested (a second daemon on another port with a fake token, restarted under a live
`MCPManager`), the client answered three calls after the restart in about a second. The claim had
shaped the whole plan and nearly stopped the deploy. The same test also exposed a real bug (the
menu call holding the server's start) that reading alone had not shown.

**How to apply:** when a sentence of the form "X can't / will / won't" about runtime behaviour is
about to go in a reply, ask: was it run? If not — run it (a probe container, a script against the
real client, a timing) or say plainly "unverified, from the code". A difference between the probe
and the real setup (no proxy, a fake token) is often where the finding is. Record the result in the
learning log either way.

**Feasibility claims too** (2026-12-06): I offered the user a design option — the Telegram daemon
fetching the model list itself — without looking at what the daemon mounts (its state dir and the
Telegram secrets: no API key). A menu option's premise is checked before it is offered; the smallest
look at the real setup (a compose file's `volumes:`) decides it, and the user had picked the option
before I found out.

**And an experiment can pass for the wrong reason** (2026-12-07, the restart item): a scratch probe
typed into a restarting REPL and "showed" typed prompts reached the successor — it typed while the old
prompt was still up, in raw mode; typed a second later they arrived as an unsubmitted draft (cooked
turns Enter into a newline). Three rules from that turn: a passing probe's *timing* is checked against
the mechanism before it closes a question; the regression test is written against the **unchanged**
code first — it says whether a fix is needed at all (an inbox change built on a reading of the code
was disproved that way, before it shipped); and a loop of runs with long timeouts stops at its first
failure — eight runs at 70 s each were read only after the eighth.

**And the suite's world is smaller than the machine's** (2026-12-07, the viewer's sweep): three live
defects hid behind the fixtures' convenience — the pty child runs no hooks (a Stop hook of 0.28 s draws
a frame while the turn is still `running`), the fake fast model answers at once (the recap lands before
the first frame), and every scenario's transcript fits the screen (the viewer's offset is always 0). A
feature "tested live" on a fixture's world is not tested on the user's: when a path depends on timing,
hooks or a long session, the scenario must carry that timing, that hook, that length — or the claim
stays a reading. A sub-agent's "not found" in an inventory is the finding, not a gap in the inventory.

**A refusal's cause is read from the record, never explained from the guard's wording** (2026-12-07):
told twice that `push` "needs a confirmation typed in the terminal — a relayed message doesn't
count", I passed that on to the user as fact, twice; it was invented. The record (`notes/scratch`-
style scan of the session's tool results; `notes/tools/session_tail.py`) showed the same call
*asked* twice that day and answered from the chat, then *denied* twice: the refusal text `auto mode: …`
is built only in `PermissionPolicy.decide_async` — it is the classifier's verdict, and a classifier
deny ends the call with no ask. The user's "why can't you do that for push?" was the right question.
Read the refusal's text and the code path that produces it before saying who declined and why; count
the attempts from the record, not from memory (I said three; there were two).
