# Architecture review: tool weight — standard depth, focus: cost (2026-12-10)

**Target:** the path a tool takes from an MCP server's `tools/list` to the request's `tools`:
`mcp_client.py` → `app.py` → `tools/__init__.py` → `loop.py` → `provider/`.
**Purpose:** the user's "make an architecture sweep over tool weight, what can be done?" (2026-12-10).
**Depth:** standard — the map and its numbers are the orchestrator's; three finite traces were run by sub-agents
and every line they led to was re-read here.
**Drivers:** cost (tokens a step carries), correctness (a tool the model picks must run), cache stability,
modifiability.
**Constraints:** one developer; z.ai's Anthropic-compatible endpoint, its cache coverage unmeasured; records
additive; the system prompt frozen per session.
**Confidence:** high for the structure — every line cited below was read. The weights are measured live
(`notes/tools/tool_chars.py`). Not tested: how the model behaves under a collapsed schema (an experiment, below).

**Summary.** Every tool of every connected server rides every request, whole: 162 tools and 150,175 chars from four
servers, ≈45k tokens with metro's own — 58 % of this checkout's first request. Three quarters of it is input
schema, not description. Nothing in metro bounds the list, and the largest server carries a deferral of its own
that metro cannot use from a turn. What can be done, by saving per hour: a project-level switch (S), then deferred
schemas on a wire list that never changes (M, default off). The feature is worth ≈8 % of the tokens the record
carries — modest here, where three of the four servers are never called, and larger where they are used.

## The system as built

```
~/.metro/config.toml [mcp.servers.*] · ~/.metro/mcp.json · <cwd>/.mcp.json (a trusted directory)
        │  load_server_specs — [mcp] disabled drops a server by name (config.py:374, :567)
        ▼
MCPManager._connect_all (mcp_client.py:397-423)        one owner task holds every server's scope
        │  tools/list, paged → MCPTool (mcp_client.py:260-269): name, description, schema ($-keys stripped)
        ▼
Runtime._register_mcp (app.py:74-85) → ToolRegistry._tools (tools/__init__.py:242-276): a dict by name
        │  each request: loop.py:815 tools.specs() → to_sdk_tools (provider/anthropic_provider.py:110-112)
        ▼
request body (anthropic_provider.py:245-263): model · max_tokens · system · messages · tools (+ the endpoint's own)
```

- **Weighed live, this checkout:** gitlab 98 tools / 91,919 chars · wiki 35 / 33,650 · youtrack 23 / 20,973 ·
  telegram 6 / 3,633 — 162 tools, 150,175 chars, 927 a tool. metro's own 13: 13,830. Not weighed: codegraph's 4 and
  the web's two (≈7k, estimated).
- **Schema is 75 % of it** (112,875 chars); descriptions are 31,949. The heaviest: `create_merge_request_thread`
  5,785 (5,575 of schema), youtrack `search_issues` 4,045 (3,353 of description), `list_merge_requests` 3,526,
  `list_issues` 2,978.
- At ≈3.8 chars a token: ≈45k tokens of tools on a fresh request here, against a system prompt of ≈32k.
- Over the record: 97 of ≈24,000 calls reach an MCP tool (telegram 88, codegraph 9); GitLab, YouTrack and the wiki:
  none, in 43 sessions.

**Load-bearing decisions**

1. Every registered tool is on every request: `loop.py:815` passes `tools.specs()` to each attempt, and `specs()`
   has no view (`tools/__init__.py:268-270`).
2. Sorted by name — in two places (`tools/__init__.py:269-270`, `anthropic_provider.py:111-112`) — for the
   cached prefix.
3. The list changes by command alone: `/mcp reload` (`app.py:87-104`), `/trust` (`app.py:122`), `/clear`,
   `/worktree`, a resume (the servers as they are then, `app.py:372`).
4. Risk and trust are decided per call, from the wrapper's capabilities and its `mcp__<server>__` name
   (`permissions.py:354-382`); the loop looks the tool up by name on every step (`loop.py:884`); an unregistered
   name is an error to the model, never a run (`loop.py:915-917`).
5. A tool's object keeps its whole schema: `validate_args`, the classifier's `description[:300]`
   (`auto_mode.py:119-120`) and a sub-agent's registry (`tools/agent.py:267-275`, the parent's tools at spawn) read it.
6. Nothing records what a session offered, and metro has no prices for zai (`config.py:365`, `types.py:206-211`):
   a step's cost is $0, so only tokens can be counted.

**Drift from the docs:** none on this path. METRO.md's "tools are sorted by name everywhere" is both sorts. The
comment "tools render before system" (`anthropic_provider.py:111`) names the API's cache order; the JSON body puts
`tools` last, which is not the same thing.

## Findings

### High

