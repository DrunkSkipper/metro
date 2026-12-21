---
name: annotate-changes
description: Annotate and present code changes (working tree, commit, or git range) as a file-by-file walkthrough with diff hunks and Why-annotations for human review, rendered both in chat and as a styled PDF. Use when the user asks to review changes, show what changed with explanations, or annotate a diff/commit/branch.
argument-hint: [commit | range | path ...] [--no-pdf] (default: working tree vs HEAD)
---

# Annotate changes for review

Present the requested changes as a reviewable, annotated walkthrough, like a
guided self-review: every hunk shown, every non-obvious decision explained,
every risk named.

## 1. Determine the target

- Explicit argument wins: a commit (`git show <ref>`), a range
  (`git diff <a>..<b>`), or paths (`git diff -- <paths>`).
- Otherwise, in order: working tree vs HEAD (`git diff HEAD`), then HEAD
  commit (`git show HEAD`), then branch vs its upstream/base.
- Start with `git diff --stat` and state the scope in one line before the
  walkthrough.

## 2. Ground truth before annotating

- Read the surrounding code for each hunk (callers, related flags,
  invariants, the function's contract) before explaining it. Never invent
  rationale.
- If a commit message exists, use it for intent — but verify its claims
  against the actual code.
- If intent is genuinely ambiguous, write `intent unclear: <what and why>`
  instead of guessing. Wrong explanations are worse than admitted gaps.

## 3. Format

- One section per file: `## N. \`path (+X/-Y)\`` from the stat — one code
  span, ASCII `-`: a U+2212 minus falls back to a different font in the
  heading and renders misaligned against the `+`.
- Quote hunks in diff code blocks. Trim long unchanged boilerplate with
  `...`, but never elide lines you annotate.
- After each hunk or logical group, annotate:
  - **What** — one line, plain language.
  - **Why** — the reason for this shape: alternatives rejected, constraints
    honored, upstream/compat concerns.
  - **Effects/risks** — behavioral consequences, edge cases, and anything a
    reviewer should scrutinize (including intentional oddities).
- Order files for readability: either diff order or biggest logical change
  first — pick one and keep it.

## 4. Wrap-up

- **Net effect**: what behavior changes, and what provably does not
  (e.g. "non-X routes behave identically except ...").
- **Verification state**: what was built/tested and what was not; name
  untested paths explicitly.
- **Reviewer hat**: a short list of things worth a second look, even if
  they were deliberate — stale assumptions, dead code the diff should have
  removed, behavior changes that may surprise other components.

## 5. PDF output (default unless args contain `--no-pdf`)

Render the same walkthrough as a styled PDF, on the fly, after posting the
in-chat version.

- **Location**: work in the project's scratch dir (`.metro/scratch/` under metro) — a
  subfolder `annotate-<shortref>/`. Never /tmp, never the Desktop; temp artifacts belong to
  the project. The dir is transient: once the PDF is verified it moves to the repo root and
  the dir is deleted (see **Finalize**).
- **Toolchain**: `pandoc` + `weasyprint`. If missing, say so
  and stop after the chat walkthrough — do not fall back to another engine
  without asking.
- **Markdown source** `<repo>-<shortref>-annotate-review.md`:
  - YAML title block: `title` (commit subject), `subtitle` (`Annotated
    changes for review — commit <sha> (branch <branch>)`), `author`, `date`.
  - The chat walkthrough content: hunks in ```diff fences, scope/context
    prose, wrap-up sections.
  - Annotations as pandoc fenced divs: `::: what`, `::: why`, `::: risk`
    (what/why/effects blocks from section 3), plus `::: ok` for verified
    results and `::: context` for background. Styling for all five ships in
    the stylesheet.
- **Stylesheet**: `cp <this-skill-dir>/pdf.css .` then stamp the footer:
  `sed -i '' 's/__FOOTER__/<repo> <ref> - annotate-changes/' pdf.css`.
  It provides WHAT/WHY/RISKS chips, diff line coloring (skylighting spans:
  `span.va` added / `span.st` deleted / `span.dt` hunk header), page footers
  with `N / M` counters.
- **Render**:
  ```sh
  pandoc <file>.md -f markdown-smart --pdf-engine=weasyprint \
    --css pdf.css --toc --toc-depth=1 --syntax-highlighting=pygments \
    -o <file>.pdf
  ```
  `-f markdown-smart` is required: it keeps `--flags`, `->` and `...` ASCII
  instead of typographic substitutions.
- **Verify before reporting done**: `qlmanage -t -s 1400 -o . <file>.pdf`,
  then Read the produced `.png` (page 1 only — check title block, TOC, and
  that diff colors render). `mdls -name kMDItemNumberOfPages <file>.pdf` for
  the page count, but it can be stale or null right after writing — trust
  the rendered footer counter instead.
- **Finalize** (only after verification passes): move the PDF out of the
  scratch dir to the repo root and remove the dir —
  `mv <file>.pdf <repo-root>/ && rm -rf annotate-<shortref>/`. The
  deliverable is `<repo-root>/<file>.pdf`; report that path plus the page
  count. This deletes the `.md`/`pdf.css` sources by design (the PDF is
  not regenerable afterward) and also cleans up the qlmanage `.png`.
  Do not leave the scratch dir behind.
- **Open** the PDF for the user as the last step: `open <repo-root>/<file>.pdf`.
- **Gotchas**: run pandoc *before* qlmanage (it hangs thumbnailing a
  nonexistent file); keep `pandoc … -o` and `qlmanage` in separate Bash
  calls so a slow render doesn't hit the 2-minute call cap and background.

## Tone

- Honest over polite: describe what the diff actually does, including
  mistakes and leftovers.
- Annotations must be specific ("clears CHANGED so downstream re-selection
  triggers this pass"), never generic ("updates flags").
- Default reply language: English; translate only if explicitly asked.
