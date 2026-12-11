"""Known secrets are named in a tool's result, never shown (`metro.redact`)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from conftest import Call, FakeProvider, FakeTool, Say, collect, make_loop

from metro.config import Config
from metro.redact import known_secrets
from metro.types import ToolResultBlock

TOKEN = "glpat-" + "x" * 24
SETTINGS_TOKEN = "sk-ant-" + "y" * 24
BEARER = "Bearer perm-" + "z" * 20
URL = "http://127.0.0.1:8765/mcp/abc123def456"


def test_only_declared_secrets_are_replaced_and_only_whole_values(tmp_path: Path) -> None:
    """The values metro resolves are replaced by their names: a provider's key, a secret-named value of the
    environment or of settings.json's `env`, an MCP server's auth header (the whole `Bearer …` and the bare
    token under it), the daemon's URL. A name that says where a secret is (`KEY_FILE`), a plain header, a
    plain env entry, a value under twelve characters: left alone — an exact match, never a guess."""
    (tmp_path / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": SETTINGS_TOKEN, "PLAIN": "plain-value-longer"}}))
    cfg = replace(Config(), telegram={"url": URL})
    spec = SimpleNamespace(
        name="youtrack",
        headers={"Authorization": BEARER, "X-Custom": "custom-header-value"},
        env={"GITLAB_PERSONAL_ACCESS_TOKEN": TOKEN, "PLAIN": "plain-env-value-long"},
    )
    env = {
        "GITLAB_PERSONAL_ACCESS_TOKEN": TOKEN,
        "ZAI_API_KEY": "short",
        "KEY_FILE": "/keys/the-file-itself",
        "SSH_AUTH_SOCK": "/run/user/ssh",
    }
    redact = known_secrets(cfg, env=env, specs=[spec], home=tmp_path)
    text = f"env: {TOKEN} · settings: {SETTINGS_TOKEN} · header: {BEARER} · bare: {BEARER[7:]} · url: {URL}"
    assert redact(text) == (
        "env: [redacted: GITLAB_PERSONAL_ACCESS_TOKEN] · settings: [redacted: ANTHROPIC_AUTH_TOKEN]"
        " · header: [redacted: youtrack Authorization header] · bare: [redacted: youtrack Authorization header]"
        " · url: [redacted: the Telegram daemon URL]"
    )
    for plain in ("short", "/keys/the-file-itself", "/run/user/ssh", "custom-header-value", "plain-env-value-long", "plain-value-longer"):
        assert redact(plain) == plain
    empty = tmp_path / "empty"
    empty.mkdir()
    assert known_secrets(Config(), env={}, home=empty).secrets == ()  # nothing declared: the identity


async def test_through_the_loop_a_result_names_the_secret_on_the_wire_in_the_record_and_on_screen(tmp_path: Path) -> None:
    """The loop forms a result once (`AgentLoop._redacted`): the content, the summary and the diff carry the
    name, so neither the next request, nor the transcript, nor the frontends' event holds the value."""
    fake = FakeProvider([Call("t", {"text": "x"}), Say("done")])
    tool = FakeTool("t", output=f"token={TOKEN}", summary=f"token {TOKEN}", diff=f"-{TOKEN}")
    loop = make_loop(fake, tmp_path, tools=[tool])
    loop.redact = known_secrets(Config(), env={"GITLAB_PERSONAL_ACCESS_TOKEN": TOKEN}, home=tmp_path)
    events = await collect(loop, "go")
    (block,) = [b for m in loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
    assert block.content == "token=[redacted: GITLAB_PERSONAL_ACCESS_TOKEN]"
    assert block.summary == "token [redacted: GITLAB_PERSONAL_ACCESS_TOKEN]" and block.diff == "-[redacted: GITLAB_PERSONAL_ACCESS_TOKEN]"
    assert loop.redact(TOKEN[:20]) == TOKEN[:20]  # a part of a value is not the value: an exact match, never a guess
    assert TOKEN not in loop.session.path.read_text()
    assert TOKEN not in repr(fake.requests[-1]["messages"]) and TOKEN not in repr(events)
