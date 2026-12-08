# Architecture review: the `code-review` skill — deep, no focus (2026-12-07)

**Purpose:** after the sweep of the transcript viewer, the user's next target — "make architecture sweep on code review skill": is a skill written for Claude Code on 12-01 and moved to `.metro/skills` unchanged on 12-05 still right under metro, where the standing "Code review" rule runs it on every review step.
**Drivers (inferred):** precision of findings · coverage per file · cost (a pass is minutes of sub-agent time) · independence of the fresh eyes · composability with `review-full` · portability across the two harnesses.
**Constraints:** one developer; the skill is one file with no scripts; `review-full` and the global rule apply to every project; both harnesses run on this machine.
**Confidence:** high — the structure is traced in the skill and in the tool sources (`tools/agent.py`, `tools/git.py`, `tools/bash.py`, `tools/files.py`, `tools/skill.py`, `skills.py`); the runtime is the session records (105 sessions) and one dry run. Not exercised: a GitLab MR target, a run under Claude Code, the OCR CLI itself.
**Probes:** three sub-agents (a fresh-eyes read of the text, the sub-agent's diff path through the tools, a dry run of the Reviewer brief alone) and a scan of the session records; none kept (the scratch directory is gitignored), their recipe is in the memory note `measurement-recipes`.
**Summary:** the core is sound — an 8-item checklist, a read-only sub-agent as the fresh eyes, the orchestrator verifying, a JSON block to merge on. Its hand-offs are implicit, and two of them already failed in every recorded run: the brief is not a self-contained hand-off, and the diff it asks for is not obtainable by the party that reviews.

## The system as built

```
"review X" → Skill(review-full) ─┬─ Step 1: Skill(code-review)   (resolvable only inside this repo)
                                  │   Steps 1-2  orchestrator: Bash `git diff …` (10k chars a call)
                                  │   Step 3     Agent(brief) → read-only sub-agent: Git reads, Read, Grep; no shell
                                  │   Steps 4-5  orchestrator verifies, reports prose + JSON block
                                  └─ Step 2: Bash `ocr delegate preview|rule` (a plugin command)
                                     Step 3: merge by (file, line-range, "root cause")
```

- One file, 101 lines, 4.5 KB, no scripts; created 12-01 (`359a60a`), moved 12-05 with zero content change (`f3a32e3`).
- Under metro `code-review` is resolvable only inside this repo: the two plugins ship commands, metro loads plugin skills only (`skills.py:178`).
- Five runs under metro, 30 Nov – 3 Dec: all through `review-full`, all self-reviews of uncommitted trees here, none since.
- Those runs launched 14 reviewer sub-agents: 4 stopped at 25 steps with nothing, 10 completed in 2–11 minutes each.
- **Load-bearing decisions:** precision over recall (`SKILL.md:16-18`) · the fresh eyes produce, the orchestrator verifies (`:39-44`, `:72-76`) · coverage per file (`:28-29`) · the target resolved first by raw git lines (`:20-27`) · the JSON block as the merge contract (`:93-100`).
- **Drift from the docs:** the description says it "runs as a fresh sub-agent", but only Step 3 does. `review-full` says "do not block on it" and "a forked background agent … returns findings JSON"; the skill says "wait for its result", and metro's `Skill` tool returns text, synchronously (`tools/skill.py:36-45`).

### Rules the system enforces, and where

| Rule | Where |
|---|---|
| the reviewer is read-only | `tools/agent.py:268-273` (`ReadOnlyView`), `tools/__init__.py:204-214` |
| an output is cut at 10k chars | `tools/bash.py:22`, `tools/git.py:30` — head 80 % + tail 20 % (`tools/__init__.py:33-40`) |
| a sub-agent's answer is cut at 30k chars | `tools/agent.py:38` |
| only a reviewer's last message returns on a normal end | `tools/agent.py:57-63`; the trail in between only on an early end (`:66-72`, `:357-384`) |
| a step budget the model cannot lift past the cap | `tools/agent.py:47-54` |
| the instructions are in a sub-agent's prompt | `tools/agent.py:262`, `prompts.py:359-360` |

## Findings

### Critical

None.

### High

- **A1. The Reviewer brief is not a self-contained hand-off** (contract; accidental; high) — `SKILL.md:41-44` tells the sub-agent it "sees only the brief and the repository"; `:48` then points it at "the resolved target (see Step 1)". No slot for the refs, the file list, the claim, the conventions file or a step budget.
  - **Record:** 0 of 11 reviewer prompts carried the brief verbatim; the orchestrator wrote a new one each time, the target in it.
  - **Dry run:** handed the brief alone, a sub-agent spent its first call loading the skill to find Step 1, then inferred the target.
  - **Fix (S):** the brief as a template with named inputs; each finding written as it is confirmed, and the final message the whole report.
- **A2. The diff Step 1 asks for is not obtainable by the party that reviews** (runtime; expired; high) — `SKILL.md:22-27` are shell lines, and a metro sub-agent has no Bash (`tools/bash.py:120`, dropped at `tools/agent.py:268-271`). Its `Git diff` was cut at 10,000 chars with no paging, and the hint named `log`'s `limit` and `Bash` (`tools/git.py:220-222`). The orchestrator's Bash cuts at 10k too (`tools/bash.py:22`).
  - **Record:** 10 of 10 completed reviews open with "no shell tool, so I could not run `git diff`" and reviewed the files as they stand — a deleted line cannot be seen that way. A 40-file change was hand-sharded into 7 reviewers; 4 were lost at the cap.
  - **Fix (S):** sized first (`--stat`), then one diff per file or the whole diff to one file read by ranges; the tool named per harness.
- **A3. The composition disagrees with the skill four ways** (contract; expired; high)
  - **Execution:** `review-full/SKILL.md:16-18` expects "a forked background agent" that returns JSON; `SKILL.md:43-44` says "wait for its result"; metro's Skill tool returns text synchronously.
  - **Availability:** under metro `code-review` exists only in this repo; elsewhere `Skill(code-review)` answers "unknown skill" (the 30 Nov record).
  - **Severity:** the skill has four levels, the OCR delegate three (`delegate-review.md:63-67`), `review-full` groups by four.
  - **Fixes:** the OCR command says "automatically fix High and Medium" (`delegate-review.md:69`); the skill says review-only; only the global METRO.md settles it.
  - **Fix (S–M):** one sentence each in `review-full`; decide where the standard pass lives.

### Medium

- **A4. Step 4's outputs have no slot** (contract; accidental; high) — `SKILL.md:75-76` says "drop false positives silently" and demote to "worth checking"; the template at `:80-91` has neither, nor "could not check". In 5 of 5 recorded runs the verifier was the change's author: a true finding dropped as a false positive leaves no trace. **Fix (S):** a `Worth checking` section and a "dropped N" line under Coverage.
- **A5. No path for a reviewer that ends early** (runtime; accidental; high) — `SKILL.md:41-44` says only "wait for its result". Since 12-05 the harness returns findings with a note (`tools/agent.py:357-363`), which the skill would report as complete coverage. **Fix (S):** a stopped reviewer is a partial review; split and run again.
- **A6. The JSON block is not what its own brief produces** (contract; accidental; high) — the brief asks for `path:line` (`SKILL.md:67`); the block wants `start_line`, `end_line`, `category` (`:96-98`). `review-full/SKILL.md:35` deduplicates by "root cause", a field in no schema. **Fix (S):** the brief asks for the block's fields; add `target`; state the key.
- **A7. The instructions file is the other harness's** (docs; expired; high) — `SKILL.md:33` and `:65` name `CLAUDE.md`; metro's is `METRO.md`, already in a sub-agent's prompt (`prompts.py:359-360`). This repo's `CLAUDE.md` is a 43 KB snapshot from 12-05 against a 66 KB `METRO.md`. **Fix (S):** "the harness's instructions file".

### Low

- **A8.** Undefined terms with two readings: "reviewable file", "a branch" (merge-base against what), "MR" (by which id, fetched how), whether the reviewer may run tests, the verdict's vocabulary, when the JSON block is emitted.
- **A9.** `architecture-review/SKILL.md:36` points at "`code-review`'s Step 1" by number — an ordinal as the interface.

### Worth checking

- Whether `diff.external` or textconv settings reach `Git diff` (no flag blocked them).
- The official `/code-review` plugin is GitHub-only (`gh`), so it is no fallback for GitLab MRs.

## Scenarios

- Add a severity or category → 3 files, 5 places, no owner for the vocabulary → bends (A3, A6)
- Review an MR by number in pt-ngfw under metro → "unknown skill", then an improvised pass → bends (A3)
- A 3,000-line MR → one diff cut at 10k, its middle lost → bends (A2)
- The reviewer stops at its cap → findings so far, coverage silent → bends (A5)
- A change updates `METRO.md`'s contract → docs drift checked against the stale `CLAUDE.md` → bends (A7)
- Self-review before a commit → the author drops the reviewer's finding silently → bends (A4)
- Edit the skill on day one → one file, no code → holds

## Recommendations

1. **Now** (S each, all inside the skill): the brief as a template with named inputs (A1, A5) · the diff sized first, then per file or to one file (A2) · `Worth checking` plus a dropped line (A4) · the brief asks for the JSON's fields, add `target`, state the key (A6) · the harness's instructions file (A7).
2. **Next:** settle where the standard pass lives and fix `review-full`'s four sentences (A3). Harness side: paging on `Git diff` and a correct hint; `--no-ext-diff --no-textconv` on `Git`; `SUBAGENT_PROMPT` and the `Agent` description say "no git" while a sub-agent does have `Git`'s read operations.
3. **Leave:** the 8-item checklist (it survived every recorded run), precision over recall, the orchestrator verifies, one file with no scripts.

## Preserve

- The 8-item checklist — it survived every recorded run.
- The fresh-eyes sub-agent, read-only by construction.
- Coverage per file, and the JSON block as the one merge contract.

## Coverage & limits

Examined: the skill, both copies of `review-full` (identical), the OCR plugin's two commands, the official plugin's command, metro's Skill, Agent, Git, Bash and Read tools, 105 session records. Every sub-agent lead was re-read before it was judged. Skipped: the OCR CLI itself, and Claude Code's runtime.

**Verdict:** the core is right; the hand-offs are not written down — two of them failed in every recorded run.

```json
{"target": ".metro/skills/code-review/SKILL.md", "depth": "deep",
 "drivers": ["precision", "coverage", "cost", "independence", "composability", "portability"],
 "findings": [
  {"id": "A1", "title": "The Reviewer brief is not a self-contained hand-off", "category": "contract", "severity": "high", "origin": "accidental", "confidence": "high",
   "evidence": [".metro/skills/code-review/SKILL.md:41-44", ".metro/skills/code-review/SKILL.md:48"],
   "scenario": "the brief pasted as written: no target, file list, claim or budget — 0 of 11 recorded reviewer prompts carried it verbatim",
   "fix": "a template with named inputs (refs, files, the claim, conventions file, step budget)", "cost": "S"},
  {"id": "A2", "title": "Step 1's diff is not obtainable by the party that reviews; no scale strategy", "category": "runtime", "severity": "high", "origin": "expired", "confidence": "high",
   "evidence": [".metro/skills/code-review/SKILL.md:22-27", "src/metro/tools/bash.py:120", "src/metro/tools/agent.py:268-271", "src/metro/tools/git.py:220-222", "src/metro/tools/bash.py:22"],
   "scenario": "a metro sub-agent has no shell; Git diff is cut at 10k chars with no paging — 10 of 10 recorded reviews could not run git diff and reviewed the files instead",
   "fix": "stat first, one diff per file, the tool named per harness; whole files through Read", "cost": "S"},
  {"id": "A3", "title": "The composition (review-full, OCR) disagrees with the skill on execution, availability, severity and fixes", "category": "contract", "severity": "high", "origin": "expired", "confidence": "high",
   "evidence": ["~/.metro/skills/review-full/SKILL.md:16-18", ".metro/skills/code-review/SKILL.md:43-44", "src/metro/tools/skill.py:36-45", "src/metro/skills.py:178", "~/.metro/plugins/cache/open-code-review/open-code-review/1.0.0/commands/delegate-review.md:63-69"],
   "scenario": "a review asked in any metro project but this one: Skill(code-review) answers unknown skill; the standard pass is improvised",
   "fix": "one sentence each in review-full; decide where the standard pass lives (user-level skill or an inline fallback)", "cost": "M"},
  {"id": "A4", "title": "Step 4's outputs (worth checking, could not check, dropped findings) have no slot", "category": "contract", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": [".metro/skills/code-review/SKILL.md:75-76", ".metro/skills/code-review/SKILL.md:80-91"],
   "scenario": "self-review: the author drops the reviewer's true finding as a false positive; no trace",
   "fix": "a Worth checking section and a 'dropped N' line under Coverage", "cost": "S"},
  {"id": "A5", "title": "No path for a reviewer that ends early", "category": "runtime", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": [".metro/skills/code-review/SKILL.md:41-44", "src/metro/tools/agent.py:357-363"],
   "scenario": "a reviewer at its step cap returns findings so far with a note; reported as complete coverage",
   "fix": "a stopped reviewer is a partial review: name the files it did not reach, split and run again", "cost": "S"},
  {"id": "A6", "title": "The JSON block is not what its own brief produces, and lacks the merge key", "category": "contract", "severity": "medium", "origin": "accidental", "confidence": "high",
   "evidence": [".metro/skills/code-review/SKILL.md:67-70", ".metro/skills/code-review/SKILL.md:95-100", "~/.metro/skills/review-full/SKILL.md:35"],
   "scenario": "merging two finding sets by hand: no end_line, no category, no 'root cause' field",
   "fix": "the brief asks for the block's fields; add target; state the key", "cost": "S"},
  {"id": "A7", "title": "The instructions file is the other harness's (CLAUDE.md, not METRO.md)", "category": "docs", "severity": "medium", "origin": "expired", "confidence": "high",
   "evidence": [".metro/skills/code-review/SKILL.md:33", ".metro/skills/code-review/SKILL.md:65", "src/metro/prompts.py:359-360"],
   "scenario": "a change that updates METRO.md: docs drift is checked against a stale CLAUDE.md snapshot",
   "fix": "name the harness's instructions file", "cost": "S"},
  {"id": "A8", "title": "Undefined terms with two readings (reviewable, a branch, MR, running tests, verdict, when the JSON block is emitted)", "category": "contract", "severity": "low", "origin": "accidental", "confidence": "high",
   "evidence": [".metro/skills/code-review/SKILL.md:25-29", ".metro/skills/code-review/SKILL.md:35", ".metro/skills/code-review/SKILL.md:93"],
   "scenario": "two runs of one diff give different coverage and verdicts", "fix": "one line per term", "cost": "S"},
  {"id": "A9", "title": "A step number as the interface (architecture-review points at 'code-review's Step 1')", "category": "coupling", "severity": "low", "origin": "accidental", "confidence": "medium",
   "evidence": ["~/.metro/skills/architecture-review/SKILL.md:36"],
   "scenario": "the steps renumbered; the reference silently points elsewhere", "fix": "name the step, or extract the target grammar", "cost": "S"}
 ],
 "preserve": ["the 8-item checklist", "precision over recall", "a read-only sub-agent produces, the orchestrator verifies", "coverage per file", "the JSON block as the one merge contract"],
 "verdict": "The core is right; the hand-offs are not written down — two of them failed in every recorded run."}
```

## After the sweep

On the user's "Go" (Telegram, the same day):

- **The skill** (`.metro/skills/code-review/SKILL.md`): the Reviewer brief is a template with named inputs — target, the diff's way in, the files, the claim, the step budget, the instruction files — and says that the final message is the whole report (A1); the diff is sized first and read per file or from one file by ranges, `Git`'s paged `diff` named for metro (A2); a stopped reviewer is a partial review, its unreached files named (A5); the report has `Worth checking`, a dropped count and "could not check" (A4); the reviewer writes each finding in the JSON block's fields, the block carries `target`, `stats` and `worth_checking`, and the merge key is stated (A6); the instruction files are named per harness (A7); the terms of A8 are defined where they are used — reviewable files, a branch's merge-base, an MR by `<project>!<iid>` through the GitLab tools, the reviewer runs nothing, the verdict's shape, the block always emitted. Step 1 keeps its heading, so `architecture-review`'s reference holds (A9, left as it is).
- **The harness** (`src/metro/tools/git.py`, `src/metro/prompts.py`, `src/metro/tools/agent.py`): a `Git` diff too long for one result is paged by lines (`offset`), never cut, and the remaining hint names a narrower command; `diff` and `show` run with `--no-ext-diff --no-textconv`; the sub-agent prompt and the `Agent` description no longer say "no git". Two tests in `tests/test_git.py`.
- **Resolved after the sweep (2026-12-08, the user's word):** A3 — the skill stays in the repo as the bundle's source and the setup installs it: `make skills` copies every `.metro/skills/*/SKILL.md` into `~/.metro/skills/`, and `make bootstrap` runs it first, so every metro project resolves `code-review`. `review-full`'s metro copy (`~/.metro/skills/review-full/SKILL.md`) now says the pass runs in step, where an unknown `code-review` comes from, that OCR applies no fix unless asked, the level mapping and the merge key; its Claude Code twin is unchanged, where the pass forks in the background.
- **Found on the way:** after an in-process `/clear` every Telegram keyboard was posted under the new session's id while the inbox kept polling under the old one — buttons dead until a restart. Fixed the same day (`Repl._tg_session`; README, decisions log).
