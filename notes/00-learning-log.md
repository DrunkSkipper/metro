# Learning log

One entry per work session. Format:

```
## <date> — <phase>
- did: ...
- learned: ...
- broke: ...        # failures are the best entries
- next: ...
```

## 2026-11-28 — plan + bootstrap
- did: empty repo → git init on `main`; design plan (two passes: own draft + an independent
  design agent, reconciled) approved; uv package scaffold, Makefile, README skeleton, this log
- learned: `mcp` 2.x replaced `ClientSession(read, write)` with `Client(...)`
  (`mcp/client/client.py`, verified in the sibling venvs) — most examples online still show the
  1.x shape; `anthropic` 2.x (on `httpx2`) *yields* mid-stream `error` events instead of raising,
  so `get_final_message()` can hand back `stop_reason=None` unless the loop checks; the Z.ai
  coding plan answers a second `getUpdates` poller on the same bot token with 409
- broke: nothing yet
- next: phase 1 — provider + types + instructions/memory + `metro doctor`

## 2026-11-29 — phase 1: provider + types + instructions/memory + doctor
- did: provider-neutral `types.py`, `AnthropicProvider` (SDK streaming, metro-owned retries,
  cache_control placement), `AgentLoop` with the decide-then-execute tool step and the
  `finally` guard for orphaned `tool_use`, CLAUDE.md hierarchy + memory contract in the frozen
  system prompt, `metro doctor`, one-shot CLI; 55 tests (FakeProvider + `httpx2.MockTransport` SSE)
- learned: `glm-5.4[1m]` → `1211 Unknown Model` — the `[1m]` suffix is Claude Code's alias marker,
  the real id is `glm-5.4`; Z.ai's Anthropic endpoint streams tool input **buffered**
  (`content_block_start` carries the full input, no `input_json_delta`), accepts adaptive
  `thinking` with signed blocks, accepts `max_tokens=128000`, tolerates 2 concurrent requests,
  and takes `cache_control` without ever reporting cache reads; the SDK's parsed events use the
  plain SSE names — `raw_message_start` etc. are the *wire* union's discriminators (cost me one
  debug round: the loop saw no events); `DefaultAsyncHttpxClient(transport=MockTransport)` works
  for SSE fixtures
- broke: doctor crashed on `_keys(None)` because I matched the raw names there too
- next: phase 2 — tools (files/search/bash/Skill), permissions, skills
