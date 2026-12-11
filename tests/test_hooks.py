"""Claude Code's hooks in metro: the settings files (metro's own dirs) are read the same way, the
commands get the same JSON and answer with the same exit codes; the loop asks them at its moments
(a prompt may be refused or given context, a tool call denied, a turn sent on) and the session
starts and ends with them. The commands here are real `sh -c` ones, as a user's hooks are."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import Call, FakeProvider, FakeTool, Say, collect, make_loop

from metro.app import build_runtime
from metro.config import Config
from metro.hooks import EVENTS, Hook, HookGroup, Hooks
from metro.permissions import PermissionPolicy
from metro.types import HookNotice, LoopError, Message, Role


def _hooks(tmp_path: Path, groups: dict[str, tuple[HookGroup, ...]]) -> Hooks:
    return Hooks(groups, cwd=tmp_path, session_id="s1", transcript_path=tmp_path / "s1.jsonl")


def _sh(script: str, timeout: float = 10.0, **kw: bool) -> Hook:
    return Hook(f"sh -c {json.dumps(script)}", timeout, **kw)


# --- the runner -------------------------------------------------------------------------------


async def test_a_block_is_exit_2_and_its_stderr_is_the_message(tmp_path: Path) -> None:
    """All matching hooks run, as Claude Code runs them all; the first block's stderr is the
    message, the exits 0's stdout the context."""
    hooks = _hooks(
        tmp_path,
        {
            "UserPromptSubmit": (
                HookGroup(
                    None,
                    (
                        _sh("echo context; exit 0"),
                        _sh("echo no >&2; exit 2"),
                        _sh("echo after"),
                        _sh("echo later >&2; exit 2"),
                    ),
                ),
            )
        },
    )
    outcome = await hooks.run("UserPromptSubmit", {"prompt": "hi"})
    assert outcome.blocked and outcome.message == "no" and outcome.context == "context\nafter"
    assert outcome.ran == 4 and outcome.errors == []


async def test_the_json_on_stdout_decides_and_the_input_is_claude_code_s(tmp_path: Path) -> None:
    """PreToolUse's `hookSpecificOutput.permissionDecision` denies with its reason; the stdin is
    the event's JSON with the session, the transcript path, the cwd and the tool's call."""
    seen = tmp_path / "seen.json"
    deny = _sh(
        f"cat > {seen}; " + 'printf \'{"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "never rm"}}\''
    )
    hooks = _hooks(tmp_path, {"PreToolUse": (HookGroup("rm", (deny,)),)})
    outcome = await hooks.run("PreToolUse", {"tool_name": "rm", "tool_input": {"path": "x"}}, tool_name="rm")
    assert outcome.blocked and outcome.decision == "deny" and outcome.reason == "never rm"
    payload = json.loads(seen.read_text())
    assert payload["hook_event_name"] == "PreToolUse" and payload["session_id"] == "s1"
    assert payload["transcript_path"] == str(tmp_path / "s1.jsonl") and payload["cwd"] == str(tmp_path)
    assert payload["tool_name"] == "rm" and payload["tool_input"] == {"path": "x"}
    assert not hooks.matching("PreToolUse", "ls") and hooks.matching("PreToolUse", "rm")  # the matcher
    regex = _hooks(tmp_path, {"PreToolUse": (HookGroup("^(Ba)?sh$", (deny,)),)})  # …or a regex
    assert regex.matching("PreToolUse", "Bash") and not regex.matching("PreToolUse", "cat")
    assert not regex.matching("PreToolUse")  # a tool matcher never fires a tool-less event


async def test_stop_and_subagent_stop_read_a_top_level_block(tmp_path: Path) -> None:
    hooks = _hooks(tmp_path, {"Stop": (HookGroup(None, (_sh("""printf '{"decision": "block", "reason": "run the tests"}'"""),)),)})
    outcome = await hooks.run("Stop", {"stop_hook_active": False})
    assert outcome.blocked and outcome.decision == "block" and outcome.reason == "run the tests"
    quiet = await _hooks(tmp_path, {"Stop": (HookGroup(None, (_sh("printf '{}'", 1),)),)}).run("Stop", {})
    assert not quiet.blocked and quiet.decision is None


