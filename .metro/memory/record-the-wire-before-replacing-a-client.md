---
name: record-the-wire-before-replacing-a-client
description: Before replacing a client library with own code, record the real wire first and keep it as fixtures — the recording is the specification; hand-written test frames had hidden a dropped `signature_delta` for a week (the API client build, 2026-12-09)
metadata:
  type: feedback
---

Replacing a client library (the `anthropic` SDK → metro's own over `httpx2`, 2026-12-09) started with the
wire **recorded raw** — one small request a shape, the SSE frames as they came (`notes/scratch/wire_record.py`,
kept as `tests/fixtures/wire/`) — before a line of the new client. What the recording showed, the
hand-written test frames never had: a `signature_delta` closes every thinking block (the old provider
forwarded the text alone and the signature reached the transcript *through the SDK's final message* —
a client assembling its own final message must keep it); usage is split across `message_start` and
`message_delta`; the models page paginates in camelCase on z.ai.

**Why:** the old library's tests encode what the old library does, not what the server sends; and its
silently-good behaviours (merging usage, keeping signatures, adding headers) are invisible until the
thing replacing it lacks them.

**How to apply:** (1) inventory the library's *uses* first — count the files that import it, list the
operations; the seam is usually one protocol. (2) Record the wire with a throwaway script over the raw
HTTP client, the key resolved through the project's own config, never named. (3) Read the frames before
designing: each finding becomes a line of the assembler. (4) Keep the recording as test fixtures and
write the tests *from the frames* (count the deltas in the fixture, never from memory). (5) The old
library's own suite, run unchanged against the new code, is the regression oracle — swap only the
class that constructs the client. (6) Uninstall the library and run the whole suite: that is the
acceptance, not "the tests pass with it still there". (7) An acceptance naming two endpoints is two
acceptances — one passing is recorded as passing, the other as unverified with its reason.
Also learned there: check the HTTP library for what was going to be hand-rolled — `httpx2` ships an SSE
reader (`EventSource`); the planned parser was the SDK's value all along, and not even that.
