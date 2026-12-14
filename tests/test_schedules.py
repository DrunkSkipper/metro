"""Scheduled turns: the five-field cron, the store's two files, a fire (a fake run in place of the
subprocess) and the tick's claim (`schedules.py`). The session's side is `test_repl.py`'s."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from metro.schedules import (
    FILENAME,
    Fired,
    Proc,
    Schedule,
    fire,
    listing,
    load,
    next_fire,
    parse_add,
    read,
    save,
    slug,
    tick,
    write,
)


def dt(*a: int) -> datetime:
    return datetime(*a)


def entry(**kw: object) -> dict[str, object]:
    return {
        "name": "nightly",
        "cron": "0 9 * * *",
        "prompt": "scan the MR queue",
        "cwd": "/nowhere",
        "created": "2026-12-01T00:00:00",
        **kw,
    }


def test_the_cron_s_five_fields() -> None:
    assert next_fire("9 9 * * *", dt(2026, 12, 12, 10, 0, 5)) == dt(2026, 12, 13, 9, 9)  # minute 9 of hour 9; the seconds do not count
    assert next_fire("*/15 * * * *", dt(2026, 12, 12, 10, 7)) == dt(2026, 12, 12, 10, 15)
    assert next_fire("0 9 * * 1", dt(2026, 12, 12, 10, 0)) == dt(2026, 12, 14, 9, 0)  # a Saturday: the next Monday
    assert next_fire("30 2 29 2 *", dt(2026, 12, 12)) == dt(2028, 2, 29, 2, 30)  # a day that comes every four years
    assert next_fire("0 9 1,15 * *", dt(2026, 12, 1, 9, 0)) == dt(2026, 12, 15, 9, 0)
    assert next_fire("0 0 1 * 1", dt(2026, 12, 12)) == dt(2026, 12, 14, 0, 0)  # the first, or a Monday: either, as cron's
    assert next_fire("0 0 30 2 *", dt(2026, 12, 12)) is None  # never: four years looked
    with pytest.raises(ValueError, match="five fields"):
        next_fire("9 9 * *", dt(2026, 1, 1))
    with pytest.raises(ValueError, match="minute"):
        next_fire("60 9 * * *", dt(2026, 1, 1))
    assert next_fire("0 9 * * 0", dt(2026, 12, 12)) == dt(2026, 12, 13, 9, 0)  # cron's 0 is Sunday and 1 is Monday
    with pytest.raises(ValueError, match="weekday"):
        next_fire("0 9 * * 8", dt(2026, 1, 1))


def test_the_store_is_two_files_read_whole_and_written_one_entry(tmp_path: Path) -> None:
    """The user's file, then a trusted project's; untrusted, the project's is not read. A file is read whole
    at every look, and an entry is kept with the others of its file. A wrong one is said, with its file."""
    home, project = tmp_path / "home", tmp_path / "proj"
    home.mkdir()
    (project / ".metro").mkdir(parents=True)
    user_file, project_file = home / FILENAME, project / ".metro" / FILENAME
    user_file.write_text(json.dumps([entry()]))
    project_file.write_text(json.dumps([entry(name="build", cron="*/20 * * * *")]))
    assert [s.name for s in load(home, project, trusted=False)] == ["nightly"]
    both = load(home, project, trusted=True)
    assert [s.name for s in both] == ["nightly", "build"] and [s.where() for s in both] == ["user", "project"]
    kept = Schedule("extra", "0 7 * * *", "a third", str(tmp_path), created="2026-12-02T00:00:00", path=user_file)
    save(kept)
    assert [s.name for s in read(user_file)] == ["nightly", "extra"]  # added beside the one that was there
    kept.enabled = False
    save(kept)
    assert read(user_file)[1].enabled is False and len(read(user_file)) == 2  # replaced by name
    assert [ln.split(" · ")[0] for ln in listing(both)] == ["1. nightly", "2. build"] and "(project)" in listing(both)[1]
    user_file.write_text("{not json")
    with pytest.raises(ValueError, match="not JSON"):
        load(home, project)
    user_file.write_text(json.dumps([entry(cron="sometimes")]))
    with pytest.raises(ValueError, match="five fields"):
        load(home, project)


def test_the_command_s_line_is_a_cron_and_a_prompt() -> None:
    assert parse_add('"0 9 * * 1-5"  scan the MR queue for red builds') == ("0 9 * * 1-5", "scan the MR queue for red builds")
    assert parse_add("*/15 * * * * say hi") == ("*/15 * * * *", "say hi")
    with pytest.raises(ValueError, match="five fields"):
        parse_add('"every morning" scan')
    assert slug("Scan the MR queue!") == "scan-the-mr-queue" and slug("!!!") == "schedule"


async def test_a_fire_is_a_headless_run_whose_result_line_comes_back(tmp_path: Path) -> None:
    """The run as the CLI takes it, in the entry's directory; its `result` line is the answer, the steps,
    the cost and the session to resume. No result line — a crash — is an error with stderr's last line."""
    s = Schedule("nightly", "0 9 * * *", "scan the MR queue", str(tmp_path), created="2026-12-01T00:00:00")
    seen: dict[str, object] = {}

    async def fake(argv: list[str], cwd: str) -> Proc:
        seen.update(argv=argv, cwd=cwd)
        line = {
            "type": "result",
            "subtype": "success",
            "result": "3 MRs need review",
            "num_turns": 12,
            "total_cost_usd": 0.04,
            "session_id": "s1",
        }
        return Proc(0, json.dumps({"type": "system", "subtype": "init"}) + "\n" + json.dumps(line) + "\n")

    fired = await fire(s, spawn=fake)
    assert fired == Fired(True, "ok · 12 steps · $0.04 · 0 s", "3 MRs need review", "s1")
    argv = seen["argv"]
    assert isinstance(argv, list) and argv[2:] == [
        "metro",
        "scan the MR queue",
        "--output-format",
        "json",
        "-p",
        "auto",
        "--max-turns",
        "40",
    ]
    assert seen["cwd"] == str(tmp_path)

    async def crashed(argv: list[str], cwd: str) -> Proc:
        return Proc(3, "", "metro: no provider key\n")

    failed = await fire(s, spawn=crashed)
    assert failed.ok is False and failed.words.startswith("error · no result line (exit 3): metro: no provider key")


