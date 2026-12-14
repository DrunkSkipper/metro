"""Scheduled turns: a prompt that starts itself — `/schedule "<cron>" <prompt>` in a session, or the store's
file by hand.

**The store** is `~/.metro/schedules.json` (the user's) and a trusted project's `.metro/schedules.json`, read
whole at every look: nothing is cached, so a file edited by hand is read as it is. An entry: `name`, `cron`
(five fields, local time), `prompt`, `cwd`, `mode` (the unattended run's permission mode, `auto` by default),
`enabled`, `created`, `last_run`, `last_result`.

**A fire is a headless run of its own**: `metro "<prompt>" --output-format json -p <mode> --max-turns N` in the
entry's `cwd`, a subprocess (`sys.executable -m metro`), its `result` line read back (`json_ui`). Its own
session, crash-isolated, the open session's runtime untouched. An unattended run is the pipe's: an ask is
denied (in `auto` the classifier answers first), so nothing waits on a person.

**Who ticks**: any open session (`watch`, now and every `TICK_S`) and `metro schedule run` — a crontab or a
launchd line — so a schedule fires with no session open too. **A fire is claimed before it runs**: `last_run`
is written first, so a second session leaves it alone; a time that passed with nobody ticking fires once when
one does — `due` counts from `last_run`, which is then now: one catch-up run, not one per missed fire. A claim
never reported (its session died) is released after the run's cap.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

TICK_S = 30  # an open session's look
MAX_TURNS = 40  # a fire's cap: a runaway costs at most this many steps
RUN_TIMEOUT_S = 3600  # …and its cap on the clock
FILENAME = "schedules.json"

_real_sleep = asyncio.sleep  # bound at import: a test's `fast_sleep` must not make the tick a hot loop

FIELDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day", 1, 31),
    ("month", 1, 12),
    ("weekday", 0, 7),
)  # the weekday as cron's: 0 and 7 are Sunday


# --- the cron -----------------------------------------------------------------------------------------------


def _numbers(spec: str, low: int, high: int, what: str) -> frozenset[int] | None:
    """One field's numbers; `None` is every one of them (`*`). A number, `a-b`, `*/n`, `a/n`, and lists."""
    if spec == "*":
        return None
    out: set[int] = set()
    for whole in spec.split(","):
        part, _, step_s = whole.partition("/")
        step = 1
        if step_s:
            if not step_s.isdigit() or int(step_s) == 0:
                raise ValueError(f"cron: {what} {spec!r}: a step is a number above zero")
            step = int(step_s)
        if part == "*":
            first, last = low, high
        elif "-" in part:
            a, _, b = part.partition("-")
            if not (a.isdigit() and b.isdigit()):
                raise ValueError(f"cron: {what} {spec!r}: a range is two numbers")
            first, last = int(a), int(b)
        elif part.isdigit():
            first = int(part)
            last = high if step_s else first  # `5/15`: from 5, every 15
        else:
            raise ValueError(f"cron: {what} {spec!r}: a number, a range, a list or *")
        if not low <= first <= last <= high:
            raise ValueError(f"cron: {what} {spec!r}: {low} to {high}")
        out.update(range(first, last + 1, step))
    return frozenset(out)


