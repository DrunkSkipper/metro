"""The Telegram front-end on a fake bus: turns, live status, permission buttons, commands."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, Fail, FakeProvider, FakeTool, Hold, Say, retryable

from metro.app import Runtime, build_runtime
from metro.config import Config
from metro.telegram_ui import (
    Bus,
    BusError,
    MCPBus,
    TelegramFrontend,
    TelegramInbox,
    question_answer,
    question_done,
    question_post,
    unwrap_quote,
)
from metro.types import QuestionOption, QuestionSpec, ToolUseBlock

CHAT = "4242"


class FakeBus(Bus):
    def __init__(self) -> None:
        self.updates: asyncio.Queue[list[dict[str, Any]]] = asyncio.Queue()
        self.sent: list[tuple[str, str | None]] = []
        self.status: list[str] = []
        self.edits: list[tuple[int, str]] = []
        self.cleared: list[bool] = []  # per edit: whether the keyboard was to go
        self.asks: list[tuple[str, list[tuple[str, str]]]] = []
        self.ask_flags: list[tuple[bool, bool]] = []  # per ask: (a button a row, a typed reply awaited)
        self.ask_ids: list[int] = []  # per ask: the message's id — what a reply to it names
        self.no_force_reply = False  # a daemon from before the flag: the call is refused
        self.answers: list[tuple[str, str | None]] = []
        self.pulses: list[int] = []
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

    async def edit(self, message_id: int, text: str, *, clear_keyboard: bool = False) -> bool:
        self.edits.append((message_id, text))
        self.cleared.append(clear_keyboard)
        return True

    async def ask(self, text: str, buttons: list[tuple[str, str]], *, one_a_row: bool = False, force_reply: bool = False) -> int:
        if force_reply and self.no_force_reply:
            raise BusError("error: unexpected argument force_reply")
        self.next_id += 1
        self.asks.append((text, buttons))
        self.ask_flags.append((one_a_row, force_reply))
        self.ask_ids.append(self.next_id)
        return self.next_id

    async def answer(self, callback_id: str, text: str | None = None) -> None:
        self.answers.append((callback_id, text))

    async def pulse(self, seconds: int) -> None:
        self.pulses.append(seconds)

    def push_message(self, text: str, chat: str = CHAT, reply_to: int | None = None, image: dict[str, Any] | None = None) -> None:
        rec: dict[str, Any] = {"kind": "message", "chat_id": chat, "message_id": 1, "text": text, "date": 0}
        if reply_to is not None:
            rec["reply_to"] = reply_to  # what it replies to: the daemon's record carries it
        if image is not None:
            rec["image"] = image  # a photo the daemon fetched (`Daemon._photo`)
        self.updates.put_nowait([rec])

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


_real_sleep = asyncio.sleep  # bound at import: `fast_sleep` makes the name an instant fake that never yields


async def wait_yielding(pred, limit: float = 5.0) -> None:
    """`wait_until` under `fast_sleep`: that fixture's sleep never yields, so a loop on it starves the task it
    waits for — and `asyncio.timeout` with it, the deadline's callback never running (2026-12-18: two tests
    spun to the phase timeout). This one sleeps for real between looks."""
    deadline = asyncio.get_running_loop().time() + limit
    while not pred():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError(f"not within {limit:.0f} s")
        await _real_sleep(0.01)


_LIVE: list[Harness] = []  # every started harness, stopped on teardown however the test ended


@pytest.fixture(autouse=True)
async def _stop_every_harness() -> AsyncIterator[None]:
    """A failed assert before `h.stop()` left the frontend's task polling and the runtime's MCP
    owner alive; pytest-asyncio's loop close then hung the worker forever, with no failure text
    (four times on 2026-12-03). Every harness is closed on teardown regardless; a test's own
    `stop()` is idempotent on the second call (the task is done)."""
    _LIVE.clear()
    yield
    for h in list(_LIVE):
        await h.stop()


class Harness:
    def __init__(
        self, tmp_path: Path, script: list, tools: list | None = None, provider: type[FakeProvider] | None = None, **kw: Any
    ) -> None:
        self.cfg = replace(
            Config(),
            permission_mode="ask",
            telegram={**Config().telegram, **kw.pop("telegram", {})},
        )
        self.fake = (provider or FakeProvider)(script)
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
        _LIVE.append(self)  # closed on teardown even if the test never reaches its `stop()`
        await asyncio.sleep(0.02)
        return self

    async def stop(self) -> int:
        self.frontend.stopping.set()
        assert self.task is not None
        if self.task.done():
            return 1 if self.frontend.errors else 0  # a second stop (the fixture's): nothing left to await
        try:
            return await asyncio.wait_for(self.task, 5)
        except TimeoutError:
            # a failed assert must never hang the worker: the frontend's task is torn down hard
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            for t in list(asyncio.all_tasks()):
                if t is not asyncio.current_task() and not t.done() and getattr(t.get_coro(), "__qualname__", "").startswith("MCPManager"):
                    t.cancel()
            return 1


async def test_message_runs_a_turn_with_live_status(tmp_path: Path) -> None:
    h = await Harness(tmp_path, [Say("Hello from metro")]).start()
    h.bus.push_message("hi")
    await wait_until(lambda: any("✅" in t for _, t in h.bus.edits))
    assert "Hello from metro" in h.bus.texts()
    assert h.bus.status and "thinking…" in h.bus.status[0]
    code = await h.stop()
    assert code == 0 and h.bus.started
    bindings = json.loads((tmp_path / "telegram.json").read_text())
    assert bindings[CHAT]["session_id"] == h.runtimes[0].session.id and bindings[CHAT]["mode"] == "ask"


async def test_permission_buttons_allow_deny_and_timeout(tmp_path: Path) -> None:
    tool = FakeTool("Write", output="Wrote")
    h = await Harness(
        tmp_path,
        [
            Call("Write", {"text": "a.txt"}),
            Say("done"),
            Call("Write", {"text": "b.txt"}),
            Say("again"),
            Call("Write", {"text": "c.txt"}),
            Say("third"),
        ],
        tools=[tool],
        permission_timeout=0.3,
    ).start()
    h.bus.push_message("one")
    await wait_until(lambda: bool(h.bus.asks))
    text, buttons = h.bus.asks[-1]
    assert "Write" in text and [b[0] for b in buttons] == ["Allow", "Deny", "Always (session)"]
    call_id = buttons[0][1].split(":", 1)[1]
    h.bus.push_callback(f"allow:{call_id}")
    await wait_until(lambda: "done" in h.bus.texts())
    assert tool.calls == [{"text": "a.txt"}] and h.bus.answers[-1] == (
        "cb1",
        "Allow",
    )
    # the decision edit drops the keyboard; the status edits around it keep theirs
    assert any("ALLOW" in t and cleared for (_, t), cleared in zip(h.bus.edits, h.bus.cleared, strict=True))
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
    tool = FakeTool("Write", output="Wrote")
    h = await Harness(
        tmp_path,
        [
            Call("Write", {"text": "a"}),
            Say("one"),
            Call("Write", {"text": "b"}),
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


async def test_a_call_that_asks_whatever_the_grants_say_offers_no_always(tmp_path: Path) -> None:
    """`Always (session)` on `!host` or a push granted nothing that covered the next question (2026-12-10):
    such a call's keyboard is Allow and Deny alone."""

    class Host(FakeTool):
        def always_asks(self, args: dict[str, Any]) -> bool:
            return True

    tool = Host("Bash", output="ran")
    h = await Harness(tmp_path, [Call("Bash", {"text": "!host ls"}), Say("done")], tools=[tool]).start()
    h.bus.push_message("go")
    await wait_until(lambda: bool(h.bus.asks))
    _, buttons = h.bus.asks[-1]
    assert [b[0] for b in buttons] == ["Allow", "Deny"]
    h.bus.push_callback("allow:" + buttons[0][1].split(":", 1)[1])
    await wait_until(lambda: "done" in h.bus.texts())
    assert tool.calls == [{"text": "!host ls"}]
    await h.stop()


async def test_yolo_still_asks_for_a_call_that_asks_in_every_mode(tmp_path: Path) -> None:
    """Yolo is the policy's to apply, never the chat's: under it the policy asks for nothing but the calls
    that ask in every mode (`!host`, a push — before the mode) and a hook's ask, so an ask that reaches
    the chat is posted whatever the mode. Until 2026-12-12 the chat approved those unseen."""

    class Host(FakeTool):
        def always_asks(self, args: dict[str, Any]) -> bool:
            return True

    plain, host = FakeTool("Write", output="wrote"), Host("Bash", output="ran")
    h = await Harness(
        tmp_path,
        [Call("Write", {"text": "a"}), Call("Bash", {"text": "!host ls"}), Say("done")],
        tools=[plain, host],
    ).start()
    h.bus.push_message("/mode yolo")
    await wait_until(lambda: "mode set to yolo" in h.bus.texts())
    h.bus.push_message("go")
    await wait_until(lambda: bool(h.bus.asks))
    text, buttons = h.bus.asks[-1]
    assert "Bash" in text and [b[0] for b in buttons] == ["Allow", "Deny"]  # no "always": a grant would cover nothing
    h.bus.push_callback("allow:" + buttons[0][1].split(":", 1)[1])
    await wait_until(lambda: "done" in h.bus.texts())
    assert len(h.bus.asks) == 1  # the `Write` under yolo is the policy's own allow: no question
    assert plain.calls == [{"text": "a"}] and host.calls == [{"text": "!host ls"}]
    await h.stop()


