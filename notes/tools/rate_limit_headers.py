"""What the endpoint says of its limits: the response headers of two small real requests — a one-shot message
and the models list — through metro's own client, config and key path (no key is named or printed).

    !host uv run python notes/tools/rate_limit_headers.py

Measured 2026-12-10 on z.ai (glm-5.4): nothing of limits on either answer — `date`, `content-type`, `x-log-id`,
`x-process-time`, `ga-traceid`, `set-cookie`, HSTS, `vary`, `alt-svc`. Only a refusal's `retry-after` speaks of
them, and the client already reads that one.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from metro import doctor
from metro.app import build_provider
from metro.cli import build_parser, load_cfg
from metro.provider import transport

HIDE = {"set-cookie", "authorization", "proxy-authenticate"}  # never printed, whatever they hold


def show(title: str, resp: Any) -> None:
    print(f"=== {title}: {resp.status_code}")
    for name in sorted(resp.headers, key=str.lower):
        if name.lower() in HIDE:
            print(f"  {name}: <hidden>")
            continue
        print(f"  {name}: {resp.headers[name][:160]}")


async def main() -> int:
    cfg = load_cfg(build_parser().parse_args([]))
    provider = build_provider(cfg)
    model = getattr(cfg, "model", "") or cfg.active_provider().model
    if not model:
        sys.exit("no model configured")
    wire = doctor.Wire(provider)
    body: dict[str, Any] = {"model": model, "max_tokens": 16, "messages": [{"role": "user", "content": "Say ok."}]}
    resp = await transport.send(provider.client, wire._request(body, stream=False))
    show(f"a one-shot message ({model})", resp)
    await resp.aread()
    await resp.aclose()
    req = transport.build_request(
        "GET", provider._url("/v1/models"), key=provider.key, auth=provider.auth, api_version=provider.api_version
    )
    resp = await transport.send(provider.client, req)
    show("the models list", resp)
    await resp.aread()
    await resp.aclose()
    await provider.close()
    return 0


sys.exit(asyncio.run(main()))
