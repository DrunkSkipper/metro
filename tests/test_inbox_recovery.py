"""The inbox's recovery when the dead daemon's close does not end (2026-12-18).

The daemon was rebuilt under a running REPL. Its turn-side client came back in minutes; its inbox did not:
`telegram: the inbox's poll failed — RuntimeError: MCP server 'telegram' is not connected (retrying in 60s)`,
every 60 s, for good. The one recovery path there is `mark_dead` → `connect_all` → the poll again, and its
close is bounded by `DEAD_CLOSE_S` precisely because the SDK's `terminate_session` may hang. `test_mcp.py`
covers the close that ends; this file covers the one that does not.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from metro.mcp_client import MCPManager, ServerSpec
from metro.telegram_ui import TelegramInbox

POLL_FIXTURE = Path(__file__).parent / "fixtures" / "servers" / "poll_mcp_server.py"


class Sink:
    """stderr as a list: what the inbox prints there, kept for the test."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def write(self, s: str) -> int:
        if s.strip():
            self.lines.append(s.strip())
        return len(s)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


@pytest.fixture
async def hung_manager(tmp_path: Path) -> AsyncIterator[MCPManager]:
    """A real `MCPManager` whose stack close never ends — as the real one hangs: inside `stack.aclose()`, in
    the owner task (the SDK's `terminate_session` awaiting a DELETE nobody answers). The real `_aclose` runs
    and detaches the stack first; what parks is a callback the stack itself runs. Everything else is the real
    code: the owner task, `_drop_dead`, `_connect_all`, `_request`.
    The teardown lets the parked close go and opens its gate, so the owner still on that close finishes it
    in its own task, then closes the manager as any test does."""
    manager = MCPManager([ServerSpec("telegram", sys.executable, [str(POLL_FIXTURE)])], log_dir=tmp_path / "logs")
    real_connect = manager._connect_all
    parked: list[asyncio.Task] = []

    async def connect_and_park_on_close() -> list:
        tools = await real_connect()
        assert manager._stack is not None
        never = asyncio.Event()  # set at the teardown: until then the stack's close does not return
        manager._hung_never = never  # type: ignore[attr-defined]
        # last in, first out: this runs before the stack's own exits, so their close waits on it — awaited,
        # as a callback must be (`callback` would drop the coroutine unawaited: 2026-12-18, the test then passed
        # for the wrong reason)
        manager._stack.push_async_callback(_park, never, parked)
        return tools

    manager._connect_all = connect_and_park_on_close  # type: ignore[method-assign]
    try:
        yield manager
    finally:
        for task in parked:
            task.cancel()
        if getattr(manager, "_hung_never", None) is not None:
            manager._hung_never.set()  # type: ignore[attr-defined]
        await asyncio.sleep(0.05)  # the owner let go on the hung close lands it now, in its own task
        await asyncio.wait_for(manager.aclose(), 10)


async def _park(never: asyncio.Event, parked: list[asyncio.Task]) -> None:
    """A callback on the stack that never returns: the stack's `aclose` waits here, in the owner task."""
    parked.append(asyncio.current_task())  # type: ignore[arg-type]
    await never.wait()


async def _until(cond: Callable[[], bool], limit: float = 5.0, say: Callable[[], str] = lambda: "") -> None:
    """A bounded wait on a condition: never a bare sleep. `say` is what the test knows at the deadline."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while not cond():
        if loop.time() > deadline:
            raise TimeoutError(f"not reached in time — {say()}")
        await asyncio.sleep(0.01)


async def test_a_close_that_outlives_its_bound_still_ends_in_a_reconnect(hung_manager: MCPManager) -> None:
    """The server dies, the bounded close gives up, and the reconnect `connect_all` queues behind it must still
    land. Before the fix `connect_all()` never returned: its reconnect was queued to the owner still on the
    hung close, and the inbox answered `is not connected` every 60 s for good."""
    manager = hung_manager
    tools = {t.name: t for t in await manager.connect_all()}
    assert manager.connected and manager.dead == []
    out = await tools["mcp__telegram__die"].run({}, None)  # type: ignore[arg-type]
    assert out.is_error and manager.dead == ["telegram"]  # the transport died under a call: marked

    manager.DEAD_CLOSE_S = 0.2  # the bound, short for the test
    await asyncio.wait_for(manager.connect_all(), 5)  # gives up on the close at the bound, as designed

    out = await manager.call("telegram", "poll_telegram", {})
    assert not out.is_error and out.content == "[]", (out.content, manager.dead, list(manager._clients))
    assert manager.connected and manager.dead == []


async def test_the_inbox_comes_back_to_polling_after_a_hung_close(hung_manager: MCPManager, monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop itself (`TelegramInbox._run`) over the real manager: the daemon dies under a poll, the close
    hangs past its bound, and the inbox must poll again on the new client — never the 60 s ladder of
    `is not connected`."""
    manager = hung_manager
    manager.DEAD_CLOSE_S = 0.2
    tools = {t.name: t for t in await manager.connect_all()}
    sink = Sink()
    monkeypatch.setattr(sys, "stderr", sink)  # the line the user saw drawn above the prompt
    inbox = TelegramInbox(manager, "S", on_input=lambda t: None, on_callback=lambda r: None, pulse_seconds=0.01)
    inbox.poll_seconds = 0  # an int on the wire: the daemon's schema refuses a fraction at the server
    inbox.daemon_poll_cap_s = 0.01
    inbox.poll_grace_s = 5.0  # a poll through a real stdio handshake takes its time: not the daemon-gone bound
    inbox.start()
    state = lambda: f"polls={inbox.polls} dead={manager.dead} clients={list(manager._clients)} stderr={sink.lines[-2:]}"  # noqa: E731
    try:
        await _until(lambda: inbox.polls >= 2, say=state)  # polling on the first client
        await tools["mcp__telegram__die"].run({}, None)  # type: ignore[arg-type]  # the daemon goes: the next poll finds the transport dead
        await _until(lambda: inbox.polls >= 4, limit=10, say=state)  # the reopen, then polls on the new client
    finally:
        inbox.stop()
    not_connected = [ln for ln in sink.lines if "is not connected" in ln]
    assert not not_connected, not_connected[-3:]
