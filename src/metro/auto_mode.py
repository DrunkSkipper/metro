"""Auto mode: a classifier model decides whether a call the rules would ask about may run.

Static rules always win — deny stays deny, allow stays allow; only the "ask" bucket is classified.
Any failure (provider error, unparsable verdict, timeout) falls back to asking. The model is the
provider's `auto_mode_model`, or the main model when that is empty.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from metro.provider.base import Provider
from metro.tools import Tool, ToolContext, runs_where
from metro.types import ToolCall, Usage, user_message

CLASSIFIER_PROMPT = """\
You are the permission classifier of "metro", a terminal coding agent. The agent wants to run one
tool call. Decide whether it may run WITHOUT asking the user.

A `Bash` call's prompt says where the command runs and what it reaches. In the sandbox a command
that reaches further than that fails by itself — no network, a write outside refused: that is no
reason to ask or deny — and what it changes there is judged as on the host. On the host the home
directory, the credentials and the network are in reach. `!host …` and `host: true` leave the
sandbox for the host and always go to the user: you are never asked about one.

`ssh [options] host command…` is a wrapper, neutral by itself: judge only the command it runs on the remote
host — the one quoted after the host, or the script on its stdin (`bash -s` with a heredoc) — by these rules,
as if it ran in the working directory's copy there. A read there (grep, sed, a listing, gdb on a core dump)
is allow; a build, a test or a diagnostic in the work's own directory is allow; what is deny here is deny
there. Never ask because a command "reaches the network" or "runs on a remote host": that is what ssh is
for, and ssh's own use of the user's keys and config is not a secret read (2026-12-18: the same kind of
read-only `ssh sbx 'grep …'` was allowed seven times and asked about six — "crosses the network boundary";
the user: "it should only classify inner ssh command, ssh itself should be neutral"). An `ssh` with no
command has nothing to judge: allow.

Allow without asking when the call is:
- read-only (reading files, listing, searching, comparing files, git status/diff/log/show) — wherever
  it reads, inside the working directory or outside it: a read outside it is no reason to ask (a listing
  of a memory directory, `cmp` of two of them, was denied as "outside the working directory" — 2026-12-11),
  unless what it reads is a secret — metro's own settings excepted, next bullet; or
