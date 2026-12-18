---
name: trimming-metro-md
description: How METRO.md's size is held — since 2026-12-19 by a distillate beside it (METRO.brief.md is what the context carries, the reference stays whole), with a guard test; the 2026-12-12 trim's audit method for when the brief is rewritten
metadata:
  type: project
---

Since 2026-12-19 `METRO.md` is the reference and **`METRO.brief.md` beside it is what the context carries**
(`instructions.BRIEF`: `load_instructions` takes the brief's text under the file's path; no brief, the file
as before — so every other project is untouched). The user's design, chosen over a trim: "use metro as at is
standing, but the context will go from a distilled file". The brief is 24k, the reference 82k; this
checkout's instruction part fell from 93k to 36k chars.

**Why:** a trim of the file itself grew back in a week (72k → 82k, dated clauses inside the big bullets);
a distillate holds the line by construction, and the reference keeps every story where it is useful.

**How to apply:**
- A rule added to `METRO.md` goes into the brief in the same change — one clause, in its paragraph.
  `tests/test_source.py::test_the_brief_stays_a_brief_and_names_what_the_reference_names` holds the brief
  under 30k and refuses an identifier the reference does not spell (a ghost sends the model looking; a
  shorthand like `keep_*_turns` fails it — spell the names).
- Measure first: the instruction part as a session composes it is
  `len(render_instructions(load_instructions(cwd)))`; `/context` shows it per part.
- When the brief is rewritten, audit for lost rules with two fresh readers (`Agent`), half the reference
  each, each finding verified against the source before it counts — and **say "verify in batches of at most
  8 a step"**: on 2026-12-19 the second auditor listed 18 candidates, tried to verify them all in one
  response, and the burst guard cut it at call 33 (its list survived in the `subagent` record).
  16 rules were restored from that audit on the first distillation.
- The larger lever is still the tool list: `mcp.disabled` in `.metro/settings.json` (this checkout:
  codegraph, gitlab, wiki, youtrack — about 40k of about 44k tool tokens).
- Open: the global `~/.metro/METRO.md` (12k) has no brief; one would be `~/.metro/METRO.brief.md`.
