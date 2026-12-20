"""JSONL transcripts under ~/.metro/sessions: append-only, write-through, resumable.

One JSON object per line, `ts` everywhere. Every message appended to the loop's list is persisted
(full blocks, thinking included), so a transcript is both the audit log and the resume source.
A new session's file is created by its first record: one that ran no turn and saved no context
is never saved.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import secrets
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, TextIO

from metro import __version__
from metro.config import metro_dir
from metro.types import ImageBlock, Message, Plan, Role, ToolResultBlock, _image_ext, summary_message, user_message


def sessions_dir(root: Path | None = None) -> Path:
    d = (root or metro_dir()) / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_session_id(now: dt.datetime | None = None) -> str:
    return f"{now or dt.datetime.now():%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"


class SessionSink(Protocol):
    """What a loop needs of a session: `SessionStore` (the JSONL file), or `NullSession`."""

    def append(self, type: str, **rec: Any) -> dict[str, Any]: ...

    def append_message(self, message: Message) -> None: ...


class NullSession:
    """A session that records nothing: a sub-agent's loop (`tools.agent`). Its transcript lives
    and dies with the call — the answer is the parent's tool result, nothing else is kept."""

    id = "subagent"
    path: Path | None = None

    def append(self, type: str, **rec: Any) -> dict[str, Any]:
        return {"type": type, **rec}

    def append_message(self, message: Message) -> None:
        return None


def _record(type: str, **rec: Any) -> dict[str, Any]:
    return {"ts": dt.datetime.now().isoformat(timespec="milliseconds"), "type": type, **rec}


def _line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, default=str) + "\n"


class SessionStore:
    """One transcript file. `create` prepares a new one — id, path and the `session_start` header
    in memory — and the file is opened by the first record (`append`), the header first: a session
    that ran no turn and saved no context is never on disk, not in `metro sessions`, not behind
    a crash either. `session_end` alone does not start it. Opened on an existing path (a resume),
    the file is held open at once."""

    def __init__(self, path: Path, fh: TextIO | None = None, *, header: dict[str, Any] | None = None) -> None:
        self.path = path
        self.id = path.stem
        self._header = header
        self._fh = fh if fh is not None else (None if header is not None else path.open("a", encoding="utf-8"))
        self._staged: list[dict[str, Any]] = []  # kept in memory until a record is written (`stage`)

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
        return cls(
            path,
            header=_record(
                "session_start",
                id=sid,
                cwd=str(cwd),
                model=model,
                provider=provider,
                metro_version=__version__,
                frontend=frontend,
                chat_id=chat_id,
                system_prompt=system_prompt,
            ),
        )

    @property
    def started(self) -> bool:
        """The file is on disk: a record was written, or the store opened an existing transcript."""
        return self._fh is not None

    def stage(self, type: str, **rec: Any) -> None:
        """A record kept in memory until the next one is written: a session that never starts keeps nothing on
        disk (`tool_weight` is staged at every start, 2026-12-10 — written by `session_start` alone it saved
        every REPL that ran no turn); a transcript already on disk takes it at once."""
        if self._fh is not None:
            self.append(type, **rec)
            return
        self._staged.append(_record(type, **rec))

    def append(self, type: str, **rec: Any) -> dict[str, Any]:
        record = _record(type, **rec)
        if self._fh is None:
            if type == "session_end":
                return record  # the end of a session that never started keeps nothing
            assert self._header is not None
            self._fh = self.path.open("a", encoding="utf-8")
            self._fh.write(_line(self._header))
            for staged in self._staged:  # what a start kept in memory goes first: nothing of it started the file
                self._fh.write(_line(staged))
            self._staged.clear()
        self._fh.write(_line(record))
        self._fh.flush()
        return record

    def append_message(self, message: Message) -> None:
        self._keep_images(message)
        self.append("message", **message.to_dict())

    def _keep_images(self, message: Message) -> None:
        """A picture's bytes go to a file beside the transcript and the record names it: base64 in a JSONL line
        would be megabytes a picture, read back whole at every resume (the user's choice, 2026-12-08). Numbered
        on from what the directory holds, so a resumed session never overwrites."""
        pictures: list[ImageBlock] = [b for b in message.content if isinstance(b, ImageBlock)]
        pictures += [i for r in message.content if isinstance(r, ToolResultBlock) for i in r.images]
        fresh = [b for b in pictures if b.data and not b.file]
        if not fresh:
            return
        folder = images_dir(self.path)
        folder.mkdir(parents=True, exist_ok=True)
        n = max((int(p.name.partition(".")[0]) for p in folder.iterdir() if p.name.partition(".")[0].isdigit()), default=0)
        for b in fresh:
            n += 1
            b.file, b.path = f"{n:04d}{_image_ext(b.media_type)}", folder
            (folder / b.file).write_bytes(base64.b64decode(b.data))

    def close(self) -> None:
        if self._fh is not None and not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> SessionStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


