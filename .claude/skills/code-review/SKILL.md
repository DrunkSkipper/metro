---
name: code-review
description: >
  Standard code review of a change set — working tree, commit range, branch vs
  its base, or an MR — for correctness bugs, regressions, edge cases, security
  and test gaps (not style). Runs as a fresh sub-agent when one is available,
  verifies every finding against the code, and reports findings with
  path:line, severity, why and a fix, plus a verdict and a JSON block for
  merging. Use when user asks to review a diff/branch/commit/MR, and as the
  standard pass of review-full.
argument-hint: <target: working tree | <base>..<head> | branch | MR>
---

# Code review (standard pass)

Review-only: never apply fixes unless asked. Precision over recall — a false
alarm costs more trust than a missed nit; stay silent when the context is
unclear, and say what you could not check.

## Step 1 — Resolve the target

- Working tree: `git --no-pager diff HEAD` **plus** the untracked files
  (`git ls-files --others --exclude-standard`), read in full.
- Range `<base>..<head>`: `git --no-pager diff --no-ext-diff <base>..<head>`;
  a single commit: `<commit>^..<commit>`; a branch: `git merge-base` first.
- MR: fetch it, use the MR's merge-base as `<base>`; read its description
  for the intent.
- Record the stats (files, +/-) and the list of reviewable files. Coverage is
  mandatory: every reviewable file gets read, even if only to say "clean".

## Step 2 — Gather context before judging

Read the project's CLAUDE.md (architecture, conventions, traps), the full
text of every added file, and the surrounding functions of each hunk — not
just the hunk. Find the tests that cover the touched code and what they
assert. Check what the change claims to do (commit messages, MR text, the
user's words) against what it does.

## Step 3 — Review in a fresh context

When an `Agent` tool is available, delegate the review to a sub-agent with
the Reviewer brief below (it sees only the brief and the repository — no
conversation context), and wait for its result. Otherwise apply the brief
yourself against the target.

### Reviewer brief

Review ONLY the resolved target (see Step 1) for:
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
8. **Docs drift** — CLAUDE.md / README statements the change made false.

Ignore pure style and formatting. For each finding: `path:line`, severity
(critical/high/medium/low), what is wrong, why (cite the code), a concrete
fix. Also list what you verified as correct that a reviewer might worry
about, and end with a one-line verdict.

## Step 4 — Verify before reporting

Re-read the cited lines for every finding; confirm the failing path is
actually reachable (callers, config, data). Drop false positives silently.
Demote anything speculative to "worth checking", with what would settle it.

## Step 5 — Report

```
## Review: <target> — <files> files, +<n> −<m>
### Critical
- `path:line` — what. Why. Fix.
### High / Medium / Low
…
### Verified correct
- …
### Coverage
<reviewable files read; anything skipped and why>
**Verdict:** <one line>
```

Then a machine-readable block for merging (review-full deduplicates on it):

```json
{"findings": [{"path": "...", "start_line": 0, "end_line": 0, "severity": "high",
               "category": "correctness|edge-case|error-handling|security|performance|
                            dead-code|tests|docs",
               "content": "...", "fix": "..."}],
 "verdict": "..."}
```