- **W1 The whole list rides every step, and nothing bounds it** (config; deliberate, its reason gone — metro began
  with thirteen tools of its own; high). Evidence: the weights above; `loop.py:815`; `tools/__init__.py:268-270`.
  Mechanism: `load_server_specs` decides *which servers*, each server's `tools/list` decides *what it offers*, and
  metro sends all of it, always. Scenario: this checkout — 78k tokens before the first word, 58 % of them tools,
  for three servers that were never called in 43 sessions; in pt-ngfw, 98 GitLab tools would ride along for the
  dozen its skills use. Fix: the smallest move is a switch where the work is — a project's `mcp.disabled` and
  `/mcp off|on <server>` (S). The cause is removed by a budget on the wire's list: deferred schemas (M, W2).
- **W2 The weight is schema, not description** (data ownership; deliberate; high). 112,875 of 150,175 chars are
  input schemas. So a cap on descriptions — the obvious trim — would save a quarter at a loss of usage rules;
  collapsing schemas keeps every tool as findable as today. Scenario: `create_merge_request_thread` costs 5,575
  chars of `position` schema that matter only once the model has chosen it. Fix: a tool outside the budget goes
  with its name, its description and an empty schema; the full one reaches the model through the conversation when
  first needed (Recommendation 2). Cost M.

### Medium

- **W3 The largest server has a deferral of its own, and metro cannot use it from a turn** (contract; accidental;
  high). `discover_tools` reports: `core` 38 tools (default) and `pipelines` 58 active, 21 categories inactive
  (`merge_requests` 46, `issues` 24, …); a fresh connect lists 98. No env in the spec names the sets (its env is
  empty). metro lists a server's tools once per connect (`mcp_client.py:413-418`) and re-lists only on
  `/mcp reload` (`mcp_client.py:578-597`, `app.py:100-102`). Scenario: the model calls
  `discover_tools("merge_requests")`, the server activates 46 tools — and the model's next call to one of them is
  "unknown tool" until the user runs `/mcp reload` from the terminal. Fix: honor the protocol's
  `tools/list_changed` (re-list that server between steps, a row saying so), or at least say it in the result.
  Cost S–M.
- **W4 z.ai's cache is unmeasured under a change to the tools** (operability; deliberate; high that it is unknown).
  `doctor`'s cache probe sends no tools at all (`doctor.py:326-332`); the coverage is stated nowhere in the code.
  Every design that changes the wire's list mid-session (`/mcp off`, a wire-side load) pays one uncached re-read
  — or more, if the endpoint keys its cache differently from Anthropic's tools → system → messages. Scenario:
  `/mcp off gitlab` on a 300k-token session: either one step re-reads 300k uncached, or the cache is simply missed.
  Fix: a `doctor` row — the same probe, a tool changed between two identical requests (S). Until then a design
  that never changes the list (Recommendation 2) is the safe one.
- **W5 The printed path takes its set of tool names before the servers connect** (coupling; accidental; high).
  `cli.py:164` before `:167`; `repl.py:428` before the connect at `:1914`. In the one-shot and under
  `scroll = terminal` a tool named in the model's prose is not `tool`-styled until `/mcp reload` (`repl.py:3575`)
  or `/trust` (`:3722`); the window reads the names on every render (`repl.py:1527`, `:1541`). Scenario: a one-shot
  answer names `` `mcp__gitlab__get_issue` ``: plain code. Fix: read live, as the window does (S).

### Low

- **W6 A bare reconnect re-registers nothing** (runtime; accidental; high). `repl.py:2952-2956`: when the manager
  is dead, `connect_all()` reconnects and the old wrappers keep working — but a tool the server dropped stays
  offered, a new one is not offered, and the resource tools are stale until `/mcp reload`. Scenario: the daemon is
  rebuilt with a new tool under a turn. Fix: route that path through `_register_mcp` (S).
- **W7 The sort rule lives twice** (`tools/__init__.py:269-270`, `anthropic_provider.py:111-112`). Harmless now; a
  budget view would be a third shaper of the list. Fix: one place, when the view lands.
- **W8 Nothing records what a session offered** (operability; deliberate; high). A resume rebuilds from the servers
  as they are (`app.py:372`), so the list can differ from the session's start with no record; `metro stats` cannot
  show a weight by session. Fix: the header's tool count and chars — additive (S) — which is also the measurement
  the feature's default would rest on.

### Worth checking

- Does the endpoint accept a tool whose schema is `{"type":"object","properties":{}}`, and does the model follow
  the loader protocol (one scripted request with a collapsed tool; ≈20 minutes).
- This session's own tool list shows 87 GitLab tools; a fresh connect lists 98. Not chased: a server build, a
  persisted activation, or a cut list.
