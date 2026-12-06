"""Provider protocol, errors, and the retry policy metro owns (the SDK client runs with
max_retries=0)."""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol, runtime_checkable

from metro.types import Message, ModelInfo, ProviderEvent, ToolSpec


class ProviderError(Exception):
    retryable = False
    retry_after: str | None = None  # the server's Retry-After header, when it sent one


class RetryableProviderError(ProviderError):
    retryable = True


@runtime_checkable
class Provider(Protocol):
    def stream(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> AsyncIterator[ProviderEvent]: ...

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        max_tokens: int,
        on_text: Callable[[str], None] | None = None,
    ) -> Message: ...

    async def list_models(self) -> list[ModelInfo]: ...


def backoff_delay(attempt: int, *, base: float = 1.0, cap: float = 30.0) -> float:
    return min(base * 2 ** (attempt - 1), cap) + random.uniform(0, 0.5)


async def retry_call[T](
    fn: Callable[[], Awaitable[T]],
    *,
    on_retry: Callable[[int, float, str], None] | None = None,
    max_attempts: int = 6,
    sleep: Callable[[float], Awaitable[None]] | None = None,  # resolved per call (tests patch it)
    delay: Callable[[int], float] = backoff_delay,
) -> T:
    """Retry a non-streaming call on retryable provider errors (pattern of mr_writer's glm.py)."""
    for attempt in range(1, max_attempts + 1):
        try:
            return await fn()
        except ProviderError as e:
            if not e.retryable or attempt == max_attempts:
                raise
            wait = delay(attempt)
            if on_retry is not None:
                on_retry(attempt, wait, str(e))
            await (sleep or asyncio.sleep)(wait)
    raise AssertionError("unreachable")


class StreamInterrupted(ProviderError):
    """Failure after visible output — retrying would duplicate text already on screen."""


def wrap_stream_error(e: ProviderError, shown: bool) -> ProviderError:
    """`shown`: text was streamed in this attempt. Thinking alone does not count — it is buffered,
    never on screen — so a failure after it stays retryable (`AgentLoop._stream`, 2026-12-05)."""
    if shown and e.retryable:
        return StreamInterrupted(str(e))
    return e