async def test_under_yolo_a_call_that_asks_in_every_mode_is_denied_when_nobody_answers(tmp_path: Path) -> None:
    """The same ask left unanswered: the timeout denies it as any other — yolo does not run it."""

    class Host(FakeTool):
        def always_asks(self, args: dict[str, Any]) -> bool:
            return True

    host = Host("Bash", output="ran")
    h = await Harness(
        tmp_path,
        [Call("Bash", {"text": "!host ls"}), Say("done")],
        tools=[host],
        permission_timeout=0.3,
    ).start()
    h.bus.push_message("/mode yolo")
    await wait_until(lambda: "mode set to yolo" in h.bus.texts())
    h.bus.push_message("go")
    await wait_until(lambda: "done" in h.bus.texts())
    assert host.calls == [] and any("TIMEOUT" in t for _, t in h.bus.edits)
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


QUESTION = {
    "question": "Which design?",
    "options": [
        {"label": "Unbounded", "description": "waits for the user"},
        {"label": "Bounded", "description": "300 s, then the default"},
    ],
    "default": "Unbounded",
}


def _answers(h: Harness) -> list[tuple[str, bool]]:
    """Every tool result of the session so far: (content, is_error)."""
    return [(b.content, b.is_error) for m in h.runtimes[0].loop.messages for b in m.tool_results()]


def _cid(h: Harness, ask: int = -1) -> str:
    """The call id a posted question's buttons name."""
    return h.bus.asks[ask][1][0][1].split(":", 1)[1]


def _question_edit(h: Harness, ask: int = -1) -> tuple[str, bool]:
    """The last edit of a posted question's message: (text, whether its keyboard was to go). The turn's
    status receipt is edited after it, so "the last edit" is not it."""
    msg = h.bus.ask_ids[ask]
    i = max(i for i, (m, _) in enumerate(h.bus.edits) if m == msg)
    return h.bus.edits[i][1], h.bus.cleared[i]


async def test_a_question_is_a_keyboard_and_a_tap_answers_it(tmp_path: Path) -> None:
    """The Question tool in the chat: the sentence, the options (`●` the recommended one), and a button
    an option, `⌨ Type something`, `✕ Skip`. An option's tap is the answer and Skip a dismissal — the
    tool's results — and the message ends as the record of what was chosen, its keyboard gone."""
    script = [Call("Question", QUESTION), Say("first answer"), Call("Question", QUESTION), Say("second answer")]
    h = await Harness(tmp_path, script).start()
    h.bus.push_message("go")
    await wait_until(lambda: len(h.bus.asks) == 1)
    text, buttons = h.bus.asks[0]
    assert text == "❓ Which design?\n● Unbounded — waits for the user\n○ Bounded — 300 s, then the default"
    cid = _cid(h)
    assert buttons == [
        ("● Unbounded", f"0:{cid}"),
        ("Bounded", f"1:{cid}"),
        ("⌨ Type something", f"type:{cid}"),
        ("✕ Skip", f"skip:{cid}"),
    ]
    assert h.bus.ask_flags[0] == (True, False)  # a menu: each button its own row
    h.bus.push_callback(f"1:{cid}")
    await wait_until(lambda: "first answer" in h.bus.texts())
    assert _answers(h) == [("Bounded", False)] and h.bus.answers[-1] == ("cb1", "Bounded")  # the toast: the button's text
    assert _question_edit(h) == ("❓ Which design?\n→ Bounded", True)
    h.bus.push_message("next")
    await wait_until(lambda: len(h.bus.asks) == 2)
    h.bus.push_callback(f"skip:{_cid(h)}")
    await wait_until(lambda: "second answer" in h.bus.texts())
    assert _answers(h) == [("Bounded", False), ("the user dismissed the question", True)]
    assert _question_edit(h, 1) == ("❓ Which design?\n→ skipped", True)
    await h.stop()


async def test_type_something_awaits_a_typed_reply_and_the_keyboard_still_answers(tmp_path: Path) -> None:
    """`⌨ Type something`: a second message awaits the reply, and the reply to it is the answer,
    verbatim — never the next prompt. The keyboard stays meanwhile: an option tapped instead is the
    answer. A daemon that cannot post the reply message (one from before the flag): the question's own
    message is the one to reply to."""
    script = [
        Call("Question", QUESTION),
        Say("first answer"),
        Call("Question", QUESTION),
        Say("second answer"),
        Call("Question", QUESTION),
        Say("third answer"),
    ]
    h = await Harness(tmp_path, script).start()
    h.bus.push_message("go")
    await wait_until(lambda: len(h.bus.asks) == 1)
    h.bus.push_callback(f"type:{_cid(h)}")
    await wait_until(lambda: len(h.bus.asks) == 2)
    assert h.bus.asks[1] == ("❓ Which design?\n⌨ Type your answer:", []) and h.bus.ask_flags[1] == (False, True)
    h.bus.push_message("my own words", reply_to=h.bus.ask_ids[1])
    await wait_until(lambda: "first answer" in h.bus.texts())
    assert _answers(h) == [("my own words", False)] and _question_edit(h, 0) == ("❓ Which design?\n→ `my own words`", True)
    # the keyboard outlived `Type something`: an option tapped while the reply is awaited
    h.bus.push_message("next")
    await wait_until(lambda: len(h.bus.asks) == 3)
    h.bus.push_callback(f"type:{_cid(h)}")
    await wait_until(lambda: len(h.bus.asks) == 4)
    h.bus.push_callback(f"1:{_cid(h, 2)}")
    await wait_until(lambda: "second answer" in h.bus.texts())
    assert _answers(h)[-1] == ("Bounded", False) and _question_edit(h, 2) == ("❓ Which design?\n→ Bounded", True)
    assert _question_edit(h, 3) == ("❓ Which design?\n→ Bounded", True)  # the reply bar's message too: none is left asking
    # the loser's answer: a typed reply to a question already answered is said once, never a prompt (2026-12-08)
    runtimes = len(h.runtimes)
    h.bus.push_message("too late", reply_to=h.bus.ask_ids[3])
    await wait_until(lambda: any("already closed" in t for t in h.bus.status))
    assert len(h.runtimes) == runtimes and _answers(h)[-1] == ("Bounded", False) and "too late" not in "".join(h.bus.texts())
    # a daemon from before the flag: the reply message cannot go out — the question's own is replied to
    h.bus.no_force_reply = True
    h.bus.push_message("then")
    await wait_until(lambda: len(h.bus.asks) == 5)
    h.bus.push_callback(f"type:{_cid(h, 4)}")
    await wait_until(lambda: any("reply to this message" in t for _, t in h.bus.edits))
    h.bus.push_message("42", reply_to=h.bus.ask_ids[4])
    await wait_until(lambda: "third answer" in h.bus.texts())
    assert _answers(h)[-1] == ("42", False) and _question_edit(h, 4) == ("❓ Which design?\n→ `42`", True)
    state = h.frontend.chats[CHAT]
    assert not state.typing and not state.pending and not state.menus  # nothing left waiting
    assert not any(t.startswith("✗") for t in h.bus.texts())  # the replies were answers: no turn ran on them
    await h.stop()


async def test_a_photo_from_the_chat_is_the_prompt_s_picture(tmp_path: Path) -> None:
    """A photo sent to the chat (2026-12-08): its caption is the prompt and the picture rides on the prompt's message —
    the model sees it; without a caption the prompt is `(a photo)`."""
    import base64

    from metro.types import ImageBlock

    h = await Harness(tmp_path, [Say("a red disc"), Say("a red disc again")]).start()
    data = base64.b64encode(b"\xff\xd8jpeg-bytes").decode()
    h.bus.push_message("what is this?", image={"media_type": "image/jpeg", "data": data})
    await wait_until(lambda: "a red disc" in h.bus.texts())
    (first,) = [m for m in h.runtimes[0].loop.messages if m.role.value == "user"]
    assert [type(b).__name__ for b in first.content] == ["TextBlock", "ImageBlock"] and first.text == "what is this?"
    h.bus.push_message("", image={"media_type": "image/jpeg", "data": data})
    await wait_until(lambda: "a red disc again" in h.bus.texts())
    (second,) = [m for m in h.runtimes[0].loop.messages if m.role.value == "user"][1:]
    assert second.text == "(a photo)" and isinstance(second.content[1], ImageBlock)
    assert not h.frontend.chats[CHAT].photos  # taken with their words, nothing left waiting
    await h.stop()


async def test_the_text_before_a_question_is_sent_to_the_chat_before_it(tmp_path: Path) -> None:
    """The lead-in first: the turn's answer is one message at its end and the question's menu goes out the
    moment it is raised — until 2026-12-10 the text the model showed before its question landed after the
    question (the REPL's inbox had it too). What is sent is taken: the answer holds what came after."""
    script = [Call("Question", QUESTION, text="Reading go as…"), Say("done")]
    h = await Harness(tmp_path, script).start()
    h.bus.push_message("go")
    await wait_until(lambda: len(h.bus.asks) == 1)
    assert "Reading go as…" in h.bus.texts()  # out before the menu it led into: the turn is still waiting on it
    h.bus.push_callback(f"1:{_cid(h)}")
    await wait_until(lambda: "done" in h.bus.texts())
    assert h.bus.texts().count("Reading go as…") == 1  # taken: not sent again with the answer
    await h.stop()