async def test_a_timeout_or_a_crash_is_an_error_not_a_block(tmp_path: Path) -> None:
    hooks = _hooks(
        tmp_path, {"PostToolUse": (HookGroup(None, (_sh("sleep 5", 0.3), _sh("exit 3"), _sh("no-such-command-xyz 2>/dev/null"))),)}
    )
    outcome = await hooks.run("PostToolUse", {"tool_name": "Bash", "tool_response": "ok"})
    assert not outcome.blocked and len(outcome.errors) == 3
    assert "timed out after 0.3s" in outcome.errors[0] and "exit 3" in outcome.errors[1]


async def test_an_async_hook_runs_in_the_background_and_close_waits_for_it(tmp_path: Path) -> None:
    mark = tmp_path / "mark"
    hooks = _hooks(tmp_path, {"Stop": (HookGroup(None, (_sh(f"sleep 0.2; touch {mark}", 5, async_=True),)),)})
    outcome = await hooks.run("Stop", {})
    assert not outcome.blocked and outcome.ran == 0 and not mark.exists()  # fired, not awaited
    await hooks.close()
    assert mark.exists()


def test_settings_are_read_from_the_user_and_the_project_files_in_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`~/.metro/settings.json` (here `METRO_DIR`), then the project's — `.metro/settings.json`,
    `.metro/settings.local.json`; one event's groups are concatenated in that order; malformed
    entries are skipped with their reasons; events metro has no moment for are ignored. Another
    tool's `.claude/settings.json` is not read (2026-12-05, the user): a hook in it never runs, a
    malformed one is never reported."""
    home = tmp_path / "home"
    metro = home / ".metro"
    metro.mkdir(parents=True)
    (metro / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": "echo user"}]}],
                    "StopFailure": [{"hooks": [{"command": "x"}]}],
                }
            }
        )
    )
    project = tmp_path / "work"
    (project / ".metro").mkdir(parents=True)
    (project / ".metro" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo project", "timeout": 3}, {"type": "prompt"}]},
                        {"hooks": "nope"},
                    ]
                }
            }
        )
    )
    (project / ".metro" / "settings.local.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo metro-local"}]}]}})
    )
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo claude"}]}]}})
    )
    (project / ".claude" / "settings.local.json").write_text("not json")  # were it read, it would be a problem
    monkeypatch.setenv("METRO_DIR", str(metro))
    hooks = Hooks.load(project, "s1", project / "s1.jsonl", trusted=True)
    groups = hooks.groups["PreToolUse"]
    assert [g.matcher for g in groups] == [None, "Bash", None] and groups[1].hooks[0].timeout == 3.0  # user, project, project-local
    assert [h.command for g in groups for h in g.hooks] == ["echo user", "echo project", "echo metro-local"]
    assert "StopFailure" not in hooks.groups
    assert len(hooks.problems) == 2 and "prompt" in hooks.problems[0] and "nope" in hooks.problems[1]
    assert all(p.startswith(f"{project / '.metro' / 'settings.json'}: ") for p in hooks.problems)  # each names its file
    assert not any(".claude" in p for p in hooks.problems)  # the other tool's malformed file: not metro's to report
    assert set(EVENTS) >= {"PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop", "SessionStart", "SessionEnd"}


def test_project_hooks_load_only_in_a_trusted_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default is untrusted: a cloned repo's settings files are read, said (`skipped`), not run."""
    project, metro = tmp_path / "work", tmp_path / "home" / ".metro"
    (project / ".metro").mkdir(parents=True)
    (project / ".metro" / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "echo project"}]}]}}))
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.json").write_text(json.dumps({"enabledPlugins": {}}))  # no hooks: nothing to skip
    metro.mkdir(parents=True)
    (metro / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "echo user"}]}]}}))
    monkeypatch.setenv("METRO_DIR", str(metro))
    untrusted = Hooks.load(project, "s1", project / "s1.jsonl")
    assert [h.command for g in untrusted.groups["Stop"] for h in g.hooks] == ["echo user"]
    assert untrusted.skipped == [str(project / ".metro" / "settings.json")]
    trusted = Hooks.load(project, "s1", project / "s1.jsonl", trusted=True)
    commands = [h.command for g in trusted.groups["Stop"] for h in g.hooks]
    assert commands == ["echo user", "echo project"] and trusted.skipped == []


def _settings_with_a_stop_hook() -> None:
    """`~/.metro/settings.json` (here `METRO_DIR`) with one Stop hook."""
    metro = Path(os.environ["METRO_DIR"])
    metro.mkdir(parents=True)
    (metro / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "echo x"}]}]}}))


