"""MCP: schema sanitizing, result formatting, the JSON server files (`mcp.json`, `.mcp.json`), and a real stdio server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import Call, FakeProvider, FakeTool, Say, collect, make_loop

from metro.app import build_runtime
from metro.config import Config
from metro.mcp_client import (
    MCPManager,
    ServerSpec,
    format_content,
    load_server_specs,
    sanitize_schema,
)
from metro.permissions import Allow, Ask
from metro.tools import DEFERRED_SCHEMA, ToolContext, ToolRegistry
from metro.tools.deferred import LoadArguments
from metro.types import ToolCall, ToolResultBlock

FIXTURE = Path(__file__).parent / "fixtures" / "servers" / "echo_mcp_server.py"


@pytest.fixture
async def echo_manager(tmp_path: Path) -> AsyncIterator[MCPManager]:
    """An `MCPManager` over the echo fixture server, not connected — a test connects as it needs, and the teardown
    closes it whatever happened before: unclosed, pytest-asyncio's teardown waits for good on the SDK's stdio reader
    and the server stays alive, so a failed assert before a bare close hung the run (2026-12-09, 2026-12-11)."""
    manager = MCPManager([ServerSpec("echo", sys.executable, [str(FIXTURE)])], log_dir=tmp_path / "logs")
    try:
        yield manager
    finally:
        await asyncio.wait_for(manager.aclose(), 10)


def test_sanitize_schema() -> None:
    s = sanitize_schema(
        {
            "type": "object",
            "properties": {"a": {"type": "string", "$ref": "#/$defs/x"}},
            "required": ["a", 3],
            "$defs": {"x": {}},
        }
    )
    assert s["type"] == "object" and s["required"] == ["a"] and "$defs" not in s and "$ref" not in s["properties"]["a"]
    assert sanitize_schema(None) == {"type": "object", "properties": {}, "required": []}
    assert sanitize_schema({"properties": "nope"})["properties"] == {}


def test_format_content() -> None:
    text = SimpleNamespace(type="text", text="hello")
    img = SimpleNamespace(type="image", mime_type="image/png", data="AAAA")
    res = SimpleNamespace(type="resource", resource=SimpleNamespace(text="file body", mime_type="text/plain"))
    other = SimpleNamespace(type="weird", model_dump=lambda: {"k": 1})
    out = format_content([text, img, res, other], {"structured": True})
    assert "hello" in out and "[image image/png, 4 bytes" in out and "file body" in out
    assert '{"k": 1}' in out and '{"structured": true}' in out


def test_load_server_specs_merges_the_json_scopes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`~/.metro/mcp.json` (user scope + `projects/<cwd>` local scope, Claude Code's shape), then
    `<cwd>/.mcp.json`; metro's `[mcp.servers.*]` wins by name, `disabled` drops one."""
    monkeypatch.setenv("GITLAB_PERSONAL_ACCESS_TOKEN", "tok")
    home = tmp_path / "metro"
    home.mkdir()
    cwd = tmp_path / "proj"
    cwd.mkdir()
    (home / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "codegraph": {
                        "command": "/bin/sh",
                        "args": ["-c", "exec codegraph start stdio"],
                        "env": {"K": "1"},
                    },
                    "gitlab": {"command": "npx", "args": ["-y", "${GITLAB_PERSONAL_ACCESS_TOKEN}"]},
                    "youtrack": {
                        "type": "http",
                        "url": "https://x/mcp",
                        "headers": {"Authorization": "Bearer ${GITLAB_PERSONAL_ACCESS_TOKEN}"},
                    },
                    "sse-old": {"type": "sse", "url": "https://x/sse"},
                    "bare-url": {"url": "https://x/mcp"},
                    "disabled-one": {"command": "true"},
                },
                "projects": {str(cwd.resolve()): {"mcpServers": {"local-only": {"command": "python3", "args": ["s.py"]}}}},
            }
        )
    )
    (cwd / ".mcp.json").write_text(json.dumps({"mcpServers": {"proj": {"command": "docker", "args": ["run"]}}}))
    cfg = Config()
    cfg.mcp_disabled = ["disabled-one"]
    cfg.mcp_servers = {"gitlab": {"command": "my-gitlab", "trust": "read_only"}}
    notes: list[str] = []
    specs = {s.name: s for s in load_server_specs(cfg, cwd, home, notes, trusted=True)}
    assert set(specs) == {"codegraph", "gitlab", "local-only", "proj", "youtrack", "bare-url"}
    assert specs["gitlab"].command == "my-gitlab" and specs["gitlab"].trust == "read_only"  # metro wins
    assert specs["codegraph"].env == {"K": "1"} and specs["codegraph"].args == [
        "-c",
        "exec codegraph start stdio",
    ]
    # an HTTP server is a spec, not a note: its headers with the env expanded; a URL without a type is one too
    yt, bare = specs["youtrack"], specs["bare-url"]
    assert yt.is_http and yt.url == "https://x/mcp" and yt.headers == {"Authorization": "Bearer tok"} and not yt.command
    assert yt.target == "https://x/mcp" and bare.is_http and bare.headers == {}
    assert any("sse-old" in n and "not supported" in n for n in notes) and any("disabled-one" in n for n in notes)
    assert not any("youtrack" in n or "bare-url" in n for n in notes)  # nothing said about a working server
    # a URL without http(s), or headers that are not an object: a config error naming the server
    cfg_url = Config()
    cfg_url.mcp_servers = {"bad-url": {"type": "http", "url": "youtrack.example/mcp"}}
    with pytest.raises(ValueError, match=r"'bad-url'.*no http\(s\) url"):
        load_server_specs(cfg_url, cwd, home, notes, trusted=True)
    cfg_bad = Config()
    cfg_bad.mcp_servers = {"bad-headers": {"type": "http", "url": "https://x/mcp", "headers": ["nope"]}}
    with pytest.raises(ValueError, match=r"'bad-headers'.*headers must be an object"):
        load_server_specs(cfg_bad, cwd, home, notes, trusted=True)
    # no file: only metro's own servers, and nothing is said
    empty = tmp_path / "empty"
    empty.mkdir()
    notes = []
    assert [s.name for s in load_server_specs(cfg, empty, empty, notes)] == ["gitlab"] and notes == []