INTERRUPTED = "Interrupted: metro exited before this tool call completed"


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


def last_plan(path: Path) -> Plan | None:
    """The last plan the model published in a transcript (`progress` records), as it stood — its `done` and its
    note with it; None when there is none or no file yet. Only a line that says `progress` is parsed: the REPL asks
    at every start and for every session it swaps in (`Repl._restore_plan`), and a transcript runs to megabytes."""
    found: dict[str, Any] | None = None
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if '"progress"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a torn last line, dropped as `read_records` drops it
                if rec.get("type") == "progress":
                    found = rec
    except OSError:
        return None  # a session that saved nothing yet has published nothing
    if found is None:
        return None
    steps = tuple(s for s in found.get("steps") or [] if isinstance(s, str))
    return Plan(steps, max(0, min(int(found.get("done") or 0), len(steps))), str(found.get("note") or ""))


# --- resume -------------------------------------------------------------------------


@dataclass
class SessionMeta:
    id: str
    path: Path
    started: str
    cwd: str
    model: str
    frontend: str
    system_prompt: str
    check: str | None = None  # the declared check the last prompt was composed with (`prompt` record)
    turns: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0
    first_prompt: str = ""
    last_ts: str = ""


def scan_session(path: Path) -> SessionMeta | None:
    """Summarize a transcript: header + turn_end aggregates (cost included)."""
    records = read_records(path)
    start = next((r for r in records if r.get("type") == "session_start"), None)
    if start is None:
        return None
    meta = SessionMeta(
        id=str(start.get("id") or path.stem),
        path=path,
        started=str(start.get("ts") or ""),
        cwd=str(start.get("cwd") or ""),
        model=str(start.get("model") or ""),
        frontend=str(start.get("frontend") or "terminal"),
        system_prompt=str(start.get("system_prompt") or ""),
    )
    for r in records:
        if r.get("type") == "turn_end":
            meta.turns += 1
            usage = r.get("usage") or {}
            meta.tokens_in += (
                int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_read_input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0)
            )
            meta.tokens_out += int(usage.get("output_tokens") or 0)
            meta.cache_read += int(usage.get("cache_read_input_tokens") or 0)
            meta.cost_usd += float(r.get("cost_usd") or 0.0)
        elif r.get("type") == "message" and not meta.first_prompt and r.get("role") == "user":
            first = next((b.get("text") for b in r.get("content", []) if b.get("type") == "text"), "")
            meta.first_prompt = " ".join(str(first).split())[:80]
        elif r.get("type") == "model":
            meta.model = str(
                r.get("model") or meta.model
            )  # the last `/model <id>`: what the session ended on, and what a resume comes back on
        elif r.get("type") == "prompt":
            # the last recomposed prompt (`/trust`, `/reload`): what a resume comes back on, with its check
            meta.system_prompt = str(r.get("system_prompt") or meta.system_prompt)
            meta.check = r.get("check")
        if r.get("ts"):
            meta.last_ts = str(r["ts"])
    return meta


def list_sessions(root: Path | None = None, *, cwd: str | None = None, limit: int = 20) -> list[SessionMeta]:
    """Newest first by the start time (to the millisecond: two sessions of one second would
    otherwise order by the random half of their ids)."""
    metas = []
    for path in sessions_dir(root).glob("*.jsonl"):
        meta = scan_session(path)
        if meta is None:
            continue
        if cwd is not None and meta.cwd != str(Path(cwd).resolve()):
            continue
        metas.append(meta)
    metas.sort(key=lambda m: (m.started, m.id), reverse=True)
    return metas[:limit]


def find_session(ref: str, *, cwd: Path | None = None, root: Path | None = None) -> SessionMeta:
    """`latest` (for cwd when given) or an id / id prefix — or its random half, whole or by prefix
    (`ea475601` of `20261206T030005-ea475601`, `ea475` too): the date half is every session of that
    day's, so the half after the dash is what a transcript and a person name a session by, shortened
    from the right like a git hash. A prefix of the whole id wins; the half is tried when none did
    (2026-12-06: a report ended "`metro --resume ea475601`" — "no session matches")."""
    sessions = list_sessions(root, cwd=str(cwd.resolve()) if cwd else None, limit=10_000)
    if ref == "latest":
        if not sessions:
            raise SessionError("no sessions found" + (f" for {cwd}" if cwd else ""))
        return sessions[0]
    matches = [m for m in sessions if m.id == ref or m.id.startswith(ref)]
    if not matches:  # the random half by prefix: `ea475601`, `ea475` — a short hash's convention
        matches = [m for m in sessions if m.id.rsplit("-", 1)[-1].startswith(ref)]
    if not matches:
        raise SessionError(f"no session matches {ref!r}")
    if len(matches) > 1:
        raise SessionError(f"{ref!r} is ambiguous: " + ", ".join(m.id for m in matches[:5]))
    return matches[0]


