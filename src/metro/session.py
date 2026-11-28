"""JSONL transcripts under ~/.metro/sessions: append-only, write-through, resumable.

One JSON object per line, `ts` everywhere. Every message appended to the loop's list is persisted
(full blocks, thinking included), so a transcript is both the audit log and the resume source.
"""

from __future__ import annotations

import datetime as dt
import json
import secrets
from pathlib import Path
from typing import Any, TextIO

from metro import __version__
from metro.config import metro_dir
from metro.types import Message


def sessions_dir(root: Path | None = None) -> Path:
    d = (root or metro_dir()) / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_session_id(now: dt.datetime | None = None) -> str:
    return f"{now or dt.datetime.now():%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"


class SessionStore:
    def __init__(self, path: Path, fh: TextIO | None = None) -> None:
        self.path = path
        self.id = path.stem
        self._fh = fh or path.open("a", encoding="utf-8")

    @classmethod
    def create(
        cls,
        *,
        cwd: Path,
        model: str,
        provider: str,
        system_prompt: str,
        frontend: str = "terminal",
        chat_id: str | None = None,
        metro_root: Path | None = None,
        session_id: str | None = None,
    ) -> SessionStore:
        sid = session_id or new_session_id()
        path = sessions_dir(metro_root) / f"{sid}.jsonl"
        store = cls(path)
        store.append(
            "session_start",
            id=sid,
            cwd=str(cwd),
            model=model,
            provider=provider,
            metro_version=__version__,
            frontend=frontend,
            chat_id=chat_id,
            system_prompt=system_prompt,
        )
        return store

    def append(self, type: str, **rec: Any) -> dict[str, Any]:
        record = {"ts": dt.datetime.now().isoformat(timespec="milliseconds"), "type": type, **rec}
        self._fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self._fh.flush()
        return record

    def append_message(self, message: Message) -> None:
        self.append("message", **message.to_dict())

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def read_records(path: Path) -> list[dict[str, Any]]:
    """Every record of a transcript, in order; a torn last line (crash mid-write) is dropped."""
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records
