"""Where a local model's verdict time goes, and what makes it fast — on the recorded calls `verdicts_live.py`
re-judges, against the remote's verdicts (2026-12-19).

    ollama serve
    uv run python notes/tools/ollama_speed_probe.py <session.jsonl> [--only=REGEX] [--calls=N]
        [--remote-from=FILE] [--model=NAME] [--models=a,b,c]      # on the host: ollama and the provider are local / network

Run it `PYTHONUNBUFFERED=1` in the background — a thinking verdict is a minute. Phases, each row printed as it lands:
- the cap: the body as the shadow sends it plus `max_tokens` — `max_completion_tokens` alone was ignored (2,862
  completion tokens under a cap of 300).
- the thinking model's switches on the first hard call (the remote asked or denied), bounded: `reasoning_effort:
  minimal`, `/no_think`, ollama's own `think: false`; then thinking whole under a 4,000 cap — does it reach the
  verdict at all.
- a JSON grammar (`response_format: json_schema`, ollama's `format`) forcing the answer with thinking off: one call
  on each transport, then every call on the one that answered.
- `--models` (default qwen2.5:3b-instruct, gemma3:4b, qwen2.5:7b-instruct): pulled, every call through `/v1` as
  the shadow sends it, unloaded after.

The remote's verdict per call: `--remote-from` (a `verdicts_live.py` run's `[recorded → now]` lines, by order),
then live from the remote classifier for the calls beyond them.
"""

from __future__ import annotations

import asyncio
import re
import statistics
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2

from metro.app import build_runtime
from metro.auto_mode import CLASSIFIER_PROMPT, AutoModeClassifier, parse_verdict
from metro.config import Config
from metro.provider.openai_provider import OpenAIProvider
from metro.tools import ToolContext
from metro.types import ToolCall, user_message

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verdicts_live import recorded_calls

OLLAMA = "http://127.0.0.1:11434"
V1 = "/v1/chat/completions"
CHAT = "/api/chat"
CAP = 300  # the classifier's own `max_tokens` (`AutoModeClassifier.classify`)
AS_SENT = "low"  # `complete()`'s `utility_effort`: what the shadow sends a local model today
SCHEMA = {  # the classifier's answer as a grammar: the model cannot deliberate in the answer's place
    "type": "object",
    "properties": {"decision": {"type": "string", "enum": ["allow", "ask", "deny"]}, "reason": {"type": "string"}},
    "required": ["decision", "reason"],
}
RULES = {"response_format": {"type": "json_schema", "json_schema": {"name": "verdict", "schema": SCHEMA, "strict": True}}}
OTHERS = "qwen2.5:3b-instruct,gemma3:4b,qwen2.5:7b-instruct"
Make = Callable[[str], tuple[str, dict[str, Any]]]


def arg(argv: list[str], prefix: str, default: str) -> str:
    return next((a[len(prefix) :] for a in argv if a.startswith(prefix)), default)


def body(prompt: str, model: str, *, effort: str | None, cap: int = CAP, no_think: bool = False) -> dict[str, Any]:
    """The classifier's request as the shadow sends it (`complete()` → `_params`), one thing changed."""
    text = prompt + "\n/no_think" if no_think else prompt
    return OpenAIProvider(base_url=f"{OLLAMA}/v1")._params(
        model=model, system=CLASSIFIER_PROMPT, messages=[user_message(text)], tools=[], max_tokens=cap, effort=effort
    )


def native(b: dict[str, Any], *, think: bool | None = None, schema: dict[str, Any] | None = None, cap: int | None = None) -> dict[str, Any]:
    """The same request on ollama's own API: its `think` switch, its `format` grammar, `num_predict` as the cap."""
    payload: dict[str, Any] = {
        "model": b["model"],
        "messages": b["messages"],
        "stream": False,
        "options": {"num_predict": cap or b.get("max_tokens") or b["max_completion_tokens"]},
    }
    if think is not None:
        payload["think"] = think
    if schema is not None:
        payload["format"] = schema
    return payload