def test_load_server_specs_survives_json_that_is_not_an_object(tmp_path: Path) -> None:
    """Valid JSON of the wrong shape is a note, never a crash at startup: a `mcp.json` that is a
    list, a `mcpServers` that is a string, a `projects` that is a list, a `.mcp.json` of `null` —
    the servers that are readable still load."""
    home, cwd = tmp_path / "metro", tmp_path / "proj"
    home.mkdir()
    cwd.mkdir()
    (home / "mcp.json").write_text(json.dumps({"mcpServers": {"good": {"command": "python3", "args": ["g.py"]}}, "projects": []}))
    notes: list[str] = []
    specs = {s.name: s for s in load_server_specs(Config(), cwd, home, notes)}
    assert set(specs) == {"good"} and any("mcp.json: projects: not an object" in n for n in notes)
    (home / "mcp.json").write_text("[]")
    (cwd / ".mcp.json").write_text("null")
    notes = []
    assert load_server_specs(Config(), cwd, home, notes) == []
    assert [n.rsplit(": ", 1)[-1] for n in notes] == ["not an object", "not an object"]
    (home / "mcp.json").write_text(json.dumps({"mcpServers": "nope", "projects": {str(cwd.resolve()): {"mcpServers": 7}}}))
    (cwd / ".mcp.json").write_text(json.dumps({"mcpServers": {"late": {"command": "true"}}}))
    notes = []
    assert [s.name for s in load_server_specs(Config(), cwd, home, notes, trusted=True)] == ["late"]
    assert sum("not an object" in n for n in notes) == 2
    notes = []
    assert load_server_specs(Config(), cwd, home, notes) == []  # untrusted (the default): read, said, never started
    assert notes[-1] == f"{cwd / '.mcp.json'}: skipped, the directory is not trusted (/trust)"


@pytest.mark.slow
async def test_real_stdio_server(tmp_path: Path) -> None:
    warnings: list[str] = []
    good = ServerSpec("echo", sys.executable, [str(FIXTURE)])
    bad = ServerSpec("nope", "/nonexistent/binary-xyz")
    manager = MCPManager([good, bad], log_dir=tmp_path / "logs", warn=warnings.append)
    try:
        tools = {t.name: t for t in await manager.connect_all()}
        assert set(tools) == {
            "mcp__echo__echo",
            "mcp__echo__add",
            "mcp__echo__fail",
            "mcp__echo__img",
            "mcp__echo__die",
        }
        assert tools["mcp__echo__add"].is_read_only and not tools["mcp__echo__echo"].is_read_only
        out = await tools["mcp__echo__echo"].run({"text": "hi"}, None)  # type: ignore[arg-type]
        assert out.content == "echo: hi" and not out.is_error
        out = await tools["mcp__echo__fail"].run({}, None)  # type: ignore[arg-type]
        assert out.is_error and "boom" in out.content
        out = await tools["mcp__echo__img"].run({}, None)  # type: ignore[arg-type]
        assert "[image image/png" in out.content and not out.is_error
        assert manager.status["echo"].state == "ok" and manager.status["echo"].tools == 5
        assert manager.status["nope"].state == "failed" and warnings and "nope" in warnings[0]
        assert (tmp_path / "logs" / "mcp-echo.log").exists()
        summary = "\n".join(manager.summary())
        assert "echo: ok · 5 tool(s)" in summary and "nope: failed" in summary
    finally:
        await manager.aclose()
    assert manager._clients == {}


