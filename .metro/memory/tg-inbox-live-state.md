---
name: tg-inbox-live-state
description: How to tell whether the REPL's Telegram inbox is really connected to the daemon (sockets on both sides — the log says nothing), why a probe must never poll with a synthetic session id, how to verify that a Telegram command reached the REPL and in what order (the session's records + the daemon log's UTC stamps), and where a swept button press routes (`sent.json`) — read before the router's TTLs; the shape of a dead chat default after a restart that followed a `/clear` (2026-12-18); and a plain message "not delivered" with two live sessions — the chat's default, a busy one holding it silently (2026-12-19)
metadata:
  type: feedback
---

After a daemon restart under a running REPL, the inbox's state is read from sockets, on both sides:

- host: `lsof -nP -iTCP:8765` — the REPL's sockets. A healthy inbox always has one `ESTABLISHED`
  (a long poll is always in flight); a lone `CLOSE_WAIT` means the connection is dead.
- container: `docker compose -f docker/telegram/compose.yaml exec -T telegram sh -c 'cat /proc/net/tcp'`
  — sockets to `:223D`; none with state `01` means nobody is connected.

None of the files or logs shows it: the daemon does not log polls, `offset.json` is written by *any*
idle poll (a probe's too), `sessions.json` only at shutdown or a `/sessions` tap.

**Never call the daemon's `poll_telegram` with a synthetic session id** ("probe-…"): it registers that
session as live in the user's chat, and since `Router.register` (2026-12-06) a live session takes a dead
chat default over. My probe of 2026-12-06 13:02 may have made a phantom session the chat's default for
its ten-minute TTL — the stale-`probe` trap the code already warns about (2026-12-03).

**Why:** on 2026-12-06 I made three wrong statements in one sitting about whether the inbox had
reconnected after a rebuild — each from inference (a quiet log, a file my own probe had written),
none from a look. The user was tapping dead buttons throughout.

**How to apply:** after any daemon restart, run the two checks before saying a word about the inbox,
and state what they show. `/mcp reload` reconnects only the turn's MCP client, never the inbox's own
connection; a fresh process (`/restart`) reconnects both.

**Did a Telegram command reach the REPL, and in what order?** (2026-12-07) Two records, never the
model's own view of the conversation: the session file (`notes/tools/session_tail.py marks` — turn
boundaries, each `compaction` / `turn_error` between them, the context of each turn's last step) and the
daemon's log for arrival and order (`docker compose -f docker/telegram/compose.yaml logs -t --since 1h`
— it logs every update; its stamps are UTC, local is +3). A `/command` that ran no turn leaves nothing
in the transcript, and after a compaction the model sees only what was kept — so "it is yours to send"
was said of a `/compact` that had already run: the user had sent it ten seconds before the message I
was answering. Read the session before saying a command was not sent.

**A tap answered "No metro instance took a button press" at once** (2026-12-08): read
`~/.metro/telegram/sent.json` — each keyboard's message id → the session key it was posted under — and
ask what polls under that key. A sweep 2 ms after the tap (`docker logs -t`) is `Router.orphaned` (routed
to a key nothing polls), not the 120 s expiry. The inbox is built once per process and a `/clear`,
`/new` or `/resume` swaps the runtime under it; until 2026-12-08 keyboards were posted under
`rt.session.id`, so after a `/clear` every button was dead while plain messages (the chat's default,
the old key) kept arriving. I first argued from the router's TTLs toward a heartbeat that never stopped
and said so on screen — the tables answer in one look.