class SessionError(Exception):
    pass


def images_dir(path: Path) -> Path:
    """Where a session's pictures live: beside its transcript, `<id>.images/` — a directory there is no `*.jsonl`
    to a listing."""
    return path.with_suffix(".images")


def replay(records: list[dict[str, Any]], saved: dict[str, list[Message]] | None = None, images: Path | None = None) -> list[Message]:
    """Rebuild the message list: messages in order, compaction records applied, a `restore` record
    going back to its `checkpoint` — the list as it was when saved, whatever came between (a
    compaction included, since the checkpoint was taken before it). `saved`, when given, receives
    the checkpoint lists by name, for `/resume <name>` on the live loop.`images` is where the
    session's pictures live (`images_dir`): a replayed one learns it, and reads its bytes on demand."""
    messages: list[Message] = []
    saved = {} if saved is None else saved
    for rec in records:
        kind = rec.get("type")
        if kind == "message":
            messages.append(Message.from_dict(rec))
        elif kind == "recap":
            # the fast model's line, written after its answer (`Repl._recap`): back onto that message,
            # so a resumed session's recap reads the line and not the answer's opening
            for m in reversed(messages):
                if m.id == rec.get("message_id"):
                    m.recap = str(rec.get("recap") or "")
                    break
        elif kind == "compaction":
            kept = set(rec.get("kept_ids") or [])
            summary = summary_message(str(rec.get("summary", "")), id=str(rec.get("summary_id") or "") or None)
            messages = [summary, *[m for m in messages if m.id in kept]]
        elif kind == "checkpoint":
            saved[str(rec.get("name", ""))] = list(messages)
        elif kind == "restore":
            messages = list(saved.get(str(rec.get("name", "")), messages))
    if images is not None and images.is_dir():
        for m in messages:
            for b in m.content:
                for picture in [b, *(b.images if isinstance(b, ToolResultBlock) else [])]:
                    if isinstance(picture, ImageBlock):
                        picture.path = images
    return messages


def latest_prompt(records: list[dict[str, Any]]) -> tuple[str, str | None]:
    """The prompt a transcript ends on: the last `prompt` record's text and check (`Runtime.recompose_prompt`:
    `/trust`, `/reload`), else the header's (`session_start`). A `prompt` record without one — `check`
    left out, `None` — means none; the header's is not looked into. (`scan_session` folds it; this is the
    one reading for whoever holds the records already.)"""
    start = next((r for r in records if r.get("type") == "session_start"), None)
    text = str((start or {}).get("system_prompt") or "")
    check = None
    for rec in records:
        if rec.get("type") == "prompt":
            text = str(rec.get("system_prompt") or text)
            check = rec.get("check")
    return text, check


REPAIR_LOOKAHEAD = 8  # how far below its tool_use message a results message may have landed


def repair_pairing(messages: list[Message], reason: str = INTERRUPTED) -> list[Message]:
    """A transcript `assert_pairing` would refuse, made sendable: every tool_use message gets the message
    that answers it directly after it. A paired list comes back as it is.

    The tail (a crash, kill -9): calls left unanswered get error results. And a list two turns broke at
    once (2026-12-06: a Telegram message started a second turn under a running one, and its prompt
    landed between the first turn's tool_use message and its results — the tail repair saw nothing, and
    every later turn of that session failed the check before its first request): the results go back
    under their calls, and what came between follows them, a prompt the turn never read still a prompt.
    Calls nobody answered within `REPAIR_LOOKAHEAD` messages get error results; results whose call is
    not right before them are dropped, with a message they alone filled: the API takes neither."""
    out: list[Message] = []
    i = 0
    while i < len(messages):
        m = messages[i]
        uses = m.tool_uses() if m.role is Role.ASSISTANT else []
        if not uses:
            out.append(m)
            i += 1
            continue
        want = {u.id for u in uses}
        found = next(
            (
                j
                for j in range(i + 1, min(len(messages), i + REPAIR_LOOKAHEAD + 1))
                if messages[j].role is Role.USER and {b.tool_use_id for b in messages[j].tool_results()} == want
            ),
            None,
        )
        if found is None:
            out += [m, user_message(blocks=[ToolResultBlock(u.id, reason, True) for u in uses])]
            i += 1
        else:
            out += [m, messages[found], *repair_pairing(messages[i + 1 : found], reason)]
            i = found + 1
    fixed: list[Message] = []
    for m in out:
        results = m.tool_results()
        if results:
            asked = {u.id for u in fixed[-1].tool_uses()} if fixed and fixed[-1].role is Role.ASSISTANT else set()
            stray = {b.tool_use_id for b in results} - asked
            if stray:
                m = replace(m, content=[b for b in m.content if not (isinstance(b, ToolResultBlock) and b.tool_use_id in stray)])
                if not m.content:
                    continue
        fixed.append(m)
    return fixed


