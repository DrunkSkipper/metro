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