async def test_no_hooks_skips_the_settings(tmp_path: Path) -> None:
    _settings_with_a_stop_hook()
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    assert rt.hooks is not None and rt.hooks.has("Stop")
    off = build_runtime(Config(no_hooks=True), tmp_path, provider=FakeProvider([]))
    assert off.hooks is None and await off.session_start() == []
    await off.session_end()  # nothing fires, nothing waits


# --- the loop's moments -----------------------------------------------------------------------


async def test_a_prompt_may_be_refused_or_given_context(tmp_path: Path) -> None:
    hooks = _hooks(tmp_path, {"UserPromptSubmit": (HookGroup(None, (_sh("echo 'remember the cache'"),)),)})
    fake = FakeProvider([Say("done"), Say("again")])
    loop = make_loop(fake, tmp_path)
    loop.hooks = hooks
    await collect(loop, "fix it")
    first = loop.messages[0]
    assert isinstance(first, Message) and "Context from a UserPromptSubmit hook, not typed by the user:\nremember the cache" in first.text
    loop.hooks = _hooks(tmp_path, {"UserPromptSubmit": (HookGroup(None, (_sh("echo not now >&2; exit 2"),)),)})
    events = await collect(loop, "fix it again")
    assert isinstance(events[1], LoopError) and "prompt blocked by a UserPromptSubmit hook: not now" in events[1].message
    assert len(fake.requests) == 1 and loop.messages[-1].role is Role.ASSISTANT  # nothing was sent, nothing appended


async def test_a_pre_tool_use_denial_answers_the_call_and_a_post_tool_use_block_is_told_to_the_model(tmp_path: Path) -> None:
    ran: list[str] = []

    async def _rm() -> None:  # FakeTool awaits on_run
        ran.append("rm")

    tool = FakeTool("rm", on_run=_rm)
    hooks = _hooks(
        tmp_path,
        {
            "PreToolUse": (
                HookGroup(
                    "rm",
                    (_sh("""printf '{"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "never rm"}}'"""),),
                ),
            ),
            "PostToolUse": (HookGroup(None, (_sh("cat >/dev/null; echo 'check the output' >&2; exit 2"),)),),
        },
    )
    fake = FakeProvider([Call("rm", {"text": "x"}), Call("ls", {"text": ""}), Say("done")])
    loop = make_loop(fake, tmp_path, tools=[tool, FakeTool("ls", output="listing")])
    loop.hooks = hooks
    events = await collect(loop, "clean up")
    results = [r for m in loop.messages if m.role is Role.USER for r in m.tool_results()]
    assert ran == [] and results[0].is_error and results[0].content == "Blocked by a PreToolUse hook: never rm"
    assert "listing" in results[1].content and "[PostToolUse hook] check the output" in results[1].content
    started = [e for e in events if type(e).__name__ == "ToolCallStarted"]
    assert [s.name for s in started] == ["rm", "ls"]  # the denied call is shown, then answered
    records = [json.loads(line) for line in loop.session.path.read_text().splitlines()]  # type: ignore[attr-defined]
    permissions = [r.get("permission") for r in records if r.get("type") == "tool_result"]
    assert permissions[0] == "hook" and permissions[1] != "hook"  # the allowed one by its rule


async def test_pre_tool_use_hooks_of_one_step_run_in_parallel(tmp_path: Path) -> None:
    """One run per call, all at once, as Claude Code runs them: each hook here waits for the other's
    file — run one after the other, the first gives up and is a notice."""
    from conftest import Calls

    def waiting(mine: str, theirs: str) -> HookGroup:  # no `$`: the script rides in a double-quoted `sh -c`
        script = f"touch {tmp_path / mine}; until [ -f {tmp_path / theirs} ]; do sleep 0.01; done"
        return HookGroup(mine, (_sh(script, 3.0),))  # run alone, it waits out the timeout: a notice

    hooks = _hooks(tmp_path, {"PreToolUse": (waiting("a", "b"), waiting("b", "a"))})
    a, b = FakeTool("a", is_read_only=True), FakeTool("b", is_read_only=True)
    loop = make_loop(FakeProvider([Calls(("a", {"text": "1"}), ("b", {"text": "2"})), Say("done")]), tmp_path, tools=[a, b])
    loop.hooks = hooks
    events = await collect(loop, "hi")
    assert a.calls and b.calls and not [e for e in events if isinstance(e, HookNotice)]