def next_fire(cron: str, after: datetime) -> datetime | None:
    """The next moment the five fields match, after `after` (local time, naive); `None` when none does in
    four years (`0 0 30 2 *`). The fields walk forward — a month, a day, an hour, a minute at a time — so the
    search is short. Day-of-month and day-of-week match as cron's: either, when both are named."""
    fields = cron.split()
    if len(fields) != 5:
        raise ValueError(f"cron: five fields (minute hour day month weekday), got {len(fields)}: {cron!r}")
    minute, hour, day, month, weekday = (_numbers(f, lo, hi, name) for (name, lo, hi), f in zip(FIELDS, fields, strict=True))
    weekday = None if weekday is None else frozenset((n + 6) % 7 for n in weekday)  # onto Python's: Monday is 0
    t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = t + timedelta(days=366 * 4)
    while t < limit:
        if month is not None and t.month not in month:
            t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)  # the next month's first minute
            continue
        if day is None and weekday is None:
            fits = True
        elif day is None:
            fits = t.weekday() in weekday  # type: ignore[operator]
        elif weekday is None:
            fits = t.day in day
        else:
            fits = t.day in day or t.weekday() in weekday
        if not fits:
            t = (t + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if hour is not None and t.hour not in hour:
            t = (t + timedelta(hours=1)).replace(minute=0)
            continue
        if minute is not None and t.minute not in minute:
            t += timedelta(minutes=1)
            continue
        return t
    return None


# --- the store ------------------------------------------------------------------------------------------------


def _moment(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp) if stamp else datetime(2000, 1, 1)


def stamp() -> str:
    """Now, as the store writes its moments (`fromisoformat` reads it back)."""
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class Schedule:
    name: str
    cron: str
    prompt: str
    cwd: str
    mode: str = "auto"
    enabled: bool = True
    created: str = ""
    last_run: str = ""
    last_result: str = ""  # "" never ran · "running" (claimed) · "ok" · "error"
    path: Path = field(default_factory=Path, compare=False, repr=False)

    @classmethod
    def from_dict(cls, d: dict[str, Any], path: Path) -> Schedule:
        """An entry as read; the cron is checked where it is read — a wrong one never starts a session."""
        for key in ("name", "cron", "prompt", "cwd"):
            if not isinstance(d.get(key), str) or not d[key]:
                raise ValueError(f"{path}: an entry needs a {key}")
        next_fire(d["cron"], datetime.now())
        return cls(
            d["name"],
            d["cron"],
            d["prompt"],
            d["cwd"],
            str(d.get("mode") or "auto"),
            bool(d.get("enabled", True)),
            str(d.get("created") or ""),
            str(d.get("last_run") or ""),
            str(d.get("last_result") or ""),
            path,
        )

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if k != "path"}

    def next(self) -> datetime | None:
        return next_fire(self.cron, _moment(self.last_run or self.created))

    def due(self, now: datetime) -> bool:
        nxt = self.next()
        return self.enabled and nxt is not None and nxt <= now

    def where(self) -> str:
        """`user` or `project`: which file holds it."""
        return "project" if self.path.parent.name == ".metro" else "user"


def files(home: Path, cwd: Path, *, trusted: bool) -> list[Path]:
    """The user's file, then a trusted project's — its own is executable config: it starts turns unattended."""
    out = [home / FILENAME]
    if trusted:
        out.append(cwd / ".metro" / FILENAME)
    return out


def read(path: Path) -> list[Schedule]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except ValueError as e:
        raise ValueError(f"{path}: not JSON ({e})") from None
    if not isinstance(data, list) or not all(isinstance(d, dict) for d in data):
        raise ValueError(f"{path}: a list of entries")
    return [Schedule.from_dict(d, path) for d in data]


def load(home: Path, cwd: Path, *, trusted: bool = False) -> list[Schedule]:
    out: list[Schedule] = []
    for path in files(home, cwd, trusted=trusted):
        out.extend(read(path))
    return out


def write(entries: Sequence[Schedule], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([s.to_dict() for s in entries], indent=2, ensure_ascii=False) + "\n")


def save(entry: Schedule) -> None:
    """One entry into its file — replaced by name, or added — the others as they are."""
    others = [s for s in read(entry.path) if s.name != entry.name]
    write([*others, entry], entry.path)


def remove(entry: Schedule) -> None:
    write([s for s in read(entry.path) if s.name != entry.name], entry.path)


