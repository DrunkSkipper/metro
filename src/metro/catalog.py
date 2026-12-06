"""The provider's models as `/model` offers them: fetched through `Provider.list_models`, kept five
minutes, one request shared by everyone who asks while one is under way. A failed fetch keeps the
last good list and carries its reason — a dead endpoint is hit once per TTL, never per keystroke.

Z.ai serves the Models API on its Anthropic-compatible base (`GET {base_url}/v1/models`, probed
2026-12-06; the user: "models should be available from api endpoint(find one for z.ai)").
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from metro.types import ModelInfo

TTL_S = 300.0


@dataclass
class ModelList:
    """What the last fetch left: the models (newest released first) and, after a failure, why. An
    error never empties `models` — the list as it was stays, with the reason beside it."""

    models: list[ModelInfo] = field(default_factory=list)
    error: str = ""
    fetched_at: float = 0.0  # monotonic: when the endpoint was last asked, well or badly


class ModelCatalog:
    def __init__(self, fetch: Callable[[], Awaitable[list[ModelInfo]]], *, ttl: float = TTL_S) -> None:
        self._fetch = fetch
        self.ttl = ttl
        self._list = ModelList()
        self._task: asyncio.Task[None] | None = None
        self.on_update: Callable[[], None] | None = None  # a fetch landed: the REPL re-offers the list

    def peek(self) -> ModelList:
        """What is had, at once — the completion's source: it never waits."""
        return self._list

    def stale(self) -> bool:
        return time.monotonic() - self._list.fetched_at >= self.ttl

    def warm(self) -> None:
        """Fetch behind the UI if stale (the completion's first `/model ` starts it). No running loop:
        nothing — the command's own `get` fetches for itself."""
        if self.stale():
            self._start()

    def _start(self) -> None:
        if self._task is None:
            try:
                self._task = asyncio.create_task(self._run())
            except RuntimeError:  # no running loop
                self._task = None

    async def get(self, *, refresh: bool = False) -> ModelList:
        """The list, asked for afresh when stale — always when `refresh` — and one request for every
        caller that arrives while one is under way. A caller that gives up (Ctrl-C) does not take the
        shared fetch with it."""
        if refresh or self.stale():
            self._start()
        if self._task is not None:
            await asyncio.shield(self._task)
        return self._list

    async def _run(self) -> None:
        try:
            models = await self._fetch()
            self._list = ModelList(models=list(models), fetched_at=time.monotonic())
        except Exception as e:  # the endpoint's word is the reason; the last good list stays
            self._list.error = f"{type(e).__name__}: {e}"[:200]
            self._list.fetched_at = time.monotonic()  # asked again after the TTL, or on `/model refresh`
        finally:
            self._task = None
        if self.on_update is not None:
            self.on_update()
