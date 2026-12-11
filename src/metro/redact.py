"""Known secrets never reach a transcript: the credential values metro itself resolves are replaced by their
names in a tool's result before it is recorded, sent or shown (`AgentLoop._redacted`, 2026-12-10).

What is known is declared, never guessed at: each provider's key; the values of the environment and of
`~/.metro/settings.json`'s `env` whose *name* says secret (`…_TOKEN`, `…_API_KEY`, `…_SECRET`, `…_PASSWORD`,
`…_CREDENTIAL` — not `…_KEY_FILE`: a path is not a token); an MCP server's auth headers and its secret-named
env; the Telegram daemon's URL, which carries the bot token. An exact match, twelve characters or more — a
shorter value is not a token (the suite's `test-key`, a PIN). What nobody declared is not seen: the sandbox,
`deny_paths` and the modes are the other layers.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from metro.config import Config, ConfigError, metro_dir

if TYPE_CHECKING:
    from metro.mcp_client import ServerSpec

MIN_CHARS = 12
_SECRET = re.compile(r"(?:^|_)(?:TOKEN|SECRETS?|PASSWORD|PASSWD|CREDENTIALS?|APIKEY|KEY)(?:$|_)")
_WHERE = re.compile(r"(?:^|_)(?:FILE|PATH|SOCK|DIR|NAME|CMD|COMMAND)(?:$|_)")  # …not a value: where one is kept
_HEADER = re.compile(r"authorization|api[-_]?key|token|secret|cookie", re.I)


def secret_named(name: str) -> bool:
    """Does a variable's name say its value is a secret? By whole words of the name
    (`GITLAB_PERSONAL_ACCESS_TOKEN`, `ZAI_API_KEY`), and never when it names where one is (`KEY_FILE`)."""
    words = re.sub(r"[^A-Z0-9]+", "_", name.upper())
    return bool(_SECRET.search(words)) and not _WHERE.search(words)


@dataclass(slots=True)
class Redactor:
    """`(value, name)` pairs, the longest value first — a URL before the token inside it. Calling it on a text
    replaces each value it holds by `[redacted: <name>]`; with nothing known it is the identity."""

    secrets: tuple[tuple[str, str], ...] = ()

    def __call__(self, text: str) -> str:
        if not self.secrets:
            return text
        for value, name in self.secrets:
            if value in text:
                text = text.replace(value, f"[redacted: {name}]")
        return text


def known_secrets(
    cfg: Config,
    env: Mapping[str, str] | None = None,
    specs: Sequence[ServerSpec] = (),
    home: Path | None = None,
) -> Redactor:
    """The secrets metro can declare, resolved as it resolves them: a provider's key by its own rules, the
    environment as the process has it, settings.json's `env`, the servers' specs as loaded. One nothing is
    found for is an empty `Redactor`."""
    found: dict[str, str] = {}

    def add(value: Any, name: str) -> None:
        text = str(value or "").strip()
        if len(text) >= MIN_CHARS:
            found.setdefault(text, name)

    for name, pc in cfg.providers.items():
        try:
            add(pc.resolve_key(), f"{name} key")
        except ConfigError:
            continue
    for name, value in (os.environ if env is None else env).items():
        if secret_named(name):
            add(value, name)
    try:
        data = json.loads(((home or metro_dir()) / "settings.json").read_text())
    except (OSError, ValueError):
        data = {}
    for name, value in (data.get("env") or {}).items() if isinstance(data, dict) else []:
        if secret_named(str(name)):
            add(value, str(name))
    for spec in specs:
        for header, value in spec.headers.items():
            if _HEADER.search(header):
                add(value, f"{spec.name} {header} header")
                if value.strip().lower().startswith(("bearer ", "token ")):  # the scheme is not the secret
                    add(value.strip().split(None, 1)[1], f"{spec.name} {header} header")
        for name, value in spec.env.items():
            if secret_named(name):
                add(value, name)
    add(cfg.telegram.get("url") or (env or {}).get("TELEGRAM_MCP_URL", ""), "the Telegram daemon URL")
    return Redactor(tuple(sorted(found.items(), key=lambda kv: -len(kv[0]))))


__all__ = ["MIN_CHARS", "Redactor", "known_secrets", "secret_named"]
