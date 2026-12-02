"""The Telegram front-end on a fake bus: turns, live status, permission buttons, commands."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, FakeProvider, FakeTool, Say

from metro.app import Runtime, build_runtime
from metro.config import Config
from metro.telegram_ui import Bus, MCPBus, TelegramFrontend, unwrap_quote

CHAT = "4242"


class FakeBus(Bus):
    def __init__(self) -> None:
        self.updates: asyncio.Queue[list[dict[str, Any]]] = asyncio.Queue()
        self.sent: list[tuple[str, str | None]] = []
        self.status: list[str] = []
        self.edits: list[tuple[int, str]] = []
        self.asks: list[tuple[str, list[tuple[str, str]]]] = []
        self.answers: list[tuple[str, str | None]] = []
        self.next_id = 100
        self.started = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        return None

    async def poll(self, seconds: int) -> list[dict[str, Any]]:
        try:
            return await asyncio.wait_for(self.updates.get(), 0.05)
        except TimeoutError:
            return []

    async def send(self, text: str, header: str | None = None) -> None:
        self.sent.append((text, header))

    async def post_status(self, text: str) -> int:
        self.next_id += 1
        self.status.append(text)
        return self.next_id

    async def edit(self, message_id: int, text: str) -> bool:
        self.edits.append((message_id, text))
        return True

    async def ask(self, text: str, buttons: list[tuple[str, str]]) -> int:
        self.next_id += 1
        self.asks.append((text, buttons))
        return self.next_id

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        self.answers.append((callback_id, text))

    def push_message(self, text: str, chat: str = CHAT) -> None:
        self.updates.put_nowait([{"kind": "message", "chat_id": chat, "message_id": 1, "text": text, "date": 0}])

    def push_callback(self, data: str, chat: str = CHAT) -> None:
        self.updates.put_nowait(
            [
                {
                    "kind": "callback",
                    "callback_id": "cb1",
                    "chat_id": chat,
                    "message_id": 5,
                    "data": data,
                }
            ]
        )

    def texts(self) -> list[str]:
        return [t for t, _ in self.sent]


async def wait_until(pred, limit: float = 5.0) -> None:
    """Poll a condition with a deadline (the bus has no event to await on)."""
    async with asyncio.timeout(limit):
        while not pred():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


class Harness:
    def __init__(self, tmp_path: Path, script: list, tools: list | None = None, **kw: Any) -> None:
        self.cfg = replace(
            Config(),
            permission_mode="ask",
            telegram={**Config().telegram, **kw.pop("telegram", {})},
        )
        self.fake = FakeProvider(script)
        self.tools = tools or []
        self.bus = FakeBus()
        self.runtimes: list[Runtime] = []
        self.frontend = TelegramFrontend(
            self.cfg,
            tmp_path / "work",
            bus=self.bus,
            allowed_chats=[CHAT],
            allowed_dirs=[tmp_path],
            state_file=tmp_path / "telegram.json",
            runtime_factory=self.factory,
            permission_timeout=kw.get("permission_timeout", 300.0),
            status_interval=kw.get("status_interval", 0.2),
        )
        self.task: asyncio.Task | None = None

    def factory(self, cwd: Path, chat_id: str, session_id: str | None, mode: str) -> Runtime:
        rt = build_runtime(
            replace(self.cfg, permission_mode=mode),
            cwd,
            provider=self.fake,
            frontend="telegram",
            chat_id=chat_id,
        )
        for t in self.tools:
            rt.loop.tools.add(t)
        self.runtimes.append(rt)
        return rt

    async def start(self) -> Harness:
        (self.frontend.cwd).mkdir(parents=True, exist_ok=True)
        self.task = asyncio.create_task(self.frontend.run())
        await asyncio.sleep(0.02)
        return self

    async def stop(self) -> int:
        self.frontend.stopping.set()
        assert self.task is not None
        return await asyncio.wait_for(self.task, 5)


async def test_message_runs_a_turn_with_live_status(tmp_path: Path) -> None:
    h = await Harness(tmp_path, [Say("Hello from metro")]).start()
    h.bus.push_message("hi")
    await wait_until(lambda: any("✅" in t for _, t in h.bus.edits))
    assert "Hello from metro" in h.bus.texts()
    assert h.bus.status and "streaming…" in h.bus.status[0]
    code = await h.stop()
    assert code == 0 and h.bus.started
    bindings = json.loads((tmp_path / "telegram.json").read_text())
    assert bindings[CHAT]["session_id"] == h.runtimes[0].session.id and bindings[CHAT]["mode"] == "ask"


async def test_permission_buttons_allow_deny_and_timeout(tmp_path: Path) -> None:
    tool = FakeTool("write_file", output="Wrote")
    h = await Harness(
        tmp_path,
        [
            Call("write_file", {"text": "a.txt"}),
            Say("done"),
            Call("write_file", {"text": "b.txt"}),
            Say("again"),
            Call("write_file", {"text": "c.txt"}),
            Say("third"),
        ],
        tools=[tool],
        permission_timeout=0.3,
    ).start()
    h.bus.push_message("one")
    await wait_until(lambda: bool(h.bus.asks))
    text, buttons = h.bus.asks[-1]
    assert "write_file" in text and [b[0] for b in buttons] == ["Allow", "Deny", "Always (session)"]
    call_id = buttons[0][1].split(":", 1)[1]
    h.bus.push_callback(f"allow:{call_id}")
    await wait_until(lambda: "done" in h.bus.texts())
    assert tool.calls == [{"text": "a.txt"}] and h.bus.answers[-1] == (
        "cb1",
        "Allow",
    )
    assert any("ALLOW" in t for _, t in h.bus.edits)
    h.bus.push_message("two")
    await wait_until(lambda: len(h.bus.asks) == 2)
    h.bus.push_callback("deny:" + h.bus.asks[-1][1][0][1].split(":", 1)[1])
    await wait_until(lambda: "again" in h.bus.texts())
    assert len(tool.calls) == 1 and any("DENY" in t for _, t in h.bus.edits)
    h.bus.push_message("three")
    await wait_until(lambda: "third" in h.bus.texts())
    assert any("TIMEOUT" in t for _, t in h.bus.edits) and len(tool.calls) == 1
    await h.stop()


async def test_always_grants_for_the_session(tmp_path: Path) -> None:
    tool = FakeTool("write_file", output="Wrote")
    h = await Harness(
        tmp_path,
        [
            Call("write_file", {"text": "a"}),
            Say("one"),
            Call("write_file", {"text": "b"}),
            Say("two"),
        ],
        tools=[tool],
    ).start()
    h.bus.push_message("go")
    await wait_until(lambda: bool(h.bus.asks))
    h.bus.push_callback("always:" + h.bus.asks[-1][1][0][1].split(":", 1)[1])
    await wait_until(lambda: "one" in h.bus.texts())
    h.bus.push_message("again")
    await wait_until(lambda: "two" in h.bus.texts())
    assert len(h.bus.asks) == 1 and len(tool.calls) == 2
    await h.stop()


async def test_stop_cancels_a_running_turn(tmp_path: Path) -> None:
    gate = asyncio.Event()
    slow = FakeTool("Bash", block=gate)
    h = await Harness(tmp_path, [Call("Bash", {"text": "sleep 100"}), Say("never")], tools=[slow]).start()
    h.bus.push_message("run")
    await wait_until(lambda: bool(h.bus.asks))
    h.bus.push_callback("allow:" + h.bus.asks[-1][1][0][1].split(":", 1)[1])
    await wait_until(lambda: h.runtimes[0].loop._active_tools == 1)
    h.bus.push_message("/stop")
    await wait_until(lambda: any("cancelled" in t for _, t in h.bus.edits))
    assert "cancelling the running turn" in h.bus.texts() and "never" not in h.bus.texts()
    assert h.runtimes[0].loop.messages[-1].tool_results()[0].is_error
    await h.stop()


async def test_commands_and_safety(tmp_path: Path) -> None:
    tool = FakeTool("write_file", output="Wrote")
    h = await Harness(
        tmp_path,
        [Call("write_file", {"text": "a"}), Say("wrote"), Say("answered")],
        tools=[tool],
    ).start()
    h.bus.push_message("hi", chat="999")
    await asyncio.sleep(0.1)
    assert h.bus.texts() == [] and h.runtimes == []  # unknown chat ignored
    h.bus.push_message("/help")
    await wait_until(lambda: any("/start" in t for t in h.bus.texts()))
    h.bus.push_message("/mode yolo")
    await wait_until(lambda: "mode set to yolo" in h.bus.texts())
    h.bus.push_message("/cd /etc")
    await wait_until(lambda: any("not allowed" in t for t in h.bus.texts()))
    h.bus.push_message("/nope")
    await wait_until(lambda: any("unknown command" in t for t in h.bus.texts()))
    h.bus.push_message("/mode@somebot ask")
    await wait_until(lambda: "mode set to ask" in h.bus.texts())
    h.bus.push_message("/mode yolo")
    await wait_until(lambda: h.bus.texts().count("mode set to yolo") == 2)
    h.bus.push_message("write it")  # yolo: no buttons
    await wait_until(lambda: "wrote" in h.bus.texts())
    assert h.bus.asks == [] and tool.calls
    h.bus.push_message("> line one\n> line two")
    await wait_until(lambda: "answered" in h.bus.texts())
    assert h.fake.requests[-1]["messages"][-1].text == "line one\nline two"
    await h.stop()


async def test_start_and_new_without_a_prompt_save_no_session(tmp_path: Path) -> None:
    """/start and /new each prepare a session; without a prompt neither reaches the disk (the
    binding names the live one; a restart finds it missing and starts fresh). The first prompt
    saves the one that runs it."""
    from metro.session import list_sessions

    h = await Harness(tmp_path, [Say("saved now")]).start()
    try:
        h.bus.push_message("/start")
        await wait_until(lambda: any(" ready · cwd" in t for t in h.bus.texts()))
        h.bus.push_message("/new")
        await wait_until(lambda: any(t.startswith("new session") for t in h.bus.texts()))
        assert len(h.runtimes) == 2 and not h.runtimes[0].session.path.exists()
        assert list_sessions() == []
        h.bus.push_message("hi")
        await wait_until(lambda: any("saved now" in t for t in h.bus.texts()))
        assert [m.id for m in list_sessions()] == [h.runtimes[1].session.id]
    finally:
        await h.stop()


async def test_queued_messages_run_in_order(tmp_path: Path) -> None:
    gate = asyncio.Event()
    slow = FakeTool("slow", block=gate)
    h = await Harness(tmp_path, [Call("slow", {"text": "1"}), Say("first"), Say("second")], tools=[slow]).start()
    h.bus.push_message("one")
    await wait_until(lambda: bool(h.bus.asks))
    h.bus.push_callback("allow:" + h.bus.asks[-1][1][0][1].split(":", 1)[1])
    await wait_until(lambda: h.runtimes[0].loop._active_tools == 1)
    h.bus.push_message("two")
    await asyncio.sleep(0.1)
    assert "second" not in h.bus.texts() and h.runtimes[0].loop.turn == 1
    gate.set()
    await wait_until(lambda: "second" in h.bus.texts())
    assert h.bus.texts().index("first") < h.bus.texts().index("second") and h.runtimes[0].loop.turn == 2
    await h.stop()


def test_mcp_bus_poller_command_normal_and_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    """The private poller is `python -m metro.telegram_mcp --poll` from an install; a frozen build
    (PyInstaller) is its own interpreter and has no `-m`, so it is `metro mcp telegram --poll`."""
    normal = MCPBus("t").manager.specs[0]
    assert normal.command == sys.executable
    assert normal.args[:3] == ["-m", "metro.telegram_mcp", "--poll"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    bus = MCPBus("t", chat_id_file=Path("ids"), allowed_chats=["1"], learn_first_chat=True)
    spec = bus.manager.specs[0]
    assert spec.command == sys.executable
    assert spec.args == [
        "mcp",
        "telegram",
        "--poll",
        "--chat-id-file",
        "ids",
        "--allow",
        "1",
        "--learn",
    ]


def test_unwrap_quote() -> None:
    assert unwrap_quote("> a\n> b") == "a\nb"
    assert unwrap_quote("> a\n\n> b") == "a\n\nb"
    assert unwrap_quote("a\n> b") == "a\n> b"
    assert unwrap_quote("plain") == "plain"


_ = pytest
