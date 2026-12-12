"""Shared fixtures: an isolated metro home (and Claude's registry), a loop factory, a fake tool."""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from metro import sound as snd
from metro.config import SCRATCH
from metro.loop import AgentLoop
from metro.provider import RetryableProviderError
from metro.session import SessionStore
from metro.tools import ToolContext, ToolRegistry
from metro.types import (
    Message,
    MessageDone,
    MessageStart,
    ModelInfo,
    ProviderEvent,
    Role,
    StopReason,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolInputDelta,
    ToolOutput,
    ToolSpec,
    ToolUseBlock,
    ToolUseStart,
    Usage,
)

# The suite's tmp is an ordinary directory on every machine. pytest's default is the system's, and on Linux
# that is `/tmp` — the policy's scratch ground (`config.SCRATCH`: an `rm` under it never asks), so a
# `tmp_path` there had its deletions allowed where six tests read an ask (2026-12-10: 19 more passed the
# moment the tmp moved out of the sandbox's `/tmp`). `/dev/shm` is the tmpfs every Linux has (12 MB for the
# whole suite); a Mac's own tmp (`/var/folders`) needs nothing. pytest numbers its runs under the root as
# under the default, so two sessions testing one tree do not clobber each other.
if Path(tempfile.gettempdir()).resolve().is_relative_to(SCRATCH.expanduser().resolve()) and os.access("/dev/shm", os.W_OK):
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", "/dev/shm")


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep tests off the real ~/.metro — the sessions, and the setup it holds too (METRO.md,
    settings.json, mcp.json, skills, plugins, memory)."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))  # the sessions, the setup, and config.toml with its themes
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    # …and a key that opens no door: a runtime built without a provider makes the real one, and the real one
    # wants a key (`ProviderConfig.resolve_key`); the tests that resume that way send no request. Until
    # 2026-12-10 they passed on the developer's own `~/.zai_key` alone — and failed in the sandbox, where no
    # home is mounted. A test of the missing-key error deletes it itself (`test_key_resolution_order`).
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setenv(
        "METRO_NO_SANDBOX", "1"
    )  # no test starts a container: Bash runs on the host, as before the sandbox (the pty child inherits it)
    return tmp_path


