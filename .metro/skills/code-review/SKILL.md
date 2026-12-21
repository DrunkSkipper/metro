---
name: code-review
description: >
  Standard code review of a change set — working tree, commit range, branch vs
  its base, or an MR — for correctness bugs, regressions, edge cases, security
  and test gaps (not style). Runs as a fresh sub-agent when one is available,
  verifies every finding against the code, and reports a JSON block for
  merging, then the findings with path:line, severity, why and a fix, ending
  in a verdict. Use when user asks to review a diff/branch/commit/MR, and as the
  standard pass of review-full.
argument-hint: <target: working tree | <base>..<head> | branch | MR>
---

# Code review (standard pass)

Review-only: never apply fixes unless asked. Precision over recall — a false
alarm costs more trust than a missed nit; say what you could not check. Two
roles: **you** resolve the target and verify (Steps 1, 2, 4, 5); a **reviewer**
in a fresh context finds (Step 3) and gets everything it needs in its brief.

## Step 1 — Resolve the target

- Working tree: staged + unstaged against `HEAD`, **plus** the untracked files
  (`git ls-files --others --exclude-standard`) — new, read whole.
- Range `<base>..<head>`; a single commit is `<commit>^..<commit>`; a branch
  is diffed from `git merge-base <target-branch> HEAD` — the branch it merges
  into, else the default branch.
- MR (`<project>!<iid>`): the GitLab tools — `get_merge_request` for the
  description and `diff_refs`, `list_merge_request_changed_files`, then
  `get_merge_request_file_diff` a path at a time. Its surrounding code is read
  at the MR's head (`git fetch` it, then `git show <head_sha>:<path>` or a
  worktree); read at your own `HEAD`, it is a context gap — said under Coverage.

Then the diff, sized first — one call's output is cut at 10k chars:

1. `git --no-pager diff --no-ext-diff --no-textconv --stat <refs>`: the files
   and their +/-.
2. The **reviewable files**: every path there but lockfiles, generated and
   vendored files and binaries — each named under Coverage as skipped, with
   its reason. Coverage is mandatory: every reviewable file is read, even if
   only to say "clean".
3. A file or a small group per call
   (`git --no-pager diff --no-ext-diff --no-textconv --no-color <refs> -- <paths>`);
   past about three calls' worth (30k chars), the whole diff once to a file
   outside the tree (`--output=/tmp/review-<head>.diff`, then `Read` by
   ranges — 50k chars a call). Under metro, `Git`'s `diff` with `paths` pages a
   long diff by lines (`offset`).

Record `<refs>`, the stats (files, +/-), the reviewable list and the diff's
way in (a file, or the per-file calls).

## Step 2 — Gather context before judging

What the change claims — commit subjects, MR description, the user's words;
Step 3 hands it to the reviewer, Step 4 checks the change against it. The
project's instruction files (`METRO.md` under metro, `CLAUDE.md` under Claude
Code — in your prompt already; a nested one the change touches is read again),
the surrounding functions of each hunk — not just the hunk — and the tests
that cover the touched code and what they assert.

## Step 3 — Review in a fresh context

With an `Agent` tool: one reviewer per ~10 files — about two steps a file,
plus ten for the context, is its `max_turns` (recorded: two 10-file groups
finished in 25 steps, 29 files in 60; a 40-file tree in one 25-step reviewer
stopped with nothing). Each gets the brief below with its `{{…}}` filled in —
the rest as written, its checklist not paraphrased. Without the tool, apply
it yourself.

### Reviewer brief