@pytest.mark.slow
async def test_resources_and_prompts_are_listed_at_connect_read_and_gotten(tmp_path: Path, echo_manager: MCPManager) -> None:
    """What the fixture offers beyond its tools: a resource, a template and a picture, two prompts. They
    are listed at connect (`report`, `/mcp`'s rows), a resource is read by URI and a prompt is gotten with
    its arguments; a read or a get of what the server has not is an error output, never a raise, and never
    the server's failure. Closed, the manager offers nothing."""
    manager = echo_manager
    try:
        await manager.connect_all()
        st = manager.status["echo"]
        assert (st.state, st.tools, st.resources, st.prompts) == ("ok", 5, 3, 2)
        by_uri = {r.uri: r for r in manager.all_resources()}
        assert set(by_uri) == {"echo://hello", "echo://dot.png", "echo://upper/{text}"}
        upper = by_uri["echo://upper/{text}"]
        assert upper.template and upper.mime_type == "text/plain" and not by_uri["echo://hello"].template
        assert manager.has_resources
        greet = manager.find_prompt("echo", "greet")
        assert greet is not None and greet.command == "echo:greet" and greet.signature == "name [punctuation]"
        assert greet.arguments == [("name", True), ("punctuation", False)] and greet.description == "Greet someone by name."
        assert manager.find_prompt("echo", "nope") is None and manager.find_prompt("nowhere", "greet") is None
        assert greet.flat == "echo_greet"  # Telegram's spelling: its bot commands have no colon
        assert [p.command for p in manager.by_command("echo_greet")] == ["echo:greet"]
        assert [p.command for p in manager.by_command("echo:dialogue")] == ["echo:dialogue"]
        assert manager.by_command("echo_gree") == [] and manager.by_command("nowhere:greet") == []
        out = await manager.read_resource("echo", "echo://hello")
        assert (out.content, out.is_error, out.images) == ("hello from a resource", False, [])
        out = await manager.read_resource("echo", "echo://upper/abc")
        assert out.content == "ABC"
        out = await manager.read_resource("echo", "echo://dot.png")
        assert [i.media_type for i in out.images] == ["image/png"] and out.content == "[image image/png]"
        out = await manager.read_resource("echo", "echo://nope")
        assert out.is_error and manager.status["echo"].state == "ok"  # the call's failure, not the server's
        out = await manager.read_resource("nowhere", "echo://hello")
        assert out.is_error and "not connected" in out.content
        reply = await manager.get_prompt("echo", "greet", {"name": "world", "punctuation": "?"})
        assert (reply.text, reply.images, reply.error) == ("Say hello to world?", [], None)
        reply = await manager.get_prompt("echo", "dialogue", {})
        assert reply.text == '<message role="assistant">\nReady.\n</message>\n\nGo.'
        reply = await manager.get_prompt("echo", "nope", {})
        assert reply.error is not None and manager.status["echo"].state == "ok"
        assert "echo: ok · 5 tool(s) · 3 resource(s) · 2 prompt(s) · " in manager.summary()[0]
        report = "\n".join(manager.report())
        assert "  prompt /echo:greet name [punctuation] — Greet someone by name." in report
        assert "  prompt /echo:dialogue — Two messages, one of each role." in report
        assert "  resource echo://hello — A greeting, as text." in report
        assert "  template echo://upper/{text} — The text, uppercased." in report
        assert "not available" not in report  # the fixture answers every list
    finally:
        await manager.aclose()
    assert manager.resources == {} and manager.prompts == {} and not manager.has_resources