async def test_the_tick_claims_before_it_runs_and_fires_once(tmp_path: Path) -> None:
    """A due entry is claimed in its file — `last_run` written first, so a second session leaves it alone —
    then fired, then marked. The same moment asked again fires nothing: the next time is counted from
    `last_run`. A claim its session never reported is released after the run's cap."""
    path = tmp_path / FILENAME
    path.write_text(json.dumps([entry(cwd=str(tmp_path), last_run="2026-12-12T09:00:00")]))
    now = dt(2026, 12, 13, 9, 0)
    calls: list[str] = []
    claims: list[str] = []  # what each fire was claimed with: its tick's own `now`

    async def fake(argv: list[str], cwd: str) -> Proc:
        calls.append(cwd)
        seen = read(path)[0]
        assert seen.last_result == "running"  # claimed first
        claims.append(seen.last_run)
        return Proc(0, json.dumps({"type": "result", "subtype": "error", "result": "it broke", "num_turns": 3}) + "\n")

    rows = await tick(tmp_path, tmp_path / "x", now=now, spawn=fake)
    assert calls == [str(tmp_path)] and len(rows) == 1
    assert rows[0][0].startswith("⏰ nightly: error · 3 steps") and rows[0][1] == "it broke"
    assert claims == [
        now.isoformat(timespec="seconds")
    ]  # the tick's own moment, never the wall clock (2026-12-12: it was, and held only before 09:00)
    done = load(tmp_path, tmp_path / "x")[0]
    assert done.last_result == "error" and done.next() == dt(2026, 12, 14, 9, 0)
    assert await tick(tmp_path, tmp_path / "x", now=now + timedelta(minutes=1), spawn=fake) == [] and calls == [str(tmp_path)]

    stale = read(path)[0]
    stale.last_run, stale.last_result = (now - timedelta(hours=2)).isoformat(timespec="seconds"), "running"
    save(stale)
    later = now + timedelta(hours=2)
    assert await tick(tmp_path, tmp_path / "x", now=later, spawn=fake) == []  # released: marked, not fired
    assert load(tmp_path, tmp_path / "x")[0].last_result == "error"
    assert len(await tick(tmp_path, tmp_path / "x", now=later, spawn=fake)) == 1 and len(calls) == 2
    assert claims[-1] == later.isoformat(timespec="seconds")  # the later tick's moment

    off = read(path)[0]
    off.enabled, off.last_run = False, "2026-12-12T09:00:00"
    write([off], path)
    assert await tick(tmp_path, tmp_path / "x", now=later + timedelta(hours=1), spawn=fake) == [] and len(calls) == 2  # off is off