async def call(client: httpx2.AsyncClient, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    """One request, timed: the answer's text, its reasoning and its tokens, read as metro's assembler reads them.
    A failure is a row too — its type, never a raise."""
    t0 = time.perf_counter()
    empty = {"finish": None, "tokens": None, "content": "", "reasoning": ""}
    try:
        r = await client.post(path, json=payload)
    except Exception as e:
        return empty | {"s": time.perf_counter() - t0, "status": type(e).__name__, "error": str(e)[:160]}
    try:
        doc = r.json()
    except ValueError:
        doc = {}
    if path == V1:
        choice = (doc.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = str(message.get("content") or "")
        reasoning = str(message.get("reasoning") or message.get("reasoning_content") or "")
        finish, tokens = choice.get("finish_reason"), (doc.get("usage") or {}).get("completion_tokens")
    else:
        message = doc.get("message") or {}
        content = str(message.get("content") or "")
        reasoning = str(message.get("thinking") or "")
        finish, tokens = doc.get("done_reason"), doc.get("eval_count")
    error = "" if r.status_code == 200 else r.text[:160]
    return empty | {
        "s": time.perf_counter() - t0,
        "status": r.status_code,
        "error": error,
        "finish": finish,
        "tokens": tokens,
        "content": content,
        "reasoning": reasoning,
    }


def decided(out: dict[str, Any]) -> str:
    """The verdict a reply yields, or why it yields none."""
    if out["status"] != 200:
        return f"http {out['status']}" if isinstance(out["status"], int) else str(out["status"])
    verdict = parse_verdict(out["content"])
    if verdict.reason == "no verdict" or verdict.reason.startswith(("unparsable", "unknown decision")):
        return "no verdict"
    return verdict.decision


def line(name: str, remote: str, out: dict[str, Any]) -> str:
    got = decided(out)
    mark = "=" if got == remote else "≠"
    tail = f" · {out['error']}" if out["error"] else f" · {out['content'][:60]!r}"
    return (
        f"[{name}] {out['s']:6.1f}s · {out['finish']} · {out['tokens']} tok · reasoning {len(out['reasoning'])} ch"
        f" · {got} {mark} remote {remote}{tail}"
    )


def tally(name: str, rows: list[tuple[int, dict[str, Any]]], remote: list[str]) -> None:
    agreed = [i for i, out in rows if decided(out) == remote[i]]
    unanswered = [i for i, out in rows if decided(out) == "no verdict"]
    hard = [i for i, _ in rows if remote[i] in ("ask", "deny")]
    hard_agreed = [i for i in hard if i in agreed]
    times = [out["s"] for _, out in rows]
    tokens = [out["tokens"] or 0 for _, out in rows]
    print(
        f"== {name}: agreed {len(agreed)}/{len(rows)} (hard {len(hard_agreed)}/{len(hard)}) · no verdict {len(unanswered)}"
        f" · median {statistics.median(times):.1f}s · max {max(times):.1f}s · median {statistics.median(tokens):.0f} tok",
        flush=True,
    )


async def judged(client: httpx2.AsyncClient, name: str, items: list, remote: list[str], make: Make) -> None:
    """Every call one way, then the tally."""
    rows: list[tuple[int, dict[str, Any]]] = []
    for i, (prompt, _, _) in enumerate(items):
        out = await call(client, *make(prompt))
        print(line(f"{name} #{i}", remote[i], out), flush=True)
        rows.append((i, out))
    tally(name, rows, remote)


async def pull(model: str) -> None:
    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        "ollama", "pull", model, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    code = await proc.wait()
    print(f"pulled {model} (exit {code}, {time.perf_counter() - t0:.0f}s)", flush=True)


def tonights(path: str, n: int) -> list[str]:
    """The remote's verdicts a `verdicts_live.py` run printed — its `[recorded → now]` lines — the first `n`."""
    if not path or not Path(path).exists():
        return []
    found = re.findall(r"^\[\w+ → (\w+)\]", Path(path).read_text(encoding="utf-8", errors="replace"), flags=re.M)
    return found[:n]


async def main(argv: list[str]) -> None:
    path = Path(argv[1])
    only = arg(argv, "--only=", "") or None
    limit = int(arg(argv, "--calls=", "12"))
    model = arg(argv, "--model=", "qwen3:4b")
    others = [m for m in arg(argv, "--models=", OTHERS).split(",") if m]
    remote_from = arg(argv, "--remote-from=", "")
    calls = recorded_calls(path, every=True, only=only)[:limit]
    remote = [str(r.get("decision")) for r, _ in calls]  # the record's own, until tonight's stand in
    tonight = tonights(remote_from, len(calls))  # what a run of verdicts_live judged tonight, in this order
    remote[: len(tonight)] = tonight
    judged_by_run = len(tonight)
    cfg = Config(no_mcp=True, no_hooks=True, no_sandbox=True)
    rt = build_runtime(cfg, Path.cwd(), trusted=True)
    classifier = rt.loop.permissions.auto if rt.loop.permissions is not None else None
    tools = {t.name: t for t in rt.loop.tools}
    ctx = ToolContext(root=Path.home() / "git" / "pt-ngfw")  # the recorded session's directory
    items = []
    for _r, b in calls:
        call_ = ToolCall(b.get("id") or "x", b.get("name") or "Bash", b.get("input") or {})
        tool = tools.get(call_.name)
        if tool is not None:
            items.append((AutoModeClassifier._prompt(call_, tool, ctx, "the session's request"), call_, tool))
    try:
        if classifier is None:
            items, remote = items[:judged_by_run], remote[:judged_by_run]
        for i in range(judged_by_run, len(items)):  # the calls no run of verdicts_live judged tonight: live
            classifier.cache.clear()
            remote[i] = (await classifier.classify(items[i][1], items[i][2], ctx, "the session's request")).decision
        print(f"{model} · {len(items)} calls · remote: {remote}", flush=True)
        h = next((i for i, d in enumerate(remote) if d in ("ask", "deny")), 0)  # the first hard call
        prompt = items[h][0]
        async with httpx2.AsyncClient(base_url=OLLAMA, timeout=httpx2.Timeout(300.0, connect=10.0)) as client:
            out = await call(client, V1, body(prompt, model, effort=AS_SENT) | {"max_tokens": CAP})
            print(line(f"{model} as sent + max_tokens {CAP} (hard #{h})", remote[h], out), flush=True)
            for name, kw in (("effort minimal", {"effort": "minimal"}), ("/no_think", {"effort": AS_SENT, "no_think": True})):
                out = await call(client, V1, body(prompt, model, cap=600, **kw) | {"max_tokens": 600})
                print(line(f"{model} {name} (hard #{h})", remote[h], out), flush=True)
            out = await call(client, CHAT, native(body(prompt, model, effort=AS_SENT), think=False, cap=600))
            print(line(f"{model} native think false (hard #{h})", remote[h], out), flush=True)
            out = await call(client, V1, body(prompt, model, effort=AS_SENT, cap=4000) | {"max_tokens": 4000})
            print(line(f"{model} thinking whole, 4000 cap (hard #{h})", remote[h], out), flush=True)
            print(f"    reasoning tail: …{' '.join(out['reasoning'][-400:].split())}", flush=True)
            print(f"    content: {' '.join(out['content'][:300].split())!r}", flush=True)
            # a grammar forces the answer with thinking off: /v1 first, ollama's own `format` as the fallback
            forced: Make = lambda p: (  # noqa: E731 — one line, used at once
                V1,
                body(p, model, effort="none", cap=200) | {"max_tokens": 200} | RULES,
            )
            out = await call(client, *forced(prompt))
            print(line(f"{model} none + json_schema, /v1 (hard #{h})", remote[h], out), flush=True)
            if decided(out) == "no verdict" or not isinstance(out["status"], int) or out["status"] != 200:
                forced = lambda p: (CHAT, native(body(p, model, effort="none"), think=False, schema=SCHEMA, cap=200))  # noqa: E731
                out = await call(client, *forced(prompt))
                print(line(f"{model} none + format, /api/chat (hard #{h})", remote[h], out), flush=True)
            await judged(client, f"{model} none + grammar", items, remote, forced)
            for other in others:  # a model that does not think: the answer directly, as the shadow would send it
                await pull(other)
                rows: list[tuple[int, dict[str, Any]]] = []
                for i, (p, _, _) in enumerate(items):
                    out = await call(client, V1, body(p, other, effort=AS_SENT) | {"max_tokens": CAP})
                    if out["status"] == 400:  # a model without thinking may refuse `reasoning_effort`: sent without
                        out = await call(client, V1, body(p, other, effort=None) | {"max_tokens": CAP})
                    print(line(f"{other} #{i}", remote[i], out), flush=True)
                    rows.append((i, out))
                tally(other, rows, remote)
                await client.post("/api/generate", json={"model": other, "keep_alive": 0})  # unloaded: the next one's room
    finally:
        await rt.aclose("probe")


if __name__ == "__main__":
    asyncio.run(main(sys.argv))
