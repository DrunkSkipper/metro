"""The wire's transport for metro's own API client: a request built (auth, headers, body) and a failure
classified -- over httpx2, with no SDK.

The frames themselves are httpx2.EventSource's (the SSE line decoding, multi-line `data:`, comments and
CRLF are that's, not metro's); what metro adds sits on either side of them. Every failure comes back as a
`ProviderError` (`base.py`): the classification is a function of the status and the body -- `RETRYABLE_STATUS`,
`RETRYABLE_ERROR_TYPES` -- never of a client library's classes, and a `retry-after` header rides along. A
transport that times out or drops is retryable, as the SDK's wrapped errors were
(`anthropic_provider.map_sdk_error`, until 2026-12-09).
"""

from __future__ import annotations

import json
from typing import Any

import httpx2

from metro.provider.base import ProviderError, RetryableProviderError

ANTHROPIC_BASE = "https://api.anthropic.com"
DEFAULT_API_VERSION = "2023-06-01"  # probed with this (wire_record.py, 2026-12-09): answered where the SDK sends 2026-10-21
USER_AGENT = "metro-api/1"

RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
RETRYABLE_ERROR_TYPES = {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}


class ApiError(Exception):
    """A response the endpoint refused (4xx, 5xx): its status, its body as it came, and `retry-after` when it
    sent one — the one header of a refusal the client reads (`doctor` quotes it, the loop's retry waits for it).
    Raised by the transport; the provider turns it into a `ProviderError`."""

    def __init__(self, status: int, body: Any, retry_after: str | None = None) -> None:
        super().__init__(f"HTTP {status}: {describe_body(body)}")
        self.status = status
        self.body = body if isinstance(body, dict) else None
        self.retry_after = retry_after


def classify(status: int, body: Any) -> bool:
    """Whether a failure is worth retrying: by status, else by the error's own type (a mid-stream
    `event: error` arrives on a 200: its type is all there is)."""
    etype = (body or {}).get("error", {}).get("type") if isinstance(body, dict) else None
    return status in RETRYABLE_STATUS or etype in RETRYABLE_ERROR_TYPES


def describe_body(body: Any) -> str:
    """The endpoint's own words for a failure: the error object's message, else its type, else the body."""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        return str(err.get("message") or err.get("type") or body)
    return str(body)[:400]


ERROR_LABELS = {  # the loop's error lines: a status in words
    400: "invalid request",
    401: "authentication",
    402: "billing",
    403: "permission",
    404: "not found",
    408: "timeout",
    409: "conflict",
    413: "too large",
    429: "rate limited",
    500: "server error",
    502: "bad gateway",
    503: "overloaded",
    504: "gateway timeout",
    529: "overloaded",
}


def auth_headers(key: str, auth: str) -> dict[str, str]:
    """The credential as the endpoint takes it — bearer or `x-api-key`; none at all without a key (a server on
    localhost asks none: the OpenAI-compatible wire, 2026-12-18)."""
    if not key:
        return {}
    return {"authorization": f"Bearer {key}"} if auth == "bearer" else {"x-api-key": key}


def build_request(
    method: str,
    url: str,
    *,
    key: str,
    auth: str,
    api_version: str | None = DEFAULT_API_VERSION,  # a wire's version header; None on a wire without one
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    accept: str = "application/json",
) -> httpx2.Request:
    """One request as the endpoint takes it: bearer or `x-api-key` by `auth` (nothing without a key),
    `anthropic-version` when the wire has one, JSON in -- and no telemetry: the SDK's dozen `X-Stainless-*`
    headers were its own, not the API's."""
    headers = {
        "accept": accept,
        "content-type": "application/json",
        "user-agent": USER_AGENT,
        **auth_headers(key, auth),
    }
    if api_version:
        headers["anthropic-version"] = api_version
    return httpx2.Request(method, url, headers=headers, params=params, json=json_body)


async def send(client: httpx2.AsyncClient, req: httpx2.Request) -> httpx2.Response:
    """Send it and refuse what is not a success: a refused status is an `ApiError` (its body whole), a
    transport that timed out or dropped is a retryable `ProviderError` -- named by httpx2's class, as the
    SDK's were. The response comes back unread (`stream=True`): the caller reads it."""
    try:
        resp = await client.send(req, stream=True)
    except httpx2.HTTPError as e:
        raise RetryableProviderError(f"{type(e).__name__}: {e}") from e
    if resp.status_code >= 400:
        try:
            parsed = json.loads(await resp.aread())
        except (ValueError, httpx2.HTTPError):
            parsed = None
        raise ApiError(resp.status_code, parsed, resp.headers.get("retry-after"))
    return resp


def to_provider_error(e: ApiError) -> ProviderError:
    """The endpoint's refusal as metro's: retryable by `classify`, `retry_after` kept, the message the
    endpoint's own."""
    cls = RetryableProviderError if classify(e.status, e.body) else ProviderError
    err = cls(f"HTTP {e.status} {ERROR_LABELS.get(e.status, '')}: {describe_body(e.body)}".strip())
    err.retry_after = e.retry_after
    return err