@pytest.mark.slow
async def test_the_model_lists_and_reads_resources_through_the_two_tools(tmp_path: Path) -> None:
    """The model's side: with a server that has resources the two tools are registered, and they run like
    any read-only tool — the list in one step, a read in the next; nothing to ask."""
    from conftest import Calls, Say, collect

    from metro.types import ToolResultBlock

    cfg = Config()
    cfg.mcp_servers = {"echo": {"command": sys.executable, "args": [str(FIXTURE)]}}
    fake = FakeProvider([Calls(("ListMcpResources", {}), ("ReadMcpResource", {"server": "echo", "uri": "echo://upper/abc"})), Say("done")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    try:
        await rt.connect_mcp()
        names = set(rt.loop.tools.names())
        assert {"ListMcpResources", "ReadMcpResource", "mcp__echo__echo"} <= names
        await collect(rt.loop, "list them, then read one")
        results = [b for m in rt.loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
        assert not results[0].is_error
        assert "echo · echo://upper/{text} (template: fill the {placeholders}) — The text, uppercased. [text/plain]" in results[0].content
        assert results[1].content == "ABC" and not results[1].is_error
    finally:
        # an unclosed MCP owner task keeps the loop from closing: a failed assert must still show (2026-12-09)
        await asyncio.wait_for(rt.aclose("test"), 10)


@pytest.mark.slow
async def test_doctor_counts_what_a_server_offers_beyond_its_tools(tmp_path: Path) -> None:
    from metro.doctor import mcp_rows

    cfg = Config()
    cfg.mcp_servers = {"echo": {"command": sys.executable, "args": [str(FIXTURE)]}}
    rows = await mcp_rows(cfg, tmp_path, tmp_path / "logs")
    assert [(r.check, r.status) for r in rows] == [("mcp echo", "ok")]
    assert "5 tool(s) · 3 resource(s) · 2 prompt(s) · " in rows[0].detail


@pytest.mark.slow
async def test_a_dead_transport_is_marked_and_the_stack_reopens(tmp_path: Path, echo_manager: MCPManager) -> None:
    """The daemon restarts under a call in flight: the client answers `Connection closed` for good
    (every later call in 0 ms, against a server that is back — the REPL's Telegram inbox was deaf
    for an evening, 2026-12-05). The call marks the server dead, `connected` is false, and
    `connect_all()` — what the inbox's loop calls next — drops the old stack under a timeout (its
    close may hang in the SDK's terminate_session) and connects every server again; the call then
    succeeds. `aclose()` on a dead manager must not hang either."""
    manager = echo_manager
    tools = {t.name: t for t in await manager.connect_all()}
    assert manager.connected and manager.dead == []
    out = await tools["mcp__echo__die"].run({}, None)  # type: ignore[arg-type]
    assert out.is_error and "Connection closed" in out.content
    assert manager.dead == ["echo"] and not manager.connected
    out = await tools["mcp__echo__echo"].run({"text": "again"}, None)  # type: ignore[arg-type]
    assert out.is_error and "Connection closed" in out.content  # every later call: the same, at once
    tools = {t.name: t for t in await manager.connect_all()}  # the inbox's recovery
    assert manager.dead == [] and manager.connected and set(tools) >= {"mcp__echo__echo", "mcp__echo__die"}
    out = await tools["mcp__echo__echo"].run({"text": "again"}, None)  # type: ignore[arg-type]
    assert out.content == "echo: again" and not out.is_error
    await asyncio.wait_for(manager.aclose(), 10)  # the owner that may hang is abandoned, not awaited forever
    assert manager._clients == {}


@pytest.mark.slow
async def test_aclose_of_a_dead_manager_does_not_hang(tmp_path: Path, echo_manager: MCPManager) -> None:
    """A REPL whose daemon died under a poll exits: `aclose()` on the still-dead manager is bounded
    (the SDK's `__aexit__` awaits a DELETE the dead server never answers — measured: 20 s and
    still waiting, 2026-12-05). The dead stack is dropped first; nothing waits for the hang."""
    manager = echo_manager
    tools = {t.name: t for t in await manager.connect_all()}
    await tools["mcp__echo__die"].run({}, None)  # type: ignore[arg-type]
    assert manager.dead == ["echo"]
    t = time.monotonic()
    await asyncio.wait_for(manager.aclose(), 10)
    assert time.monotonic() - t < MCPManager.DEAD_CLOSE_S + 7, "the dead close was awaited, not abandoned"
    assert manager._clients == {}


@pytest.mark.slow
async def test_a_dead_owner_is_replaced_and_the_stack_reopens(tmp_path: Path, echo_manager: MCPManager) -> None:
    """The daemon died under an idle poll and its transport's generator was swept after it: anyio's
    `Attempted to exit cancel scope in a different task` killed the manager's owner task, and
    `connect_all` — the inbox's recovery — waited on the corpse for good (measured 2026-12-06: 20 s and
    hung; the chat went deaf, "no metro instance took a button press"). An owner that died is replaced:
    the dead stack dropped (its scope belonged to a task that is gone), a fresh owner connects afresh."""
    manager = echo_manager
    await manager.connect_all()
    assert manager._owner is not None
    manager._owner.cancel()  # what the swept generator's RuntimeError did, in the owner
    with contextlib.suppress(asyncio.CancelledError):
        await manager._owner
    manager._dead.add("echo")
    assert manager._owner.done() and manager.dead == ["echo"]
    tools = {t.name: t for t in await asyncio.wait_for(manager.connect_all(), 15)}  # hung for good before
    assert manager.dead == [] and manager.connected and not manager._owner.done()
    out = await tools["mcp__echo__echo"].run({"text": "after"}, None)  # type: ignore[union-attr]
    assert out.content == "echo: after" and not out.is_error
    await asyncio.wait_for(manager.aclose(), 10)


@pytest.mark.slow
async def test_aclose_with_a_dead_owner_does_not_hang(tmp_path: Path, echo_manager: MCPManager) -> None:
    """A REPL whose daemon died under a poll exits while its owner is already dead: `aclose` returns at
    once — nothing is queued onto the corpse — and the manager is left closed."""
    manager = echo_manager
    await manager.connect_all()
    assert manager._owner is not None
    manager._owner.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await manager._owner
    manager._dead.add("echo")
    await asyncio.wait_for(manager.aclose(), 5)
    assert manager._clients == {} and manager._owner is None and not manager.connected


@pytest.mark.slow
async def test_close_from_another_task_than_connect(tmp_path: Path, echo_manager: MCPManager) -> None:
    """A queued /clear closes the servers from the drain task, not the prompt task that opened
    them: anyio forbids exiting a cancel scope from another task, so one task owns them."""
    manager = echo_manager
    tools = await asyncio.create_task(manager.connect_all())
    assert tools and manager.connected
    await asyncio.create_task(manager.aclose())  # must not raise "cancel scope in a different task"
    assert not manager.connected and manager._clients == {} and manager._owner is None
    await manager.aclose()  # idempotent


@pytest.mark.slow
async def test_real_http_server(tmp_path: Path) -> None:
    """A streamable-HTTP server (the SDK's own, on 127.0.0.1): the manager connects, lists, calls,
    the headers ride the request; a URL nobody answers is one failed status, the others unaffected;
    the summary names the endpoint; close ends the session (the fixture's DELETE) without a trace."""
    warnings: list[str] = []
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).parent / "fixtures" / "servers" / "http_mcp_server.py"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        port = (await asyncio.wait_for(proc.stdout.readline(), 10)).decode().strip()
        assert port.isdigit(), f"the fixture printed no port: {port!r}"
        # the port is printed before uvicorn binds: under xdist load the manager could connect first
        # and read a refused socket as a failed server. Wait for the listener, not just the number.
        for _ in range(100):
            try:
                _, w = await asyncio.open_connection("127.0.0.1", int(port))
                w.close()
                break
            except OSError:
                await asyncio.sleep(0.05)
        good = ServerSpec("http", url=f"http://127.0.0.1:{port}/mcp", headers={"Authorization": "Bearer tok"}, startup_timeout=10)
        bad = ServerSpec("down", url="http://127.0.0.1:9/mcp", startup_timeout=2)
        manager = MCPManager([good, bad], log_dir=tmp_path / "logs", warn=warnings.append)
        try:
            tools = {t.name: t for t in await manager.connect_all()}
            assert set(tools) == {"mcp__http__whoami", "mcp__http__add"}
            assert (
                tools["mcp__http__add"].is_read_only and not tools["mcp__http__whoami"].is_read_only
            )  # the annotations ride HTTP as over stdio
            out = await tools["mcp__http__whoami"].run({}, None)  # type: ignore[arg-type]
            assert out.content == "Bearer tok" and not out.is_error  # the header reached the server
            out = await tools["mcp__http__add"].run({"a": 2, "b": 3}, None)  # type: ignore[arg-type]
            assert out.content == "5" and not out.is_error
            assert manager.status["http"].state == "ok" and manager.status["http"].tools == 2
            assert manager.status["down"].state == "failed" and any("down" in w for w in warnings)
            summary = "\n".join(manager.summary())
            assert "http: ok · 2 tool(s)" in summary and f"· http://127.0.0.1:{port}/mcp" in summary  # the endpoint, not a process
            assert "down: failed" in summary and "127.0.0.1:9/mcp" in summary
        finally:
            await manager.aclose()
        assert manager._clients == {}
    finally:
        proc.kill()
        await asyncio.wait_for(proc.wait(), 5)


@pytest.mark.slow
async def test_trust_in_mcp_json_reaches_the_policy_and_mcp_reload_makes_an_edit_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `trust` in `~/.metro/mcp.json` is the policy's: the specs are the truth. `echo` has no
    read-only annotation, so without trust it asks; with `trust: all` in the file it runs unasked —
    and `/mcp reload` (`Runtime.reload_mcp`) makes a later edit live without a restart (the user:
    "I've added telegram mcp to trusted, why it still asks permission?" — the specs were read once
    at build, and the policy read metro's table alone, 2026-12-04)."""

    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    home = tmp_path / "metro"
    cwd = tmp_path / "proj"
    mcp_json = home / "mcp.json"

    def write_spec(trust: str | None) -> None:  # pathlib in a thread: the test is async (ASYNC240)
        home.mkdir(exist_ok=True)
        cwd.mkdir(exist_ok=True)
        server = {"command": sys.executable, "args": [str(FIXTURE)]} | ({"trust": trust} if trust else {})
        mcp_json.write_text(json.dumps({"mcpServers": {"echo": server}}))

    await asyncio.to_thread(write_spec, None)

    def decision(rt: Any) -> Any:
        tool = rt.loop.tools.get("mcp__echo__echo")
        assert tool is not None
        return rt.loop.permissions.decide(ToolCall("c1", "mcp__echo__echo", {"text": "x"}), tool, ToolContext(root=cwd))

    rt = build_runtime(Config(no_hooks=True), cwd, provider=FakeProvider([]))
    await rt.connect_mcp()
    try:
        assert isinstance(decision(rt), Ask) and "echo" not in rt.loop.permissions.trust  # no trust in the file yet: asks
        await asyncio.to_thread(write_spec, "all")
        notes = await rt.reload_mcp()
        assert any("reconnected echo" in n for n in notes)
        assert isinstance(decision(rt), Allow) and rt.loop.permissions.trust == {"echo": "all"}  # live: no restart
        assert rt.loop.tools.get("mcp__echo__echo") is not None  # re-registered
    finally:
        await rt.aclose("test")


def test_a_project_s_settings_switch_servers_off_where_the_work_is(tmp_path: Path) -> None:
    """`mcp.disabled` in a project's `.metro/settings.json` drops servers in that directory alone — the tool
    list is the largest part of a request (2026-12-10: ≈45k tokens, three of four servers never called), so
    where the work is says what it needs. Read only in a trusted directory, the last file's word, and the
    user's `[mcp] disabled` still applies beside it."""
    home, cwd = tmp_path / "metro", tmp_path / "proj"
    home.mkdir()
    (cwd / ".metro").mkdir(parents=True)
    (home / "mcp.json").write_text(
        json.dumps({"mcpServers": {"a": {"command": "true"}, "b": {"command": "true"}, "c": {"command": "true"}}})
    )
    (cwd / ".metro" / "settings.json").write_text(json.dumps({"mcp": {"disabled": ["b"]}}))
    (cwd / ".metro" / "settings.local.json").write_text(json.dumps({"mcp": {"disabled": ["a", "c"]}}))
    cfg = Config()
    cfg.mcp_disabled = ["c"]
    notes: list[str] = []
    specs = load_server_specs(cfg, cwd, home, notes, trusted=True)
    assert [s.name for s in specs] == ["b"]  # the local file's word over the shared one's; the user's beside them
    assert "a: disabled" in notes and "c: disabled" in notes and not any(n.startswith("b:") for n in notes)
    untrusted = load_server_specs(cfg, cwd, home, notes, trusted=False)
    assert [s.name for s in untrusted] == ["a", "b"]  # not trusted: only the user's list is read


@pytest.mark.slow
async def test_mcp_off_and_on_take_a_server_s_tools_off_the_list_and_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`/mcp off <server>` (`Runtime.mcp_switch`): the wrappers leave the registry, the connection stays;
    `/mcp on` lists them again from the live client. The switch is the session's — a `/mcp reload`
    re-registers everything and takes them off again — and a dead manager's recovery re-registers too
    (`reconnect_mcp`): until 2026-12-10 the bare reconnect left the registry as it was. The tool list is
    the largest part of a request (2026-12-10): a server nobody calls need not ride every step."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    home, cwd = tmp_path / "metro", tmp_path / "proj"

    def write_spec() -> None:  # pathlib in a thread: the test is async (ASYNC240)
        home.mkdir(exist_ok=True)
        cwd.mkdir(exist_ok=True)
        server = {"command": sys.executable, "args": [str(FIXTURE)]}
        (home / "mcp.json").write_text(json.dumps({"mcpServers": {"echo": server}}))

    await asyncio.to_thread(write_spec)
    rt = build_runtime(Config(no_hooks=True), cwd, provider=FakeProvider([]))
    await rt.connect_mcp()
    try:
        assert rt.loop.tools.get("mcp__echo__echo") is not None
        assert "no such server" in await rt.mcp_switch("nope", on=False)
        assert "off for this session" in await rt.mcp_switch("echo", on=False)
        assert rt.loop.tools.get("mcp__echo__echo") is None and rt.mcp_off == {"echo"}
        await rt.reload_mcp()  # everything re-registered — and the session's switch stands over it
        assert rt.loop.tools.get("mcp__echo__echo") is None
        assert "is on" in await rt.mcp_switch("echo", on=True)
        assert rt.loop.tools.get("mcp__echo__echo") is not None and not rt.mcp_off
        rt.loop.tools.discard("mcp__echo__echo")  # what a stale registry looks like after a daemon restart
        rt.mcp.mark_dead("echo", "test")
        await rt.reconnect_mcp()
        assert rt.loop.tools.get("mcp__echo__echo") is not None and not rt.mcp.dead
    finally:
        await rt.aclose("test")


async def test_a_deferred_tool_rides_the_wire_as_its_name_description_and_an_empty_schema(tmp_path: Path) -> None:
    """`deferred` on a tool (the runtime's mark, `[mcp] defer_tools`): its spec keeps the name and the
    description and carries an empty schema — the list is 75 % schema (2026-12-10) — while the tool's own
    schema stays whole, so a call is validated against it. `LoadArguments` returns that whole schema; the
    `tool_weight` figures count what the wire carries."""
    whole = {"type": "object", "properties": {"a": {"type": "string", "description": "x" * 400}}, "required": ["a"]}
    heavy = SimpleNamespace(name="mcp__x__heavy", description="Heavy.", input_schema=whole, is_read_only=True, server="x", deferred=True)
    light = SimpleNamespace(
        name="mcp__x__light", description="Light.", input_schema={"type": "object", "properties": {}}, is_read_only=True, server="x"
    )
    reg = ToolRegistry([heavy, light])
    specs = {s.name: s for s in reg.specs()}
    assert specs["mcp__x__heavy"].input_schema == DEFERRED_SCHEMA and specs["mcp__x__heavy"].description == "Heavy."
    assert specs["mcp__x__light"].input_schema == light.input_schema and heavy.input_schema is whole
    assert reg.deferred() == ["mcp__x__heavy"]
    sent = sum(len(s.name) + len(s.description) + len(json.dumps(s.input_schema, separators=(",", ":"))) for s in specs.values())
    assert reg.weight() == {"tools": 2, "chars": sent, "deferred": 1}
    out = await LoadArguments(reg).run({"tool": "mcp__x__heavy"}, ToolContext(root=tmp_path))
    assert not out.is_error and json.loads(out.content) == {"name": "mcp__x__heavy", "input_schema": whole}
    assert (await LoadArguments(reg).run({"tool": "nope"}, ToolContext(root=tmp_path))).is_error


async def test_a_heavy_mcp_tool_is_deferred_unasked(tmp_path: Path) -> None:
    """`[mcp] defer_tools` is on by default (the user's choice, 2026-12-12): with no flag set the runtime defers a
    heavy tool — a light one (under `defer_floor`) and a server named `full` ride whole, and the switch off defers
    nothing. `_defer` is the one rule; the slow test below is its registration through a real server."""
    heavy = SimpleNamespace(
        server="gitlab", input_schema={"type": "object", "properties": {"q": {"type": "string", "description": "x" * 400}}}
    )
    light = SimpleNamespace(server="gitlab", input_schema={"type": "object", "properties": {"q": {"type": "string"}}})

    async def deferred(cfg: Config, tool: SimpleNamespace) -> bool:
        rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]))
        try:
            return rt._defer(tool)
        finally:
            await rt.aclose("test")

    on = Config(no_hooks=True)
    assert await deferred(on, heavy) and not await deferred(on, light)
    assert not await deferred(replace(on, mcp_full=["gitlab"]), heavy)
    assert not await deferred(replace(on, mcp_defer=False), heavy)