**A Telegram instruction that repeats right after a restart is the same record, not a new one**
(2026-12-09; fixed the same evening, `6a0dbb4`: the REPL carries the last message it ran through the exec,
`RESTART_TG_RUN_ENV`, and the successor drops a re-handed record at or below it). Before doing a repeated
instruction a second time, count its arrivals in the daemon's log (`docker logs -t metro-telegram | rg -i
'<text>'`) against its turns in the session file (`turn_start` stamps; the ISO stamps are local, the
float `ts` is UTC): more turns than messages is the daemon re-handing it. The mechanism, from
`Router.take`: a take is acknowledged only by the same client's next *idle* poll; a message waiting under
a turn keeps the inbox on its heartbeat, and the exec cuts every other poll — so each successor (a new
client) gets the predecessor's last take again, run or not, and newer messages sit behind it. **The ten
deaf minutes after a restart were a second bug, found by experiment** (`8f8c976`): the daemon was being
rebuilt under the successor's *first handshake*, `Repl._connect_inbox` failed once and returned with "the
inbox retries in the background" — no loop, zero polls for the life of the process; the messages were
answered "no longer live" at the sweep, and the `/sessions` tap had no part in it (a later restart caught
the daemon up). The handshake retries now. **My accounts of this were wrong three times before the
experiment** — "dropped at the restart's few seconds", "the tap re-routed the chat", "the routing": the
router claims a chat's unrouted messages for a polling session in every case, and a message under the idle
park is taken within one pulse (`notes/scratch/route_probe.py`, `park_probe.py`, `handshake_probe.py`,
`task_probe.py`). **How to find the next one**: the daemon's log says *when* (arrivals, "unclaimed"), the
session's records say *whether metro was even turning* (a ten-minute gap in them: the inbox, not a turn);
then clear each candidate by a script against the real class before naming a cause. A restart executed by
code from before the fix still re-hands: reply in one line, change nothing.

**A daemon REBUILD under a running REPL can leave it deaf for good** (2026-12-09 night, `35c3f46`): the
replaced process's transport says nothing under an idle poll, the SDK's read waits out the call timeout
(minutes), and until then no socket to 8765 at all — `lsof -nP -iTCP:8765 -sTCP:ESTABLISHED` empty while
the REPL lives. The user sees `the inbox's poll failed — MCP server 'telegram' is not connected
(retrying in 60s)` only once the read finally fails, and that retry reused the dead client. A poll is
bounded now (`TelegramInbox._poll_call`), past it `MCPManager.mark_dead` and the stack reopens. **A
clean `docker stop` is not the silent case**: it closes the socket, the transport answers `Connection
closed` at once, and the old recovery fires (`notes/scratch/recover_live.py` recovered in half a second) —
so a probe that only stops the container proves nothing about a rebuild; the silent shape is the test's.
**Before rebuilding the daemon from a turn that then needs Telegram**, know the REPL's inbox goes deaf
until its poll's bound and the stack's reopening (measured 2026-12-18: about five minutes), a restart at once. **`pgrep -f 'python -m metro'`
from the Bash tool returns nothing even with the REPL alive** — read the process's own ancestry
(`ps -o ppid= -p $$` up the chain) before calling it dead. **The chat's `/` menu** is per chat
(`scope: chat`, the narrowest): the bot's commands plus the default session's `server_prompt` prompts,
pushed when they change (`Daemon.refresh_chat_menu`) — see it with `getMyCommands` for the chat, never
from the daemon's log alone.

**"its session is no longer live" 3 ms after a message arrives = the turn's heartbeat died silently**
(2026-12-09 23:50, the user's own test; `62ba64a`). Not the routing, not a rebuild, not the TTL arithmetic:
the *busy* heartbeat — a long poll with no bound — had lost its transport and never returned, so no beat
went out again; `Sessions.live()` aged the row past 600 s on the next sweep and answered the message as
routed-to-nobody. The signature: the daemon up for hours (not a rebuild), the message *routed* (the log's
"its session", never "routed to nobody"), the turn running the whole time, and `lsof` showing one
ESTABLISHED socket plus one half-closed (the dead call). The heartbeat is bounded now as the idle poll is,
and reopens the stack *inside* itself — the loop's `continue` would race its own dead-check at the top.
**The user's `/sessions` tap did nothing** here either: it looked like it because the next message happened
on a live beat. **A plain Telegram message under a turn now joins the turn** (`inject`, marked; never queued
as the next turn again — `/commands` still wait): when the user sends a test under a running turn, the proof
is the record carrying `The user sent this while you were working: [from telegram] …`, not the harness's own
mid-turn channel (which carries terminal-typed prompts and hides the bug). **And a message sent from the
harness while a turn runs is not the bot's**: say so to the user before testing through it.

**A rebuild's cost to a running REPL, measured (2026-12-18)**: `docker compose build` (the layers cached,
seconds), then `up -d` — the swap. Under a turn the REPL held **no socket to 8765 at +45 s or +65 s**, and
its client answered again by +5 min: the inbox's own recovery (the heartbeat's bound — the daemon's cap, 50 s,
plus the 15 s grace — then the stack dropped and reopened), with no restart and no reload. So neither "deaf
for good" nor "back at once": minutes. **The no-prompt check**, when the host's `lsof` would be a third ask: a
call through the session's own client that changes nothing in the chat — `answer_callback` with an id that was
never issued (`answerCallbackQuery … query ID is invalid`): any answer proves the client. A call refused by the
argument check proves nothing (six empty `edit_telegram` invokes did exactly that). The daemon's state dir does
not help: `sessions.json` is the chat defaults, `offset.json` the update offset — no beat is on disk.

**"its session is no longer live" ten minutes after a restart that followed a `/clear`** (2026-12-18 18:50;
the key is carried since, `RESTART_TG_SESSION_ENV`). Not a dead heartbeat, not a rebuild: the chat's *default*
was the predecessor's inbox key — a `/clear` leaves the inbox polling under the first session's id — and the
successor, a new process, polled under the resumed session's; `Router.register` never displaces a default the
TTL still counts live, so the chat's messages were routed to a key nothing polled until `Sessions.live()` aged it
out. The signature, readable without a socket: the daemon up for hours, the message *routed* (the log's "its
session"), the "unclaimed" line exactly `SESSION_TTL_S` (600 s) after the predecessor's `session_end` in the
session file, and a `session_end, reason: clear` earlier in that process's life. Without the `/clear` there is no
hole: the key is the resumed session's id and the successor refreshes the same row two seconds in. The daemon's
log has no heartbeats — a `menu:` line is the moment a default changed (the menu refreshes on the default's beat
alone); `docker logs -t` is UTC, as is the sandbox's `date`; a session record's `ts` and a session's id are
local (+3).

**`is not connected` once a minute, a lone `CLOSE_WAIT`, half an hour after a rebuild** (2026-12-18 19:55;
reopened again since: `TelegramInbox._cut`, `MCPManager.is_connected`). Not the silent death and not the dead
mark: the reopen had *failed* — it landed in the replacement daemon's start-up window, which listened three
seconds after its container started — and `_connect_all` clears the mark whether or not the server came back. The
loop looked for the mark alone: neither dead nor connected, never reopened. `lsof` said it in one line:
ESTABLISHED on the busy REPL, CLOSE_WAIT alone on the idle one. The row names the state: `MCP error … Connection
closed` is a dead transport (reopened at once); `MCP server 'telegram' is not connected` is a client that is
gone. After a rebuild wait for `listening` in the daemon's log (≈3 s after `Started`) before expecting a client
back — `--build` has that window by design — and say the restart at the turn's end to a REPL still on old code.

**A keyboard goes out and nothing comes back — the inbox's own connection** (2026-12-18 20:30–20:50; cause of
that night's silence not found: no row, no log line). The REPL posts with one MCP client and the inbox polls with
another (`MCPBus`, its own manager): a keyboard in the chat proves the first and nothing about the second. The
daemon's queue is the fact: `poll_telegram(session=<this session's key>, poll_seconds=1)` over the main client —
what it returns was not being taken (four taps, ten minutes). A sessionless poll is no listing: it claims unclaimed
updates. `docker logs` shows the taps arriving and never who took them. Since 20:50 the loop says a fault, an end and
a reconnect, and `/tg` prints the inbox's key, polling or stopped, and its last poll — read that first.

**A plain message "not delivered" while two of the user's sessions are live — the chat's default, not the inbox**
(2026-12-19 11:26; all 30 turns of the session terminal-typed, taps delivered within half a second, four plain
messages of the evening never reached it). A plain message goes to the chat's *default*: the first live session to register
after the daemon's start or after the old default died (`Router.register`; `~/.metro/telegram/sessions.json` is only
a *picked* default — here a 12-09 session). A busy default keeps every plain message in its own queue until its turn
ends — no sweep (it is live), no word in the chat; the other session, 7.5 h into one turn, had taken the default
during a sleep. **The idle inbox was fine** (`notes/scratch/probe_inbox_idle.py`: a real `MCPBus` + `TelegramInbox`
over the real transport takes a routed message in 0.11 s, a restart's shape included). **The facts, in order**:
`sent.json` (which key the bot's sends are recorded under — a *reply* routes to the sender whatever the default; a
pasted quote does not), `notes/scratch/probe_turn_origins.py <id>` (which turns were the chat's — run it on the *other*
session too: there the proof was, its `telegram` turns 36–37 at 12:18 and 12:25), and only then the inbox. `/sessions` in
the chat names the default (`(default)`) and moves it; since 2026-12-19 the daemon says in the chat when it parks a
message for a session in a turn, and a `/sessions` row marks the ones in a turn and counts what waits. **Never drain
another session's queue** (12:51, my error): `poll_telegram(session=<other>)` is a *take*, not a listing — no client
id, nothing kept pending. Asked to drop two obsolete messages, I polled from a half-hour-old log and took a new one
instead (`Go with 2+3 while waiting on core`, sent 12:35) for good: the queue holds what is there *now*. The
stranded messages are the user's — they resend after `/sessions`, or the turn ends. A poll under *this* session's
own key is safe only while `[]` is the expected answer; it drops what it returns.
