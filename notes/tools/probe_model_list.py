"""Probe: which endpoint lists the models of Z.ai's Anthropic-compatible API.

Read-only GETs with the key metro's own config resolves (`ProviderConfig.resolve_key`, the
path every turn takes); the key is never printed. The candidates:
  1. the SDK's own `client.models.list()` (GET <base>/v1/models)
  2. the OpenAI-compatible API's `GET /api/paas/v4/models`
"""

import asyncio

import anthropic
import httpx2

from metro.config import load_config


async def main() -> None:
    pc = load_config().active_provider()
    key = pc.resolve_key()
    base = pc.base_url
    client = anthropic.AsyncAnthropic(auth_token=key, base_url=base, max_retries=0)
    try:
        page = await client.models.list(limit=100)
        print(f"SDK models.list: ok, {len(page.data)} models")
        for m in page.data:
            print("  ", m.id, "|", m.display_name, "|", m.created_at)
        print("  has_more:", page.has_more, "| first_id:", page.first_id, "| last_id:", page.last_id)
    except Exception as e:
        print("SDK models.list: FAIL", type(e).__name__, str(e)[:300])
    await client.close()

    headers = {"Authorization": f"Bearer {key}", "x-api-key": key, "anthropic-version": "2023-06-01"}
    async with httpx2.AsyncClient(timeout=20) as http:
        for url in (
            f"{base}/v1/models",
            "https://api.z.ai/api/paas/v4/models",
            "https://api.z.ai/api/coding/paas/v4/models",
        ):
            try:
                r = await http.get(url, headers=headers)
                print(f"\nGET {url} -> {r.status_code} {r.headers.get('content-type', '')}")
                body = r.text
                print(body[:2500] + ("…" if len(body) > 2500 else ""))
            except Exception as e:
                print(f"\nGET {url} -> EXC {type(e).__name__} {str(e)[:200]}")


if __name__ == "__main__":
    asyncio.run(main())