async def test_an_empty_call_to_a_deferred_tool_is_refused_with_its_whole_schema(tmp_path: Path) -> None:
    """The net under a deferred schema (the probe, 2026-12-10: with no schema in sight the model sends `{}` again
    and again): a call that fails validation carries the tool's whole schema with its refusal and nothing runs — a
    tool that is not deferred is refused as ever. A deferred tool with nothing required, called empty, is refused
    the same way (2026-12-12: it ran on its defaults, the model never seeing a field). The call that follows, with
    the arguments, runs."""
    heavy, plain, loose = (
        FakeTool("mcp__x__heavy", is_read_only=True),
        FakeTool("Write", is_read_only=True),
        FakeTool("mcp__x__loose", is_read_only=True),
    )
    heavy.deferred = loose.deferred = True
    loose.input_schema = {"type": "object", "properties": {"text": {"type": "string"}}}  # nothing required: `{}` validates
    fake = FakeProvider(
        [Call("mcp__x__heavy", {}), Call("Write", {}), Call("mcp__x__loose", {}), Call("mcp__x__heavy", {"text": "x"}), Say("done")]
    )
    loop = make_loop(fake, tmp_path, tools=[heavy, plain, loose])
    await collect(loop, "go")
    results = [b.content for m in loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
    whole = json.dumps(heavy.input_schema, ensure_ascii=False, separators=(",", ":"))
    assert results[0] == f"invalid arguments: missing required argument(s): text — its arguments: {whole}"
    assert results[1] == "invalid arguments: missing required argument(s): text"  # nothing deferred: no schema rides
    assert results[2] == (
        f"mcp__x__loose was called before its arguments were loaded — LoadArguments brings them — its arguments: "
        f"{json.dumps(loose.input_schema, ensure_ascii=False, separators=(',', ':'))}"
    )
    assert results[3] == "ok" and heavy.calls == [{"text": "x"}] and plain.calls == [] and loose.calls == []


@pytest.mark.slow
async def test_defer_tools_keeps_a_heavy_tool_s_arguments_behind_loadarguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`[mcp] defer_tools`, set by nothing (the default): a heavy MCP tool is on the wire as its name, its description
    and an empty schema; `LoadArguments` — offered only while something is deferred — answers with the whole schema,
    and the call that follows runs against it. The wire's list never changes, so the cached prefix holds; the
    `tool_weight` record says what the list weighs. A server named `full` is never deferred and gets no loader,
    and the switch off defers nothing."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    home, cwd = tmp_path / "metro", tmp_path / "proj"

    def write_spec() -> None:  # pathlib in a thread: the test is async (ASYNC240)
        home.mkdir(exist_ok=True)
        cwd.mkdir(exist_ok=True)
        (home / "mcp.json").write_text(json.dumps({"mcpServers": {"echo": {"command": sys.executable, "args": [str(FIXTURE)]}}}))

    await asyncio.to_thread(write_spec)
    fake = FakeProvider([Call("LoadArguments", {"tool": "mcp__echo__echo"}), Call("mcp__echo__echo", {"text": "x"}), Say("done")])
    cfg = replace(Config(no_hooks=True), permission_mode="yolo", mcp_defer_floor=10)  # no `defer_tools`: the default
    rt = build_runtime(cfg, cwd, provider=fake)
    notes = await rt.connect_mcp()
    try:
        assert any("5 tool(s) deferred" in n for n in notes) and rt.loop.tools.get("LoadArguments") is not None
        async for _ in rt.loop.run_turn("go"):
            pass
        wire = {t.name: t.input_schema for t in fake.requests[-1]["tools"]}
        assert wire["mcp__echo__echo"] == DEFERRED_SCHEMA and "LoadArguments" in wire  # the same list at every step
        results = [b.content for m in rt.loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
        assert json.loads(results[0]) == {"name": "mcp__echo__echo", "input_schema": rt.loop.tools.get("mcp__echo__echo").input_schema}
        assert "x" in results[1]  # the call ran, validated against the whole schema
        await rt.session_start()
        assert '"tool_weight"' in await asyncio.to_thread(rt.session.path.read_text)
    finally:
        await rt.aclose("test")
    for whole in (replace(cfg, mcp_full=["echo"]), replace(cfg, mcp_defer=False)):
        rt2 = build_runtime(whole, cwd, provider=FakeProvider([]))
        try:
            assert not any("deferred" in n for n in await rt2.connect_mcp())
            assert rt2.loop.tools.get("LoadArguments") is None and not rt2.loop.tools.deferred()
        finally:
            await rt2.aclose("test")


async def test_a_server_s_word_that_its_tools_changed_waits_for_the_next_step(echo_manager) -> None:
    """`notifications/tools/list_changed` (`MCPManager._on_message`): the server is named, and nothing is read
    on the SDK's read loop — `take_changed` hands the names to the runtime, once."""
    from mcp.types import ToolListChangedNotification

    on_message = echo_manager._on_message("echo")
    await on_message(ToolListChangedNotification())
    await on_message(RuntimeError("a stream's fault"))  # another notification is no list's change
    assert echo_manager.take_changed() == ["echo"] and echo_manager.take_changed() == []
    assert await echo_manager.refresh("echo") is None  # not connected: nothing to read


@pytest.mark.slow
async def test_a_changed_tool_list_is_read_again_between_two_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server says its tools changed: before the next request the runtime reads the list again and
    re-registers the wrappers (`AgentLoop.before_step`, `Runtime._apply_tool_changes`) — the tool list is the
    head of the cache, so never inside a step — and the model is told with that step's results. `/mcp off`
    stands over the fresh list."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    home, cwd = tmp_path / "metro", tmp_path / "proj"

    def write_spec() -> None:  # pathlib in a thread: the test is async (ASYNC240)
        home.mkdir(exist_ok=True)
        cwd.mkdir(exist_ok=True)
        (home / "mcp.json").write_text(json.dumps({"mcpServers": {"echo": {"command": sys.executable, "args": [str(FIXTURE)]}}}))

    await asyncio.to_thread(write_spec)
    from mcp.types import ToolListChangedNotification

    fake = FakeProvider([Call("mcp__echo__echo", {"text": "x"}), Say("done"), Say("again")])
    rt = build_runtime(replace(Config(no_hooks=True), permission_mode="yolo", mcp_full=["echo"]), cwd, provider=fake)
    try:
        await rt.connect_mcp()
        before = sorted(n for n in rt.loop.tools.names() if n.startswith("mcp__echo__"))
        await rt.mcp._on_message("echo")(ToolListChangedNotification())
        async for _ in rt.loop.run_turn("go"):
            pass
        assert any("[echo] its tool list changed on the server's word" in m.text for m in rt.loop.messages)
        assert sorted(n for n in rt.loop.tools.names() if n.startswith("mcp__echo__")) == before
        results = [b for m in rt.loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
        assert not results[0].is_error and "x" in results[0].content  # the re-registered wrapper runs
        assert rt.mcp.take_changed() == []  # the word was consumed
        await rt.mcp_switch("echo", on=False)
        await rt.mcp._on_message("echo")(ToolListChangedNotification())
        async for _ in rt.loop.run_turn("once more"):
            pass
        assert not any(n.startswith("mcp__echo__") for n in rt.loop.tools.names())  # off stays off
    finally:
        await rt.aclose("test")