```text
You are a fresh code reviewer. You see this brief, the repository and the
session's instructions — no conversation history.

Target: {{TARGET}} — what is compared: `working tree vs HEAD <sha>` (staged,
unstaged, untracked) | `<base>..<head>` | MR `<project>!<iid>`
Diff: {{DIFF}} — the way in: a diff file, read by ranges (`offset`, `limit`),
or per file (`Git` `diff` with `paths`, paged by `offset`)
Files: {{FILES}} — one a line: `<A|M|D|R> <path> +<n> −<m>`; untracked marked
The change claims: {{CLAIM}} — up to five lines
Steps: at most {{MAX_TURNS}}, about two a file plus ten for the context.

Review ONLY this target for:
1. **Correctness and regressions** — does the new logic do what the change
   claims; what existing behaviour changed without being asked to.
2. **Edge cases** — empty/None/odd inputs, unicode and display width,
   boundary indices, config layering and defaults, caching keys, import
   cycles and lazy-import contracts, frozen/immutable types, concurrency
   (shared state, tasks, threads), cancellation and cleanup.
3. **Error handling** — swallowed or broad exceptions, lost tracebacks,
   partial states after a failure.
4. **Security** — injection (shell, SQL, HTML, terminal escape sequences in
   untrusted text), path traversal, secrets in logs or files, unsafe
   deserialization, permission checks bypassed.
5. **Performance** — only on evident hot paths: repeated work in loops,
   O(n²) on real sizes, blocking calls inside async code.
6. **Dead code** — unreachable branches, unused imports/variables/params.
7. **Tests** — do they pin the new behaviour; what path is untested; did an
   assertion change to fit the code rather than the contract.
8. **Docs drift** — {{INSTRUCTIONS}}, README statements the change made false.

Ignore pure style and formatting. You review by reading — no tests, no
commands: a doubt reading cannot settle is a finding for the caller to verify.
Cite changed lines only, each read in its file, not in the diff alone.

Write each finding down the moment it is confirmed, before your next call, as
one line:
`- <path>:<start>-<end> · <severity> · <category> — what is wrong. Why: <the
code, cited>. Fix: <concrete>.`
Severity — critical: data loss, a security hole, a crash or a wrong result on
the main path; high: a real bug on a reachable path, or a behaviour the change
did not ask for; medium: an edge case that will be hit, a test the new
behaviour lacks, docs made false; low: anything else worth a line.
Category: correctness, edge-case, error-handling, security, performance,
dead-code, tests, docs.
As you finish a file: `reviewed <path> — clean` or `reviewed <path> — <n> finding(s)`.

Your final message is the report, complete — on a normal end only it comes
back; what you wrote along the way comes back only if you are stopped early:
- the findings, one line each as above;
- **Verified correct** — what you checked that a reviewer might worry about;
- **Could not check** — what was out of reach;
- **Verdict** — one line: what must change before it ships, or `ship`.
```

## Step 4 — Verify before reporting

Re-read the cited lines for every finding; confirm the failing path is
actually reachable (callers, config, data) — and run the touched path's narrow
test, one check, where reading cannot settle it. A false positive is dropped
and counted; what neither settles goes to **Worth checking**, with what would.

A reviewer that ended early is a **partial review**: its result says
`[stopped after N steps…]` or `[ended early…]`. Its findings stand; a file
with no `reviewed …` line was not reached — named under Coverage, and either
split into a smaller group and run again or reported as unreviewed. Never
report coverage as complete on a stopped reviewer.

## Step 5 — Report

The machine-readable block first, then the report — always, `findings: []`
when clean (review-full deduplicates on it: one finding when the `path` is the
same and the line ranges overlap — the higher severity kept, the richer text).
First, so the verdict is the last line the user reads (the user, 2026-12-21:
"why are you showing raw json after your text verdict? should be vice versa"),
and a relay that splits a long message cuts prose, not the block. review-full's
merged report keeps this order.

```json
{"target": "...", "stats": {"files": 0, "added": 0, "deleted": 0},
 "findings": [{"path": "...", "start_line": 0, "end_line": 0, "severity": "high",
               "category": "correctness|edge-case|error-handling|security|performance|
                            dead-code|tests|docs",
               "content": "...", "fix": "..."}],
 "worth_checking": [{"path": "...", "content": "...", "settled_by": "..."}],
 "verdict": "..."}
```

Then the report, its verdict the last line:

```
## Review: <target> — <files> files, +<n> −<m>
### Critical
- `path:start-end` — what. Why. Fix.
### High / Medium / Low
…
### Worth checking
- <what> — what would settle it
### Verified correct
- …
### Coverage
<reviewable files read; skipped, and why; not reached by a stopped reviewer;
dropped as false positives: N; what could not be checked>
**Verdict:** <one line: what must change before it ships, or `ship`>
```