async def test_stop_under_an_open_question_cancels_it_and_leaves_nothing_waiting(tmp_path: Path) -> None:
    """`/stop` cancels the turn the question waits in — typed into the reply bar too, a command is a
    command, never the answer — and the question's tables are empty after it."""
    h = await Harness(tmp_path, [Call("Question", QUESTION), Say("never")]).start()
    h.bus.push_message("go")
    await wait_until(lambda: len(h.bus.asks) == 1)
    h.bus.push_callback(f"type:{_cid(h)}")
    await wait_until(lambda: len(h.bus.asks) == 2)
    state = h.frontend.chats[CHAT]
    assert len(state.typing) == 1 and list(state.pending) == [_cid(h, 0)]
    h.bus.push_message("/stop", reply_to=h.bus.ask_ids[1])
    await wait_until(lambda: "cancelling the running turn" in h.bus.texts())
    await wait_until(lambda: not state.pending and not state.typing and not state.menus)
    assert "never" not in h.bus.texts() and h.runtimes[0].loop.messages[-1].tool_results()[0].is_error
    await h.stop()


def test_the_question_s_chat_text_and_taps() -> None:
    spec = QuestionSpec.from_args(QUESTION)
    assert spec is not None
    assert [label for label, _ in question_post(spec, "c1")[1]] == ["● Unbounded", "Bounded", "⌨ Type something", "✕ Skip"]
    assert [data for _, data in question_post(spec, "c1")[1]] == ["0:c1", "1:c1", "type:c1", "skip:c1"]
    assert question_answer(spec, "0") == "Unbounded" and question_answer(spec, "1") == "Bounded"
    assert question_answer(spec, "skip") is None and question_answer(spec, "7") is None  # a keyboard that outlived its message
    assert question_done(spec, "Bounded") == "❓ Which design?\n→ Bounded"
    assert question_done(spec, "two lines\n`second`") == "❓ Which design?\n→ `two lines` …"
    assert question_done(spec, None) == "❓ Which design?\n→ skipped" and "nobody could be asked" in question_done(spec, "")
    bare = QuestionSpec("Which?", [QuestionOption("a", ""), QuestionOption("b", "")])
    assert question_post(bare, "c")[0] == "❓ Which?\n○ a\n○ b"  # no recommended one: no ● anywhere
    # `context` travels in the question's own message, above the sentence — one message, in order (2026-12-09)
    with_context = QuestionSpec.from_args(
        {**QUESTION, "context": "Measured: a persistent container saves 0.09 s a call.\nIt shares /tmp between calls."}
    )
    assert with_context is not None and with_context.context.startswith("Measured:")
    posted = question_post(with_context, "c1")[0]
    assert posted.startswith("Measured: a persistent container saves 0.09 s a call.\nIt shares /tmp between calls.\n\n❓ ")
    assert question_post(QuestionSpec.from_args(QUESTION), "c1")[0].startswith("❓ ")  # no context: as before, no blank head
    assert QuestionSpec.from_args({**QUESTION, "context": 42}) is None  # a non-string context is no question


async def test_commands_and_safety(tmp_path: Path) -> None:
    tool = FakeTool("Write", output="Wrote")
    h = await Harness(
        tmp_path,
        [Call("Write", {"text": "a"}), Say("wrote"), Say("answered")],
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
    h.bus.push_message("/mode bogus")
    await wait_until(lambda: any(t.startswith("usage: /mode auto|ask|yolo|read-only") for t in h.bus.texts()))
    h.bus.push_message("/mode read-only")  # the alias too
    await wait_until(lambda: "mode set to read-only" in h.bus.texts())
    h.bus.push_message("> line one\n> line two")
    await wait_until(lambda: "answered" in h.bus.texts())
    assert h.fake.requests[-1]["messages"][-1].text == "line one\nline two"
    await h.stop()


async def test_read_only_mode_denies_the_rest_without_asking(tmp_path: Path) -> None:
    """`read-only`: the policy lets a read-only tool through and denies the rest without an ask — never
    a button, never the 5-minute wait (the AFK case: nothing can change, nothing needs an answer)."""
    writer, reader = FakeTool("Write", output="Wrote"), FakeTool("Read", output="contents", is_read_only=True)
    h = await Harness(
        tmp_path,
        [Call("Read", {"text": "a"}), Call("Write", {"text": "a"}), Say("done")],
        tools=[writer, reader],
    ).start()
    h.bus.push_message("/mode read-only")
    await wait_until(lambda: "mode set to read-only" in h.bus.texts())
    h.bus.push_message("look, don't touch")
    await wait_until(lambda: "done" in h.bus.texts())
    assert reader.calls == [{"text": "a"}] and writer.calls == [] and h.bus.asks == []
    results = [b for m in h.runtimes[0].loop.messages for b in m.tool_results()]
    assert len(results) == 2 and not results[0].is_error and results[1].is_error and "read-only mode" in results[1].content
    bindings = json.loads((tmp_path / "telegram.json").read_text())
    assert bindings[CHAT]["mode"] == "read-only"  # kept: the next start opens in it
    await h.stop()


async def test_a_bare_mode_shows_a_keyboard_and_a_tap_sets_it(tmp_path: Path) -> None:
    """`/mode` alone is a keyboard, one row a mode with the current one marked; the tap is routed like any
    other callback (the data is the daemon's to pass, the instance's to read) and sets the mode — while
    a turn runs too. `mode:` is nobody's permission ask: no "expired" answer, no timeout."""
    gate = asyncio.Event()
    h = await Harness(tmp_path, [Call("Write", {"text": "a"}), Say("done")], tools=[FakeTool("Write", block=gate)]).start()
    try:
        h.bus.push_message("/mode")
        await wait_until(lambda: bool(h.bus.asks))
        text, buttons = h.bus.asks[-1]
        assert text == "Permission mode:" and [b[0] for b in buttons] == [
            "auto — a classifier approves safe calls",
            "● ask — every risky call asks",
            "yolo — nothing asks but !host, fetch, pull and push",
            "read-only — only read-only tools run",
            "plan — read and think; the plan is approved before anything changes",
        ]  # `MODE_LABELS`' order, the current one marked
        assert [b[1] for b in buttons] == ["mode:auto", "mode:ask", "mode:yolo", "mode:read-only", "mode:plan"]
        h.bus.push_callback("mode:yolo")
        await wait_until(lambda: "mode set to yolo" in h.bus.texts())
        assert h.bus.answers[-1] == ("cb1", "yolo")
        h.bus.push_message("go")
        await wait_until(
            lambda: bool(h.runtimes) and any(isinstance(b, ToolUseBlock) for m in h.runtimes[0].loop.messages for b in m.content)
        )
        h.bus.push_callback("mode:read-only")  # mid-turn: the policy flips under the running one
        await wait_until(lambda: "mode set to read-only" in h.bus.texts())
        assert h.runtimes[0].loop.permissions is not None and h.runtimes[0].loop.permissions.mode == "read-only"
        assert all(t != "expired" for _, t in h.bus.answers)  # `mode:` is no permission ask: nothing to expire
        gate.set()
        await wait_until(lambda: "done" in h.bus.texts())
    finally:
        gate.set()
        await h.stop()


async def test_session_end_hooks_fire_on_every_way_a_chat_leaves_a_runtime(tmp_path: Path) -> None:
    """`/new`, `/cd`, `/resume` and shutdown close the runtime as the REPL does: the `session_end`
    record with its reason, and the SessionEnd hook run (`aclose(reason=…)`, never a bare close). The
    hook (`fixtures/write_reason_hook.py`) reads Claude's JSON off stdin and appends the reason."""
    marker = tmp_path / "hook-ran"

    def settings() -> Path:
        import os

        metro = Path(os.environ["METRO_DIR"])
        metro.mkdir(parents=True, exist_ok=True)
        hook = Path(__file__).parent / "fixtures" / "write_reason_hook.py"
        (metro / "settings.json").write_text(
            json.dumps({"hooks": {"SessionEnd": [{"hooks": [{"type": "command", "command": f"{sys.executable} {hook} {marker}"}]}]}})
        )
        return metro

    await asyncio.to_thread(settings)
    h = await Harness(tmp_path, [Say("a"), Say("b"), Say("c"), Say("d")]).start()
    try:
        h.bus.push_message("hi")
        await wait_until(lambda: "a" in h.bus.texts())
        first = h.runtimes[0]
        h.bus.push_message("/new")
        await wait_until(lambda: first._closed)
        await wait_until(lambda: any(t.startswith("new session") for t in h.bus.texts()))
        h.bus.push_message("hi")
        await wait_until(lambda: "b" in h.bus.texts())
        second = h.runtimes[1]
        h.bus.push_message(f"/cd {tmp_path / 'work'}")
        await wait_until(lambda: second._closed)
        await wait_until(lambda: any(t.startswith("cwd set to") for t in h.bus.texts()))
        h.bus.push_message("hi")
        await wait_until(lambda: "c" in h.bus.texts())
        third = h.runtimes[2]
        h.bus.push_message("/resume latest")
        await wait_until(lambda: third._closed)
        await wait_until(lambda: any(t.startswith("resumed ") for t in h.bus.texts()))
        h.bus.push_message("hi")
        await wait_until(lambda: "d" in h.bus.texts())
    finally:
        await h.stop()
    reasons = marker.read_text().splitlines() if marker.exists() else []
    assert reasons == ["/new", "/cd", "/resume", "telegram exit"]
    records = [json.loads(line) for line in third.session.path.read_text().splitlines()]
    assert [r["reason"] for r in records if r.get("type") == "session_end"] == ["/resume"]


def test_an_allowed_dir_is_a_trusted_one(tmp_path: Path) -> None:
    """The project's `.mcp.json` servers load from a chat in an allowed dir (`build_runtime(trusted=)`):
    `cwd_trusted` says no, the front-end's `allowed_dirs` say yes."""
    from metro.config import cwd_trusted
    from metro.mcp_client import load_server_specs

    project = tmp_path / "proj"
    project.mkdir()
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"echo": {"command": sys.executable, "args": ["x"]}}}))
    assert not cwd_trusted(project)
    notes: list[str] = []
    assert load_server_specs(Config(), project, notes=notes, trusted=False) == [] and notes
    assert [s.name for s in load_server_specs(Config(), project, notes=[], trusted=True)] == ["echo"]