def test_an_entry_is_checked_as_it_is_read(tmp_path: Path) -> None:
    path = tmp_path / FILENAME
    path.write_text(json.dumps([{"name": "x", "cron": "0 9 * * *"}]))  # no prompt, no cwd
    with pytest.raises(ValueError, match="an entry needs a prompt"):
        read(path)


async def test_the_session_lists_adds_and_fires_what_is_due(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`/schedule` in a session (`Repl._cmd_schedule`): the list, an entry added to the user's file, and the
    session's tick (`_watch_schedules`) — a due entry is fired as the session opens and its row kept. The run
    is the fake's: a real one is a subprocess on the provider's key."""
    from conftest import ScriptedRepl

    from metro import schedules
    from metro.config import Config, metro_dir

    home = metro_dir()
    home.mkdir(parents=True, exist_ok=True)
    path = home / FILENAME
    path.write_text(json.dumps([entry(cwd=str(tmp_path), cron="0 0 30 2 *")]))  # never due (February 30th): the list alone
    ran: list[list[str]] = []

    async def fake(argv: list[str], cwd: str) -> Proc:
        ran.append(argv)
        line = {
            "type": "result",
            "subtype": "success",
            "result": "good morning",
            "num_turns": 2,
            "total_cost_usd": 0.01,
            "session_id": "abc",
        }
        return Proc(0, json.dumps(line) + "\n")

    monkeypatch.setattr(schedules, "_spawn", fake)
    out = io.StringIO()
    script = ['/schedule "0 0 30 2 *" say good morning', "/schedule", ""]
    await ScriptedRepl(Config(no_mcp=True), tmp_path, script=script, out=out, history=None).run()
    text = out.getvalue()
    assert "schedule say-good-morning: 0 0 30 2 *" in text and ran == []
    assert [s.name for s in schedules.read(path)] == ["nightly", "say-good-morning"]
    assert (
        "1. nightly" in text and "2. say-good-morning" in text and text.count("next never") == 3
    )  # the added line and both rows: no clock in it

    due = Schedule("due", "0 9 * * *", "scan", str(tmp_path), created="2026-12-01T00:00:00", last_run="2026-12-01T09:00:00", path=path)
    schedules.write([due], path)
    out2 = io.StringIO()
    await ScriptedRepl(Config(no_mcp=True), tmp_path, script=[""], out=out2, history=None).run()
    assert len(ran) == 1 and "⏰ due: ok · 2 steps" in out2.getvalue() and "good morning" in out2.getvalue()
    assert schedules.read(path)[0].last_result == "ok"

    (path).write_text("{")
    out3 = io.StringIO()
    await ScriptedRepl(Config(no_mcp=True), tmp_path, script=["/schedule", ""], out=out3, history=None).run()
    assert "schedule: " in out3.getvalue() and "not JSON" in out3.getvalue()  # a bad file is said, never a dead session
