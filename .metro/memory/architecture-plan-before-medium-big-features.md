---
name: architecture-plan-before-medium-big-features
description: For every medium or big feature, plan first as an architect (the architecture-review / agentic_architecture skill), get the design agreed, then implement — never code a large feature straight from a one-line ask
metadata:
  type: feedback
---

Before implementing any **medium or big** feature (a new component, a new transport, a
cross-module behaviour — anything beyond a one-line fix or a default), produce a design plan
first, as an architect, using the **architecture-review skill** (`architecture-review`, or the
CodeGraph `agentic_architecture` tool where it is indexed — not for metro itself, see the
no-codegraph note). Then implement against the agreed design.

**Why:** the user's standing rule (2026-12-03, on the Telegram MCP container): "for all medium &
big features this will be a way to go". A plan on the table catches the design choices that
matter — routing, ownership, transport, state — before they are buried in code; the container's
"one poller per bot token, N instances, reply-to routing" was settled in the plan, not found
while debugging.

**How to apply:** for a feature that touches more than one module or adds a component:
1. Run `Skill: architecture-review` over the target as it stands (the structure map, the
   load-bearing decisions, the failure model) — read-only.
2. Write the design: the components, the data and the ownership, the interfaces, the failure
   cases; name the open choices and give a recommendation.
3. Ask the user to confirm the plan (the choices especially). Implement only on a yes.
4. Small fixes, defaults and one-liners do not need this — just do them and report.