@pytest.mark.slow  # the retry's real backoff (a second to a second and a half): the clock is its subject
async def test_a_retry_and_a_hook_notice_reach_the_chat(tmp_path: Path) -> None:
    """A scheduled retry (`⟳ retry n in Xs — reason`) and a hook's notice (`⚠ …`) are sent to the chat:
    events the user must see, not buried in a status post. Both are the loop's own: the provider
    fails retryably once (`RetryScheduled`), and a UserPromptSubmit hook that cannot run is a
    `HookNotice`. No `fast_sleep`: it makes `wait_until`'s poll instant too, a hot loop that starves
    the frontend."""

    def settings() -> None:
        import os

        metro = Path(os.environ["METRO_DIR"])
        metro.mkdir(parents=True, exist_ok=True)
        (metro / "settings.json").write_text(
            json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "definitely-not-a-command-xyz"}]}]}})
        )

    await asyncio.to_thread(settings)
    h = await Harness(tmp_path, [Fail(retryable("overloaded")), Say("ok")]).start()
    try:
        h.bus.push_message("hi")
        await wait_until(lambda: "ok" in h.bus.texts(), limit=12.0)  # the retry's real backoff (1 to 1.5 s) under a loaded parallel run
        texts = "\n".join(h.bus.texts())
        # the backoff is 1 s plus a jitter of up to 0.5 s, rounded to a tenth (`status.retry_row`: one format for every front-end)
        assert re.search(r"⟳ retry 1 in 1\.\ds — overloaded", texts) and ("⚠ UserPromptSubmit hook: " in texts)
    finally:
        await h.stop()


async def test_a_session_start_hook_runs_for_the_chat_and_its_context_reaches_the_first_turn(tmp_path: Path) -> None:
    """The chat front-end never ran the SessionStart hooks (2026-12-12, the REPL's architecture sweep R4): `aclose`
    ran SessionEnd, and a session's start — a `caffeinate` in the user's own setup — never started for a chat session.
    Now `_ensure_runtime` calls `session_start` as the terminal and the one-shot do: the hook's stdout is the first
    turn's context, marked as not the user's, and its trouble is a note in the chat."""
    from metro.types import Role

    def settings() -> None:
        import os

        metro = Path(os.environ["METRO_DIR"])
        metro.mkdir(parents=True, exist_ok=True)
        (metro / "settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [
                            {"hooks": [{"type": "command", "command": "echo 'today: release day'"}]},
                            {"hooks": [{"type": "command", "command": "definitely-not-a-command-xyz"}]},
                        ]
                    }
                }
            )
        )

    await asyncio.to_thread(settings)
    h = await Harness(tmp_path, [Say("ok")]).start()
    try:
        h.bus.push_message("hi")
        await wait_until(lambda: "ok" in h.bus.texts())
        (first, *rest) = [m.text for m in h.runtimes[0].loop.messages if m.role is Role.USER and m.text]
        assert first.startswith("hi") and "Context from a SessionStart hook, not typed by the user:\ntoday: release day" in first
        assert all("SessionStart" not in t for t in rest)  # the first turn's context only
        assert any("SessionStart hook:" in t for t in h.bus.texts())  # the hook that could not run: a note in the chat
    finally:
        await h.stop()


async def test_oneshot_answers_outside_the_session_and_keeps_nothing(tmp_path: Path) -> None:
    """`/oneshot <q>`: `loop.ask` — the answer comes back, the transcript, the turn counter and the
    totals stand; the bare form says its usage. The asserts sit in a `finally` with `stop()` under
    them: a failed one must not leave the frontend's task polling (xdist would hang on it)."""
    h = await Harness(tmp_path, [Say("first"), Say("side answer"), Say("never")]).start()
    try:
        h.bus.push_message("hi")
        await wait_until(lambda: "first" in h.bus.texts())
        loop = h.runtimes[0].loop
        before = (len(loop.messages), loop.turn, loop.usage.output_tokens, loop.cost_usd)
        h.bus.push_message("/oneshot what is 2+2")
        await wait_until(lambda: "side answer" in h.bus.texts())
        assert (len(loop.messages), loop.turn, loop.usage.output_tokens, loop.cost_usd) == before  # nothing counted
        assert "✅ oneshot" in h.bus.edits[-1][1] and not h.bus.asks
        assert any(s.startswith("⏳ oneshot") for s in h.bus.status)  # its own status post, closed by the edit above
        h.bus.push_message("/oneshot")
        await wait_until(lambda: any("usage: /oneshot" in t for t in h.bus.texts()))
        assert "never" not in h.bus.texts()
    finally:
        await h.stop()


async def test_an_mcp_prompt_runs_from_the_chat_as_a_skill_does(tmp_path: Path) -> None:
    """`/echo:greet world` in the chat — or `/echo_greet world`, Telegram's spelling: the daemon knows no
    such command and routes it on; the headless
    client resolves it as it resolves a skill — the prompt is fetched, and its text is the turn's. What
    cannot be resolved is said in the chat, and no turn starts."""
    from conftest import PromptMCP

    from metro.types import Role

    h = Harness(tmp_path, [Say("hello from the prompt"), Say("hello again")])
    build = h.factory

    def factory(cwd, chat_id, session_id, mode):
        rt = build(cwd, chat_id, session_id, mode)
        rt.mcp = PromptMCP()  # type: ignore[assignment]
        return rt

    h.frontend._factory = factory  # type: ignore[method-assign]
    await h.start()
    try:
        h.bus.push_message("/echo:greet world")
        await wait_until(lambda: "hello from the prompt" in h.bus.texts())
        loop = h.runtimes[0].loop
        assert [m.text for m in loop.messages if m.role is Role.USER] == ["Say hello to world!"]
        h.bus.push_message("/echo_greet metro")  # Telegram's spelling: what its bot commands are made of
        await wait_until(lambda: "hello again" in h.bus.texts())
        assert [m.text for m in loop.messages if m.role is Role.USER] == ["Say hello to world!", "Say hello to metro!"]
        h.bus.push_message("/echo_greet")
        await wait_until(lambda: any("/echo_greet name [punctuation]: missing: name=…" in t for t in h.bus.texts()))
        assert loop.turn == 2
    finally:
        await h.stop()


async def test_status_is_the_session_s_own_answer_and_metro_status_the_one_liner(tmp_path: Path) -> None:
    """2026-12-19, the user: "rebuild daemon to use new /status. rename previous tg /status command to
    /metro_status". `/metro_status` is the harness's line (idle here); `/status` goes to the session as a side
    question with the transcript as its context — the answer comes back as `/oneshot`'s does, nothing kept."""
    h = await Harness(tmp_path, [Say("first"), Say("all done here"), Say("never")]).start()
    try:
        h.bus.push_message("hi")
        await wait_until(lambda: "first" in h.bus.texts())
        loop = h.runtimes[0].loop
        h.bus.push_message("/metro_status")
        await wait_until(lambda: any(t.startswith("idle · cwd") for t in h.bus.texts()))
        before = (len(loop.messages), loop.turn, loop.side_questions)
        h.bus.push_message("/status")
        await wait_until(lambda: "all done here" in h.bus.texts())
        assert (len(loop.messages), loop.turn) == before[:2] and loop.side_questions == 1  # nothing kept
        assert "✅ status" in h.bus.edits[-1][1] and "never" not in h.bus.texts()
        request = h.fake.requests[-1]
        assert request["tools"] == [] and [m.text for m in request["messages"]][:-1] == ["hi", "first"]  # the transcript rode along
        assert request["messages"][-1].text.endswith("Question: current status")
    finally:
        await h.stop()


async def test_status_under_a_running_turn_is_answered_beside_it(tmp_path: Path) -> None:
    """2026-12-19, the user: "make /status be sent out-of-band". Asked from the chat while the turn runs, it is
    answered beside it: its own status post, closed with its own `✅ status`; the turn's post and its status
    model are not touched, and the turn goes on (held here, as a long first step is)."""
    h = await Harness(tmp_path, [Hold("first"), Say("a turn is running, on its first step")]).start()
    try:
        h.bus.push_message("hi")
        await wait_until(lambda: any(s.startswith("⏳") for s in h.bus.status))
        state = h.frontend.chats[CHAT]
        turn_post, activity = h.bus.status[0], state.model.activity if state.model else ""
        h.bus.push_message("/status")
        await wait_until(
            lambda: "a turn is running, on its first step" in h.bus.texts() and any(t.startswith("✅ status") for _, t in h.bus.edits)
        )
        assert state.turn_task is not None and not state.turn_task.done()  # the turn is still under way
        assert h.bus.status == [turn_post, "⏳ status · thinking…"]  # a post of its own; the turn's stands
        assert state.model is not None and state.model.activity == activity  # and the turn's status model is as it was
        request = h.fake.requests[1]
        assert request["tools"] == [] and "- a turn is running: turn " in request["messages"][-1].text
    finally:
        await h.stop()


