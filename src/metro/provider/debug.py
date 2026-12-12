"""`--debug`: every request to the provider as one line in `<metro home>/logs/wire.log`.

What a request weighed and what it cost, request by request, where the session's records stop: a side question's
calls have no record (`loop.side_usage`), the classifier's ride a turn's `extra_usage`, and the provider work was
done with a scratch script each time until 2026-12-12. A line is a request's shape and its outcome, never a body —
the system prompt, the tools and the messages are the session's to hold, and a log under metro's home is read by
every project's sandbox. An error's text is the endpoint's own words and may quote a request back: it goes through
the redactor (`redact.known_secrets`).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from metro.types import Message


def plain(text: str) -> str:
    return text


@dataclass
class WireLog:
    """Where the lines go (`logs/wire.log` under metro's home: one file for every session of the machine, a pid
    on each line) and what may be said in them. A log that cannot be written is left alone: it never takes a
    request down."""

    path: Path
    redact: Callable[[str], str] = plain

    def note(self, **fields: Any) -> None:
        line = json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "pid": os.getpid(), **fields}, default=str)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(self.redact(line) + "\n")
        except OSError:
            pass


def shape(kind: str, params: dict[str, Any]) -> dict[str, Any]:
    """What a request is without its content: what it weighed and how it was asked."""
    if kind == "models":
        return {"kind": kind}
    messages, tools, system = params.get("messages") or [], params.get("tools") or [], params.get("system") or []
    return {
        "kind": kind,
        "model": params.get("model"),
        "messages": len(messages),
        "message_chars": sum(len(json.dumps(m)) for m in messages),
        "system_chars": sum(len(str(b.get("text", ""))) for b in system) if isinstance(system, list) else len(str(system)),
        "tools": len(tools),
        "tool_chars": sum(len(json.dumps(t)) for t in tools),
        "max_tokens": params.get("max_tokens"),
        "effort": (params.get("output_config") or {}).get("effort"),
    }


class RequestLog:
    """One request as `--debug` follows it: opened with its shape, closed once — with the message (its usage, its
    stop reason), with the error, or with neither, which says the caller left the stream (`cut`)."""

    def __init__(self, log: WireLog, kind: str, params: dict[str, Any]) -> None:
        self.log = log
        self.fields = shape(kind, params)
        self.started = time.monotonic()
        self.closed = False

    def close(self, message: Message | None = None, error: BaseException | None = None, **extra: Any) -> None:
        if self.closed:
            return
        self.closed = True
        fields = {**self.fields, **extra, "ms": int((time.monotonic() - self.started) * 1000)}
        if error is not None:
            fields["error"] = f"{type(error).__name__}: {error}"
        elif message is not None:
            fields["usage"] = asdict(message.usage) if message.usage is not None else None
            fields["stop_reason"] = str(getattr(message.stop_reason, "value", message.stop_reason) or "")
        elif not extra:
            fields["cut"] = True
        self.log.note(**fields)


def follow(log: WireLog | None, kind: str, params: dict[str, Any]) -> RequestLog | None:
    """A request to follow, or None with `--debug` off: the provider's one line at each request site."""
    return None if log is None else RequestLog(log, kind, params)