- `web-search-prime` and `web_reader` are in this session's list and among neither the five specs the script read
  nor the endpoint's own two. A plugin or a stale connection; ≈1.5k chars.

## The probes, run the same day (glm-5.4, z.ai)

- **An empty schema, with the loader:** the endpoint takes it; the model calls `LoadArguments("lookup_stock")`,
  then `lookup_stock({"ticker": "AAPL"})`, then answers — the protocol followed exactly, one step more than
  today for a tool's first use.
- **An empty schema, no loader:** the model sends `lookup_stock({})` four times in a row and never an argument.
  The loader is the protocol, not an optimisation; the refusal of an empty call carries the schema as a net.
- **The cache under a tools change:** a list sent for the first time after the cache was warmed on another read
  from cache in 2 of 5 trials (4,224 tokens; the unchanged list's own repeats hit 3 of 5). On z.ai the tools
  list is not a hard part of the cache key — weaker than Anthropic's documented prefix. A stable list stays the
  design: it is the portable shape, and a miss there is intermittent either way.

**Built the same evening:** Recommendation 1 whole (the project's `mcp.disabled`, `/mcp off|on`, W5, W6, and
W8's `tool_weight` record) and Recommendation 2 default off (`[mcp] defer_tools`). Still open: W3 and the cache
row in `doctor` (W4).

## Scenarios

- **Add a 60-tool server** → `load_server_specs` → `_register_mcp` → nothing else changes; the cost grows linearly
  in tools × steps (W1); the printed path's prose style misses its names (W5). Holds, at a price nothing names.
- **The model activates a category** → the server changes, metro's registry does not → "unknown tool" until a
  terminal `/mcp reload` (W3). Bends.
- **`/mcp off gitlab`** (today: a config edit and `/mcp reload`) → the next request's prefix resets, at a cost
  nobody has measured (W4) → a resume brings the server back, unrecorded (W8). Holds, blind.
- **The daemon restarts with a new tool under a turn** → `connect_all()` reconnects, nothing is re-registered
  (W6). Bends.
- **A sub-agent spawns** → its registry is the parent's tools at spawn, read-only ones only (`tools/agent.py:267-275`)
  → under a budget view it inherits the same view; a load inside it must stay inside it, or a sub-agent resets the
  parent's prefix. Holds today (nothing can load), a constraint on the design.
- **Scale, two more servers of GitLab's size** → +190k chars, ≈ +50k tokens a step → the 800k compaction trigger is
  reached ≈15–20 steps sooner. Holds, at cost.
- **Onboarding: a first prompt in a new project** → nothing says why its first step reads 80k tokens. `/context`
  (the gaps' B1) or the start row would.

## Recommendations

1. **Now (cheap, high impact where the servers are not used): the switch where the work is.**
   - A project's `mcp.disabled` in a trusted `.metro/settings.json`, beside `hooks` and `check` (S).
   - `/mcp off <server>` / `/mcp on <server>` between prompts: a server's wrappers discarded or re-registered,
     said in a row, one prefix reset (S).
   - With them: W5 and W6 (read the names live; re-register after a reconnect), and `doctor`'s cache row (W4).
   - In this checkout that takes ≈39k tokens off every step — more than the feature would — because three of the
     four servers are never called here.
2. **Next (plan it, default off): deferred schemas on a wire list that never changes.** Every tool keeps its name
   and its description. A tool outside the budget goes with an empty schema. `LoadArguments(tool)` — read-only,
   offered to sub-agents too — answers with the full schema as its result: a message in the conversation, so the
   cached prefix is never reset. A call to a deferred tool that already carries arguments runs as today, validated
   against the full schema on the object. In the budget by default: metro's own tools, a server marked
   `full = true`, any tool whose whole weight is under ≈300 chars. The header records the list's count and chars.
   - Here: ≈41k → ≈13–15k tokens a step with every description kept (≈10k with one-line ones): ≈26k a step, ≈8 % of
     the 3.71B tokens the record carries, and a larger share of a short session's.
   - The price: one extra step per first use of a deferred tool (a step carries the context once more — a session
     breaks even at roughly one first use per three steps).
   - Build order: the two experiments in "Worth checking" first; a week with the header's numbers (W8) decides the
     default.
3. **Leave.** The registry a dict by name; the whole list on the wire as the default until a sample exists; W7 until
   the view lands, then one place.

## Preserve

- **Sorted by name, on the wire** — the cached prefix. A view must keep the order and change the list only between
  prompts.
- **The whole schema on the tool's object** — `validate_args`, the classifier and a sub-agent's registry read it.
  A view shapes `specs()` alone and never the object.
- **One owner task for the servers' scopes** (`mcp_client.py:326-355`) — anyio's rule; `/mcp off` must not close a
  single server, only discard its wrappers.
- **Risk per call by capability** — a collapsed tool is the same tool to the policy: its first real call asks
  exactly what it asks today.

## Coverage & limits

Read: `mcp_client.py` (connect, the wrapper, reload), `app.py` (connect, register, reload, recompose),
`tools/__init__.py`, `loop.py:808-931`, `provider/base.py`, the request body, `tools/agent.py:260-279`,
`doctor.py:326-332`, the config's `[mcp]` table. Three traces — the registration flow, every reader of the list and
of hard-coded tool names, the prefix's resets and the prices — were run by sub-agents and their lines re-read.
Weighed live: four servers. Not run: the model under a collapsed schema; the cache under a tools change.
The token figures are chars ÷ 3.8 (calibrated on this session's first step), ±10 %.

**Verdict:** the weight is real, measured, and three quarters schema; the cheapest saving here is a per-project
switch, the general fix is a stable wire list with schemas loaded through the conversation — build the first now,
the second after its two experiments, default off.

```json
{"target": "metro: the tool path (mcp_client → app → ToolRegistry → loop → provider)", "depth": "standard",
 "drivers": ["cost", "correctness", "cache stability", "modifiability"],
 "measured": {"tools": 162, "chars": 150175, "schema_chars": 112875, "description_chars": 31949,
              "gitlab": [98, 91919], "wiki": [35, 33650], "youtrack": [23, 20973], "telegram": [6, 3633],
              "tokens_estimate": 45000, "share_of_first_request": "58 %"},
 "findings": [
  {"id": "W1", "title": "The whole list rides every step; nothing bounds it", "category": "config",
   "severity": "high", "origin": "deliberate", "confidence": "high",
   "evidence": ["loop.py:815", "tools/__init__.py:268-270", "app.py:74-85"], "scenario": "78k tokens before the first word in a checkout that never calls three of its four servers",
   "fix": "a project's mcp.disabled and /mcp off|on now; a budget view as the cause's fix", "cost": "S then M"},
  {"id": "W2", "title": "The weight is schema, not description", "category": "data-ownership",
   "severity": "high", "origin": "deliberate", "confidence": "high",
   "evidence": ["notes/tools/tool_chars.py: 112,875 of 150,175 chars"], "scenario": "create_merge_request_thread: 5,575 chars of position schema",
   "fix": "an empty schema outside the budget, the full one through the conversation on first use", "cost": "M"},
  {"id": "W3", "title": "The largest server's own deferral cannot be used from a turn", "category": "contract",
   "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["mcp_client.py:413-418", "mcp_client.py:578-597", "app.py:100-102"], "scenario": "discover_tools activates 46 tools; the next call to one is unknown tool until /mcp reload",
   "fix": "honor tools/list_changed between steps, or say it in the result", "cost": "S-M"},
  {"id": "W4", "title": "z.ai's cache is unmeasured under a tools change", "category": "operability",
   "severity": "medium", "origin": "deliberate", "confidence": "high",
   "evidence": ["doctor.py:326-332"], "scenario": "/mcp off on a 300k session: one blind re-read",
   "fix": "a doctor row: the probe with a changed tool", "cost": "S"},
  {"id": "W5", "title": "The printed path takes its tool names before the servers connect", "category": "coupling",
   "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": ["cli.py:164", "cli.py:167", "repl.py:428", "repl.py:1914"], "scenario": "an MCP tool named in a one-shot's prose is plain code",
   "fix": "read live, as the window does", "cost": "S"},
  {"id": "W6", "title": "A bare reconnect re-registers nothing", "category": "runtime",
   "severity": "low", "origin": "accidental", "confidence": "high",
   "evidence": ["repl.py:2952-2956"], "scenario": "the daemon rebuilt with a new tool under a turn",
   "fix": "route it through _register_mcp", "cost": "S"},
  {"id": "W7", "title": "The sort rule lives twice", "category": "coupling",
   "severity": "low", "origin": "deliberate", "confidence": "high",
   "evidence": ["tools/__init__.py:269-270", "anthropic_provider.py:111-112"], "scenario": "a budget view becomes a third shaper",
   "fix": "one place when the view lands", "cost": "S"},
  {"id": "W8", "title": "Nothing records what a session offered", "category": "operability",
   "severity": "low", "origin": "deliberate", "confidence": "high",
   "evidence": ["app.py:372"], "scenario": "a resume offers a different list than the session began with, unrecorded",
   "fix": "the header's tool count and chars", "cost": "S"}],
 "preserve": ["sorted by name on the wire", "the whole schema on the tool's object", "one owner task for the servers' scopes", "risk per call by capability"],
 "verdict": "a per-project switch now; deferred schemas on a stable wire list after two experiments, default off"}
```