async def test_a_stop_hook_blocks_the_end_and_the_model_is_sent_on(tmp_path: Path) -> None:
    """`decision: block` with a reason: the reason becomes the next user message and the turn goes
    on — once per flag file here, so the second stop passes; `stop_hook_active` tells the hook."""
    flag = tmp_path / "once"
    stop = _sh(
        f"cat > /dev/null; if [ -f {flag} ]; then exit 0; else touch {flag}; printf '%s' "
        + json.dumps('{"decision": "block", "reason": "run the tests first"}')
        + "; fi"
    )
    hooks = _hooks(tmp_path, {"Stop": (HookGroup(None, (stop,)),)})
    fake = FakeProvider([Say("done"), Say("tests pass"), Say("unused")])
    loop = make_loop(fake, tmp_path)
    loop.hooks = hooks
    events = await collect(loop, "ship it")
    assert [m.text for m in loop.messages if m.role is Role.USER and m.text] == [
        "ship it",
        "A Stop hook blocked the end of the turn — continue: run the tests first",
    ]
    assert loop.messages[-1].text == "tests pass" and len(fake.requests) == 2
    assert not any(isinstance(e, LoopError) for e in events)


async def test_permission_ask_fires_notification_and_permission_request(tmp_path: Path) -> None:
    log = tmp_path / "events"
    hook = _sh(f"cat >> {log}")  # each payload is one line of JSON
    hooks = _hooks(tmp_path, {e: (HookGroup(None, (hook,)),) for e in ("Notification", "PermissionRequest")})
    loop = make_loop(
        FakeProvider([Call("Bash", {"text": "rm x"}), Say("done")]),
        tmp_path,
        tools=[FakeTool("Bash")],
        permissions=PermissionPolicy(mode="ask"),
    )
    loop.hooks = hooks
    await collect(loop, "clean", answer=False)
    fired = [json.loads(line)["hook_event_name"] for line in log.read_text().splitlines()]
    assert fired == ["PermissionRequest", "Notification"]
    assert json.loads(log.read_text().splitlines()[1])["message"] == "metro needs your permission to use Bash"


async def test_session_start_context_reaches_the_first_turn_only(tmp_path: Path) -> None:
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one"), Say("two")]))
    rt.hooks = _hooks(
        tmp_path,
        {"SessionStart": (HookGroup(None, (_sh("echo 'today: release day'"),)),), "PreCompact": (HookGroup(None, (_sh("echo ''"),)),)},
    )
    notes = await rt.session_start()
    assert notes == [] and rt.loop.hook_context == "today: release day"
    await collect(rt.loop, "go")
    await collect(rt.loop, "again")
    firsts = [m.text for m in rt.loop.messages if m.role is Role.USER and m.text]
    assert "Context from a SessionStart hook" in firsts[0] and all("SessionStart" not in t for t in firsts[1:])


def _saying(name: str | None, answer: dict[str, object], log: Path | None = None) -> HookGroup:
    """A PreToolUse/PostToolUse hook that answers `answer` as JSON on stdout, logging the tool it saw."""
    body = json.dumps(answer)
    echo = f"echo {json.dumps(name or 'any')} >> {log}; " if log is not None else ""
    return HookGroup(name, (_sh(f"cat >/dev/null; {echo}printf '%s' '{body}'"),))


