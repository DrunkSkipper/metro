"""Background tasks: `Bash(background: true)` answers with a task id at once, the `Task` tool lists, reads
and stops them, a task's end is a notice (never a second tool result, never a turn of its own), and a
runtime that ends leaves no task running (`tools.tasks`, the design:
`notes/reviews/background-tasks-2026-12-11.md`; the user's choice: a task lives in its session's process)."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import Call, FakeProvider, Say, collect, make_loop

from metro.app import build_runtime
from metro.config import Config
from metro.tools.bash import Bash
from metro.tools.tasks import MAX_TASKS, STOP_GRACE, TaskRegistry, TaskTool
from metro.types import NoticeDelivered, ToolResultBlock

SH = "/bin/sh"  # the tests' shell: present on a Mac and on the image


async def _until(pred: Callable[[], bool]) -> None:
    """Wait for a condition, with a deadline — never a bare sleep: what a task has written by a fixed moment is
    the machine's load, not the registry's behaviour (2026-12-11)."""
    async with asyncio.timeout(5):
        while not pred():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


def _registry(tmp_path: Path, ended: list | None = None) -> TaskRegistry:
    return TaskRegistry(log_root=tmp_path / "tasks", on_finish=(lambda t: ended.append(t)) if ended is not None else None)


async def test_a_task_is_read_mid_flight_and_ends_with_its_exit(tmp_path: Path) -> None:
    """Started, it answers with its id; its output is read while it runs; at its end the exit code, the
    seconds, `on_finish`, and the log file holds the whole of it."""
    ended: list = []
    reg = _registry(tmp_path, ended)
    flag = tmp_path / "go"  # the task cannot print `last` before the test says so: an event, not a window of real time
    script = f'echo first; while [ ! -e "{flag}" ]; do sleep 0.05; done; echo last; exit 3'
    shown = "echo first; …waits for the test's flag…; echo last; exit 3"  # the row's words: a row cuts a long command
    task = await reg.start_host([SH, "-c", script], shown, cwd=None, env=None)
    assert task.id == 1 and task.state == "running" and task.where == "host"
    await _until(lambda: "first" in reg.output(1))
    assert "last" not in reg.output(1)  # read while it runs: it waits on the flag
    assert [re.sub(r"· \d+s ·", "· Ns ·", row) for row in reg.rows()] == [f"⏳ task 1 · running · Ns · {shown}"]
    flag.touch()
    await asyncio.gather(*task._tasks)
    assert task.state == "finished" and task.exit_code == 3 and ended == [task]
    assert re.sub(r"· \d+s ·", "· Ns ·", task.row()) == f"✓ task 1 · exit 3 · Ns · {shown}"
    assert "first\nlast" in reg.output(1) and "finished" in reg.output(1)
    assert task.log == tmp_path / "tasks" / "1.log" and task.log.read_text() == "first\nlast\n"


async def test_stop_kills_the_whole_group_at_once_and_aclose_stops_every_task(tmp_path: Path) -> None:
    """`stop`: the process group, not the shell alone — a plain `sleep` ended at once (until 2026-12-11 the
    signal reached the shell and the stop ran out its grace on the sleep holding the pipes). The state is
    `stopped`, `on_finish` is not called. `aclose` stops every running task, bounded, and says their rows."""
    reg = _registry(tmp_path)
    t1 = await reg.start_host([SH, "-c", "sleep 30"], "sleep 30", cwd=None, env=None)
    t2 = await reg.start_host([SH, "-c", "sleep 30 & wait"], "sleep 30 & wait", cwd=None, env=None)
    t0 = time.monotonic()
    assert await reg.stop(1) == "stopped task 1" and time.monotonic() - t0 < STOP_GRACE
    assert t1.state == "stopped" and t1.exit_code is not None and t1.exit_code < 0
    assert await reg.stop(1) == "task 1 is not running (stopped)" and await reg.stop(9) == "no task 9"
    said = await reg.aclose()
    assert said == ["stopped task 2"] and reg.running == [] and t2.state == "stopped"
    assert await reg.aclose() == []  # nothing running: nothing said


async def test_the_cap_refuses_a_fifth_task_naming_the_running_ones(tmp_path: Path) -> None:
    reg = _registry(tmp_path)
    for _ in range(MAX_TASKS):
        await reg.start_host([SH, "-c", "sleep 30"], "sleep 30", cwd=None, env=None)
    with pytest.raises(RuntimeError, match=f"too many tasks running \\({MAX_TASKS}\\): stop one first"):
        await reg.start_host([SH, "-c", "sleep 30"], "sleep 30", cwd=None, env=None)
    await reg.aclose()


async def test_a_buffer_past_its_cap_keeps_the_head_and_the_tail_and_says_what_was_dropped(tmp_path: Path) -> None:
    """A firehose: the buffer keeps the head whole and the tail by halves (a foreground call's rule), the
    dropped bytes are counted and named, and the log file has all of it."""
    reg = _registry(tmp_path)
    big = "x" * 5000
    task = await reg.start_host(
        [SH, "-c", f"echo head; for i in $(seq 1 700); do echo {big}; done; echo tail-line"], f"for … echo {big[:5]}…", cwd=None, env=None
    )
    await asyncio.gather(*task._tasks)
    text = task.text()
    assert text.startswith("head") and "tail-line" in text and task.dropped > 0
    assert "bytes not captured — the whole log:" in text and len(text) <= 2 * 2 * 1024 * 1024 + 200  # a cap a stream
    assert task.log is not None and task.log.stat().st_size > 3_000_000  # the whole of it on disk


async def test_the_task_tool_lists_reads_and_stops(tmp_path: Path) -> None:
    """`Task(list)` the rows, running first; `Task(output)` the tail with the task's head line; `Task(stop)`.
    List and output are read-only calls, stop is local: the task was started under a permission the user
    granted."""
    reg = _registry(tmp_path)
    tool = TaskTool(reg)
    assert (
        tool.is_read_only_call({"action": "list"})
        and tool.is_read_only_call({"action": "output"})
        and not tool.is_read_only_call({"action": "stop"})
    )
    assert tool.local_call({"action": "stop"}) and not tool.local_call({"action": "list"})
    assert (await tool.run({"action": "list"}, None)).content == "no tasks"
    t = await reg.start_host([SH, "-c", "echo one; echo two; sleep 30"], "echo one; echo two; sleep 30", cwd=None, env=None)
    await _until(lambda: "one\ntwo" in reg.output(1))  # both lines are in before they are read
    listed = (await tool.run({"action": "list"}, None)).content
    assert listed == t.row()
    out = (await tool.run({"action": "output", "id": 1}, None)).content
    assert out.startswith("task 1 · running · ") and out.endswith("one\ntwo")
    assert (await tool.run({"action": "output", "id": 1, "tail": 1}, None)).content.endswith("two")
    assert (await tool.run({"action": "output"}, None)).is_error  # which task?
    assert (await tool.run({"action": "stop", "id": 1}, None)).content == "stopped task 1" and t.state == "stopped"
    assert (await tool.run({"action": "fly"}, None)).is_error


async def test_a_finished_task_is_a_notice_beside_the_results_never_a_turn_of_its_own(tmp_path: Path) -> None:
    """The loop: `notify` lands with the next tool results, after the user's, in its own words (`NOTICE_NOTE`:
    not the user's, no reply needed) — so the `tool_use`/`tool_result` pairing holds and the model is not
    told the user spoke. One that lands between prompts stays pending for the frontends and never starts
    a turn (an injection does)."""
    reg = _registry(tmp_path)
    fake = FakeProvider([Call("Bash", {"command": "true"}), Say("done")])
    loop = make_loop(fake, tmp_path, tools=[Bash(sandbox=None, tasks=reg), TaskTool(reg)])  # `make_loop` takes a list
    reg.on_finish = lambda task: loop.notify("background " + task.row())
    loop.notify("background early")  # before the turn: waits for the results of its first step
    events = await collect(loop, "go")
    delivered = [e.text for e in events if isinstance(e, NoticeDelivered)]
    assert delivered == ["background early"]
    user_msgs = [m for m in loop.messages if m.role.value == "user" and isinstance(m.content[0], ToolResultBlock)]
    sent = "".join(getattr(b, "text", "") for b in user_msgs[-1].content)
    assert "A background task of this session ended" in sent and "background early" in sent and "not a message from the user" in sent
    loop.notify("background late")  # no turn running: the frontends' row
    assert loop.pending_notices == ["background late"] and loop.take_pending_notices() == ["background late"] and loop.pending_notices == []


async def test_bash_background_answers_at_once_and_the_runtime_stops_the_task_on_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through a real turn: `Bash(background: true)` answers at once with `started task 1` (under a second for
    a `sleep 30`), the call is a success, and `Runtime.aclose` stops the task — a session that ends leaves
    no child behind. The tool is the session's own: a sub-agent's and `/init`'s reader's lists do not carry it."""
    from metro.tools import session_only

    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    cfg = replace(Config(), no_hooks=True, no_mcp=True, no_sandbox=True, permission_mode="yolo")
    fake = FakeProvider([Call("Bash", {"command": "sleep 30", "background": True}), Say("started")])
    rt = build_runtime(cfg, tmp_path, provider=fake)
    try:
        task_tool = next(t for t in rt.loop.tools if t.name == "Task")
        bash = next(t for t in rt.loop.tools if t.name == "Bash")
        assert session_only(task_tool) and not session_only(bash) and bash.tasks is rt.tasks
        assert "background" in bash.input_schema["properties"]
        t0 = time.monotonic()
        await collect(rt.loop, "start a long one")
        assert time.monotonic() - t0 < 5  # not the 30 s the command would take in the foreground
        result = next(m for m in rt.loop.messages if isinstance(m.content[0], ToolResultBlock)).content[0]
        assert not result.is_error and "started task 1 · sleep 30" in result.content and "Task(list)" in result.content
        assert len(rt.tasks.running) == 1 and rt.tasks.tasks[0].where == "host"
    finally:
        await rt.aclose("exit")
    assert rt.tasks.running == [] and rt.last_task_rows == ["stopped task 1"]


async def test_a_sandboxed_background_task_is_a_named_detached_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The plan for a background task: `-d` for an answer at once and `--name` for `--rm` — the container is
    the registry's to read and remove; everything else is a foreground call's argv (the image, the mounts,
    the network, the gate). Probed on the real daemon (2026-12-11); no container is started here."""
    from metro import sandbox as mod

    monkeypatch.setattr(mod, "image_exists", lambda image: True)
    monkeypatch.setattr(mod, "docker_socket", lambda: None)
    monkeypatch.setattr(mod, "venv_dir", lambda root: tmp_path / "venv")  # an image that exists and a warmed venv
    (tmp_path / "venv").mkdir(exist_ok=True)
    (tmp_path / "venv" / "pyvenv.cfg").write_text("home = /the/sandbox/python\n")
    plain = mod.plan("echo x", tmp_path, mod.SandboxSettings(), image_ready=True).argv
    back = mod.plan("echo x", tmp_path, mod.SandboxSettings(), image_ready=True, name="metro-task-ab12cd34-1", detach=True).argv
    assert plain[2] == "--rm" and "--rm" not in back and back[2] == "-d" and back[3] == "--name=metro-task-ab12cd34-1"
    assert back[4:] == [a for a in plain[3:]]  # the rest is the foreground call's, word for word
