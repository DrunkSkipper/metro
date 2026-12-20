# What a good harness still lacks — the 12-14 list re-checked, and eight the lists never asked (2026-12-18)

**Purpose:** the user's "what else should a good harness have?" — the fifth reading (12-08 the sessions' failures,
12-10 the overview, 12-12/14 the list item by item and ten more). This one starts from that list, says what the tree
holds tonight, and asks what the earlier readings did not: *what in the model's own output and the session's own
state does the harness never check?* Two of the eight new items are the user's corrections of the last week,
measured on the records; a third was proposed and dropped as minor (N1). **For metro's own use:** the order is the
designing it, and take its number again before leaning on it.
**Read:** the 12-14 list (`harness-gaps-2026-12-12.md`), METRO.md, each item's code.
**Measured:** `notes/tools/harness_gaps_1218.py` and `notes/tools/harness_gaps.py` on 2026-12-18 — 50 real sessions
(431 turns, 13,568 steps), 67 residue files apart.
**Confidence:** a "still missing" is a search that found nothing at `0d44b49`, so a feature spelled another way
would be missed. Lines drift: the file is the anchor.
**Changed in the tree:** N2 and N3 were built the same evening, on the user's "go by their order" — each item's
paragraph and §1 say so.

## 1. What became of the 12-14 list

- Built on 12-14: **H1** (the JSON mode, both halves), **H2** (schedules), **H8**, **H9**, **H13**, **H14**, **H26**
  (`/diff`) — and the queue picker. The one commit since (12-18, the inbox's recovery) touched none of the rest.
- **Twenty-eight stand** (§3). Three statuses are corrected tonight. **H3** is smaller than listed: a history search
  is prompt_toolkit's own Ctrl-R (untested in a pty under vim keys) and multi-line input is bound (Ctrl-J, Esc+Enter
  under emacs); `@file`, a pasted block, path completion, a picture in and `#` remain. **H4** is half built —
  `send_file` came with `/diff`. **H11** lost its lever: 478 asks all time, none denied, none since 12-13.
- **Built on 12-18, the same evening, on the user's "then go by their order": N2 and N3** (group 2 of §5), with
  N1 dropped by the user as minor.

## 2. New since the lists — N1–N15

S is an hour or two, M a day or two.

**N1. The reply's language is never checked — dropped by the user (2026-12-18: "minor, not really a problem").** The
measurement stands (one session, 130 Russian blocks, 70 after the fifth ask) and the rule stays in METRO.md alone;
this line is kept so the next reading does not propose it again off the same blocks.