async def test_a_stopped_oneshot_posts_its_partial_answer_marked_cancelled(tmp_path: Path) -> None:
    """`/stop` during `/oneshot`: the cancel is caught inside `loop.ask`, which ends as a turn does —
    `TurnFinished(cancelled)` — and `collect_ask` hands the outcome on. So the chat gets the partial
    answer under `⏹ cancelled`, never as a whole one with a bare `✅` (the `/btw` sweep, A4: the client's
    own collector ignored the cancel; 2026-12-09)."""
    hold = Hold("partial answer")
    h = await Harness(tmp_path, [Say("first"), hold]).start()
    try:
        h.bus.push_message("hi")
        await wait_until(lambda: "first" in h.bus.texts())
        h.bus.push_message("/oneshot slow one")
        await wait_until(lambda: hold.holding.is_set())
        h.bus.push_message("/stop")
        await wait_until(lambda: "✗ cancelled" in h.bus.texts())
        assert "partial answer" in h.bus.texts()
        closing = [t for _, t in h.bus.edits]
        assert "✅ oneshot · ⏹ cancelled" in closing and "✅ oneshot" not in closing
    finally:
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


@pytest.mark.asyncio
async def test_the_bus_is_named_after_the_working_directory_until_a_front_end_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bus's default name is the working directory's last part — until 2026-12-18 it was "metro", and two
    REPLs in different trees were one name in the chat's `/sessions` (the user: "i cant distinguish two current
    metro sessions"). A front-end that knows its session sets `session_label` over it (`TelegramFrontend`)."""
    (tmp_path / "pt-ngfw").mkdir()
    monkeypatch.chdir(tmp_path / "pt-ngfw")
    assert MCPBus(url="http://127.0.0.1:8765/mcp").name == "pt-ngfw"


async def test_mcp_bus_over_http_rides_the_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    """`url` set: an HTTP `ServerSpec` (no child, no token needed here — the daemon has it), and
    every routed call carries the session the front-end set; `send`'s header is the instance's name
    when none is given. The stdio bus passes neither: its server has no such arguments."""
    bus = MCPBus(url="http://127.0.0.1:8765/mcp")
    spec = bus.manager.specs[0]
    assert spec.is_http and spec.url == "http://127.0.0.1:8765/mcp" and not spec.command
    calls: list[tuple[str, dict]] = []

    class Manager:
        async def call(self, server: str, tool: str, args: dict) -> Any:
            calls.append((tool, args))
            from metro.types import ToolOutput

            replies = {"poll_telegram": "[]", "post_status": "77", "edit_telegram": "edited message 3"}
            return ToolOutput(replies.get(tool, "ok"))

    bus.manager = Manager()  # type: ignore[assignment]
    bus.session, bus.name = "20261203T1132-ab", "metro · 20261203T11"
    assert await bus.poll(5) == []
    await bus.send("hi")
    await bus.send("hi", "report")
    await bus.post_status("working")
    await bus.edit(3, "x")
    await bus.edit(4, "→ ALLOW", clear_keyboard=True)
    assert [(t, a.get("session"), a.get("header")) for t, a in calls] == [
        ("poll_telegram", "20261203T1132-ab", None),
        ("send_telegram", "20261203T1132-ab", "metro · 20261203T11"),
        ("send_telegram", "20261203T1132-ab", "report"),
        ("post_status", None, None),  # not routed: no session
        ("edit_telegram", None, None),
        ("edit_telegram", None, None),
    ]
    assert calls[-1][1] == {"message_id": 4, "text": "→ ALLOW", "clear_keyboard": True}  # a decided ask's buttons go
    await bus.pulse(0)  # the busy heartbeat: the same call with `busy`, nothing taken
    assert calls[-1] == ("poll_telegram", {"session": "20261203T1132-ab", "poll_seconds": 0, "busy": True})
    stdio = MCPBus("t")
    stdio.manager = Manager()  # type: ignore[assignment]
    stdio.session, stdio.name = "s", "n"
    calls.clear()
    await stdio.send("hi")
    assert calls == [("send_telegram", {"text": "hi"})]  # the stdio server's contract, untouched


def test_run_telegram_refuses_to_start_a_poller_beside_the_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`[telegram] url` (or TELEGRAM_MCP_URL) selects the daemon's bus — and no token is asked for:
    this process must not poll, the daemon does."""
    monkeypatch.delenv("METRO_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_MCP_URL", "http://127.0.0.1:8765/mcp")
    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    made: list[MCPBus] = []

    async def fake_run(frontend: TelegramFrontend) -> int:
        made.append(frontend.bus)  # the frontend carries the bus run_telegram built
        return 0

    import metro.telegram_ui as ui

    original = ui.TelegramFrontend.run
    ui.TelegramFrontend.run = fake_run  # type: ignore[method-assign]
    try:
        assert asyncio.run(ui.run_telegram(Config(), tmp_path)) == 0
    finally:
        ui.TelegramFrontend.run = original  # type: ignore[method-assign]
    assert made and made[0].url == "http://127.0.0.1:8765/mcp" and made[0].manager.specs[0].is_http


def test_run_telegram_finds_the_daemon_in_mcp_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No `[telegram] url`, no env var — but `~/.metro/mcp.json` registers the daemon as an `http`
    server (the way the REPL's own client reaches it): the receiver uses it and starts no poller.
    It used to fall back to a stdio poller beside the daemon, and the two fought over every
    update with 409s (2026-12-03)."""
    import json

    monkeypatch.delenv("METRO_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_MCP_URL", raising=False)
    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    (tmp_path / "mcp.json").write_text(json.dumps({"mcpServers": {"telegram": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}))
    made: list[MCPBus] = []

    async def fake_run(frontend: TelegramFrontend) -> int:
        made.append(frontend.bus)  # type: ignore[arg-type]
        return 0

    import metro.telegram_ui as ui

    original = ui.TelegramFrontend.run
    ui.TelegramFrontend.run = fake_run  # type: ignore[method-assign]
    try:
        assert asyncio.run(ui.run_telegram(Config(), tmp_path)) == 0
    finally:
        ui.TelegramFrontend.run = original  # type: ignore[method-assign]
    assert made and made[0].url == "http://127.0.0.1:8765/mcp" and made[0].manager.specs[0].is_http


def test_unwrap_quote() -> None:
    assert unwrap_quote("> a\n> b") == "a\nb"
    assert unwrap_quote("> a\n\n> b") == "a\n\nb"
    assert unwrap_quote("a\n> b") == "a\n> b"
    assert unwrap_quote("plain") == "plain"


# -- the REPL's inbox: polls the daemon while idle, hands records to the REPL ------------------------


def _poll(inbox: TelegramInbox, **args: object) -> tuple[str, dict[str, object]]:
    """The call an inbox's poll makes, with its own client id: what the tests compare `FakeMCP.calls` to."""
    return ("poll_telegram", {"session": "S", "client": inbox.client, **args})


class FakeMCP:
    """What the inbox needs of the REPL's MCPManager: `call(server, tool, args)` -> a ToolOutput."""

    def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
        self.batches = [list(b) for b in batches]
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.gate = asyncio.Event()  # set when a poll should return

    async def call(self, server: str, name: str, args: dict[str, Any]) -> Any:
        from metro.types import ToolOutput

        self.calls.append((name, args))
        batch = self.batches.pop(0) if self.batches else []
        if not args.get("busy"):
            await self.gate.wait()  # a long poll: held until the test releases it
        return ToolOutput(json.dumps(batch))


async def test_the_inbox_hands_messages_and_callbacks_to_the_repl_and_takes_nothing_while_busy() -> None:
    """A message record becomes an input, a callback a callback; while the REPL is busy the inbox
    sends the heartbeat (`busy: True`) and takes nothing — the turn is not reading."""
    mcp = FakeMCP([[{"kind": "message", "text": "run it"}, {"kind": "callback", "data": "allow:toolu_1", "callback_id": "cb9"}]])
    inputs: list[str] = []
    callbacks: list[dict[str, Any]] = []
    running = False
    inbox = TelegramInbox(mcp, "S", on_input=inputs.append, on_callback=callbacks.append, busy=lambda: running, pulse_seconds=0.01)
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while len(inputs) < 1:
                mcp.gate.set()
                await asyncio.sleep(0.01)
        assert inputs == ["run it"] and [c["data"] for c in callbacks] == ["allow:toolu_1"]
        assert mcp.calls[0] == _poll(inbox, poll_seconds=40)
        running = True
        n = len(mcp.calls)
        await asyncio.sleep(0.05)
        beat = _poll(inbox, poll_seconds=0.01, busy=True)
        assert (
            all(c == beat for c in mcp.calls[n:]) and mcp.batches == []
        )  # untouched: the heartbeat asks the daemon to wait a pulse for a tap
    finally:
        inbox.stop()


async def test_the_inbox_says_the_session_s_commands_with_every_poll() -> None:
    """`commands=`: the session's commands for the chat's `/` menu, read on every poll (the daemon sets the
    chat's list when they change, so a `/mcp reload` reaches it at the next beat) and sent with each one,
    the heartbeat's too. Without a callable nothing is said — and a callable that raises costs one beat,
    never the poll."""
    commands = [("gitlab_review_merge_request", "Review a merge request")]
    mcp = FakeMCP([[]])
    running = False
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, busy=lambda: running, pulse_seconds=0.01)
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while not mcp.calls:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert mcp.calls[0] == _poll(inbox, poll_seconds=40)  # no callable: no `commands` key, as before
    finally:
        inbox.stop()
    mcp = FakeMCP([[], []])
    inbox = TelegramInbox(
        mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, busy=lambda: running, pulse_seconds=0.01, commands=lambda: commands
    )
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while len(mcp.calls) < 1:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert mcp.calls[0] == _poll(inbox, poll_seconds=40, commands=[["gitlab_review_merge_request", "Review a merge request"]])
        commands.append(("codegraph_start", "CodeGraph"))  # a reload under the inbox: read per poll
        mcp.gate.set()
        running = True
        async with asyncio.timeout(5):
            while len(mcp.calls) < 3:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert mcp.calls[2][1]["commands"][-1] == ["codegraph_start", "CodeGraph"] and mcp.calls[2][1]["busy"] is True
    finally:
        inbox.stop()