def slug(prompt: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", prompt.lower())[:4])[:32] or "schedule"


def parse_add(args: str) -> tuple[str, str]:
    """`"<cron>" <prompt>` — or unquoted: the five fields, then the prompt whole. Checked before it is kept."""
    m = re.match(r'\s*"([^"]+)"\s+(.+?)\s*$', args, re.S)
    if m is not None:
        cron, prompt = m.group(1).strip(), m.group(2).strip()
    else:
        parts = args.strip().split(None, 5)
        if len(parts) < 6:
            raise ValueError('/schedule "<cron>" <prompt>  — five fields: minute hour day month weekday')
        cron, prompt = " ".join(parts[:5]), parts[5].strip()
    next_fire(cron, datetime.now())
    return cron, prompt


def listing(schedules: Sequence[Schedule]) -> list[str]:
    """A row an entry, as `/schedule` and `metro schedule list` print them."""
    out: list[str] = []
    for n, s in enumerate(schedules, 1):
        nxt = s.next()
        when = nxt.strftime("%a %d %b %H:%M") if nxt is not None else "never"
        state = "" if s.enabled else " (off)"
        last = f" · last {s.last_result} {s.last_run[:16].replace('T', ' ')}" if s.last_run else ""
        out.append(f"{n}. {s.name}{state} · {s.cron} · next {when}{last}{'  (project)' if s.where() == 'project' else ''}")
    return out


# --- a fire ---------------------------------------------------------------------------------------------------


@dataclass
class Proc:
    code: int
    out: str = ""
    err: str = ""


Spawn = Callable[[list[str], str], Awaitable[Proc]]


async def _spawn(argv: list[str], cwd: str) -> Proc:
    proc = await asyncio.create_subprocess_exec(*argv, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), RUN_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        out, err = await proc.communicate()
        return Proc(1, out.decode("utf-8", "replace"), f"killed: over its cap of {RUN_TIMEOUT_S}s")
    except asyncio.CancelledError:  # the session is closing: the run does not outlive it
        proc.kill()
        raise
    return Proc(proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


def argv(s: Schedule, max_turns: int = MAX_TURNS) -> list[str]:
    """The headless run as the CLI takes it — on the interpreter this session runs on."""
    return [sys.executable, "-m", "metro", s.prompt, "--output-format", "json", "-p", s.mode, "--max-turns", str(max_turns)]


@dataclass
class Fired:
    ok: bool
    words: str  # the row after the name
    answer: str
    session_id: str


async def fire(s: Schedule, *, spawn: Spawn | None = None, max_turns: int = MAX_TURNS) -> Fired:
    started = time.monotonic()
    proc = await (spawn or _spawn)(argv(s, max_turns), s.cwd)
    took = time.monotonic() - started
    while_ = f"{took / 60:.0f} min" if took >= 90 else f"{took:.0f} s"
    result: dict[str, Any] = {}
    for raw in proc.out.splitlines():
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "result":
                result = obj
    if not result:
        tail = (proc.err.strip().splitlines() or ["(nothing on stderr)"])[-1][:160]
        return Fired(False, f"error · no result line (exit {proc.code}): {tail} · {while_}", "", "")
    ok = result.get("subtype") == "success"
    return Fired(
        ok,
        f"{'ok' if ok else 'error'} · {result.get('num_turns', 0)} steps · ${float(result.get('total_cost_usd') or 0):.2f} · {while_}",
        str(result.get("result") or ""),
        str(result.get("session_id") or ""),
    )


async def tick(
    home: Path, cwd: Path, *, trusted: bool = False, now: datetime | None = None, spawn: Spawn | None = None
) -> list[tuple[str, str, str]]:
    """Fire what is due, once each. A fire is claimed in the file before it runs and its result written
    after. Back: a row, the answer, the session id — a fire."""
    now = now or datetime.now()
    rows: list[tuple[str, str, str]] = []
    for s in load(home, cwd, trusted=trusted):
        if s.last_result == "running":
            if (now - _moment(s.last_run)).total_seconds() > RUN_TIMEOUT_S + 300:  # claimed by a session that died
                s.last_result = "error"
                save(s)
            continue
        if not s.due(now):
            continue
        s.last_run, s.last_result = (
            now.isoformat(timespec="seconds"),
            "running",
        )  # the tick's own moment: never the wall clock under a test's `now`
        save(s)
        try:
            fired = await fire(s, spawn=spawn)
        except BaseException:  # the session closed under it: never left claimed
            s.last_result = "error"
            save(s)
            raise
        s.last_result = "ok" if fired.ok else "error"
        save(s)
        rows.append((f"⏰ {s.name}: {fired.words}", fired.answer, fired.session_id))
    return rows


async def watch(
    home: Path,
    cwd: Path,
    *,
    trusted: bool,
    on_fire: Callable[[str, str, str], Awaitable[None]],
    on_error: Callable[[str], None],
) -> None:
    """An open session's tick — now, then every `TICK_S`, until its task is cancelled."""
    while True:
        try:
            for row in await tick(home, cwd, trusted=trusted):
                await on_fire(*row)
        except Exception as e:  # a bad file, a dead path: said, and the next tick looks again — never the session
            on_error(f"schedules: {e}")
        await _real_sleep(TICK_S)
