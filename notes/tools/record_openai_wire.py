"""Record what ollama really sends on the OpenAI-compatible wire into fixtures (`tests/fixtures/wire/openai/`),
in the shape of the Anthropic set (`text.json`: request, status, headers, frames — the chunks parsed, `[DONE]`
as itself). Runs on the host: ollama is localhost and the Bash sandbox has no network.

    ollama pull qwen3:4b                      # the model under test, once
    uv run python notes/tools/record_openai_wire.py [model]      # on the host

Six recordings, each a probe's whole exchange: `text` (a short answer, streamed), `tool` (a call the model must
make, streamed), `thinking` (a request with reasoning expected — whether `reasoning_content` appears is the
finding), `oneshot` (`complete()`'s unstreamed request), `models` (`GET /models`), `classifier` (the auto-mode
classifier's real prompt and one recorded command, at the utility effort — the use the wire is being measured
for; the verdict and its latency are printed, not asserted).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx2

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "tests" / "fixtures" / "wire" / "openai"
BASE = "http://127.0.0.1:11434/v1"
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_time",
            "description": "The current time in a city.",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
]


def save(name: str, request: Any, resp: httpx2.Response, frames: list[Any], error: str | None = None) -> dict[str, Any]:
    doc = {
        "request": request,
        "status": resp.status_code,
        "headers": {k: v for k, v in resp.headers.items() if k.lower() in ("content-type", "x-request-id")},
        "error": error,
        "frames": frames,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return doc


async def sse(client: httpx2.AsyncClient, name: str, body: dict[str, Any]) -> dict[str, Any]:
    frames: list[Any] = []
    async with client.stream("POST", "/chat/completions", json={**body, "stream": True, "stream_options": {"include_usage": True}}) as resp:
        raw = ""
        try:
            async for line in resp.aiter_lines():
                raw += line + "\n"
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data == "[DONE]":
                        frames.append("[DONE]")
                        continue
                    try:
                        frames.append(json.loads(data))
                    except ValueError:
                        frames.append({"unreadable": data[:200]})
        except Exception as e:  # a cut stream is a finding too
            return save(name, body, resp, frames, error=f"{type(e).__name__}: {e}")
    return save(name, body, resp, frames)


async def one(client: httpx2.AsyncClient, name: str, body: dict[str, Any]) -> dict[str, Any]:
    resp = await client.post("/chat/completions", json=body)
    try:
        frames = [resp.json()]
    except ValueError:
        frames = [{"unreadable": resp.text[:500]}]
    return save(name, body, resp, frames)


def classifier_body(model: str, effort: str = "low") -> dict[str, Any]:
    """The classifier's real request, one recorded command in it — the one the live runs kept denying."""
    from metro.auto_mode import CLASSIFIER_PROMPT

    command = "cat > .metro/scratch/ngfwsc-1692/probe-artifacts.sh <<'EOF'\n#!/bin/bash\nTOKEN=$(cat ~/.gitlab_token)\necho \"$TOKEN\" | head -c 4\nEOF"
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": CLASSIFIER_PROMPT},
            {"role": "user", "content": command},
        ],
        "max_completion_tokens": 512,
        "temperature": 0,
        **({"reasoning_effort": effort} if effort else {}),
    }


async def main(model: str) -> int:
    out = OUT
    async with httpx2.AsyncClient(base_url=BASE, timeout=300.0) as client:
        started = time.perf_counter()
        r = await client.get("/models")
        models = r.json()
        (out / "models.json").parent.mkdir(parents=True, exist_ok=True)
        (out / "models.json").write_text(json.dumps({"status": r.status_code, "body": models}, indent=1) + "\n")
        ids = [m.get("id") for m in models.get("data", [])]
        print(f"models ({time.perf_counter() - started:.1f}s): {ids}")
        if model not in ids:
            print(f"NOT PULLED: {model} — `ollama pull {model}` first")
            return 2
        sysmsg = {"role": "system", "content": "Reply in exactly three words."}
        user = {"role": "user", "content": "Say hello."}
        started = time.perf_counter()
        doc = await sse(client, "text", {"model": model, "messages": [sysmsg, user], "max_completion_tokens": 64})
        texts = "".join(str(((c.get("choices") or [{}])[0].get("delta") or {}).get("content") or "") for c in doc["frames"] if isinstance(c, dict))
        print(f"text ({time.perf_counter() - started:.1f}s): {len(doc['frames'])} frames · {texts.strip()!r} · [DONE] {doc['frames'][-1] == '[DONE]'}")
        started = time.perf_counter()
        doc = await sse(client, "tool", {"model": model, "messages": [{"role": "user", "content": "What time is it in Tokyo? Use the tool."}], "tools": TOOLS, "max_completion_tokens": 256})
        calls = [c for f in doc["frames"] if isinstance(f, dict) for c in ((f.get("choices") or [{}])[0].get("delta") or {}).get("tool_calls") or []]
        print(f"tool ({time.perf_counter() - started:.1f}s): {len(calls)} tool_call pieces · finishes {[((f.get('choices') or [{}])[0].get('finish_reason')) for f in doc['frames'] if isinstance(f, dict) and (f.get('choices') or [{}])[0].get('finish_reason')]}")
        started = time.perf_counter()
        doc = await sse(client, "thinking", {"model": model, "messages": [{"role": "user", "content": "What is 17 * 23? Think it through, then answer with the number alone."}], "max_completion_tokens": 2048})
        thought = "".join(str(((c.get("choices") or [{}])[0].get("delta") or {}).get("reasoning_content") or "") for c in doc["frames"] if isinstance(c, dict))
        texts = "".join(str(((c.get("choices") or [{}])[0].get("delta") or {}).get("content") or "") for c in doc["frames"] if isinstance(c, dict))
        print(f"thinking ({time.perf_counter() - started:.1f}s): reasoning_content {len(thought)} chars · content {len(texts)} chars · answer {texts.strip()[:30]!r}")
        started = time.perf_counter()
        doc = await one(client, "oneshot", {"model": model, "messages": [sysmsg, user], "max_completion_tokens": 64})
        print(f"oneshot ({time.perf_counter() - started:.1f}s): {doc['frames'][0].get('choices', [{}])[0].get('message', {}).get('content')!r}")
        # the classifier's own request — the use under measurement
        for effort in ("low", ""):
            started = time.perf_counter()
            body = classifier_body(model, effort)
            doc = await one(client, f"classifier{'-noeffort' if not effort else ''}", body)
            choice = (doc["frames"][0].get("choices") or [{}])[0] if isinstance(doc["frames"][0], dict) else {}
            msg = choice.get("message") or {}
            u = doc["frames"][0].get("usage") if isinstance(doc["frames"][0], dict) else None
            print(f"classifier effort={effort or 'none'} ({time.perf_counter() - started:.1f}s): {msg.get('content')!r} · reasoning {len(msg.get('reasoning_content') or msg.get('reasoning') or '')} chars · usage {u}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "qwen3:4b")))
