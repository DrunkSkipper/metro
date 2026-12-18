"""The restart's carry: one module for its seven names, read at a successor's start and written at a restart's end."""

from __future__ import annotations

import pytest

from metro.restart import (
    RESTART_DRAFT_ENV,
    RESTART_EFFORT_ENV,
    RESTART_ENV,
    RESTART_MCP_ENV,
    RESTART_MODE_ENV,
    RESTART_TASKS_ENV,
    RESTART_TG_ENV,
    RESTART_TG_RUN_ENV,
    RESTART_TG_SESSION_ENV,
    CarriedTask,
    RestartCarry,
)


def test_the_carry_round_trips_and_pops_what_it_takes() -> None:
    """A restarting process writes, a successor reads: what the first put there the second finds, and the
    environment is left clean — nothing of the predecessor's is carried twice. Until 2026-12-12 the writer
    (`Repl._restart`) and the reader (`Repl.__init__`) were two hand-kept lists 2,300 lines apart."""
    carry = RestartCarry(
        draft="half a pro",
        effort="high",
        tg_mirror=True,
        mode="yolo",
        mcp_off=["wiki", "echo"],
        tg_run={"4242": 447, "99": 3},
        tg_session="old-key",
    )
    env = {**carry.to_env(default_mode="auto", default_effort="medium"), "KEEP": "me"}
    back = RestartCarry.from_env(env)
    assert back.restarted and (back.draft, back.effort, back.tg_mirror, back.mode) == ("half a pro", "high", True, "yolo")
    assert back.mcp_off == ["echo", "wiki"] and back.tg_run == {"4242": 447, "99": 3} and back.tg_session == "old-key"
    assert env == {"KEEP": "me"}  # popped: every name of the carry is gone


def test_nothing_is_carried_that_the_successor_would_find_by_itself() -> None:
    """A live mode or effort that is the configured one is not carried; off states carry nothing."""
    plain = RestartCarry(mode="auto", effort="medium").to_env(default_mode="auto", default_effort="medium")
    assert plain == {RESTART_ENV: "1"}
    moved = RestartCarry(mode="yolo", effort="high").to_env(default_mode="auto", default_effort="medium")
    assert moved == {RESTART_ENV: "1", RESTART_MODE_ENV: "yolo", RESTART_EFFORT_ENV: "high"}


def test_a_malformed_carry_never_stops_the_successor() -> None:
    """A message id that is not a number, a part without a colon, an empty list: dropped, never an error — the
    successor starts whatever the predecessor managed to write."""
    env = {
        RESTART_TG_RUN_ENV: "4242:447,bad,9:x,:7",
        RESTART_MCP_ENV: ",,",
        RESTART_TASKS_ENV: "c1;sleep 9;4.5,junk,c2;no-number;here",
        RESTART_TG_SESSION_ENV: "",
    }
    back = RestartCarry.from_env(env)
    assert back.tg_run == {"4242": 447} and back.mcp_off == [] and not back.restarted and back.tg_session is None
    assert [(t.container, t.command, t.seconds) for t in back.tasks] == [("c1", "sleep 9", 4.5)]


def test_a_carried_task_keeps_its_command_whole() -> None:
    """A command's own `;` and `,` are the record's separators: percent-encoded on the way out, whole on
    the way back — a build command carries both."""
    carry = RestartCarry(tasks=[CarriedTask("metro-task-ab12cd34-1", "make check; echo a,b", 12.5)])
    env = carry.to_env(default_mode="auto", default_effort="medium")
    (back,) = RestartCarry.from_env(env).tasks
    assert (back.container, back.command, back.seconds) == ("metro-task-ab12cd34-1", "make check; echo a,b", 12.5)


def test_a_fresh_start_carries_nothing() -> None:
    assert RestartCarry.from_env({}) == RestartCarry()


def test_the_names_the_repl_tests_read_are_the_module_s() -> None:
    """`metro.repl` re-exports the seven names: the tests name them from there (about twenty sites)."""
    import metro.repl as repl_mod

    assert [
        getattr(repl_mod, n)
        for n in (
            "RESTART_ENV",
            "RESTART_DRAFT_ENV",
            "RESTART_EFFORT_ENV",
            "RESTART_TG_ENV",
            "RESTART_MODE_ENV",
            "RESTART_MCP_ENV",
            "RESTART_TG_RUN_ENV",
        )
    ] == [
        RESTART_ENV,
        RESTART_DRAFT_ENV,
        RESTART_EFFORT_ENV,
        RESTART_TG_ENV,
        RESTART_MODE_ENV,
        RESTART_MCP_ENV,
        RESTART_TG_RUN_ENV,
    ]


@pytest.mark.parametrize("name", ["RESTART_ENV", "RESTART_TG_RUN_ENV"])
def test_the_env_names_are_stable(name: str) -> None:
    """A name is a contract with a predecessor that may still be running the old code across the exec."""
    import metro.repl as repl_mod

    assert getattr(repl_mod, name) == getattr(__import__("metro.restart", fromlist=[name]), name)
