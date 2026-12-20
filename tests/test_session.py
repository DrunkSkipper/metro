"""Sessions: replay, pairing repair, listing/finding, resume runtime, dump, cost aggregation."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import Call, Calls, FakeProvider, FakeTool, Say, collect, make_loop

from metro.app import build_runtime, resume_runtime
from metro.config import Config
from metro.instructions import load_memory_index, memory_dir
from metro.loop import PairingError, assert_pairing
from metro.session import (
    INTERRUPTED,
    SessionError,
    SessionStore,
    dump,
    find_session,
    format_usage,
    last_plan,
    latest_prompt,
    list_sessions,
    read_records,
    repair_pairing,
    replay,
    scan_session,
)
from metro.types import (
    Message,
    Plan,
    Prices,
    Role,
    StopReason,
    ToolResultBlock,
    ToolUseBlock,
    user_message,
)


def write_session(root: Path, sid: str, cwd: Path, *, prefix: str = "20260101T10") -> Path:
    path = root / "sessions" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "ts": f"{prefix}:00.000",
            "type": "session_start",
            "id": sid,
            "cwd": str(cwd),
            "model": "m",
            "provider": "p",
            "frontend": "terminal",
            "system_prompt": "SYS",
        },
        {
            "ts": "x",
            "type": "message",
            "id": "u1",
            "role": "user",
            "content": [{"type": "text", "text": "first prompt"}],
        },
        {
            "ts": "x",
            "type": "message",
            "id": "a1",
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "echo", "input": {"text": "x"}}],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 2},
        },
        {
            "ts": "x",
            "type": "message",
            "id": "u2",
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
        },
        {
            "ts": "x",
            "type": "message",
            "id": "a2",
            "role": "assistant",
            "content": [{"type": "text", "text": "answer"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 20, "output_tokens": 5},
        },
        {
            "ts": "x",
            "type": "turn_end",
            "turn": 1,
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 30, "output_tokens": 7, "cache_read_input_tokens": 0},
            "cost_usd": 0.0012,
        },
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return path


async def test_round_trip_through_real_store(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Say("hi")]), tmp_path)
    await collect(loop, "hello")
    records = read_records(loop.session.path)
    messages = replay(records)
    assert messages == loop.messages  # identical after serialization
    assert_pairing(messages)
    meta = scan_session(loop.session.path)
    assert meta is not None and meta.turns == 1 and meta.tokens_in == 150 and meta.first_prompt == "hello"
    assert meta.model == "fake" and meta.frontend == "terminal"


def test_a_model_record_is_what_the_session_shows_and_resumes_on(tmp_path: Path) -> None:
    """`/model <id>` appends a `model` record: the list shows the model the session ended on, not the
    header's, and the dump says each time it changed — a new record type, so an older transcript still
    replays (2026-12-06)."""
    store = SessionStore.create(cwd=tmp_path, model="first", provider="fake", system_prompt="sys")
    store.append("turn_start", turn=1)
    store.append("model", model="second")
    store.append("model", model="third")
    store.close()
    meta = scan_session(store.path)
    assert meta is not None and meta.model == "third"
    assert "--- model: second\n--- model: third" in dump(read_records(store.path))


def test_replay_applies_compaction_and_repair_fixes_orphans(tmp_path: Path) -> None:
    base = [
        {"type": "message", "id": "u1", "role": "user", "content": [{"type": "text", "text": "a"}]},
        {
            "type": "message",
            "id": "a1",
            "role": "assistant",
            "content": [{"type": "text", "text": "b"}],
        },
        {
            "type": "compaction",
            "summary": "SUMMARY",
            "summary_id": "s1",
            "summarized_ids": ["u1"],
            "kept_ids": ["a1"],
        },
    ]
    msgs = replay(base)
    assert [m.id for m in msgs] == ["s1", "a1"] and msgs[0].text == "<summary>\nSUMMARY\n</summary>"
    orphan = [
        *base,
        {
            "type": "message",
            "id": "a2",
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "x", "input": {}},
                {"type": "tool_use", "id": "t2", "name": "y", "input": {}},
            ],
            "stop_reason": "tool_use",
        },
    ]
    repaired = repair_pairing(replay(orphan))
    assert repaired[-1].role is Role.USER
    assert [b.tool_use_id for b in repaired[-1].tool_results()] == ["t1", "t2"]
    assert all(b.is_error and b.content == INTERRUPTED for b in repaired[-1].tool_results())
    assert_pairing(repaired)
    assert [m.id for m in repair_pairing(replay(base))] == ["s1", "a1"]  # nothing to do
    assert repair_pairing([]) == []


def test_replay_repairs_a_pairing_a_second_turn_broke() -> None:
    """2026-12-06: two turns ran on one loop, and the second's prompt landed between the first turn's
    tool_use message and its results. The tail repair saw nothing (the list ended in a prompt), every
    later turn failed `assert_pairing` before its first request, and a day's session was unusable. On a
    resume each tool_use message gets the message that answers it directly after it; what came between
    follows, a prompt still. Calls nobody answered get error results; results whose call is not right
    before them are dropped — neither is a shape the API takes."""

    def msg(id: str, role: str, content: list[dict], **kw: object) -> dict:
        return {"type": "message", "id": id, "role": role, "content": content, **kw}

    def use(id: str) -> dict:
        return {"type": "tool_use", "id": id, "name": "x", "input": {}}

    def res(id: str) -> dict:
        return {"type": "tool_result", "tool_use_id": id, "content": f"r {id}"}

    def text(t: str) -> dict:
        return {"type": "text", "text": t}

    broken = [
        msg("u1", "user", [text("first")]),
        msg("a1", "assistant", [use("t1"), use("t2")], stop_reason="tool_use"),
        msg("u2", "user", [text("the second turn's prompt")]),
        msg("u3", "user", [res("t1"), res("t2")]),
        msg("u4", "user", [text("a prompt that never ran")]),
    ]
    with pytest.raises(PairingError):
        assert_pairing(replay(broken))
    repaired = repair_pairing(replay(broken))
    assert [m.id for m in repaired] == ["u1", "a1", "u3", "u2", "u4"]
    assert_pairing(repaired)
    assert repaired[2].tool_results()[1].content == "r t2"  # the results as they were, whole
    # calls nobody answered, then a prompt: error results right after them, the prompt still after
    lost = repair_pairing(replay([broken[0], broken[1], broken[4]]))
    assert [m.id for m in lost][:2] == ["u1", "a1"] and lost[2].role is Role.USER
    assert [b.tool_use_id for b in lost[2].tool_results()] == ["t1", "t2"]
    assert all(b.is_error and b.content == INTERRUPTED for b in lost[2].tool_results())
    assert lost[3].id == "u4" and len(lost) == 4
    assert_pairing(lost)
    # results whose call is not right before them: dropped — with a message that carried nothing else
    orphan = repair_pairing(replay([broken[0], broken[1], broken[4], msg("u5", "user", [res("t9")])]))
    assert len(orphan) == 4 and orphan[-1].id == "u4" and assert_pairing(orphan) is None
    # …and without one whose words were a prompt's
    mixed = repair_pairing(replay([broken[0], broken[1], broken[4], msg("u6", "user", [text("a note"), res("t9")])]))
    assert mixed[-1].id == "u6" and mixed[-1].text == "a note" and not mixed[-1].tool_results()


def test_list_and_find(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "metro"
    a = tmp_path / "a"
    b = tmp_path / "b"
    write_session(root, "20260101T100000-aaaa", a)
    write_session(root, "20260102T100000-bbbb", b, prefix="20260102T10")
    write_session(root, "20260103T100000-cccc", a, prefix="20260103T10")
    metas = list_sessions(root)
    assert [m.id for m in metas] == [
        "20260103T100000-cccc",
        "20260102T100000-bbbb",
        "20260101T100000-aaaa",
    ]
    assert [m.id for m in list_sessions(root, cwd=a)] == [
        "20260103T100000-cccc",
        "20260101T100000-aaaa",
    ]
    assert list_sessions(root, limit=1)[0].id == "20260103T100000-cccc"
    assert find_session("latest", cwd=a, root=root).id == "20260103T100000-cccc"
    assert find_session("20260102", root=root).id == "20260102T100000-bbbb"
    with pytest.raises(SessionError, match="ambiguous"):
        find_session("2026010", root=root)
    with pytest.raises(SessionError, match="no session matches"):
        find_session("zzz", root=root)
    with pytest.raises(SessionError, match="no sessions"):
        find_session("latest", cwd=tmp_path / "nowhere", root=root)
    meta = metas[-1]
    assert meta.tokens_in == 30 and meta.tokens_out == 7 and meta.cost_usd == pytest.approx(0.0012)
    assert meta.first_prompt == "first prompt"
    text = dump(read_records(meta.path))
    assert "[user] first prompt" in text and "[assistant] → echo" in text and "⎿ ok" in text
    assert "turn 1 · end_turn · in 30 · out 7 · cache 0 · $0.0012" in text
    assert format_usage(1, 2, 0, 0.0) == "in 1 · out 2 · cache 0"
    errors = dump(
        [
            {"type": "turn_error", "turn": 2, "message": "ProviderError: 529"},
            {"type": "hook_error", "event": "Stop", "message": "sleep 5: timed out"},
        ]
    )
    assert errors == "--- turn 2 · error · ProviderError: 529\n--- Stop hook · sleep 5: timed out"  # the audit log says why


def test_find_session_by_the_random_half(tmp_path: Path) -> None:
    """The user, 2026-12-06: "resume session names are invalid" — a report ended "`metro --resume
    ea475601`", and only a prefix of the whole id matched. The half whole and truncated find it; two
    sessions sharing the half's start are ambiguous; the id's own prefix wins over another's half."""
    root = tmp_path / "metro"
    write_session(root, "20260106T100000-ea475601", tmp_path, prefix="20260106T10")
    write_session(root, "20260107T100001-eabe0002", tmp_path, prefix="20260107T10")
    write_session(root, "20250105T100000-20260106", tmp_path, prefix="20250105T10")
    assert find_session("ea475601", root=root).id == "20260106T100000-ea475601"  # the whole half
    assert find_session("ea475", root=root).id == "20260106T100000-ea475601"  # truncated, like a short git hash
    with pytest.raises(SessionError, match="ambiguous"):
        find_session("ea", root=root)
    assert find_session("20260106", root=root).id == "20260106T100000-ea475601"


async def test_resume_runtime_appends_to_same_transcript(tmp_path: Path) -> None:
    fake = FakeProvider([Say("first answer"), Say("second answer")])
    cfg = Config()
    rt = build_runtime(cfg, tmp_path, provider=fake)
    await collect(rt.loop, "q1")
    await rt.aclose()
    meta = find_session("latest", cwd=tmp_path)
    assert meta.system_prompt == rt.system_prompt
    fake2 = FakeProvider([Say("second answer")])
    rt2 = resume_runtime(cfg, meta, provider=fake2)
    assert rt2.session.path == rt.session.path
    assert [m.text for m in rt2.loop.messages if m.role is Role.USER] == ["q1"]
    await collect(rt2.loop, "q2")
    assert fake2.requests[0]["messages"][0].text == "q1"  # history replayed to the model
    types = [r["type"] for r in read_records(rt2.session.path)]
    assert "session_resume" in types and types.count("turn_end") == 2
    assert find_session("latest", cwd=tmp_path).turns == 2


async def test_a_resume_on_a_prompt_that_names_another_memory_place_says_so(tmp_path: Path) -> None:
    """The memory moved into the project on 2026-12-11. A session whose prompt was composed before names the
    old place under the home: a write there is refused, and the session came back with nothing said
    (pt-ngfw, that day). A start note names both places; a prompt naming this one, or no memory at all,
    says nothing."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one")]))
    await collect(rt.loop, "hi")
    await rt.aclose()
    meta = find_session("latest", cwd=tmp_path)
    old = replace(meta, system_prompt=f"## Project memory ({tmp_path}/elsewhere)\n\n- a note\n")
    stale = resume_runtime(Config(), old, provider=FakeProvider([]))
    try:
        said = [n for n in stale.hook_notes if n.startswith("memory: this session's prompt")]
        assert len(said) == 1 and f"{tmp_path}/elsewhere" in said[0] and str(memory_dir(tmp_path)) in said[0]
    finally:
        await stale.aclose()
    same = resume_runtime(Config(), meta, provider=FakeProvider([]))  # the prompt it composed names this very place
    try:
        assert not any(n.startswith("memory: this session's prompt") for n in same.hook_notes)
    finally:
        await same.aclose()
    assert load_memory_index(tmp_path) is None or "Project memory" in load_memory_index(tmp_path)


async def test_a_resume_comes_back_on_the_prompt_the_session_composed_last(tmp_path: Path) -> None:
    """A `prompt` record (`/trust`, `/reload`: `Runtime.recompose_prompt`) is what a resume comes back on,
    with the check it was composed with — until 2026-12-09 a resume came back on the header's prompt, the
    one as the session began, and the declared check was gone from it and from the Bash tool. A transcript
    with no `prompt` record behaves as it always did: the header's."""
    from metro.tools.bash import Bash

    (tmp_path / ".metro").mkdir()
    (tmp_path / ".metro" / "settings.json").write_text('{"check": "make fast"}')
    rt = build_runtime(Config(no_mcp=True), tmp_path, provider=FakeProvider([Say("one")]))  # untrusted here: no check yet
    await collect(rt.loop, "q1")
    header_prompt = rt.system_prompt
    assert "- Check:" not in header_prompt
    rt.trusted = True
    assert rt.recompose_prompt() == "make fast"
    composed = rt.system_prompt
    await rt.aclose()
    records = read_records(rt.session.path)
    prompts = [r for r in records if r["type"] == "prompt"]
    assert [(r["check"], r["system_prompt"] == composed) for r in prompts] == [("make fast", True)]
    meta = scan_session(rt.session.path)
    assert meta is not None and meta.system_prompt == composed and meta.check == "make fast"
    assert meta.system_prompt != header_prompt and records[0]["system_prompt"] == header_prompt  # the header as it began
    assert latest_prompt(records) == (composed, "make fast")
    assert latest_prompt(records[:1]) == (header_prompt, None)  # a transcript without one: the header's

    fake = FakeProvider([Say("two")])
    rt2 = resume_runtime(Config(no_mcp=True), meta, provider=fake, trusted=False)  # resumed somewhere untrusted: the prompt is kept whole
    try:
        assert rt2.system_prompt == composed and rt2.loop.system == composed
        bash = rt2.loop.tools.get("Bash")
        assert isinstance(bash, Bash) and bash.check == "make fast"  # the prompt names it: the tool runs it
        await collect(rt2.loop, "q2")
        assert fake.requests[0]["system"] == composed  # the wire carries the prompt the session ended on
    finally:
        await rt2.aclose()


async def test_resume_seeds_the_read_before_write_guard_from_the_transcript(tmp_path: Path) -> None:
    """The guard is per process; a resumed runtime registers the files its transcript leaves the model
    knowing while they still hold that (`tools.files.seed_read_files`): after Read → Update — the
    auto-restart's case — the next Update goes through with no re-read, and a file changed since is
    left out — the guard still asks for the Read."""
    (tmp_path / "a.txt").write_text("one\ntwo\n")
    (tmp_path / "b.txt").write_text("x\n")
    edit = {"path": "a.txt", "old_string": "two", "new_string": "2"}
    fake = FakeProvider([Calls(("Read", {"path": "a.txt"}), ("Read", {"path": "b.txt"})), Say("done"), Call("Update", edit), Say("edited")])
    rt = build_runtime(Config(), tmp_path, provider=fake)
    await collect(rt.loop, "read them")
    await collect(rt.loop, "edit a")
    assert (tmp_path / "a.txt").read_text() == "one\n2\n"
    await rt.aclose()
    (tmp_path / "b.txt").write_text("changed since\n")
    rt2 = resume_runtime(Config(), find_session("latest", cwd=tmp_path), provider=fake)
    try:
        assert set(rt2.loop.ctx.read_files) == {(tmp_path / "a.txt").resolve()}
        update = rt2.loop.tools.get("Update")
        out = await update.run({"path": "a.txt", "old_string": "one", "new_string": "1"}, rt2.loop.ctx)
        assert not out.is_error and (tmp_path / "a.txt").read_text() == "1\n2\n"
        out = await update.run({"path": "b.txt", "old_string": "changed", "new_string": "x"}, rt2.loop.ctx)
        assert out.is_error and "not been read" in out.content and (tmp_path / "b.txt").read_text() == "changed since\n"
    finally:
        await rt2.aclose()


async def test_resume_repairs_orphaned_tail(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Call("echo", {"text": "x"})]), tmp_path, tools=[])
    loop.session.append("turn_start", turn=1)
    loop.messages.append(user_message("q"))
    loop.session.append_message(loop.messages[0])
    loop.messages.append(
        Message(
            role=Role.ASSISTANT,
            content=[ToolUseBlock("t1", "echo", {"text": "x"})],
            stop_reason=StopReason.TOOL_USE,
        )
    )
    loop.session.append_message(loop.messages[-1])
    loop.session.close()
    meta = find_session("latest", cwd=tmp_path)
    fake = FakeProvider([Say("recovered")])
    rt = resume_runtime(Config(), meta, provider=fake)
    assert len(rt.loop.messages) == 3 and rt.loop.messages[-1].tool_results()[0].is_error
    await collect(rt.loop, "continue")
    sent = [m for m in fake.requests[0]["messages"] if m.role is Role.USER]
    assert sent[1].tool_results()[0].content == INTERRUPTED and sent[-1].text == "continue"


async def test_resume_repairs_a_pairing_broken_mid_transcript(tmp_path: Path) -> None:
    """The session of 2026-12-06 (records 2524-2536): turn 24's tool_use message, turn 25's prompt right
    under it, turn 24's results after that. Resumed as it was, every turn failed `assert_pairing` before
    its first request — four times, a new prompt appended each time. On a resume the results go back
    under their calls; the prompts that never ran follow, and the next turn is sent with all of them."""
    loop = make_loop(FakeProvider([]), tmp_path, tools=[])
    for m in (
        user_message("2"),
        Message(
            role=Role.ASSISTANT, content=[ToolUseBlock("t1", "Read", {}), ToolUseBlock("t2", "Grep", {})], stop_reason=StopReason.TOOL_USE
        ),
        user_message("[from telegram] Sound should be always played, unless muted"),
        user_message(blocks=[ToolResultBlock("t1", "read"), ToolResultBlock("t2", "grep")]),
        user_message("[from telegram] How so?"),
        user_message("what is this?"),
    ):
        loop.messages.append(m)
        loop.session.append_message(m)
    loop.session.close()
    meta = find_session("latest", cwd=tmp_path)
    fake = FakeProvider([Say("recovered")])
    rt = resume_runtime(Config(), meta, provider=fake)
    assert [m.text for m in rt.loop.messages] == [
        "2",
        "",
        "",
        "[from telegram] Sound should be always played, unless muted",
        "[from telegram] How so?",
        "what is this?",
    ]
    assert_pairing(rt.loop.messages)  # before the first request, where the session had failed
    await collect(rt.loop, "go on")
    sent = [m.text for m in fake.requests[0]["messages"] if m.role is Role.USER]
    assert sent == [
        "2",
        "",
        "[from telegram] Sound should be always played, unless muted",
        "[from telegram] How so?",
        "what is this?",
        "go on",
    ]


def test_store_close_and_torn_line(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    store = SessionStore(path)
    store.append("x", a=1)
    store.close()
    with path.open("a") as fh:
        fh.write('{"type": "torn"')
    assert [r["type"] for r in read_records(path)] == ["x"]


def test_a_session_that_recorded_nothing_is_never_saved(tmp_path: Path) -> None:
    """`create` keeps the header in memory: the file appears with the first record, the header
    first. No turn and no saved context — not even `session_end` (a `/clear` before any prompt) —
    and nothing is on disk, in the listing or to find; a crash could not leave one behind either."""
    root = tmp_path / "metro"
    store = SessionStore.create(cwd=tmp_path, model="fake", provider="fake", system_prompt="sys", metro_root=root)
    sid = store.id
    assert store.path == root / "sessions" / f"{sid}.jsonl" and not store.started
    assert store.append("session_end", reason="clear")["type"] == "session_end"
    store.close()
    assert not store.path.exists() and list_sessions(root) == []
    with pytest.raises(SessionError, match="no sessions"):
        find_session("latest", cwd=tmp_path, root=root)

    store = SessionStore.create(cwd=tmp_path, model="fake", provider="fake", system_prompt="sys", metro_root=root, session_id=sid)
    assert store.id == sid  # the id and the path are known before the file is: hooks, the status line
    store.append("turn_start", turn=1)
    store.append("session_end", reason="clear")
    assert store.started
    records = read_records(store.path)
    assert [r["type"] for r in records] == ["session_start", "turn_start", "session_end"]
    assert records[0]["id"] == sid and records[0]["cwd"] == str(tmp_path)
    assert [m.id for m in list_sessions(root)] == [sid]
    store.close()


async def test_resume_runtime_restores_totals_and_context(tmp_path: Path) -> None:
    fake = FakeProvider([Call("echo", {"text": "x"}), Say("answer")])
    cfg = replace(Config(), model="fake", auto_mode_model="fake", prices={"fake": Prices(input=1.0)})  # the classifier priced too
    rt = build_runtime(cfg, tmp_path, provider=fake)
    rt.loop.tools.add(FakeTool("echo"))
    await collect(rt.loop, "q1")
    await rt.aclose()
    meta = find_session("latest", cwd=tmp_path)
    rt2 = resume_runtime(cfg, meta, provider=FakeProvider([Say("ok")]))
    assert rt2.loop.turn == 1
    # the auto-mode classifier's request rides with the turn (50 in / 5 out): the record, and so a
    # resume, counts every request the turn made — as the live loop's totals did all along
    assert rt2.loop.usage.output_tokens == 15 and rt2.loop.usage.total_input == 350
    assert rt2.loop.cost_usd == pytest.approx(250 / 1e6)  # uncached input only, the classifier's included
    assert rt2.loop.context_used == 155  # the last response is what the next prompt carries


def test_replay_keeps_saved_contexts_and_restores_them() -> None:
    """A `checkpoint` record holds the list as it was; a `restore` goes back to it across whatever
    came between, a compaction included; `saved` receives the lists by name for /resume <name>."""

    def msg(i: str, role: str, text: str) -> dict:
        return {"type": "message", "id": i, "role": role, "content": [{"type": "text", "text": text}]}

    records = [
        msg("u1", "user", "one"),
        msg("a1", "assistant", "first"),
        {"type": "checkpoint", "name": "a"},
        msg("u2", "user", "two"),
        msg("a2", "assistant", "second"),
        {"type": "compaction", "summary": "S", "summary_id": "s", "summarized_ids": ["u1", "a1"], "kept_ids": ["u2", "a2"]},
        msg("u3", "user", "three"),
        {"type": "restore", "name": "a"},
        msg("u4", "user", "four"),
        {"type": "restore", "name": "never"},  # unknown: nothing changes
    ]
    saved: dict = {}
    assert [m.id for m in replay(records, saved)] == ["u1", "a1", "u4"]  # before the compaction
    assert [m.id for m in saved["a"]] == ["u1", "a1"]
    assert [m.id for m in replay(records)] == ["u1", "a1", "u4"]  # no dict given: the same list


async def test_resume_runtime_keeps_the_saved_contexts(tmp_path: Path) -> None:
    """A resumed session has its checkpoints (for /resume <name>) and lands where its last
    `restore` put it."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("first"), Say("second")]))
    await collect(rt.loop, "one")
    rt.loop.save_context("a")
    await collect(rt.loop, "two")
    assert rt.loop.resume_context("a")
    await rt.aclose()
    meta = find_session(rt.session.id)
    rt2 = resume_runtime(Config(), meta, cwd=tmp_path)
    assert [m.text for m in rt2.loop.messages] == ["one", "first"]
    assert [m.text for m in rt2.loop.checkpoints["a"]] == ["one", "first"]
    assert rt2.loop.resume_context("a") and not rt2.loop.resume_context("b")
    await rt2.aclose()


async def test_a_staged_record_rides_with_the_first_one_written(tmp_path: Path) -> None:
    """`stage`: a record kept in memory until the next one is written — a session that never starts keeps
    nothing on disk (`tool_weight` is staged at every start, 2026-12-10), and a transcript already on disk
    takes it at once."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    await rt.session_start()
    assert not rt.session.path.exists()  # staged, not written: nothing ran
    await collect(rt.loop, "one")
    lines = [json.loads(line) for line in rt.session.path.read_text().splitlines()]
    assert [line["type"] for line in lines[:3]] == ["session_start", "tool_weight", "turn_start"]
    assert lines[1]["tools"] == len(rt.loop.tools) and lines[1]["deferred"] == 0
    rt.session.stage("tool_weight", tools=1, chars=2, deferred=0)  # an open transcript takes it at once
    assert json.loads(rt.session.path.read_text().splitlines()[-1])["chars"] == 2
    await rt.aclose()
    idle = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    await idle.session_start()
    await idle.aclose("exit")
    assert not idle.session.path.exists()  # the end of a session that never started keeps nothing, staged or not


# -- the one way a runtime ends: each close runs whatever the one before did (2026-12-19, the review's A1/A2/A9)


class _Closing(FakeProvider):
    """A provider that counts its closes."""

    def __init__(self, script: list) -> None:
        super().__init__(script)
        self.closes = 0

    async def close(self) -> None:
        self.closes += 1


class _RaisingHooks:
    """A hooks table whose SessionEnd raises: the user's command, a timeout, a bad exit."""

    async def run(self, event: str, data: dict) -> object:
        raise RuntimeError("SessionEnd hook: boom")

    async def close(self) -> None:
        return None


async def test_a_raising_session_end_hook_does_not_stop_the_other_closes(tmp_path: Path) -> None:
    """`aclose` runs each stage whatever the one before did: the record written, the hook's failure a row in
    `last_task_rows` (the front-ends say them), the provider closed, the file shut — and a second call is a
    no-op, as ever."""
    provider = _Closing([])
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one")]))
    rt.provider = provider
    rt.hooks = _RaisingHooks()
    await collect(rt.loop, "one")  # a session that ran a turn is on disk; its end is read back below
    await rt.aclose("exit")
    assert [r["type"] for r in read_records(rt.session.path)][-1] == "session_end"  # the transcript says it ended
    assert any("session_end hooks did not close: RuntimeError" in row for row in rt.last_task_rows)
    assert provider.closes == 1
    await rt.aclose("exit")
    assert provider.closes == 1  # once


async def test_the_shadow_classifier_s_provider_is_the_runtime_s_to_close(tmp_path: Path) -> None:
    """A runtime with a shadow classifier owns two providers; `aclose` closes both (2026-12-19: the shadow's
    client, eager, stayed open per runtime — one socket a `/clear`)."""
    from metro import app as app_module

    shadow = _Closing([])
    real = app_module.attach_shadow

    def fake_attach(cfg, permissions, session, *, loop=None, notes):  # `permissions.auto` is set before this runs
        permissions.auto.attach_shadow(shadow, "local")
        return shadow

    provider = _Closing([])
    app_module.attach_shadow = fake_attach
    try:
        rt = build_runtime(Config(), tmp_path, provider=provider)
    finally:
        app_module.attach_shadow = real
    assert rt.shadow is shadow
    await rt.aclose("exit")
    assert provider.closes == 1 and shadow.closes == 1


async def test_a_resume_whose_build_fails_shuts_the_file_and_says_why(tmp_path: Path) -> None:
    """`resume_runtime` opens the store and writes `session_resume` before the build: a build that raises
    leaves the file closed and the transcript ending in `session_end` with the cause (the review's A9)."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([Say("one")]))
    await collect(rt.loop, "one")
    await rt.aclose("exit")
    meta = find_session("latest", cwd=tmp_path)
    with pytest.raises(ValueError, match="the build"):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("metro.app.build_runtime", lambda *a, **k: (_ for _ in ()).throw(ValueError("the build failed")))
            resume_runtime(Config(), meta)
    kinds = [r["type"] for r in read_records(meta.path)]
    assert kinds[-2:] == ["session_resume", "session_end"]
    assert "resume failed: ValueError" in [r for r in read_records(meta.path) if r["type"] == "session_end"][-1]["reason"]


def test_the_last_plan_of_a_transcript_is_read_back_as_it_stood(tmp_path: Path) -> None:
    """`last_plan`: the last `progress` record of a transcript, its `done` clamped to its steps — a line is parsed only
    when it says `progress`; a torn last line, a session without a plan and one that saved nothing yet give None
    (2026-12-20: `/loop` after a restart was to find the plan the process that published it had lost)."""
    path = write_session(tmp_path, "20260101T100000-abc", tmp_path)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "progress", "turn": 1, "steps": ["a", "b"], "done": 1, "note": ""}) + "\n")
        fh.write(json.dumps({"type": "message", "content": "progress is a word in a text that is no plan"}) + "\n")
        fh.write(json.dumps({"type": "progress", "turn": 3, "steps": ["x", "y", "z"], "done": 9, "note": "third"}) + "\n")
        fh.write('{"type": "progress", "turn": 4')  # torn: a crash mid-write
    assert last_plan(path) == Plan(("x", "y", "z"), 3, "third")
    assert last_plan(write_session(tmp_path, "20260101T110000-def", tmp_path)) is None  # a session that published no plan
    assert last_plan(tmp_path / "sessions" / "20260101T120000-none.jsonl") is None  # one that saved nothing yet
