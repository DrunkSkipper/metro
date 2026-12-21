## Architecture review: the `/sessions` label fix — quick, data-ownership focus

**Target:** the system after a change — `TelegramInbox` names itself on every poll; the daemon takes the name
through `named()`; `send_telegram`/`send_file` routed through the same rule.
**Drivers (inferred from METRO.md):** operability (the chat's view of the instances is true), modifiability
(one rule in one place), compat (a daemon and its clients ship at different times).
**Confidence:** high — every edge below was read in the code and exercised by a test.

**Summary.** A session's name in the daemon's table is written by three tools (`send_telegram`, `send_file`,
`poll_telegram`) and read by `/sessions`. Until today the row was named by *whichever touched first*, so a
terminal session — whose first touch is a poll with no header — was listed as its raw id or `metro`. The fix
adds the name to the poll. The sweep's one real finding was in the fix itself: the three writers still held
three copies of the rule, and routing them through one `named()` made a poll's name look *chosen*, so a send's
real header could no longer replace it. The rule now lives in one place, with the row remembering which kind
of name it holds.

### The system as built

```
REPL (terminal)                      daemon (docker/telegram/server.py)
  TelegramInbox ──poll_telegram───►  poll_telegram ─┐
    name=_tg_name()                  send_telegram ─┼─► _touch ─► Sessions.beat ─► table[s] = {name, chosen, …}
  repl.py own sends ─send_telegram─► send_file ─────┘                                            │
  (decorate → header)                                                                           ▼
                                                                            /sessions ─► keyboard rows "name + marks"
```

- **Load-bearing decision: the daemon owns the row, and a row's name is "last touch wins."** That was
  implicit — no code said it; three writers each computed a name. Now explicit: `Sessions.beat(chosen=)`
  is the one writer, `named()` the one rule for an unheaded touch (`server.py:437`, `:505`).
- **Compat:** both directions hold. New client → old daemon: the extra `name` argument is ignored by the MCP
  schema's extra handling (the daemon's tools take `**`-free signatures but the SDK drops unknown keys —
  proven by the running image: an older inbox poling it before the rebuild raised nothing). Old client → new
  daemon: no `name` → `named(…, session)` → the raw id, as before; repaired at the next beat from a newer client.
- **Drift from the docs:** METRO.md says "the first line of every message is the instance's name" — true for
  sends; a poll never was a message. Nothing stale.

### Findings

#### Medium
- **A1 Three writers, three rules (fixed in this change)** (`data-ownership`; origin accidental; confidence
  high) — before: `send_telegram` wrote `(header or "metro").strip()` unconditionally, `send_file` kept a
  known name, `poll_telegram` wrote the raw id. Routing all three through `named()` then broke the opposite
  case (a poll's offered name became un-replaceable by a send's chosen header). Fix: the row carries
  `chosen`; `named()` only ever fills an unchosen row. Cost S — done.

#### Low
- **A2 `"metro"` as a sentinel** (`contract`; deliberate; confidence high) — `named()` treats the literal
  `"metro"` as "a fallback", so an instance that genuinely names itself `metro` can be renamed by a poll.
  No such instance exists (the REPL's names are `<dir> · <session>`); a dedicated `chosen` flag already
  distinguishes the cases, so the literal could go. Leave until it bites.
- **A3 Tests reach into `sessions.table[..]["name"]`** (`testability`; deliberate) — the contract is read
  through the daemon's state, not the `/sessions` text. Acceptable: the keyboard row is a one-line template
  over the same field, and a text-level test would pin the formatting too.

### Scenarios
- *Add a field to the row* → `beat()` and the readers → holds, one constructor.
- *An old client after a daemon upgrade* → the raw id for one beat, repaired when a new client beats → holds.
- *A restart's successor (new session id) polls under the carried key* → `key = carry.tg_session or id`,
  the name is `_tg_name()` of the *current* dir → holds; the row is named for where it is, not where it was.
- *Two REPLs in one directory* → both `<dir> · <session>`, the session half tells them apart → holds.

### Preserve
- **The daemon as the one owner of the session table** — every reader (`/sessions`, the router's defaults,
  the queue notice) is in the same process; moving state to the clients would break the chat's single view.

### Recommendations
1. **Now:** nothing further — the sweep's finding is fixed and tested.
2. **Next:** drop the `"metro"` sentinel from `named()` once a `chosen` flag has been in the image for a
   week (A2).
3. **Leave:** the table-level tests (A3).

### Coverage & limits
Views: data & contracts, boundaries, runtime (the poll's `busy` path), tests. Not walked: the Telegram
front-end's own `bus.name` path (it sends, never polls — out of the change). One rebuild verified live.

**Verdict:** the change is sound and one rule now; its own first cut had a real bug, caught by the sweep's
own test, and is fixed.

```json
{"target": "Telegram /sessions label fix", "depth": "quick",
 "drivers": ["operability", "modifiability", "compat"],
 "findings": [
  {"id": "A1", "title": "Three writers, three rules for a row's name", "category": "data-ownership",
   "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["docker/telegram/server.py:1005", "docker/telegram/server.py:1017", "docker/telegram/server.py:1053"],
   "scenario": "a send with no header renames a poll-named row back to metro; a send's chosen header cannot replace a poll's offered name",
   "fix": "Sessions.beat(chosen=) is the one writer; named() fills an unchosen row only", "cost": "S"},
  {"id": "A2", "title": "\"metro\" as a sentinel for a fallback", "category": "contract",
   "severity": "low", "origin": "deliberate", "confidence": "high",
   "evidence": ["docker/telegram/server.py:508"], "scenario": "an instance genuinely named metro can be renamed by a poll",
   "fix": "drop the literal once chosen= has shipped a week", "cost": "S"},
  {"id": "A3", "title": "Tests read the daemon's table, not the /sessions text", "category": "testability",
   "severity": "low", "origin": "deliberate", "confidence": "high",
   "evidence": ["tests/test_telegram_daemon.py:965"], "scenario": "a formatting change to the row passes the tests",
   "fix": "none needed", "cost": "S"}],
 "preserve": ["the daemon as the one owner of the session table"],
 "verdict": "sound; the sweep's finding is fixed and tested"}
```