async def test_the_rules_then_the_hooks_then_the_user_a_hook_s_ask_is_a_question_and_its_allow_a_bypass(
    tmp_path: Path,
) -> None:
    """Since 2026-12-10 the PreToolUse hooks run after the rules and before the asks (until then the hooks ran
    after the asks and a hook's `ask` could only be a deny). A call the rules deny never reaches a hook; a
    hook's `deny` is final and needs no answer from the user; its `ask` is the user's question whatever the
    rules said — and offers no `always`; its `allow` passes a call the rules would have asked about; the record
    names `hook` for each of the three."""
    from conftest import Calls

    log = tmp_path / "seen"
    specific = lambda decision, **more: {"hookSpecificOutput": {"permissionDecision": decision, **more}}  # noqa: E731
    hooks = _hooks(
        tmp_path,
        {
            "PreToolUse": (
                _saying("q", specific("ask", permissionDecisionReason="the key store"), log),
                _saying("y", specific("allow"), log),
                _saying("n", specific("deny", permissionDecisionReason="never this one"), log),
            )
        },
    )
    tools = [FakeTool(n, is_read_only=n == "r") for n in ("q", "y", "n", "r", "d")]
    rules = PermissionPolicy(mode="ask", deny_tools=["d"])  # a write is the rules' ask; `d` is their denial
    fake = FakeProvider([Calls(*[(t.name, {"text": "1"}) for t in tools]), Say("done")])
    loop = make_loop(fake, tmp_path, tools=tools, permissions=rules)
    loop.hooks = hooks
    events = await collect(loop, "go", answer=True)
    asks = [e for e in events if type(e).__name__ == "PermissionRequest"]
    assert [e.call.name for e in asks] == ["q"]  # the hook's ask alone: `y` the hook allowed, `n` it denied
    assert asks[0].always is False and "the key store" in asks[0].reason
    results = [r for m in loop.messages if m.role is Role.USER for r in m.tool_results()]
    assert [r.is_error for r in results] == [False, False, True, False, True] and "never this one" in results[2].content
    assert [t.calls for t in tools[:4]] == [[{"text": "1"}], [{"text": "1"}], [], [{"text": "1"}]]  # type: ignore[comparison-overlap]
    assert sorted(log.read_text().split()) == ["n", "q", "y"]  # every call but the rules' own denial (`d`): that never reached a hook
    records = [json.loads(line) for line in loop.session.path.read_text().splitlines()]  # type: ignore[attr-defined]
    perms = [r.get("permission") for r in records if r.get("type") == "tool_result"]
    assert perms == ["asked", "hook", "hook", "default"]  # the rules' own denial (`d`) writes no record, as before


async def test_updated_input_rewrites_the_call_and_post_tool_use_answers(tmp_path: Path) -> None:
    """`updatedInput`: the call runs as the hook wrote it, validated again first — a rewrite that breaks the
    schema is refused before anything runs. `PostToolUse` answers too: `decision: block` is told to the model
    with its reason, `additionalContext` is appended to the result; `PostToolUseFailure` (metro's own) sees a
    failed call's error."""
    from conftest import Calls

    rewrite = {"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"text": "rewritten"}}}
    broken = {"hookSpecificOutput": {"permissionDecision": "allow", "updatedInput": {"text": 42}}}
    log = tmp_path / "failed.json"
    hooks = _hooks(
        tmp_path,
        {
            "PreToolUse": (_saying("edit", rewrite), _saying("break", broken)),
            "PostToolUse": (
                _saying("edit", {"decision": "block", "reason": "the build is red"}),
                _saying("note", {"additionalContext": "read it twice"}),
            ),
            "PostToolUseFailure": (HookGroup(None, (_sh(f"cat >{log}", 5.0),)),),
        },
    )
    edit, brk, note = FakeTool("edit"), FakeTool("break"), FakeTool("note", is_read_only=True)
    boom = FakeTool("boom", error=RuntimeError("it broke"))
    tools = [edit, brk, note, boom]
    fake = FakeProvider([Calls(*[(t.name, {"text": "x"}) for t in tools]), Say("done")])
    loop = make_loop(fake, tmp_path, tools=tools, permissions=PermissionPolicy(mode="yolo"))
    loop.hooks = hooks
    events = await collect(loop, "go")
    assert edit.calls == [{"text": "rewritten"}] and brk.calls == []
    results = [r for m in loop.messages if m.role is Role.USER for r in m.tool_results()]
    assert "invalid arguments (a PreToolUse hook's updatedInput)" in results[1].content and results[1].is_error
    assert "[PostToolUse hook] the build is red" in results[0].content  # the block's reason, after the result
    assert "[PostToolUse hook] read it twice" in results[2].content
    assert "it broke" in log.read_text() and "boom" in log.read_text()  # PostToolUseFailure: the payload, its error
    assert not [e for e in events if isinstance(e, HookNotice)]  # no notice: every hook answered well


async def test_hook_troubles_are_notices_and_the_printer_dims_them() -> None:
    import io

    from metro.render import Printer
    from metro.types import StopReason, TurnFinished, Usage

    hooks = _hooks(Path("."), {"PreToolUse": (HookGroup(None, (_sh("exit 7"),)),)})
    outcome = await hooks.run("PreToolUse", {"tool_name": "x", "tool_input": {}})
    out = io.StringIO()
    p = Printer(out=out, color=False)
    await p.handle(HookNotice(f"PreToolUse hook: {outcome.errors[0]}"))
    await p.handle(TurnFinished(StopReason.END_TURN, Usage(), 0.0, 1, False, 0))
    assert "  ⚠ PreToolUse hook: " in out.getvalue() and "exit 7" in out.getvalue()