def load_session(meta: SessionMeta, saved: dict[str, list[Message]] | None = None) -> list[Message]:
    return repair_pairing(replay(read_records(meta.path), saved, images=images_dir(meta.path)))


def session_row(meta: SessionMeta, now: dt.datetime | None = None) -> str:
    """A session as one line of the `/resume` picker (H12, 2026-12-20): its first prompt — the title nobody has
    to type — then when it started and how many turns it ran. The prompt is one line already (`SessionMeta`);
    its own row cuts it to the width."""
    now = now or dt.datetime.now()
    started = dt.datetime.fromisoformat(meta.started)
    age = now - started
    if age < dt.timedelta(hours=1):
        when = f"{max(1, int(age.total_seconds() // 60))}m ago"
    elif age < dt.timedelta(hours=24):
        when = f"{int(age.total_seconds() // 3600)}h ago"
    else:
        when = f"{age.days}d ago"
    turns = f"{meta.turns} turn{'s' if meta.turns != 1 else ''}" if meta.turns else "no turn"
    prompt = meta.first_prompt or "(no prompt)"
    return f"{when} · {turns} — {prompt}"


def format_usage(tokens_in: int, tokens_out: int, cache_read: int, cost_usd: float) -> str:
    s = f"in {tokens_in} · out {tokens_out} · cache {cache_read}"
    return s + (f" · ${cost_usd:.4f}" if cost_usd else "")


def dump(records: list[dict[str, Any]]) -> str:
    """Human-readable transcript."""
    lines: list[str] = []
    for rec in records:
        kind = rec.get("type")
        if kind == "message":
            role = str(rec.get("role"))
            for block in rec.get("content", []):
                btype = block.get("type")
                if btype == "text" and block.get("text", "").strip():
                    lines.append(f"[{role}] {block['text'].strip()}")
                elif btype == "tool_use":
                    args = json.dumps(block.get("input"), ensure_ascii=False)[:200]
                    lines.append(f"[{role}] → {block.get('name')} {args}")
                elif btype == "tool_result":
                    content = str(block.get("content", "")).strip()
                    mark = "✗" if block.get("is_error") else "⎿"
                    lines.append(f"[{role}] {mark} {' '.join(content.split())[:200]}")
        elif kind == "turn_end":
            usage = rec.get("usage") or {}
            cost = float(rec.get("cost_usd") or 0.0)
            lines.append(
                f"--- turn {rec.get('turn')} · {rec.get('stop_reason')} · "
                + format_usage(
                    int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0),
                    int(usage.get("output_tokens") or 0),
                    int(usage.get("cache_read_input_tokens") or 0),
                    cost,
                )
                + (" · cancelled" if rec.get("cancelled") else "")
            )
        elif kind == "turn_kind":  # what the turn was asked to be, from its prompt (`recap.kind_of`), and where it came from
            lines.append(f"--- turn {rec.get('turn')} · {rec.get('kind')} · {rec.get('size')} · from {rec.get('origin')}")
        elif kind == "progress":  # the turn's plan, as the model published it (`Progress`)
            lines.append(f"--- turn {rec.get('turn')} · progress {rec.get('done')}/{len(rec.get('steps') or [])} · {rec.get('note')}")
        elif kind == "auto_verdict":  # the auto-mode classifier's own words on a call: what it decided and why, as written
            lines.append(f"--- turn {rec.get('turn')} · auto mode {rec.get('decision')} · {rec.get('reason')}")
        elif kind == "check":  # the project's check, run: a tool's word (`ToolOutput.kind`), the loop's record
            lines.append(f"--- turn {rec.get('turn')} · check {'passed' if rec.get('ok') else 'FAILED'} · {rec.get('duration_ms')} ms")
        elif kind == "retry":  # a provider failure retried: which attempt, after how long, why (`loop._stream`)
            lines.append(f"--- turn {rec.get('turn')} · retry {rec.get('attempt')} in {rec.get('delay_s')}s · {rec.get('reason')}")
        elif kind == "turn_error":  # why a turn ended: the terminal's line, kept (loop._error)
            lines.append(f"--- turn {rec.get('turn')} · error · {rec.get('message')}")
        elif kind == "hook_error":
            lines.append(f"--- {rec.get('event')} hook · {rec.get('message')}")
        elif kind == "model":
            lines.append(f"--- model: {rec.get('model')}")
        elif kind == "recap":
            lines.append(f"--- recap: {rec.get('recap')}")
        elif kind == "compaction":
            lines.append(f"--- compacted: {len(rec.get('summarized_ids') or [])} message(s) summarized")
    return "\n".join(lines)
