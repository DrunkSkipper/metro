"""MCP: schema sanitizing, result formatting, Claude config import, and a real stdio server."""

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
    assert (
        s["type"] == "object"
        and s["required"] == ["a"]
        and "$defs" not in s
        and "$ref" not in s["properties"]["a"]
    )
    assert sanitize_schema(None) == {"type": "object", "properties": {}, "required": []}
    assert sanitize_schema({"properties": "nope"})["properties"] == {}


def test_format_content() -> None:
    text = SimpleNamespace(type="text", text="hello")
    img = SimpleNamespace(type="image", mime_type="image/png", data="AAAA")
    res = SimpleNamespace(
        type="resource", resource=SimpleNamespace(text="file body", mime_type="text/plain")
    )
    other = SimpleNamespace(type="weird", model_dump=lambda: {"k": 1})
    out = format_content([text, img, res, other], {"structured": True})
    assert "hello" in out and "[image image/png, 4 bytes" in out and "file body" in out
    assert '{"k": 1}' in out and '{"structured": true}' in out


def test_load_server_specs_merges_claude_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITLAB_PERSONAL_ACCESS_TOKEN", "tok")
    claude = tmp_path / "claude"
    claude.mkdir()
    cwd = tmp_path / "proj"
    cwd.mkdir()
    (claude / ".claude.json").write_text(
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
                "projects": {
                    str(cwd.resolve()): {
                        "mcpServers": {"local-only": {"command": "python3", "args": ["s.py"]}}
                    }
                },
            }
        )
    )
    (cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"proj": {"command": "docker", "args": ["run"]}}})
    )
    cfg = Config()
    cfg.mcp_disabled = ["disabled-one"]
    cfg.mcp_servers = {"gitlab": {"command": "my-gitlab", "trust": "read_only"}}
    notes: list[str] = []
    specs = {s.name: s for s in load_server_specs(cfg, cwd, claude, notes)}
    assert set(specs) == {"codegraph", "gitlab", "local-only", "proj"}
    assert (
        specs["gitlab"].command == "my-gitlab" and specs["gitlab"].trust == "read_only"
    )  # metro wins
    assert specs["codegraph"].env == {"K": "1"} and specs["codegraph"].args == [
        "-c",
        "exec codegraph start stdio",
    ]
    assert any("youtrack" in n and "http" in n for n in notes) and any(
        "disabled-one" in n for n in notes
    )
    cfg.mcp_import_claude = False
    assert [s.name for s in load_server_specs(cfg, cwd, claude)] == ["gitlab"]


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
    manager = MCPManager(
        [ServerSpec("echo", sys.executable, [str(FIXTURE)])], log_dir=tmp_path / "logs"
    )
    tools = await asyncio.create_task(manager.connect_all())
    assert tools and manager.connected
    await asyncio.create_task(manager.aclose())  # must not raise "cancel scope in a different task"
    assert not manager.connected and manager._clients == {} and manager._owner is None
    await manager.aclose()  # idempotent
