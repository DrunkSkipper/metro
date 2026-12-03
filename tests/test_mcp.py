"""MCP: schema sanitizing, result formatting, the JSON server files (`mcp.json`, `.mcp.json`), and a real stdio server."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from metro.config import Config
from metro.mcp_client import (
    MCPManager,
    ServerSpec,
    format_content,
    load_server_specs,
    sanitize_schema,
)

FIXTURE = Path(__file__).parent / "fixtures" / "echo_mcp_server.py"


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
                    "youtrack": {"type": "http", "url": "https://x/mcp"},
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
    assert set(specs) == {"codegraph", "gitlab", "local-only", "proj"}
    assert specs["gitlab"].command == "my-gitlab" and specs["gitlab"].trust == "read_only"  # metro wins
    assert specs["codegraph"].env == {"K": "1"} and specs["codegraph"].args == [
        "-c",
        "exec codegraph start stdio",
    ]
    assert any("youtrack" in n and "http" in n for n in notes) and any("disabled-one" in n for n in notes)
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
        }
        assert tools["mcp__echo__add"].is_read_only and not tools["mcp__echo__echo"].is_read_only
        out = await tools["mcp__echo__echo"].run({"text": "hi"}, None)  # type: ignore[arg-type]
        assert out.content == "echo: hi" and not out.is_error
        out = await tools["mcp__echo__fail"].run({}, None)  # type: ignore[arg-type]
        assert out.is_error and "boom" in out.content
        out = await tools["mcp__echo__img"].run({}, None)  # type: ignore[arg-type]
        assert "[image image/png" in out.content and not out.is_error
        assert manager.status["echo"].state == "ok" and manager.status["echo"].tools == 4
        assert manager.status["nope"].state == "failed" and warnings and "nope" in warnings[0]
        assert (tmp_path / "logs" / "mcp-echo.log").exists()
        summary = "\n".join(manager.summary())
        assert "echo: ok · 4 tool(s)" in summary and "nope: failed" in summary
    finally:
        await manager.aclose()
    assert manager._clients == {}


@pytest.mark.slow
async def test_close_from_another_task_than_connect(tmp_path: Path) -> None:
    """A queued /clear closes the servers from the drain task, not the prompt task that opened
    them: anyio forbids exiting a cancel scope from another task, so one task owns them."""
    manager = MCPManager([ServerSpec("echo", sys.executable, [str(FIXTURE)])], log_dir=tmp_path / "logs")
    tools = await asyncio.create_task(manager.connect_all())
    assert tools and manager.connected
    await asyncio.create_task(manager.aclose())  # must not raise "cancel scope in a different task"
    assert not manager.connected and manager._clients == {} and manager._owner is None
    await manager.aclose()  # idempotent
