---
name: global-memory-index-was-never-created
description: The global memory's MEMORY.md did not exist until 2026-12-12 — nothing in metro writes an index, the model does; the project's existed because this checkout had memories. When a memory file is written, its pointer line goes into that directory's MEMORY.md in the same turn, creating the index if it is the first
metadata:
  type: project
---

On 2026-12-12 the first global memory file (`~/.metro/memory/short-answers.md`) was written and its index
`~/.metro/memory/MEMORY.md` did not exist: the directory itself had been created a moment earlier by that
write. The project's `.metro/memory/MEMORY.md` existed only because this checkout had memories from the
start (2026-12-11's migration).

**Why:** metro reads `MEMORY.md` (`instructions.load_memory_index`) and the prompt says "add a pointer whenever
you write a file" — but no code writes or creates the index. A fresh install has an empty global memory and no
index, and a session that saves its first global memory must create the index itself or the file is never
recalled.

**How to apply:** after `Write` of a memory file, write the pointer line into the same directory's
`MEMORY.md` (`# Memory index` heading and a `- [Title](file.md) — hook` line) — creating the file when it is
the first. Check with `Read` first: a missing index is an empty memory, not an error. If this recurs, the fix
belongs in metro (a `memory.py` that keeps the index when a memory file is written, as `migrate_memory` merges
two of them) — proposed to the user, not built.
