---
name: architecture-review
description: >
  Architecture review of a system, subsystem or module as it stands (not a diff):
  builds the real structure map — context, runtime units, components, dependency
  graph, data ownership, runtime and failure model — from the code rather than
  the docs, names the load-bearing decisions, judges the design against the
  system's own quality-attribute drivers by walking concrete change, failure and
  scale scenarios, and reports evidence-backed findings (each a deliberate,
  accidental or expired trade-off), what to preserve, and a prioritised
  incremental remediation plan. The map is the reviewer's own (a script over the
  tree and the log); sub-agents get one finite question each — every place a
  rule lives, a flow traced end to end — and their findings are leads. Read-only.
  Use when the user asks for an architecture review, to assess a design or a
  codebase's structure, coupling, layering, boundaries or tech debt, "is this
  well-structured", "can it scale / evolve", or a pre-refactor or pre-scale
  assessment.
argument-hint: <repo | path | subsystem | branch/MR> [focus: boundaries|data|runtime|testability|operability|security] [quick|deep] [--out FILE]
---

# Architecture review

Review the system as it *is*, not as its docs say, and judge it by its own
drivers — never by an abstract ideal. Read-only: change nothing; a report file
only with `--out`. Line-level correctness is `code-review`'s (run it in
parallel when the user wants both); here a finding is a structural fact with a
concrete scenario that hurts.

Arguments, any order: the target; a focus word (narrows Step 2 to one view);
`quick` (one pass, the top issues, one screen) or `deep` (every view,
sub-agents, the full scenario set; `standard` is the default); `--out FILE`.

## Step 0 — Frame

- **Target**: a repo, a directory/subsystem, a module — or *the system after a
  change*: resolve the diff as `code-review`'s Step 1 does, then review the
  resulting structure, not the lines.
- **Purpose**: pre-refactor, scaling, new-feature readiness, onboarding,
  post-incident, due diligence — from the user's words, else inferred and said.
- **Drivers**: the quality attributes that matter *here* (performance, scale,
  availability, security, modifiability, testability, operability, cost) — from
  docs, tickets or the user; else inferred and listed as assumptions the reader
  can correct. Everything is judged against these.
- **Constraints** the advice must respect: team size, release cadence, frozen
  contracts, budgets.
- Read the *claimed* architecture: README, CLAUDE.md/AGENTS.md, docs/, ADRs,
  design docs, referenced tickets, build files (pyproject / meson / CMake /
  go.mod), CI. The code decides; a mismatch is a finding (Step 1.8).

## Step 1 — Build the map (from the code — yours, never a sub-agent's)

Compact — it goes into the report and into every brief. Deterministic where it
can be: one script over the tree and the log, its output kept in your notes.
The sub-agents get questions; the map stays with you, so one that dies takes
no map with it.

1. **Inventory**: modules by size, entry points (main, CLI verbs, servers,
   exported APIs), build and deploy units.
2. **Dependency graph**: module-level imports → fan-in, fan-out, cycles, lazy
   edges, layer direction. CodeGraph when the project is indexed
   (`agentic_architecture` structure/api_surface, `agentic_quality`
   complexity/coupling/hotspots, `agentic_impact` dependencies/call_chain);
   else a script over the import lines — metro's `notes/archmap.py` for a
   Python package (inventory, fan-in/out, cycles, hotspots, co-change in one
   run), `grimp`/`pydeps`, JS `madge` if installed (a scratch dir inside the
   project, never /tmp). Confirm graph claims in the files.
3. **History**: `git log --format= --name-only --since <window>` → hotspots
   (most-changed files) and co-change (files that change together): where the
   structure fights the requirements. Two files changed together three times
   are one rule in two places until proven otherwise.
4. **Runtime model**: processes / threads / tasks, startup and shutdown order,
   config load, who owns each resource and its cancellation.
5. **Data model**: the core entities, where the vocabulary lives, the single
   source of truth, wire and persistence formats at every boundary.
6. **External interfaces**: APIs, CLIs, protocols, files, env, DBs — each a
   contract with a trust level and a compatibility story.