async def test_an_inbox_with_a_name_says_it_on_every_poll() -> None:
    """The name the chat lists the session under rides every poll — the idle one and the busy heartbeat — so
    the daemon, which names a row from its first touch, never has to fall back to the raw id (2026-12-21).
    An inbox told no name sends what it always sent."""
    running = False
    mcp = FakeMCP([[], []])
    inbox = TelegramInbox(
        mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, busy=lambda: running, pulse_seconds=0.01, name="frr · 20261221T1720"
    )
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while len(mcp.calls) < 1:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert mcp.calls[0] == _poll(inbox, poll_seconds=40, name="frr · 20261221T1720")
        mcp.gate.set()  # the held idle poll returns; the loop goes on
        running = True
        async with asyncio.timeout(5):
            while len(mcp.calls) < 3:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert mcp.calls[2][1]["name"] == "frr · 20261221T1720" and mcp.calls[2][1]["busy"] is True
        assert all(c[1].get("name") == "frr · 20261221T1720" for c in mcp.calls[1:])  # every beat, not one
    finally:
        inbox.stop()
    bare = TelegramInbox(FakeMCP([]), "S", on_input=lambda t: None, on_callback=lambda r: None)  # as the tests' always were
    assert bare._name_arg() == {} and "name" not in _poll(inbox)[1]


async def test_an_unanswered_poll_means_the_daemon_is_gone_and_the_stack_is_reopened() -> None:
    """2026-12-09, live: the daemon was rebuilt under the REPL's idle poll, and sixteen minutes later the
    REPL had no connection to it. The transport says nothing when its server vanishes, the SDK's read waits
    out the manager's call timeout (minutes), and the inbox reconnected only on a *failed* poll. A poll is
    bounded now — what it asks for, the daemon's cap, and a grace — and past that the daemon is marked
    dead (`MCPManager.mark_dead`), the stack reopened, the next poll answered."""
    from metro.tools import ToolOutput

    class Gone:
        """A daemon rebuilt under its first idle poll: that call never comes back; reopened, the next one does."""

        def __init__(self) -> None:
            self.gone = True
            self.connects = 0
            self.polls = 0
            self.dead: list[str] = []

        async def connect_all(self) -> list:
            self.connects += 1
            if self.dead:
                self.dead = []
                self.gone = False
            return []

        def mark_dead(self, server: str, why: str = "") -> None:
            if server not in self.dead:
                self.dead.append(server)

        async def call(self, server: str, tool: str, args: dict[str, Any]) -> Any:
            if args.get("busy"):
                return ToolOutput("[]")
            self.polls += 1
            if self.gone:
                await asyncio.sleep(3600)
            return ToolOutput("[]")

    daemon = Gone()
    inbox = TelegramInbox(daemon, "S", on_input=lambda t: None, on_callback=lambda r: None, pulse_seconds=0.01)  # type: ignore[arg-type]
    inbox.poll_seconds = 0.1  # the shape under test, not the duration: the bound is `max(0.1, 0.1) + 0.1` seconds
    inbox.daemon_poll_cap_s = 0.1
    inbox.poll_grace_s = 0.1
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while daemon.polls < 2:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
    finally:
        inbox.stop()
    assert daemon.dead == [] and daemon.connects == 1  # marked once the grace passed, reopened once
    assert inbox.polls >= 1  # the second poll answered: the inbox is listening again


async def test_the_inbox_hands_a_tap_to_the_repl_while_a_turn_runs() -> None:
    """A busy heartbeat brings back the turn's own tap — the ask waits on it; a message in that answer
    is the next input: never a prompt under the turn, and never lost. Until 2026-12-04 the inbox took
    nothing while busy, so a Telegram turn's ask waited on a tap that could not arrive; until 2026-12-07
    it dropped such a message — the daemon hands a busy session only the reply to a message that awaits
    one, and has taken it off its queue: what `on_message` leaves is the REPL's next input."""
    mcp = FakeMCP([[{"kind": "message", "text": "later"}, {"kind": "callback", "data": "allow:toolu_1", "callback_id": "cb9"}]])
    inputs: list[str] = []
    callbacks: list[dict[str, Any]] = []
    tapped = asyncio.Event()

    def tap(rec: dict[str, Any]) -> None:
        callbacks.append(rec)
        tapped.set()

    inbox = TelegramInbox(mcp, "S", on_input=inputs.append, on_callback=tap, busy=lambda: True, pulse_seconds=0.01)
    inbox.start()
    try:
        await asyncio.wait_for(tapped.wait(), 5)
        assert [c["data"] for c in callbacks] == ["allow:toolu_1"]
        assert inputs == ["later"]  # the next input: the REPL runs it once the turn is over
        assert mcp.calls[0] == _poll(inbox, poll_seconds=0.01, busy=True)  # a long poll of one pulse
    finally:
        inbox.stop()


async def test_a_busy_heartbeat_is_a_long_poll_that_brings_a_tap_the_moment_it_is_queued() -> None:
    """Until 2026-12-05 the heartbeat returned at once and the inbox slept a pulse (30 s) between them:
    a tap on the turn's own ask waited up to 30 s (the user: yes to "a long-polling heartbeat would
    answer in about a second"). The heartbeat is a long poll now — the daemon holds it until a tap is
    queued — so the tap is handed over at once, with no pulse of sleep before the next heartbeat."""

    class Daemon:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.tap: asyncio.Future = asyncio.get_running_loop().create_future()

        async def call(self, server: str, name: str, args: dict[str, Any]) -> Any:
            from metro.types import ToolOutput

            self.calls.append(args)
            if not args.get("busy"):
                return ToolOutput("[]")
            tap, self.tap = await self.tap, asyncio.get_running_loop().create_future()  # held until a tap; then a fresh hold
            return ToolOutput(json.dumps(tap))

    taken: list[dict[str, Any]] = []
    d = Daemon()
    inbox = TelegramInbox(d, "S", on_input=lambda t: None, on_callback=taken.append, busy=lambda: True, pulse_seconds=30)  # type: ignore[arg-type]
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while not d.calls:  # noqa: ASYNC110 — nothing to await but the fake's record
                await asyncio.sleep(0.01)
            t0 = asyncio.get_running_loop().time()
            d.tap.set_result([{"kind": "callback", "data": "allow:toolu_1", "callback_id": "cb1"}])
            while not taken:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert asyncio.get_running_loop().time() - t0 < 1
        assert d.calls[0] == {
            "session": "S",
            "poll_seconds": 30,
            "busy": True,
            "client": inbox.client,
        }  # the daemon is asked to wait a pulse
    finally:
        inbox.stop()


async def test_the_turn_s_end_kicks_the_inbox_off_a_heartbeat_in_flight() -> None:
    """The turn ends under a heartbeat in flight (`kick`, from the turn task's done callback): the loop
    goes to the idle poll at once and takes what the daemon held for it; the call in flight is neither
    waited for nor cancelled — the tap it was holding is handed over when it returns."""

    class Daemon:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.held: asyncio.Future = asyncio.get_running_loop().create_future()
            self.first = True

        async def call(self, server: str, name: str, args: dict[str, Any]) -> Any:
            from metro.types import ToolOutput

            self.calls.append(args)
            if args.get("busy"):
                return ToolOutput(json.dumps(await self.held))
            first, self.first = self.first, False
            return ToolOutput(json.dumps([{"kind": "message", "text": "next"}] if first else []))

    taken: list[dict[str, Any]] = []
    inputs: list[str] = []
    running = True
    d = Daemon()
    inbox = TelegramInbox(d, "S", on_input=inputs.append, on_callback=taken.append, busy=lambda: running, pulse_seconds=30)  # type: ignore[arg-type]
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while not d.calls:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
            running = False
            inbox.kick()
            while not inputs:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert [a.get("busy") for a in d.calls][:2] == [True, None]  # the heartbeat, then the idle poll at once
        assert all(a.get("busy") is None for a in d.calls[1:])  # and idle polls from there on
        assert inputs == ["next"] and taken == []
        d.held.set_result([{"kind": "callback", "data": "allow:toolu_1", "callback_id": "cb1"}])  # the ask's tap, late
        async with asyncio.timeout(5):
            while not taken:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert [c["data"] for c in taken] == ["allow:toolu_1"]
    finally:
        inbox.stop()