@pytest.fixture(autouse=True)
def silent_cues(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No test reaches a speaker: the player is a no-op, suite-wide. A Repl a test builds is unmuted
    and its last keystroke long ago, so every test turn's end was the real cue — 81 `afplay` runs in
    test_repl + test_pty alone (2026-12-06, the user at the machine: "a lot of prompt end sounds").
    A test that counts cues replaces the recorder with its own (`cues`, `home`); the pty child does
    the same to itself (`_pty.child`).

    The default cues are a Mac's files. Elsewhere they are not on disk, and `play` rings the bell
    without naming them — so the suite gives each default a file of its own under the test's tmp,
    named as the Mac's (2026-12-10: the sandbox image has no `/System/Library/Sounds`) — under the session's
    tmp, not the test's: a directory listed by a test shows what the test put there."""

    files = {}
    root = tmp_path_factory.mktemp("sounds")
    for event, name in snd.DEFAULT_SOUNDS.items():
        path = root / Path(name).name
        path.touch()
        files[event] = str(path)
    monkeypatch.setattr(snd, "DEFAULT_SOUNDS", files)

    async def silent(name: str) -> None:
        return None

    monkeypatch.setattr(snd, "_play", silent)


@pytest.fixture(autouse=True)
def fresh_rich_styles() -> Iterator[None]:
    """rich memoises a style's ANSI codes on the style object at its first render, and its styles
    travel process-wide through caches keyed by value (`Style.parse`, `Style._add` of the stack
    combine, `text.rich_theme`) — so a test that rendered the theme's markdown under one colour
    system would fix the codes for the next test's, whatever colour system that one asks for. Every
    test starts with fresh styles."""
    from rich.style import Style

    from metro.text import rich_theme

    def clear() -> None:
        Style.parse.cache_clear()
        Style._add.cache_clear()  # the stack combine's cache, keyed by value
        rich_theme.cache_clear()

    clear()
    yield
    clear()


@pytest.fixture
def fast_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Make asyncio.sleep instant inside the loop and record the requested delays."""

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return delays


# --- scripted provider -------------------------------------------------------------


class Say:
    def __init__(self, text: str, *, stop: StopReason = StopReason.END_TURN, think: str = "") -> None:
        self.text, self.stop, self.think = text, stop, think


class Call:
    def __init__(self, name: str, input: dict[str, Any], *, text: str = "", think: str = "") -> None:
        self.text, self.think, self.calls = text, think, [(name, input)]


class Calls:
    def __init__(self, *calls: tuple[str, dict[str, Any]], text: str = "", think: str = "") -> None:
        self.text, self.think, self.calls = text, think, list(calls)


class Stop:
    def __init__(self, reason: StopReason, *, tool: tuple[str, dict[str, Any]] | None = None, text: str = "") -> None:
        self.reason, self.tool, self.text = reason, tool, text


class Fail:
    def __init__(self, error: Exception) -> None:
        self.error = error


class FailAfter:
    def __init__(self, text: str, error: Exception, *, think: str = "") -> None:
        self.text, self.error, self.think = text, error, think  # the deltas first (thinking, text), then the failure


class Hold:
    """Streams its thinking and text, then holds the stream open until the turn is cancelled: what a
    Ctrl-C mid-stream lands on. `holding` is set once the deltas are out."""

    def __init__(self, text: str, *, think: str = "") -> None:
        self.text, self.think = text, think
        self.holding = asyncio.Event()


class Burst:
    """Starts `n` tool calls — the same one, or `distinct` different ones — and never ends its response: a
    model off the rails (1,134 calls in one response, 2026-12-10). The burst cap must cut the stream at its
    (cap + 1)-th call, not wait for an end that does not come; `closed` is set once the loop closed it."""

    def __init__(self, n: int, *, name: str = "Read", text: str = "", distinct: int = 1) -> None:
        self.n, self.name, self.text, self.distinct = n, name, text, distinct
        self.closed = False


class Runaway:
    """A call whose input runs away into whitespace (2026-12-11: one `Update` turned into spaces at char 168
    of its JSON and streamed 64k output tokens): its `head`, then `spaces` whitespace characters in pieces,
    then (`end`) the `tail` that makes the JSON whole and a response as the fake always ends one — or the
    stream held open for good, and the degenerate guard is what cuts it. `streamed` counts the pieces the
    loop took; `closed` is set when it left the stream before the end."""

    def __init__(
        self,
        name: str = "Update",
        *,
        head: str = '{"text": "a',
        tail: str = 'b"}',
        spaces: int = 4_000,
        text: str = "",
        end: bool = False,
    ) -> None:
        self.name, self.head, self.tail, self.text = name, head, tail, text
        self.spaces, self.end = spaces, end
        self.streamed = 0
        self.closed = False


Step = Say | Call | Calls | Stop | Fail | FailAfter | Hold | Burst | Runaway


class FakeProvider:
    """Scripted provider: each stream() call consumes one step; records every request."""

    def __init__(self, script: list[Step], *, chunk: int = 4) -> None:
        self.script = list(script)
        self.chunk = chunk
        self.requests: list[dict[str, Any]] = []
        self.complete_requests: list[dict[str, Any]] = []
        self._n = 0
        self.models = [ModelInfo("fake", "The fake model", "2026-01-01T00:00:00Z")]  # what list_models answers
        self.model_error: Exception | None = None  # raised by list_models when set
        self.complete_line: str | None = None  # the recap's answer when set; None = a dash (nothing to recap)

    async def stream(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        max_tokens: int,
    ) -> AsyncIterator[ProviderEvent]:
        self.requests.append(
            {
                "model": model,
                "system": system,
                "messages": list(messages),
                "tools": list(tools),
                "max_tokens": max_tokens,
            }
        )
        if not self.script:
            raise RuntimeError("FakeProvider: script exhausted")
        step = self.script.pop(0)
        if isinstance(step, Fail):
            raise step.error
        yield MessageStart(Usage(input_tokens=10))
        text = getattr(step, "text", "")
        think = getattr(step, "think", "")
        calls: list[tuple[str, dict[str, Any]]] = []
        if isinstance(step, Call):
            calls = step.calls
        elif isinstance(step, Calls):
            calls = step.calls
        elif isinstance(step, Stop):
            calls = [step.tool] if step.tool else []
        for i in range(0, len(think), self.chunk):
            yield ThinkingDelta(think[i : i + self.chunk])
        for i in range(0, len(text), self.chunk):
            yield TextDelta(text[i : i + self.chunk])
        if isinstance(step, FailAfter):
            raise step.error
        if isinstance(step, Hold):
            step.holding.set()
            await asyncio.Event().wait()  # the stream stays open until the turn is cancelled
        if isinstance(step, Burst):
            try:
                for i in range(step.n):
                    self._n += 1
                    tid = f"toolu_{self._n}"
                    yield ToolUseStart(tid, step.name)
                    yield ToolInputDelta(tid, json.dumps({"offset": 397} if i % step.distinct == 0 else {"offset": 397 + i}))
                await asyncio.Event().wait()  # the response never ends: the burst cap is what cuts it
            finally:
                step.closed = True
        announced = False  # a Runaway's call was announced as its input streamed, not at the response's end
        if isinstance(step, Runaway):
            self._n += 1
            tid = f"toolu_{self._n}"
            yield ToolUseStart(tid, step.name)
            pieces = [step.head, *(" " * 500 for _ in range(step.spaces // 500))]
            if step.spaces % 500:
                pieces.append(" " * (step.spaces % 500))
            done = False
            try:
                for piece in pieces:
                    yield ToolInputDelta(tid, piece)
                    step.streamed += 1
                if not step.end:
                    await asyncio.Event().wait()  # the input never comes back: the guard is what cuts it
                done = True
            finally:
                step.closed = not done
            calls = [(step.name, json.loads(step.head + " " * step.spaces + step.tail))]
            announced = True
        blocks: list[Any] = []
        if think:
            blocks.append(ThinkingBlock(think))
        if text:
            blocks.append(TextBlock(text))
        for name, inp in calls:
            if not announced:
                self._n += 1
                tid = f"toolu_{self._n}"
                yield ToolUseStart(tid, name)
                yield ToolInputDelta(tid, json.dumps(inp))
            blocks.append(ToolUseBlock(tid, name, inp))
        stop = step.stop if isinstance(step, Say) else step.reason if isinstance(step, Stop) else StopReason.TOOL_USE
        msg = Message(
            role=Role.ASSISTANT,
            content=blocks,
            stop_reason=stop,
            usage=Usage(input_tokens=100, output_tokens=5, cache_read_input_tokens=50),
        )
        yield MessageDone(msg)

    async def close(self) -> None:
        return None

    async def list_models(self) -> list[ModelInfo]:
        if self.model_error is not None:
            raise self.model_error
        return list(self.models)

    async def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[Message],
        max_tokens: int,
        on_text: Callable[[str], None] | None = None,
    ) -> Message:
        self.complete_requests.append({"model": model, "system": system, "messages": list(messages)})
        if self.script and isinstance(self.script[0], Fail):
            raise self.script.pop(0).error
        recap = system.lstrip().startswith("# The recap")  # RECAP_PROMPT: nothing to recap, the opening stands
        text = self.complete_line if recap and self.complete_line is not None else ("-" if recap else "summary")
        return Message(
            role=Role.ASSISTANT,
            content=[TextBlock(text)],
            stop_reason=StopReason.END_TURN,
            usage=Usage(input_tokens=50, output_tokens=5),
        )


class FakeTool:
    def __init__(
        self,
        name: str,
        *,
        output: str = "ok",
        is_read_only: bool = False,
        error: Exception | None = None,
        delay: float = 0.0,
        block: asyncio.Event | None = None,
        on_run: Any = None,
        summary: str = "",
        diff: str = "",
    ) -> None:
        self.name = name
        self.block, self.on_run = block, on_run
        self.summary, self.diff = summary, diff
        self.description = f"fake {name}"
        self.input_schema = {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        }
        self.is_read_only = is_read_only
        self.calls: list[dict[str, Any]] = []
        self.output, self.error, self.delay = output, error, delay

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        self.calls.append(args)
        if self.on_run is not None:
            await self.on_run()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.block is not None:
            await self.block.wait()
        if self.error is not None:
            raise self.error
        return ToolOutput(self.output, summary=self.summary, diff=self.diff)


class ReplDriver:
    """The Repl internals a scripted test drives, by intent — the one place that knows their names,
    so a rename in `repl.py` touches this class and not the tests. `driver(repl)` wraps a Repl; what
    it does not cover (the layout tree, prompt_toolkit's bindings) a test reads for itself."""

    def __init__(self, repl: Any) -> None:
        self.repl = repl

    def start_turn(self, text: str) -> None:
        self.repl._start_turn(text)

    async def wait_idle(self) -> None:
        await self.repl._wait_idle()

    def cancel(self) -> None:
        self.repl._cancel()

    async def submit_during_turn(self, text: str) -> None:
        await self.repl._submit_during_turn(text)

    def enqueue(self, text: str) -> None:
        self.repl._enqueue(text)

    async def run_input(self, text: str) -> bool:
        return await self.repl._run_input(text, drain=False)

    def answer(self, value: str) -> None:
        self.repl._answer(value)  # sync, as the y/n/a binding's handler is

    def move_question(self, delta: int) -> None:
        self.repl._question_move(delta)

    def goto_question(self, index: int) -> None:
        self.repl._question_goto(index)

    def choose_question(self) -> None:
        self.repl._question_enter()

    def send_question(self) -> None:
        self.repl._question_send()

    def escape_question(self) -> None:
        self.repl._question_escape()

    async def rebuild(self, runtime: Any) -> None:
        await self.repl._rebuild(runtime)


def driver(repl: Any) -> ReplDriver:
    return ReplDriver(repl)


class Tty(io.StringIO):
    """A StringIO that claims to be a terminal: what the Printer writes bytes to when it must."""

    def isatty(self) -> bool:
        return True


class Policy:
    """What the loop reads of a permission policy (`permissions.PermissionPolicy` without the
    rules): `decide`, the `decide_async` the loop calls, and the classifier slot `auto`."""

    auto = None

    def decide(self, call, tool, ctx):
        raise NotImplementedError

    async def decide_async(self, call, tool, ctx, request=""):
        return self.decide(call, tool, ctx)


class PromptMCP:
    """Stands in for MCPManager with one prompt, `echo:greet` (`name` required, `punctuation` not): what
    `/echo:greet world` — or Telegram's `/echo_greet world` — asks, answered as the echo fixture answers
    `MCPManager.get_prompt` — or `reply`, given: that answer every time. `down`: a server that did not
    connect, which offers no prompt and says so (`app.expand_slash`)."""

    def __init__(self, reply: object | None = None, *, down: bool = False) -> None:
        from metro.mcp_client import McpPrompt, ServerStatus

        self.reply = reply
        self.connected = not down
        self.has_resources = False
        self.resources: dict = {}
        self.unavailable: dict = {}
        self.greet = McpPrompt("echo", "greet", "Greet someone by name.", [("name", True), ("punctuation", False)])
        self.prompts = {"echo": [self.greet]} if not down else {}
        self.status = {"echo": ServerStatus("echo", "failed", error="boom") if down else ServerStatus("echo", "ok")}
        self.asked: list[tuple[str, str, dict[str, str]]] = []

    async def connect_all(self) -> list:
        return []

    async def aclose(self) -> None:
        pass

    def summary(self) -> list[str]:
        return ["echo: ok · 0 tool(s)"]

    def report(self) -> list[str]:
        from metro.mcp_client import MCPManager

        return [*self.summary(), *MCPManager.offerings(self, "echo")]  # type: ignore[arg-type]

    def all_prompts(self) -> list:
        return [p for ps in self.prompts.values() for p in ps]

    def find_prompt(self, server: str, name: str):
        return self.greet if (server, name) == ("echo", "greet") and self.prompts else None

    def by_command(self, name: str):
        from metro.mcp_client import MCPManager

        return MCPManager.by_command(self, name)  # type: ignore[arg-type]

    async def get_prompt(self, server: str, name: str, arguments: dict[str, str]):
        from metro.mcp_client import PromptReply

        self.asked.append((server, name, arguments))
        if self.reply is not None:
            return self.reply
        return PromptReply(f"Say hello to {arguments.get('name', '')}{arguments.get('punctuation', '!')}")


class AllowAll(Policy):
    def decide(self, call, tool, ctx):
        from metro.types import Allow

        return Allow("yolo")


def make_loop(
    provider: FakeProvider,
    tmp_path: Path,
    *,
    tools: list | None = None,
    permissions=None,
    max_turns: int = 10,
    prices: dict | None = None,
) -> AgentLoop:
    session = SessionStore.create(cwd=tmp_path, model="fake", provider="fake", system_prompt="sys")
    registry = ToolRegistry(tools or [])
    return AgentLoop(
        provider=provider,
        model="fake",
        system="sys",
        session=session,
        tools=registry,
        permissions=permissions or AllowAll(),
        context=ToolContext(root=tmp_path, write_roots=[tmp_path]),
        max_turns=max_turns,
        prices=prices or {},
    )


async def collect(loop: AgentLoop, prompt: str, *, answer: bool = True, reply: str | None = "") -> list[Any]:
    """Run a turn, auto-answering permission asks (`answer`) and questions (`reply`: an option's
    label or the typed text, None = dismissed, "" = nobody could ask); returns the UI events."""
    from metro.types import PermissionRequest, QuestionRequest

    events: list[Any] = []
    async for ev in loop.run_turn(prompt):
        if isinstance(ev, PermissionRequest) and answer is not None:
            ev.future.set_result(answer)
        elif isinstance(ev, QuestionRequest):
            ev.future.set_result(reply)
        events.append(ev)
    return events


def retryable(msg: str = "overloaded") -> RetryableProviderError:
    return RetryableProviderError(msg)