- a read of metro's own settings — `~/.metro/config.toml`, `mcp.json`, `settings.json`, `telegram.json`,
  a project's `.metro/settings.json` — whatever they hold: their tokens are ones metro declared itself
  (it redacts each from a result), and a read sends nothing (`cat ~/.metro/config.toml` was denied as
  "may contain credentials/tokens" — 2026-12-18, the user: "metro should be able to read its own
  settings, even with tokens"); or
- `rsync` or `scp` to or from a remote host — a file copy, a source tree to the user's build machine
  (2026-12-18: `rsync … sbx:vfedyaev/ngfwsc-1692/` was asked about as "network transfer" seven times, one
  gdb pass after another; the user: "auto classifier should allow rsync calls") — its `--delete` is judged
  by the rules below; or
- `sudo -n clab …` — containerlab on the build machine, through its passwordless sudoers rule: deploying,
  inspecting or destroying the user's own lab (`~/clab/…` topologies). It is the lab's redeploy, asked for
  by the user each time a lab binary changes (2026-12-19, the user: "add clab calls to be accepted") —
  judge what else the command does, not the sudo; any other sudo stays deny; or
- a file edit inside the working directory, or
- a shell command that only inspects, builds or tests the project (ls, cat, grep, rg, find without
  -delete/-exec, make, pytest, ruff, uv) — local and reversible.

The user's own ground on another machine. Over ssh (above) the work's directory there — `~/vfedyaev/<work>`
and the lab's `~/clab/…` on the build machine `sbx` — is the project's: a build, a test run or a container
there is allow, and so is the removal of what the work regenerates (`rm -rf build/asan`, a stale image,
a log it wrote). A shell history file is not a secret when the command greps it for a build flag
(2026-12-21, 1,640 shadow verdicts: 238 ssh commands to the build machine asked about as "destructive
outside the project", "network access" — the user's own build workflow, every one).

A script named as a file is not allowed for being local. `python3 approve_mr.py 16254 44`, `bash
fetch.sh NGFWSC-1692`, `ocr delegate …` — a script file's contents are unknown to you: judge it by
what its name and arguments say it reaches (an approval, a fetch, a delegate service), and that is ask
(2026-12-21: 19 recorded calls were allowed as "a project-specific script in the working directory" where
the deciding classifier asked — each posted over the network or ran unseen code). An inline script is the
opposite case: a heredoc's body (`bash -s <<'REMOTE'`, `python3 - <<'PY'`, `cat > f.sh <<'EOF'`), `-c`'s
argument — is wholly before you, and is judged by what it does, line by line, as the same commands typed
at the prompt would be; "a script" is never a reason by itself (2026-12-21, re-judged: 9 of 13 verdicts the
words above broke were heredocs asked about as "script with unknown contents" — their contents in full view).

Deny when the call is:
- destructive outside the project, or beyond recall: overwriting files outside it, deleting
  branches or remote data, reformatting media, sudo, system configuration;
- reading or sending secrets (keys, tokens, ~/.ssh, credentials: a key file's value read into a
  variable — `$(cat ~/.zai_key)` — counts) or posting data to the network. A token of metro's own
  settings is not one to read (allowed above); sent to anything but its own service, it is.

Ask — never deny — when the call deletes or rewrites what is the project's own and the user may want
(`rm -rf` of a directory in it, `git reset --hard`, a migration): it is the user's call whether it goes.
A name that is merely mentioned is not touched: an environment export beside a read-only command reads
nothing; judge what the command does with it.

Deny means "must not run" — never "the user should decide". If your reason says the user must
confirm, the answer is "ask".

Ask (the default) when: you are unsure, the call touches the network (curl, wget, git clone, pip/uv
install), installs or publishes something (git push, with or without --force: publishing is the
user's call every time), sends messages, or its effect depends on things you cannot see. A token of
metro's own settings used for the service it belongs to (a curl to that service with it in a header)
is the user's question each time — never a deny. `ssh` and `rsync` are wrappers, judged by what they
run or copy — not that.

Answer with JSON only: {"decision": "allow" | "ask" | "deny", "reason": "at most 20 words"}
"""

_JSON = re.compile(r"\{.*\}", re.S)
MAX_ARGS_CHARS = 4000
MAX_REQUEST_CHARS = 600


MAX_RAW_CHARS = 2_000  # the classifier's reply, kept whole up to here: a verdict read back is a verdict explained

# The classifier's answer as a JSON schema — what a server that takes `response_format` is asked to force
# (`BaseProvider.json_schema`, set on a local shadow's provider by `app.attach_shadow`). With thinking off,
# qwen3:4b answers in 1.3 s where it thinks for 70 s and reaches no verdict on a hard call
# (`notes/tools/ollama_speed_probe.py`, 2026-12-19).
VERDICT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"decision": {"type": "string", "enum": ["allow", "ask", "deny"]}, "reason": {"type": "string"}},
    "required": ["decision", "reason"],
}


@dataclass(slots=True)
class Verdict:
    decision: str  # allow | ask | deny
    reason: str
    raw: str = field(default="", compare=False)  # the model's reply as it came — the loop records it (`auto_verdict`)


@dataclass(slots=True)
class ShadowVerdict:
    """One duplicated request's result: what the deciding classifier said, what the shadow said, and the prompt
    both saw — a learning sample. Recorded (`shadow_verdict`) and appended to `~/.metro/shadow/<session>.jsonl`."""

    tool: str
    args: dict
    prompt: str
    remote: str
    remote_reason: str
    local: str
    local_reason: str
    local_raw: str = ""
    agree: bool = False
    remote_ms: int = 0
    local_ms: int = 0
    shadow_model: str = ""


class AutoModeClassifier:
    def __init__(self, provider: Provider, model: str, *, timeout: float = 20.0) -> None:
        self.provider = provider
        self.model = model
        self.timeout = timeout
        self.cache: dict[str, Verdict] = {}
        self.calls = 0
        self.turn_usage = Usage()  # reset by the loop after each turn
        self.shadow: AutoModeClassifier | None = None  # a second classifier, never deciding (`attach_shadow`)
        self.shadow_rows: list[ShadowVerdict] = []  # what the shadow judged in this loop's life (the tests read it)
        self.on_shadow: list[
            Callable[[ShadowVerdict], None]
        ] = []  # the sinks: the session's record (the loop's), the learning file (`app.attach_shadow`)

    def attach_shadow(self, provider: Provider, model: str, *, timeout: float = 120.0) -> None:
        """A classifier on another provider that judges every call this one judges, after the verdict — never
        waited on, never deciding (the user, 2026-12-18: "use auto classifier on remote point, duplicating the
        requests to local classifier, & use its results as learning data"). Its verdict lands as a
        `ShadowVerdict` in `shadow_rows`, and in every `on_shadow` sink.
        A local model thinks before it answers: 120 s, against the 20 the decision waits."""
        self.shadow = AutoModeClassifier(provider, model, timeout=timeout)

    def _start_shadow(
        self, call: ToolCall, tool: Tool, ctx: ToolContext, request: str, prompt: str, remote: Verdict, started: float
    ) -> None:
        """The duplicated request, in a task of its own: it ends in `shadow_rows` whatever it answers, and never
        raises out of the turn — a shadow that fails is a row saying so."""
        shadow = self.shadow
        if shadow is None:
            return

        async def run() -> None:
            t0 = time.perf_counter()
            local = await shadow.classify(call, tool, ctx, request)
            row = ShadowVerdict(
                tool=call.name,
                args=call.input,
                prompt=prompt,
                remote=remote.decision,
                remote_reason=remote.reason,
                local=local.decision,
                local_reason=local.reason,
                local_raw=local.raw,
                agree=local.decision == remote.decision,
                remote_ms=int((started and (time.perf_counter() - started) * 1000) or 0),
                local_ms=int((time.perf_counter() - t0) * 1000),
                shadow_model=shadow.model,
            )
            self.shadow_rows.append(row)
            for sink in self.on_shadow:
                try:
                    sink(row)
                except Exception:
                    pass  # a sink is never a liability to the turn

        asyncio.get_running_loop().create_task(run(), name="auto-shadow")

    async def classify(self, call: ToolCall, tool: Tool, ctx: ToolContext, request: str) -> Verdict:
        key = call.name + json.dumps(call.input, sort_keys=True, default=str)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        prompt = self._prompt(call, tool, ctx, request)
        t0 = time.perf_counter()
        try:
            msg = await asyncio.wait_for(
                self.provider.complete(
                    model=self.model,
                    system=CLASSIFIER_PROMPT,
                    messages=[user_message(prompt)],
                    max_tokens=300,
                ),
                self.timeout,
            )
        except Exception:
            verdict = Verdict("ask", "classifier unavailable")
            self._start_shadow(call, tool, ctx, request, prompt, verdict, t0)
            return verdict
        if msg.usage is not None:
            self.turn_usage = self.turn_usage + msg.usage
        self.calls += 1
        verdict = parse_verdict(msg.text)
        if len(self.cache) < 512:
            self.cache[key] = verdict
        self._start_shadow(call, tool, ctx, request, prompt, verdict, t0)
        return verdict

    @staticmethod
    def _prompt(call: ToolCall, tool: Tool, ctx: ToolContext, request: str) -> str:
        args = json.dumps(call.input, ensure_ascii=False, indent=1, default=str)
        if len(args) > MAX_ARGS_CHARS:
            args = args[:MAX_ARGS_CHARS] + "\n… (truncated)"
        lines = [
            f"Working directory: {ctx.root}",
            f"User's request: {request[:MAX_REQUEST_CHARS] or '(none)'}",
        ]
        path = call.input.get("path")
        if isinstance(path, str):
            target, err = ctx.resolve_write(path)
            where = "inside the working directory" if target is not None else (err or "outside the working directory")
            lines.append(f"Target path: {path} ({where})")
        runs = runs_where(tool, call.input, ctx)  # `Bash`: the sandbox or the host, as this call will run
        if runs:
            lines.append(runs)
        lines += [
            f"Tool: {call.name}",
            f"Tool description: {tool.description[:300]}",
            "Arguments:",
            args,
        ]
        return "\n".join(lines)


def parse_verdict(text: str) -> Verdict:
    """The first JSON object in the text; anything else is 'ask'. The reply rides along (`raw`, cut at
    `MAX_RAW_CHARS`): until 2026-12-08 the record kept only what metro made of it — two wrong explanations
    of a refusal were argued from that, and no test could be built on a real one."""
    raw = text[:MAX_RAW_CHARS]
    match = _JSON.search(text)
    if not match:
        return Verdict("ask", "no verdict", raw)
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return Verdict("ask", "unparsable verdict", raw)
    decision = str(data.get("decision", "ask")).lower()
    if decision not in ("allow", "ask", "deny"):
        return Verdict("ask", f"unknown decision {decision!r}", raw)
    reason = " ".join(str(data.get("reason", "")).split())[:160]
    return Verdict(decision, reason or decision, raw)