async def test_a_heartbeat_the_daemon_never_answers_is_bounded_and_the_stack_reopened() -> None:
    """2026-12-09, 23:50:26: a turn's heartbeat whose transport died silently never returned — no beat went
    out again, the daemon aged the session past its TTL, and a message the user sent under the turn was
    answered "its session is no longer live" 3 ms after arriving. The heartbeat is bounded as the idle
    poll is: past the deadline the daemon is marked dead, the stack reopened, and the beat goes on."""
    import asyncio

    from metro.types import ToolOutput

    class Gone:
        """The first heartbeat's transport dies under it: that call never answers. The stack reopened, the
        next call answers at once."""

        def __init__(self) -> None:
            self.dead: list[str] = []
            self.beats = 0
            self.connects = 0
            self.gone = True

        async def connect_all(self) -> list:
            self.connects += 1
            self.dead = []  # as the real manager: the dead stack dropped, a fresh one opened
            self.gone = False
            return []

        def mark_dead(self, server: str, why: str = "") -> None:
            if server not in self.dead:
                self.dead.append(server)

        async def call(self, server: str, tool: str, args: dict[str, Any]) -> ToolOutput:
            if args.get("busy"):
                self.beats += 1
                if self.gone:
                    await asyncio.sleep(3600)  # the dead transport: nothing comes back
            return ToolOutput("[]")

    daemon = Gone()
    inbox = TelegramInbox(daemon, "S", on_input=lambda t: None, on_callback=lambda r: None, busy=lambda: True, pulse_seconds=0.2)  # type: ignore[arg-type]  # a pulse and a grace bound the beat: its shape, not its seconds
    inbox.daemon_poll_cap_s = 0.2
    inbox.poll_grace_s = 0.2
    inbox.start()
    try:
        async with asyncio.timeout(5):
            while daemon.beats < 2:  # noqa: ASYNC110  # the second beat only goes out once the first was abandoned
                await asyncio.sleep(0.01)
    finally:
        inbox.stop()
    assert daemon.connects == 1 and daemon.dead == []  # marked once, reopened once: the beat goes on
    assert inbox.polls == 0  # a busy inbox beats, it never idle-polls


async def test_an_inbox_parked_after_an_empty_poll_heartbeats_once_a_turn_starts() -> None:
    """The 2026-12-05 "No metro instance took a button press": the idle poll came back empty and the
    inbox parked on its wake event — `kick` had no caller, so for the rest of the process. A turn
    that started under the wait got no heartbeat: the daemon forgot the session after its TTL and
    swept the tap on the turn's own ask. The park is bounded by a pulse — and a turn's start kicks the inbox out
    of it (`Repl._spawn_turn`, 2026-12-11: until then a prompt typed under the park ran with no poll out for
    the whole pulse). Here the park is a long one and the kick is what ends it: an event, not a moment picked
    on the clock (until 2026-12-11 this flipped `running` 50 ms after the first poll and assumed the park;
    under xdist load an idle poll that began just before the flip was recorded just after it — red)."""
    mcp = FakeMCP([[]])
    running = False
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, busy=lambda: running, pulse_seconds=30)
    inbox.start()
    try:
        mcp.gate.set()  # the one idle poll returns at once: empty — and the inbox parks on its wake event
        async with asyncio.timeout(5):
            while inbox.polls < 1:  # noqa: ASYNC110 - nothing to await but the inbox's own count
                await asyncio.sleep(0.01)
        # the count is seen only once the inbox task has yielded, and it yields nowhere between that count
        # and the park: the inbox is parked now, for thirty seconds
        running = True  # a turn starts under the park
        n = len(mcp.calls)
        inbox.kick()  # as the turn's start does: the park ends now
        async with asyncio.timeout(5):
            while not any(a.get("busy") for _, a in mcp.calls):  # noqa: ASYNC110
                await asyncio.sleep(0.01)
    finally:
        inbox.stop()
    idle = _poll(inbox, poll_seconds=40)
    beat = _poll(inbox, poll_seconds=30, busy=True)  # a heartbeat asks for a pulse
    assert mcp.calls[0] == idle and all(c == idle for c in mcp.calls[:n])  # idle polls until the turn: a bounded park polls again
    assert mcp.calls[n:] and all(c == beat for c in mcp.calls[n:])  # from the turn on: the heartbeat, and nothing else


async def test_the_inbox_never_waits_behind_a_call_in_flight_on_the_turn_s_client() -> None:
    """The live condition of 2026-12-04 ("the same place for the 5th time"): on ONE MCP client a
    call waits behind any call in flight — a turn's 40 s poll held the inbox's heartbeat for 40 s,
    the tap sat in the queue for the sweep. So the inbox has its own connection: two managers, the
    turn's held open, the inbox's answers at once. The REPL's test fakes model it with a client that
    serialises; here the real `MCPManager` shape is replaced by the behaviour itself."""
    import time

    class Serialising:
        """One MCP client: a call waits for the previous one (the SDK's per-session serialisation)."""

        def __init__(self) -> None:
            self.lock = asyncio.Lock()

        async def call(self, server: str, name: str, args: dict[str, Any]) -> Any:
            from metro.types import ToolOutput

            async with self.lock:
                await asyncio.sleep(args.get("poll_seconds", 0) or 0.01)
                tap = [{"kind": "callback", "data": "allow:toolu_1", "callback_id": "cb1"}] if args.get("busy") else []
                return ToolOutput(json.dumps(tap))

    async def on_shared_client() -> float:
        shared = Serialising()
        taken: list[dict[str, Any]] = []
        inbox = TelegramInbox(shared, "S", on_input=lambda t: None, on_callback=taken.append, busy=lambda: True, pulse_seconds=0.01)
        turn_call = asyncio.ensure_future(shared.call("telegram", "poll_telegram", {"poll_seconds": 0.4}))
        await asyncio.sleep(0.02)
        inbox.start()
        t0 = time.monotonic()
        while not taken and time.monotonic() - t0 < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        waited = time.monotonic() - t0
        inbox.stop()
        await turn_call
        return waited

    async def on_own_client() -> float:
        own = Serialising()
        taken: list[dict[str, Any]] = []
        inbox = TelegramInbox(own, "S", on_input=lambda t: None, on_callback=taken.append, busy=lambda: True, pulse_seconds=0.01)
        inbox.start()
        t0 = time.monotonic()
        while not taken and time.monotonic() - t0 < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        waited = time.monotonic() - t0
        inbox.stop()
        return waited

    shared = await on_shared_client()
    own = await on_own_client()
    assert own < 0.2, own  # its own connection: the tap is taken at once
    assert shared > 0.3, shared  # on the turn's client it waited behind the 0.4 s call — the bug


async def test_a_busy_heartbeat_hands_over_taps_and_the_replies_to_a_message_that_awaits_one() -> None:
    """Under a turn the daemon hands a busy session its taps and the reply to a message that awaits one
    (the Question tool's `Type something`, 2026-12-07) — and both heartbeat paths dropped every message
    record, so a typed answer never reached the REPL. A message goes to `on_message`: taken, it is the
    question's; left (a `/command`, a reply whose question is gone), it is the next input, like any
    message — never lost."""
    import json

    from metro.types import ToolOutput

    taps: list[dict[str, Any]] = []
    inputs: list[str] = []

    class M:
        def __init__(self) -> None:
            self.records = [
                {"kind": "callback", "data": "1:c1", "callback_id": "cb"},
                {"kind": "message", "text": "my answer", "reply_to": 102},
                {"kind": "message", "text": "/stop", "reply_to": 102},
                {"kind": "message", "text": "later"},
            ]

        async def call(self, server: str, name: str, args: dict[str, Any]) -> Any:
            out, self.records = self.records, []
            return ToolOutput(json.dumps(out))

    def the_answer(rec: dict[str, Any]) -> bool:
        return rec.get("reply_to") == 102 and not rec["text"].startswith("/")

    inbox = TelegramInbox(
        M(), "S", on_input=inputs.append, on_callback=taps.append, on_message=the_answer, busy=lambda: True, pulse_seconds=0.01
    )
    inbox.start()
    try:
        await wait_until(lambda: taps and "later" in inputs, limit=5)
    finally:
        inbox.stop()
    assert taps == [{"kind": "callback", "data": "1:c1", "callback_id": "cb"}]
    assert inputs == ["/stop", "later"]


async def test_the_inbox_reopens_a_dead_client_and_polls_again() -> None:
    """The daemon restarted under a poll in flight: the client is dead for good (`MCPManager.dead` names
    it) and every poll would answer `Connection closed` in 0 ms against a daemon that is back — the
    REPL's inbox was deaf for an evening (2026-12-05). The loop sees `dead`, calls `connect_all()` (the
    stack reopened, bounded), and its next poll goes through the new client."""
    mcp = FakeMCP([])
    mcp.gate.set()
    mcp.dead = ["telegram"]  # type: ignore[attr-defined]
    reconnects = 0
    real_call = mcp.call

    async def call(server: str, name: str, args: dict[str, Any]) -> Any:
        if mcp.dead:
            from metro.types import ToolOutput

            return ToolOutput("MCP error from telegram/poll_telegram: Connection closed", True)
        return await real_call(server, name, args)

    async def connect_all() -> list[Any]:
        nonlocal reconnects
        reconnects += 1
        mcp.dead = []  # type: ignore[attr-defined]
        return []

    mcp.call = call  # type: ignore[method-assign]
    mcp.connect_all = connect_all  # type: ignore[attr-defined]
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, busy=lambda: True, pulse_seconds=0.01)
    inbox.start()
    try:
        # the poll that found the client dead, the reopen, then two more polls on the new client
        await wait_until(lambda: reconnects == 1 and sum(1 for n, _ in mcp.calls if n == "poll_telegram") >= 3, limit=5)
    finally:
        inbox.stop()
    assert reconnects == 1 and mcp.dead == []  # one reopen, then the loop went on polling on the new client