**N2. The prompt's date never moves.** `prompts.py:316` composes `Date:` once per session. **16 of 51 real
sessions span more than one calendar day; 107 of 431 turns (25 %) started on a day other than their session's
first** — each with a wrong date, and seven README rows, four log headings, a review and four memory notes were
misdated before it was noticed. S: at `run_turn`, when the day differs from the session's first, one line under the
prompt, in `HOOK_CONTEXT_NOTE`'s place (the system prompt stays frozen): `today is 2026-12-18; the prompt's Date:
is 2026-12-12`. **Built the same evening** as `prompts.date_note` (`DATE_NOTE`), under the prompt in
`loop.run_turn`, split by `text.split_hook_note` as a hook's context is.

**N3. Nothing says whether the tree was checked after the last edit.** The `check` record has four fields
(`loop.py:1263`: turn, tool_use_id, ok, duration_ms) and no order against the edits. **223 turns edited a file, 110
ran a check at all; of the 159 that edited `src/` or `tests/`, 79 had a check run and pass after the last edit — 80
ended with it unchecked** (a later turn may; a cancelled one never will). S: one closing row from records the
harness already holds — `✓ check after the last edit` / `⚠ last edit unchecked` — under the usage line, in the
recap's count row, on the chat's last message; and a column in `metro stats`. **Built the same evening** as
`recap.unchecked_edit` and the row `UNCHECKED` — a warning only, never a `✓` (the 12-05 rule), and only where the
project declares a check; `metro stats` says `edits unchecked: 55 of 68` on the shipped rule, in sessions that name
a check.

**N4. Three edit failures with a lever** (462 of 4,880 Update/Write calls, 9 %; `_locate` is an exact `str.count`,
`tools/files.py:358`). **Re-measured by its own experiment, 2026-12-18 evening** (`notes/tools/edit_anchor_experiment.py`:
191 near-misses in 51 real sessions, 172 with an excerpt) — and **the premise below was wrong**: "91 modulo whitespace"
counted first lines alone.
- *A near line shown.* The anchor's first line is in the file for **106 of 172**, under every reading of "equal" (never
  inner whitespace, never a tab), and its indentation is *identical* in 89 (off by 4 in 17). A **later** line is what
  differs: 43 diverge within the three lines an excerpt could show, and in the 26 replays the transcript allows a
  long anchor's tail (`23 of 31` lines, `11 of 12`, `8 of 9`). A whitespace-tolerant match of the whole anchor would
  have caught **4 of those 26**: not built. **Built instead:** the refusal shows where the anchor stops matching
  (`tools/files.py:_nearest`) — the first line found, the excerpt centred on the first line after it that differs,
  the anchor's own quoted; the retry copies the right line without a Read (85 of 103 retries succeeded before).
- *Not read first — 123* (79 / 44: four a day since 12-07). The refusal (`:428`) could carry what a Read would: the
  model retries in the next step instead of Read, then retry. **Measured, not built (2026-12-19):** over the 70
  refusals the sessions hold, 63 recover in two steps (a Read, then the edit — ok); the 30 "Update next" are
  multi-edit batches, a sibling file's edit in the same step, not a retry of the refused one. And the refusal that
  *does* carry content (`modified since it was read`, `_since_read`) recovers no better: 15 Update-next against the
  not-read one's 28, the same shape. A refusal's content does not shorten the recovery; the line as it stands —
  "read it with Read first" — is the whole lever. **Re-counted 2026-12-20, tool results only:** 50 refusals in 36
  steps over 10 days (3.6 a day), most a single file; the earlier "123" and a first "48 in-process" both counted
  the model's *thinking* quoting the phrase, and a probe matching relative against absolute paths. The seed is
  sound (a resume re-registers 40+ files a session); the refusals left are a file changed under its read —
  `_since_read`'s ground, refused rightly. Nothing to build.
- *Modified since it was read — 71* (49 / 17; 10 whitespace-only, a formatter): small since the "format last" rule.
  Nothing to build.

**N5. Partial revert.** `/rewind` is the whole turn (`repl.py:4189`: `rewind_last()` restores every path the turn
changed); `/diff` shows it whole; `notes/tools/revert_hunks.py` is a kept script — a second use earned. S–M: a
picker over the turn's changed paths and hunks (the `/queue` picker's shape), keep or revert each.
**Built as paths (2026-12-19, the user's choice):** `/rewind <path>…` puts the named paths back alone, the rest
kept — the guard on them alone, a `rewind` record per path, the pair spent when the tree holds nothing of the
turn; bare over several, the picker (x one, a all, esc keeps all; a pty scenario). The hunk picker stays unbuilt:
`git apply` of a filtered patch and a conflict path — a weekend, for a case the path form may already cover;
re-open it from the record when a day shows a turn whose one file wanted *half* of it back.

**N6. A second write root for a session.** The roots are fixed at build (`app.py:378`); `[tools] write_roots` is
config alone. A session that must edit two repositories — a wrap pin in one, the meson pin in the other — cannot,
short of a config edit and a reload. S: `/add-dir <path>`. The user's to change: it shapes the guards.

**N7. A turn's timeline.** `turn_end` has no duration, `records.Step` no time; `metro stats --verbose` lists a
turn's counts alone. Over the real sessions the model took 49.4 h and tools, asks and questions 37.5 h — but not
per turn. S: `metro sessions <id> --timeline`, each step's model seconds and tool seconds: where a 24-minute turn went.
**Built (2026-12-19):** `records.timeline(turn)` — the model's seconds, the tools' as the *union* of the calls'
spans, the rest as wait; `metro sessions <id> --timeline [N]`, a bar of the three and the slowest calls. On the
real 130-minute turn: 26 model, 79 tools (two reviews, three sbx polls), 25 wait. **Found on the way:** the
transcript's two clocks (`Message.ts` a UTC float, every other `ts` a naive local ISO) — `metro stats`' spans
were off by the writer's zone off the writer's machine; `writer_zone` measures it off the file now.

**N8. Diagnostics through an LSP.** H15's measurement closed lint-on-edit for *this* tree (3 of 298 checks); the
lever is a tree whose check is long. clangd on a C/C++ tree gives an unused include or a typo in milliseconds,
without a build. M: after C0 — no check has run in pt-ngfw through metro yet.

**N9. A denial carries no reason.** A "no" is a fixed text (`loop.py:1147` → `:1163`: `Permission denied:
Permission denied by user`); a prompt typed during the turn rides the next results as a separate injection. S: `n`
followed by the user's line, as the result's text. Leverage low tonight: 478 asks, none denied.
**Built (2026-12-19):** `PermissionRequest.denied_why`, set by the front-end before it resolves False, rides the
result (`Permission denied: by the user: <words>`; the bare text as ever). Three front-ends: the REPL's `n` opens a
reason line (Enter with it, Esc without — the Question's typed-answer keys on the same buffer); the one-shot's
`n <words>`; the chat's typed reply to the ask's message. The pty scenario caught two traps a scripted test could
not: a typed `y` in a reason allowed the call (the answer keys are dead while the line is open), a typed `n`
closed it bare (no `n`-again binding: a reason may start with n).

**N10. A waiting prompt is neither listed nor editable before it runs** (the user, the same evening: "prompts
queued, but not sent should be available to edit inside prompt history"). Three places a prompt waits, none of
them visible: a slash command typed under a turn, in the REPL's queue — `/queue` edits those alone
(`Repl._cmd_queue`); a Telegram message taken under a turn, in `Repl._telegram_taken`, seen nowhere until it
runs as the next turn; one not yet taken, on the daemon — where an edit of it in the chat arrives as a *second*
message (`Daemon.shape` reads `edited_message` as a message and nothing dedups by id), so the model gets both
texts. S–M: the daemon replaces a queued record when its message is edited, and says so; the REPL lists every
waiting prompt in `/queue`, and the history offers one — recalled, edited, resubmitted in its place.
**Built (2026-12-19), shape A (the user's pick: one list):** `_queue_items` is three kinds — `in`, `q`, `tg` — and
the five queue commands act on all of them in place; the picker grows when a prompt arrives while it is open.
The daemon: `shape` marks an `edited_message`, `Router.replace_queued` swaps a queued record's words (✏️),
`Router.taken` remembers who took a message and an edit of it is sent on to that instance (taken under a turn
by its heartbeat: `under_a_turn`), which replaces it in `_telegram_taken` or says it ran. The history's recall
is not built: the picker is the edit.

**N11. The question box renders its context as the model's markdown — built** (the user, 20:37 and again "still
question box with raw text": "text inside question box is not markdown rendered - raw symbols"). `widgets.context_rows`
through the transcript's one renderer (`markdown_lines`): bold, inline code on its ground, list markers, blank
rows left out. The one-shot's printed menu (`make_terminal_question`) is still the plain text; the CHANGELOG's row.

**N12. Search in the viewer highlights and colours its matches** (the user, 20:38: "search in repl/transcript should
use highlight + color"). Ctrl-O's `/` is prompt_toolkit's incremental search: no match is marked. S–M: a search
state on the window — the current match in `accent`, the others dim-lit — kept off the memo key's hot path.
**Built (2026-12-19) — and the diagnosis was wrong.** The paint existed since 12-06 (`viewer_style`'s `search` /
`incsearch`: the ground colour as ink on the accent's ground); measured in a pty, every kept match was painted, the
thinking's white rows included. The user's exact words settled it: "for grey text highlight is correct, for white
thought text — only text is colored" — `n` lands the cursor on each match in turn, and the *current* one was
`noinherit bold reverse`: cyan text on the dark row, no block. One word: `reverse` → `underline`. The current match is
the same block, bold and underlined; `run_search_paint` reads the cells.
- **A lesson**: "no highlight" was true of one cell in four — the one the user was looking at. Measure the cell
  under the cursor first.

**N13. A tool call's result a few shades darker than the model's text — built** (the user, 20:52: "tool call results should
use color a few shades darker than model response"). The theme role `result`, both renderers; the CHANGELOG's row.

**N14. A command queued under a turn said nothing — built** (the user, ~21:10: "commands, starting with ! are silently
queued with no repl line, if current turn is doing something with bash"). Enter cleared the line; the toolbar's
count was the only word — a recorded decision, two tests and a pty scenario pinning the silence. Now a dim
`(queued #n: … — waits for the turn)` row at once (`Repl._enqueue`); the echo still only when the command runs.

**N15. A home-brewed web fetch — a tool of metro's own, no MCP** (the user, 2026-12-19 02:20: "add homebrew web fetch
to it"). Today the web is three foreigners: an MCP `webReader`/`web_search_prime` server when one is
configured, and Z.ai's server-side `web_fetch`/`web_search` — whose step's usage carries the tool's own reads
(1.76M tokens billed under a 346k prompt, the ngfw day) and whose result nothing in metro bounds. A `Fetch` tool
(`tools/fetch.py`, `is_read_only`): `GET` a URL, the HTML → markdown (a reader of metro's own: the article, the
code blocks kept), the result cut at `Bash`'s 10k with a hint toward a range; a robots/SSRF rule — private
ranges refused; declared secrets redacted as every result is. It runs where `Bash` does (the sandbox is
`--network none`: a host call, the daemon's relay, or a networked sandbox — a design choice to take first).
Then the classifier's prompt names it (a fetch is a read), and the endpoint's own tools can be switched off per
provider. S–M. Evidence: no `Fetch` in `tools/`, no URL tool in the registry; `web_fetch` is the endpoint's
alone (`config.py:222`). **Built the same night** ("go", 03:00): `tools/fetch.py` + `tools/html.py`, on the host as a
read (`is_read_only`: never the classifier's, allowed in plan and read-only modes), 13 tests over a mock transport.

**N16. Permission allow rules that are regexes — `allow_bash_re`** (the user, 2026-12-19 03:10: "add to new features -
permits that allow regexes - like clab/ssh calls"). An allow rule for a shell command is a prefix today (`allow_bash`,
`permissions.allow_bash`; `_prefix_match`, `permissions.py:174`): `ssh sbx` allows every `ssh sbx …` and nothing can say
"any `sbx` call whose inner command is a read", "a `clab deploy|inspect` of any lab, never a `destroy`", or "an
`rsync` into `sbx:vfedyaev/<anything>`" — so those calls go to the classifier every time (2 s a verdict, its asks
the user's). Design: a third list beside `allow_bash`/`deny_bash`, `allow_bash_re: ["^ssh ([-\\w]+ )?sbx (grep|cat|ls|rg) .*",
"^clab (deploy|inspect) .*", "^rsync .* sbx:vfedyaev/"]` — `re.fullmatch` **per shell segment**, as the prefix is judged
per segment (every segment still needs a rule of either kind), after the deny rules (a deny prefix on any segment
wins) and **only on a `simple` command** (`complexities`: no substitution, backticks, redirection, background job or
newline — the prefix rule's own guard): a regex may be broader in what it matches, never in what it is matched
against. A user's declaration in config.toml, never a session grant (`a` keeps granting prefixes); an invalid
regex is a `ConfigError` at load naming the rule; `/permissions` lists the compiled rules beside the prefixes. The
symmetric `deny_bash_re` in the same change. Why not the classifier's prompt: the user's rule of 2026-12-18 ("classify
the inner ssh command, ssh itself neutral") is what it already does — a static rule is for the calls the user
*knows* are reads, so they cost nothing and never ask. S. Evidence: `_decide_bash`, `permissions.py:455-482` —
`by_rule` a prefix per segment, `simple` gating the auto-allow, `session_allow_bash` the `a` grants.
Tests: a regex passes a simple command and asks a compound one; a deny prefix wins over a matching regex;
an invalid regex is refused at load; `a` grants a prefix, never a regex.

**Built (2026-12-19 04:30)** — `allow_bash_re` / `deny_bash_re` in `[permissions]`, compiled at the policy's
build, checked at load (`ConfigError` naming the table and the pattern); `_decide_bash`'s `by_rule` covers a
segment by a prefix or a regex, every segment still needing one, under `simple`; the deny twin on any segment
or substitution body, where the deny prefixes are. The user chose "config only": the defaults ship empty, the
three patterns went into `~/.metro/config.toml` by hand (outside metro's own write roots, as they should be).
**A finding on the way, the rule's own and not the regex's:** `deny_bash` is checked *after* the mode's allow —
in yolo a shell `sudo …` is allowed, and the static `sudo ` prefix refuses a local sudo in `ask`/`auto` only
(`decide`, `permissions.py:434`). Not changed here; recorded for its own decision.

**Not gaps — closed tonight by the numbers.** H11 (permission rules in a project): 478 asks, 0 denied, the last on
12-12 — auto mode and the sandbox answered it. A smaller context for speed: the median step is 6–7 s from under
100k to over 500k tokens (98 % cached); the p90 *falls* with size. Moving a timed-out foreground call to the
background: 42 kills all time, 21 of them `uv run` runs — a live count by date before anything is built.
`/compact [focus]`: built. A picture in the prompt from the terminal stays in H3.

## 3. The H list that stands (26 of 28 — H5 and H23 built)

| id | what | tonight's evidence |
|---|---|---|
| H3 | `@file`, a pasted block, path completion, a picture in, `#` | `completion.py:63` completes `/` commands alone; `repl.py:493` `_turn_images` is Telegram's |
| H4 | Telegram: a picture out, a document in, a voice note in | `send_file` is built (with `/diff`); the daemon fetches photos alone |
| H5 | a second provider adapter (OpenAI-compatible) | **built 2026-12-18**: `OpenAIProvider`, `ProviderConfig.wire`, the recorded ollama frames (`tests/fixtures/wire/openai/`) |
| H6 | `context_limit` per model | `ProviderConfig.context_limit = 200_000`; `ModelInfo` is id, name, created_at |
| H7 | a fallback model | six attempts, then the turn ends; nine turns lost all time |
| H10 | MCP sampling, elicitation, roots, OAuth | no capability declared (`mcp_client.py`) |
| H11 | permission rules where the work is | stands, no lever (§2) |
| H12 | sessions: titles, search by content, fork, retention, a picker for `/resume` | **the picker built 2026-12-20**: a bare `/resume` over this directory's 12 recent (`session_row`: the first prompt, the age, the turns); `/rename`, `--grep`, retention stand — 118 sessions, nobody has typed a name |
| H15 | diagnostics on an edit | measured, skipped; N8 is the other lever |
| H16 | Git: restore, revert, tag, blame, merge, rebase | twelve operations (`tools/git.py:41-44`). **Measured 2026-12-20: the lever was a ghost.** The shell's `git` outnumbered the tool's 17× — but 4,430 of the 6,601 were one turn, the 12-05 runaway the degenerate guard now ends. Without it: ~2,200 over twenty days, **one `git status` a turn** — the ordinary look-around. The residue that needs the tool: `stash` (pop 16, push 11, list 7) and `branch --show-current` (12), ~50 calls in twenty days — a small tail, when asked for |
| H17 | Read of a PDF | "looks like a binary file (not displayed)". **Measured 2026-12-20: one PDF touch in twenty days.** Closed until a day brings more |
| H18 | skill frontmatter: `allowed-tools`, `when_to_use`, `context` | parsed, used nowhere (`skills.py:105-119`). **Measured 2026-12-20:** the skills carry the three keys the loader reads; none failed to load in twenty days — until a skill needs more |
| H19 | plugins: install and update | the cache alone is read |
| H20 | CI on a push | written, untracked: the token has no `workflow` scope |
| H21 | the frozen build ships no `docker/` | `metro.spec:18-24`; `sandbox.py:51-53` finds the Dockerfile at the checkout's path |
| H22 | a stale sandbox venv says so | no stamp beside the venv (`sandbox.py:215-286`) |
| H23 | the daemon's refused list names `/export` and `/doctor` | `docker/telegram/server.py:85` |
| H24 | the sound cues' pty scenario | the pty child is always silenced (`tests/pty_harness.py:105-108`) |
| H25 | `scroll = terminal`: rows for the endpoint's own tools | no branch in `Printer.handle` (`render.py`) |
| H27 | a status line of the user's own | **built 2026-12-20**: `[status] segments = [names]` over the table (`status.SEGMENTS`), the bar as it has been by default; the user's pick: "A named-segments list" |
| H28 | a desktop notification when a turn ends or asks | **built 2026-12-20**: `[sound] notify` — the cue's second sink, the mute's own lever (the user: "Plus controlled by the same lever as mute") |
| H29 | custom keybindings | `[keys]` names vi or emacs; the bindings are hard-coded (`repl.py:681`) |
| H30 | structured output for a headless run | no output schema in `provider/` |
| H31 | a spend cap: a session, a turn, a day | `max_turns` and `max_agent_turns` alone. **Built 2026-12-20, as a said line, off by default** — the user: "I only have rate limits, no pricing can be applied. Make this optional." Measured first: of 559 turns the median $0.73, p99 $24.97, max $40.85 — and every one of the twelve costliest ended `end_turn`, 150–270 steps of real work, no runaway left to stop (the guard ended that class 12-10); 85 % of it cache reads. A cap that ends would cut the productive turns, so `spend_warn_tokens` (input + cache reads, a rate limit's unit) says `⚠ this turn: 16M of context re-sent · 140 steps · next at 32M` at the threshold and each doubling. No hard cap |
| H32 | hooks at four more moments | none of `PreQuestion`, `TaskCompleted`, `ConfigChange`, `InstructionsLoaded` in `EVENTS`. **Measured 2026-12-20:** no hook in any settings file, no hook record in twenty days — unasked |
| H33 | sub-agents that write, in a worktree of their own | L: an architecture pass first |
| H34 | a remote tree: the tools over ssh | L: the same |
| H35 | a benchmark: recorded tasks against two prompts or efforts | M: H1, its base, is built now |

## 4. What the record says tonight

- 50 real sessions · 431 turns · 13,568 steps. **44 sessions (410 turns) in this checkout; 2 with turns (17) in
  pt-ngfw**, 12-11 → 12-14: "explain the current project", an architecture sweep of the zebra client — reading and
  GitLab calls, no host call, no build.
- A fresh request is **34.7k tokens** (this session's first step) against 84k on 12-12.
- 75 % of the steps ran above 200k and carried 89 % of the tokens; 52 % above 300k; 15 compactions; 157 resumes.
- **Time:** model 49.4 h · tools, asks and questions 37.5 h (gaps over ten minutes — sleep, a resume — left out).
- **Asks:** 478 all time, 0 denied, none since 12-13. The classifier in the sandbox era: Bash 949 allow · 19 ask · 4 deny.
- **Edits:** 4,880, 462 failed (9 %). **Bash:** 226 real errors of ~8,300 real calls (4,571 "errors" are the phantom
  calls of cut responses). **Turns that ended early:** nine provider, two degenerate.
- Reads outside the session's directory: 249 of 6,192, 177 under `~/.metro`; `deny_paths` still ships empty.

## 5. An order

0. **An OpenAI-compatible provider as a first-class citizen — built; the local Qwen measured as a shadow, not a
   switch** (the user, the same evening: "can we route auto classifier to some lightweight homebrew qwen model?" →
   "go with second endpoint, but first add openai provider as a first-level citizen. measure before actual classifier
   implementation" → on the recording's numbers: "for the time being, we should use auto classifire on remote point,
   duplicating the requests to local classifier, & use its results as learning data"). Built: `BaseProvider`,
   `OpenAIProvider`, `ProviderConfig.wire`, the recorded frames (`tests/fixtures/wire/openai/`), and the shadow
   (`auto_mode_shadow`: the remote decides, the local judges the same calls after, `shadow_verdict` records and
   `~/.metro/shadow/<session>.jsonl` samples). The switch (`auto_mode_provider`) is **not** built: qwen3:4b takes
   ~40 s a verdict against glm flash's ~2, and ollama says `stop` on a cut stream — the shadow gathers the data
   until a faster model or a trained one earns it. The measurement's tally: the log of 2026-12-19.
   **Done since (2026-12-19):** the shadow answers in JSON with no thinking (`auto_mode_shadow_json`:
   qwen3:4b at 0.7–1.3 s a verdict) and is on in `~/.metro/config.toml`; samples gather from the first session
   in `auto`. The switch itself still waits on the data. **Next, the user's (02:20): N15, a home-brewed web
   fetch.**
1. ~~C0 — a build day in pt-ngfw or FRR: the 17 turns so far only read. Its record re-ranks H15/N8, H34, the sandbox
   image and the host calls.~~ **Dropped by the user (2026-12-20, "drop c0").** The Mac's tree has no build of its own
   (its `compile_commands.json` is sbx's, rsynced back by accident; sbx's is a month stale), so the day would
   need a check that syncs and builds remotely — a decision about the tree, not a harness item. H15/N8, H34 and
   the sandbox image stay ranked as they are, on the record as it is.
2. N2 and N3 — two rows from state the harness already holds; an evening together.
3. N4 is settled as far as its record supports (its experiment and the refusal, §2); next H3's remainder (`@file`, a
   pasted block, a picture in); H12 (a session picker, `--grep`,
   retention); N10 (the user's, the same evening: a waiting prompt, listed and editable from the history).
4. H6 and H7 — an hour or two each.
5. H28 and H27 — a notification, a status line of the user's own.
6. N5–N7, N9 and the rest of §3 as they are asked for; H5, H30, H33, H34, H35 after an architecture pass.

**This is the order the user chose** (2026-12-18, "then go by their order", with N1 dropped): built down it, a group
at a time: group 2 (N2, N3) is built, the next is group 3. Medium and large ones get the architecture pass first (the user's rule).

## 6. How the numbers were taken

- `PYTHONPATH=src .venv/bin/python notes/tools/harness_gaps_1218.py` — in the sandbox: the sessions are mounted read-only.
  Every number in §2 and §4 but the ones below.
- `notes/tools/harness_gaps.py` — the all-time totals, the classifier, the reads, the turn errors.
- Each "still missing": two read-only sub-agents' searches of `src/`, `docker/`, `metro.spec` and `tests/`; every
  line quoted above was re-read before this file was written.
- A check "after the last edit": by the command (`tools/bash.py:33`'s pattern) or the `check` record, within the
  turn, passed. An old record's `ts` is epoch seconds, a new one ISO — both are parsed.
- A Russian block: an assistant text block of 30+ Cyrillic letters; the count is `notes/tools/cyrillic_in_session.py`'s
  subject, taken here over all real sessions.

## JSON

```json
{
  "date": "2026-12-18",
  "measured_with": ["notes/tools/harness_gaps_1218.py", "notes/tools/harness_gaps.py"],
  "built_by_this_document": ["N2", "N3"],
  "items": [
    {"id": "N1", "status": "dropped 2026-12-18 by the user: minor, not a problem", "title": "The reply's language is never checked", "tier": "-", "size": "-", "evidence": "130 Russian blocks in one session, no Russian prompt, 70 after the fifth ask for English", "note": "not to be proposed again"},
    {"id": "N2", "status": "built 2026-12-18", "title": "The prompt's date never moves", "tier": "done", "size": "S", "evidence": "107 of 431 turns started on a day other than their session's first", "touches": ["prompts.py", "loop.py"]},
    {"id": "N3", "status": "built 2026-12-18", "title": "Nothing says whether the tree was checked after the last edit", "tier": "done", "size": "S", "evidence": "80 of 159 code-editing turns ended with the last edit unchecked", "touches": ["loop.py", "recap.py", "stats.py", "status.py"]},
    {"id": "N4", "status": "measured 2026-12-18 evening: the refusal built, the whitespace match not (4 of 26)", "title": "Three edit failures with a lever: the near-line miss, the not-read refusal, the stale read", "tier": "experiment", "size": "S-M", "evidence": "462 of 4,880 edits failed; of 172 near-misses the first line is in the file for 106 and a later line differs (43 within reach, a long anchor's tail in the replay); 123 not read first", "touches": ["tools/files.py"]},
    {"id": "N5", "status": "built as paths 2026-12-19: /rewind <path>…, a rewind record per path, a picker (pty-proven); the hunk picker not built", "title": "Partial revert of a turn", "tier": "done (paths)", "size": "S", "touches": ["loop.py", "rewind.py", "repl.py", "widgets.py"]},
    {"id": "N6", "status": "new 2026-12-18", "title": "A second write root for a session", "tier": "smaller", "size": "S", "evidence": "roots fixed at build, app.py:378", "touches": ["commands.py", "repl.py", "app.py"], "note": "the user's to change: it shapes the guards"},
    {"id": "N7", "status": "built 2026-12-19: records.timeline + metro sessions --timeline; the two clocks fixed by writer_zone", "title": "A turn's timeline: model and tool seconds a step", "tier": "done", "size": "S", "touches": ["records.py", "cli.py", "stats.py"]},
    {"id": "N8", "status": "built 2026-12-19: measured on sbx — one-shot --check (0.13–8.7 s) beat a live LSP session (12.8 s); the Diagnostics tool, a project's declared command through Bash", "title": "Diagnostics through an LSP", "tier": "done", "size": "S", "touches": ["config.py", "app.py", "tools/diagnostics.py"]},
    {"id": "N9", "status": "built 2026-12-19: denied_why on the request; the REPL's reason line, the one-shot's n <why>, the chat's typed reply", "title": "A denial carries no reason", "tier": "done", "size": "S", "touches": ["types.py", "loop.py", "repl.py", "render.py"]},
    {"id": "N10", "status": "built 2026-12-19 (one list: in/q/tg; an edit in the chat replaces its message where it waits)", "title": "A waiting prompt is neither listed nor editable before it runs", "tier": "done", "size": "S-M", "touches": ["repl.py", "docker/telegram/server.py"]},
    {"id": "N11", "status": "built 2026-12-18 21:45", "title": "The question box shows its context as raw markdown", "tier": "smaller", "size": "S", "touches": ["layout.py", "tools/question.py"]},
    {"id": "N12", "status": "built 2026-12-19: the current match was reverse (cyan text, no block) — now bold + underline on the same ground; the diagnosis in the entry above was wrong, the paint existed", "title": "Search in the viewer highlights and colours its matches", "tier": "done", "size": "S", "touches": ["transcript.py"]},
    {"id": "N13", "status": "built 2026-12-18 21:00", "title": "A tool call's result a few shades darker than the model's text", "tier": "smaller", "size": "S", "touches": ["theme.py", "render.py", "transcript.py"]},
    {"id": "N14", "status": "built 2026-12-18 21:45", "title": "A command queued under a turn said nothing: a dim row at Enter", "tier": "smaller", "size": "S", "touches": ["repl.py"]},
    {"id": "N15", "status": "built 2026-12-19: tools/fetch.py + tools/html.py, a read on the host, 13 tests", "title": "A home-brewed web fetch: a Fetch tool of metro's own, HTML to markdown, bounded", "tier": "done", "size": "S", "touches": ["tools/fetch.py", "tools/html.py", "app.py"]},
    {"id": "N16", "status": "built 2026-12-19 04:30: allow_bash_re / deny_bash_re, per segment, simple commands only; the user's patterns in their config", "title": "Permission allow rules that are regexes: allow_bash_re, per segment, simple commands only", "tier": "done", "size": "S", "touches": ["permissions.py", "config.py"]},
    {"id": "H3", "status": "stands, smaller", "title": "The prompt line: @file, a pasted block, path completion, a picture in, #", "tier": "smaller", "size": "S each", "touches": ["completion.py", "layout.py", "repl.py"]},
    {"id": "H4", "status": "stands, half built", "title": "Telegram out and in: a picture out, a document in, a voice note in", "tier": "smaller", "size": "S-M", "touches": ["telegram_api.py", "docker/telegram/server.py"]},
    {"id": "H5", "status": "built 2026-12-18: OpenAIProvider, ProviderConfig.wire, the recorded ollama frames", "title": "A second provider adapter (OpenAI-compatible)", "tier": "done", "size": "M", "touches": ["provider/"]},
    {"id": "H6", "status": "stands", "title": "context_limit per model", "tier": "smaller", "size": "S", "touches": ["config.py", "types.py", "repl.py"]},
    {"id": "H7", "status": "stands", "title": "A fallback model", "tier": "smaller", "size": "S", "touches": ["loop.py", "config.py"]},
    {"id": "H10", "status": "stands", "title": "MCP sampling, elicitation, roots, OAuth", "tier": "smaller", "size": "S-M each", "touches": ["mcp_client.py", "config.py"]},
    {"id": "H11", "status": "stands, no lever", "title": "Permission rules in a project", "tier": "-", "size": "S-M", "evidence": "0 asks since 12-13", "note": "the user's to change"},
    {"id": "H12", "status": "the picker built 2026-12-20 (a bare /resume over this directory's 12 recent); titles, search, fork, retention stand", "title": "Sessions: titles, search, fork, retention, a picker", "tier": "done (partly)", "size": "S each", "touches": ["session.py", "cli.py", "repl.py"]},
    {"id": "H15", "status": "measured, skipped", "title": "Diagnostics on an edit", "tier": "experiment", "size": "S-M", "touches": ["config.py", "tools/files.py"]},
    {"id": "H16", "status": "measured 2026-12-20, nothing to build: the 17× was the 12-05 runaway (4,430 of 6,601); without it one git status a turn — stash and branch --show-current a ~50-call tail, when asked", "title": "Git: restore, revert, tag, blame, merge, rebase", "tier": "closed", "size": "S each", "touches": ["tools/git.py"]},
    {"id": "H17", "status": "closed 2026-12-20: one PDF touch in twenty days", "title": "Read of a PDF", "tier": "closed", "size": "S", "touches": ["tools/files.py"]},
    {"id": "H18", "status": "measured 2026-12-20: the skills carry name/description/argument-hint, the three the loader reads; no skill failed to load in twenty days — until a skill needs more", "title": "Skill frontmatter: allowed-tools, when_to_use, context", "tier": "closed (unasked)", "size": "S-M", "touches": ["skills.py"]},
    {"id": "H19", "status": "stands", "title": "Plugins: install and update", "tier": "smaller", "size": "M", "touches": ["skills.py", "cli.py"]},
    {"id": "H20", "status": "stands", "title": "CI on a push", "tier": "project", "size": "S", "touches": [".github/workflows/check.yml"]},
    {"id": "H21", "status": "stands", "title": "The frozen build ships no sandbox Dockerfile", "tier": "project", "size": "S", "touches": ["metro.spec", "sandbox.py"]},
    {"id": "H22", "status": "stands", "title": "A stale sandbox venv says so", "tier": "project", "size": "S", "touches": ["sandbox.py"]},
    {"id": "H23", "status": "built 2026-12-19: /export and /doctor are off the refused list, /status routes to the session", "title": "The daemon's refused list names /export and /doctor", "tier": "done", "size": "S", "touches": ["docker/telegram/server.py"]},
    {"id": "H24", "status": "stands", "title": "The sound cues' pty scenario", "tier": "smaller", "size": "S", "touches": ["tests/test_pty.py", "tests/pty_harness.py"]},
    {"id": "H25", "status": "stands", "title": "scroll = terminal: rows for the endpoint's own tool calls", "tier": "smaller", "size": "S", "touches": ["render.py"]},
    {"id": "H27", "status": "built 2026-12-20: `[status] segments = [names]` over `status.SEGMENTS` — picks and orders, a typo a ConfigError naming the table", "title": "A status line of the user's own", "tier": "done", "size": "S", "touches": ["status.py", "config.py"]},
    {"id": "H28", "status": "built 2026-12-20: [sound] notify — true, or asks-only for the ask's cue alone; the mute's own lever", "title": "A desktop notification when a turn ends or asks", "tier": "done", "size": "S", "touches": ["sound.py", "repl.py"]},
    {"id": "H29", "status": "stands", "title": "Custom keybindings", "tier": "smaller", "size": "S", "touches": ["config.py", "layout.py", "repl.py"]},
    {"id": "H30", "status": "stands", "title": "Structured output for a headless run", "tier": "after an architecture pass", "size": "S-M", "touches": ["cli.py", "json_ui.py", "provider/"]},
    {"id": "H31", "status": "built 2026-12-20 as a said line, off by default: `spend_warn_tokens` (context re-sent, a rate limit's unit) — a SpendNotice at the threshold and each doubling; no hard cap (the twelve costliest turns were real work)", "title": "A spend cap: a session, a turn, a day", "tier": "done", "size": "S", "touches": ["config.py", "loop.py", "status.py"]},
    {"id": "H32", "status": "measured 2026-12-20: no hook configured in any settings file and no hook record in twenty days — four more moments for hooks nobody writes", "title": "Hooks at four more moments", "tier": "closed (unasked)", "size": "S each", "touches": ["hooks.py", "loop.py", "tools/tasks.py"]},
    {"id": "H33", "status": "stands", "title": "Sub-agents that write, in a worktree of their own", "tier": "after an architecture pass", "size": "L", "touches": ["tools/agent.py", "loop.py"]},
    {"id": "H34", "status": "stands", "title": "A remote tree: the tools over ssh", "tier": "after an architecture pass", "size": "L", "touches": ["tools/", "sandbox.py", "permissions.py"]},
    {"id": "H35", "status": "stands — and with no tasks to run: measured 2026-12-20, 67 distinct first prompts over 117 sessions, the repeats the test suites' own (write hello.txt x11, one, hi, go); one real pair (show phase 2 status: 6287 steps against 685 — a runaway, the degenerate guard's ground). Candidate tasks are recorded as real work repeats, before a pass is worth its cost", "title": "A benchmark: recorded tasks against two prompts or efforts", "tier": "after an architecture pass (and a corpus)", "size": "M", "touches": ["cli.py", "stats.py", "json_ui.py"]}
  ]
}
```
