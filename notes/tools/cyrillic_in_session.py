"""Cyrillic in a session's assistant text — the slip the user had to name three times (2026-12-18: "use
russian only when needed", "all your text is still in russian").

The transcript's `message` records are read raw (`records.read_turns` keeps a step's text as a count, not
its words — a first cut scanned those counts and said "0", 2026-12-18): every assistant text block, the
final answer and the prose between a step's tool calls, is scanned for Cyrillic letters. A block with any
is printed with its time and first line.

    uv run python notes/tools/cyrillic_in_session.py [SESSION_ID_PREFIX]     # default: the newest session

CJK is counted beside it since 2026-12-20: a `/loop` turn's last fifteen blocks — the final report among
them — came out in Chinese (1,415 characters) at a 258k context, with nothing in the input carrying the
script, and this tool saw none of it (Cyrillic only). The degenerate guard is no language guard: on every
one of those blocks its repeating unit is "" and its vocabulary check -1.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from metro.config import metro_dir
from metro.session import find_session

CYRILLIC = frozenset("абвгдеёжзийклмнопрстуфхцчшщъыьэюя")


def cyrillic(text: str) -> int:
    """Cyrillic letters in a text: a count, so a stray letter is told from a paragraph."""
    return sum(ch in CYRILLIC for ch in text.lower())


def cjk(text: str) -> int:
    """CJK characters in a text: the script the turn of 2026-12-20 drifted into, uncaught by a Cyrillic count."""
    return sum(0x3400 <= ord(ch) <= 0x9FFF or 0xF900 <= ord(ch) <= 0xFAFF or 0x3040 <= ord(ch) <= 0x30FF for ch in text)


def scan(path: Path) -> list[tuple[str, str, int]]:
    """(time, first line, count) for each assistant text block in the session that carries Cyrillic."""
    found: list[tuple[str, str, int]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if '"assistant"' not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("type") != "message" or rec.get("role") != "assistant":
                continue
            blocks = rec.get("content") or rec.get("blocks") or []
            for b in blocks if isinstance(blocks, list) else []:
                text = b.get("text") if isinstance(b, dict) else None
                if isinstance(text, str) and (n := cyrillic(text) + cjk(text)):
                    found.append((str(rec.get("ts") or "?"), text.strip().splitlines()[0][:88], n))
    return found


def main(argv: list[str]) -> int:
    sessions = metro_dir() / "sessions"
    sid = argv[1] if len(argv) > 1 else ""
    meta = find_session(sid, root=metro_dir()) if sid else None  # the root is the home: `list_sessions` adds `sessions`
    path = meta.path if meta is not None else max(sessions.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    found = scan(Path(path))
    print(f"{Path(path).name}: {len(found)} assistant text block(s) with Cyrillic or CJK")
    for ts, first, n in found:
        print(f"  {ts[:19]}  [{n:>4} letters]  {first}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