async def test_an_inbox_whose_reopen_failed_tries_again_at_each_backoff_and_says_it_is_back(fast_sleep: list[float]) -> None:
    """The daemon rebuilt under an idle REPL (2026-12-18): the poll came back `Connection closed` — dead, reopened
    at once — and the reopen landed in the replacement's start-up window, three seconds before it listened.
    `_connect_all` clears the dead mark with the server still missing, and the loop, looking for the mark alone,
    never tried again: `is not connected` once a minute, a row each, and a deaf inbox for the rest of the
    process. A server with no client is reopened too, at each backoff until one holds; the recovery is said."""
    from metro.types import ToolOutput

    mcp = FakeMCP([])
    mcp.gate.set()
    mcp.dead = []  # type: ignore[attr-defined]
    reopens = 0

    async def connect_all() -> list[Any]:
        nonlocal reopens
        reopens += 1
        mcp.dead = []  # type: ignore[attr-defined]
        return []

    def is_connected(server: str) -> bool:
        return reopens >= 3  # the daemon listens from the third attempt on

    async def call(server: str, name: str, args: dict[str, Any]) -> Any:
        if not is_connected(server):
            return ToolOutput("MCP server 'telegram' is not connected", True)  # what `_request` answers with no client
        mcp.calls.append((name, args))
        return ToolOutput("[]")

    mcp.call = call  # type: ignore[method-assign]
    mcp.connect_all = connect_all  # type: ignore[attr-defined]
    mcp.is_connected = is_connected  # type: ignore[attr-defined]
    said: list[str] = []
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, on_error=said.append, pulse_seconds=0.01)
    inbox.start()
    try:
        await wait_yielding(lambda: reopens == 3 and inbox.polls >= 2, limit=5)
    finally:
        inbox.stop()
    # the first failure alone is said — the second is not news — and the recovery once
    assert [s.split(" (retrying")[0] for s in said] == [
        "telegram: the inbox's poll failed — RuntimeError: MCP server 'telegram' is not connected",
        "telegram: the inbox is back — 2 failed polls over 0 min",
    ]


async def test_a_dead_daemon_is_said_at_its_backoff_s_milestones_then_once_in_ten_minutes_never_a_row_a_minute(
    fast_sleep: list[float],
) -> None:
    """The user, 2026-12-18: "lines take more and more of repl screen" — the failed poll was a row at every 60 s
    backoff, for as long as the daemon was gone. Said at the first failure, at 8 s and at 60 s, then once in ten
    failures; the backoff itself is as it was."""
    mcp = FakeMCP([])
    mcp.gate.set()
    calls = 0

    async def boom(server: str, name: str, args: dict[str, Any]) -> Any:
        nonlocal calls
        calls += 1
        raise RuntimeError("daemon down")

    mcp.call = boom  # type: ignore[method-assign]
    said: list[str] = []
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, on_error=said.append)
    inbox.start()
    try:
        await wait_yielding(lambda: calls >= 21, limit=5)
    finally:
        inbox.stop()
    # failures 1, 4 and 7 (1 s, 8 s, 60 s), then the 60 s backoff alone, one row in ten failures — wherever the
    # instant sleep had got to when the test looked (the inbox goes on failing past 21 in no time)
    moments = [re.search(r"\(retrying in (\d+)s", s)[1] for s in said]
    assert moments[:3] == ["1", "8", "60"] and set(moments[3:]) <= {"60"}
    counts = [int(re.search(r"· (\d+) failed polls", s)[1]) for s in said[2:]]
    assert counts[0] == 7 and counts[1] % 10 == 0 and all(b - a == 10 for a, b in pairwise(counts[1:]))
    assert len(said) <= 4 + calls // 10


async def test_the_inbox_backs_off_when_the_daemon_is_down_and_never_dies() -> None:
    mcp = FakeMCP([])
    mcp.gate.set()
    calls = 0

    async def boom(server: str, name: str, args: dict[str, Any]) -> Any:
        nonlocal calls
        calls += 1
        raise RuntimeError("daemon down")

    mcp.call = boom  # type: ignore[method-assign]
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None)
    inbox.start()
    try:
        await asyncio.sleep(0.05)
        assert calls >= 1 and not inbox._task.done()  # type: ignore[union-attr]
    finally:
        inbox.stop()


async def test_a_failed_poll_is_said_to_the_listener_never_printed_above_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    """The line the user saw, raw, above the prompt, every 60 s (2026-12-18): the inbox's failure went to
    stderr by a plain print from its task — under `patch_stdout` nothing catches a stderr write, so each
    one landed in the scrollback. With `on_error` it is the listener's: the REPL keeps it as a row. Without
    one (a harness of its own) it is still printed — never silent."""
    mcp = FakeMCP([])
    mcp.gate.set()

    async def boom(server: str, name: str, args: dict[str, Any]) -> Any:
        raise RuntimeError("daemon down")

    mcp.call = boom  # type: ignore[method-assign]
    said: list[str] = []
    printed: list[str] = []

    class _Err:
        def write(self, s: str) -> int:
            printed.append(s)
            return len(s)

        def flush(self) -> None:
            pass

    monkeypatch.setattr(sys, "stderr", _Err())
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, on_error=said.append)
    inbox.start()
    try:
        await wait_until(lambda: len(said) >= 1, limit=5)
    finally:
        inbox.stop()
    assert said and said[0].startswith("telegram: the inbox's poll failed — RuntimeError: daemon down (retrying in 1s)")
    assert printed == []  # nothing above the prompt: the listener has the row
    # and with no listener the line is still said — a harness of its own is never left silent
    bare = TelegramInbox(mcp, "S2", on_input=lambda t: None, on_callback=lambda r: None)
    bare.start()
    try:
        await wait_until(lambda: any("inbox's poll failed" in p for p in printed), limit=5)
    finally:
        bare.stop()


async def test_a_fault_in_handing_a_record_out_is_said_and_the_inbox_goes_on() -> None:
    """2026-12-18, 20:40: this REPL's inbox took nothing for over ten minutes while its own posts went out —
    four of the user's taps sat in the daemon's queue. A handler's exception was outside the loop's guard: the
    task ended and no row said so. One record's fault is a row; the rest are handed, the loop goes on."""
    mcp = FakeMCP([[{"kind": "callback", "data": "allow:x"}], [{"kind": "callback", "data": "allow:y"}]])
    mcp.gate.set()
    seen: list[str] = []

    def on_callback(rec: dict[str, Any]) -> None:
        seen.append(str(rec["data"]))
        if len(seen) == 1:
            raise RuntimeError("handler fault")

    said: list[str] = []
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=on_callback, on_error=said.append, pulse_seconds=0.01)
    inbox.start()
    try:
        await wait_until(lambda: len(seen) == 2, limit=5)
        assert inbox._task is not None and not inbox._task.done()  # type: ignore[union-attr]  # the loop survived the fault
    finally:
        inbox.stop()
    assert said == ["telegram: a record could not be handed over — RuntimeError: handler fault"]


async def test_an_inbox_that_ends_by_itself_is_said_and_a_stopped_one_is_not() -> None:
    """A loop that ends with no stop is a row: nothing else would say the chat went deaf. `stop()` clears the
    task first, so it and the exit stay silent."""
    mcp = FakeMCP([])
    mcp.gate.set()
    said: list[str] = []
    inbox = TelegramInbox(mcp, "S", on_input=lambda t: None, on_callback=lambda r: None, on_error=said.append, pulse_seconds=0.01)
    inbox.start()
    inbox.stop()
    assert said == []

    async def ends_by_itself() -> None:
        raise RuntimeError("the guard missed this")

    boom = asyncio.ensure_future(ends_by_itself())
    inbox._task = boom  # type: ignore[assignment]
    boom.add_done_callback(inbox._ended)
    await asyncio.gather(boom, return_exceptions=True)
    assert said == ["telegram: the inbox stopped — RuntimeError: the guard missed this"]
    assert "stopped under S" in inbox.status()


async def test_the_inbox_status_names_its_key_its_loop_and_its_last_poll() -> None:
    """The line `/tg` shows: under which key it polls (the one a keyboard must be posted under), whether the loop
    runs, and when it last went through — the three facts that took an hour to gather by hand on 2026-12-18."""
    inbox = TelegramInbox(FakeMCP([]), "20261218T164454-ab613f4a", on_input=lambda t: None, on_callback=lambda r: None)
    assert inbox.status() == "telegram: inbox stopped under 20261218T164454-ab613f4a · 0 polls · never polled"
    inbox.last_poll = asyncio.get_running_loop().time() - 12
    inbox._task = asyncio.ensure_future(asyncio.sleep(3600))  # type: ignore[assignment]
    try:
        assert inbox.status() == "telegram: inbox polling under 20261218T164454-ab613f4a · 0 polls · last poll 12 s ago"
    finally:
        inbox._task.cancel()  # type: ignore[union-attr]
        inbox._task = None