7. **Load-bearing decisions**: the handful of choices everything rests on
   (where the vocabulary lives; one process or many; who owns the lifecycle of
   X; the wire format; what is frozen or cached; sync or async) — cite where
   the code enforces each. Most debt is a load-bearing decision held only by
   convention. List the rules the system enforces — the checks, the close
   paths, the wire formats — each with where the code applies it: a duplicated
   rule is found by listing every copy, not by smelling for it.
8. **Drift**: claimed vs built — an undocumented decision or a stale doc.

Orientation for a big target: the largest modules, the module everything
imports (the vocabulary), the module that imports everything (the wiring), the
config, the error path, the tests' fakes.

## Step 2 — Analyse by view

Probe with the questions; report only what has evidence and a scenario.

- **Boundaries & coupling** — do module names state responsibilities or
  layers? Dependency direction: a lower layer importing upward, skipped layers,
  reaching around an interface? Cycles — import cycles and *callback* cycles
  (A configures B, which calls back into A)? God modules with many reasons to
  change? Leaky abstractions: callers needing the callee's internals, internal
  types in public signatures, exceptions crossing boundaries? Duplicated
  knowledge (one rule in three places, drifting)? Vestigial structure (an
  interface with one implementation nobody fakes, a layer of one class)?
- **Data & contracts** — who owns each entity and its truth? Implicit
  invariants spanning modules ("must be called before …", "only X mutates
  this")? Temporal coupling (init order matters)? Wire types leaking into the
  core? Validation at the boundary or scattered? Contract evolution:
  versioning, old readers, rollout order? Cache and consistency rules?
- **Runtime & failure** — one concurrency model, stated and followed (threads
  vs tasks, blocking calls in async, shared mutable state)? Cancellation and
  cleanup: who cancels, what leaks? A timeout on every external call; retries
  that amplify load; partial failure leaving inconsistent state? Errors
  propagate consistently across boundaries (exception vs code vs None) with
  context? Backpressure and limits? Restart mid-work; upgrade and rollback
  against data written by the other version?
- **Cross-cutting** — config sprawl (interacting knobs, unsafe defaults,
  precedence understood)? Observability: can a request be traced end to end,
  what does a failure log? Security: trust boundaries, input validation,
  secrets, privilege? Do build units match module boundaries?
- **Testability & test architecture** — the seams: what can be faked, what
  only runs end to end? Tests reaching into internals (change detectors)?
  Contracts tested or implementations? Runtime and flakiness of the suite?
- **Evolution & operation** — what does the typical change touch (from
  co-change)? Feature flags and rollout? Operational procedures encoded or
  folklore?

### The fan-out (`deep`, with an `Agent` tool)

Up to four sub-agents in parallel, one question each. What metro's own passes
say (24 sub-agents, 2026-11-30 → 12-04): briefs of 1,300–2,000 characters that
named the starting commands answered in 2–4 minutes; 2,100-character two-part
briefs with open questions ran 8–11 minutes, and two of three died there.

- **One finite question per sub-agent.** "List every place that applies
  `<rule>`, each with `path:line` and the exact condition it checks." "Trace
  `<flow>` end to end: each hand-off with `path:line` and what can fail
  there." A brief with Part 1 and Part 2 is two sub-agents; "is there a
  missing object here?" is yours to judge from what they bring back.
- **The duplicated rule before the smell.** A rule found in every copy at once
  shows its drift on the spot; a smell ("a god module") needs a scenario you
  build anyway.
- **Self-contained and short.** It sees only its brief: the target paths, the
  map's lines that matter, the exact `rg` patterns to start from, "read the hit
  lines; a whole file only when it is the subject".
- **The answer's shape and size.** What to return per item, a character budget
  (leads, not a report: you re-read every lead), what could not be checked.
- **A step budget that fits.** `max_turns` 15–25 for an inventory of call sites,
  25–40 for a traced flow. The sub-agent is told its budget and writes each
  finding down as it confirms it; one that ends early — the limit, a provider
  failure, a cancel — hands back what it had written, with a note. Re-ask
  narrower from there: the same brief again is the same death.
- **No shell, no git.** It cannot run a diff, a test or a script: give it a
  file of excerpts when the question needs one.
- A sub-agent's finding is a lead until you have re-read its evidence.

## Step 3 — Walk the scenarios (the yardstick)

Derive 5–8 from the drivers: 2–3 **change** ("add a new X", "swap Y", "add a
field to Z"), 2–3 **failure/operation** ("a dependency is down 30 s", "restart
with work in flight", "rollback after new writes"), one **scale** (2–10×), one
**onboarding** ("a new developer ships a small change on day one"). Trace each
through the real code: the modules touched (the ripple), the invariant relied
on, where it bends. A review without scenarios is an inventory.

## Step 4 — Verify

Re-read the evidence of every finding; confirm edges and cycles in the files
(same-named modules are not an edge); confirm the scenario is realistic under
the stated constraints. Drop speculative findings or demote them to "worth
checking" with what would settle it. Classify the origin honestly: *deliberate*
(a documented or evident reason), *accidental* (no reason, or one that never
applied), *expired* (the reason is gone, the structure stayed). Confidence:
high (traced end to end), medium (inferred from structure), low (suspected).

## Step 5 — Recommend

Prioritise by impact on the drivers × likelihood × cost. For each top issue:
the smallest move that fixes the cause rather than the symptom, an incremental
path (introduce the boundary, move one caller at a time — no big-bang rewrite),
the cost (S/M/L). Name the anti-recommendations: what looks wrong but is the
right trade-off at this scale, what must not be "cleaned up". Advice that
ignores the constraints is noise.

Do not: recommend a technology swap or a rewrite without a driver demanding it;
count lines or modules as quality — measure change and failure behaviour;
report a smell without a scenario; review style or line-level correctness;
ignore what works — a system in production earned its structure.

## Step 6 — Report

To chat (or `--out FILE`, and nothing else written). Executive summary first,
then the detail; length scaled to the depth.

```
## Architecture review: <target> — <depth, focus>
**Purpose / drivers:** … (inferred ones marked)
**Constraints:** …
**Confidence:** high|medium|low — why
**Summary:** one paragraph — what it is, the three things that matter, the
single next move.

### The system as built
<one ASCII diagram: context → runtime units → components, or the layer graph>
- … (≤ 10 bullets)
**Load-bearing decisions:** … · **Drift from the docs:** …

### Findings
#### Critical — a driver fails today or on the next likely step
- **A1 <title>** (`category`; origin; confidence) — evidence: `path:line`,
  edges, numbers. Mechanism. Scenario. Fix: smallest move, then the path.
  Cost S/M/L.
#### High — a likely scenario becomes a multi-module change or a production risk
#### Medium — measurable friction with a workaround; drift that misleads
#### Low — vestigial structure, tidy-ups
### Worth checking
- <what would settle it>

### Scenarios
- <scenario> → ripple <modules> → bends at <finding / holds>

### Recommendations
1. **Now** (cheap, high impact): …
2. **Next** (plan it): …
3. **Leave** (right trade-off at this scale): …

### Preserve
- <decision> — why it is load-bearing; what breaks if "cleaned up"

### Coverage & limits
<views and modules examined; what was skipped and why; assumptions>
**Verdict:** <one line>
```

Then the machine-readable block (compositions merge on it):

```json
{"target": "...", "depth": "quick|standard|deep", "drivers": ["..."],
 "findings": [{"id": "A1", "title": "...",
               "category": "boundary|coupling|data-ownership|contract|runtime|
                            config|security|testability|operability|docs|dead-structure",
               "severity": "critical|high|medium|low",
               "origin": "deliberate|accidental|expired|unknown",
               "confidence": "high|medium|low",
               "evidence": ["path:line"], "scenario": "...", "fix": "...",
               "cost": "S|M|L"}],
 "preserve": ["..."], "verdict": "..."}
```
