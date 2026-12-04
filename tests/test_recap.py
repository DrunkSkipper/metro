"""The turn's recap (`metro.recap`): what the tool calls did, one line a kind, only the kinds that occurred."""

from __future__ import annotations

from metro.types import Message, Role, ToolResultBlock, ToolUseBlock, user_message


def turn(*steps: tuple[ToolUseBlock, str, bool]) -> list[Message]:
    """An assistant message with the uses, then the user message with their results."""
    assistant = Message(role=Role.ASSISTANT, content=[u for u, _, _ in steps])
    results = Message(
        role=Role.USER,
        content=[ToolResultBlock(tool_use_id=u.id, content=s, summary=s, is_error=err) for u, s, err in steps],
    )
    return [assistant, results]


def use(n: int, name: str, **inp) -> ToolUseBlock:
    return ToolUseBlock(f"toolu_{n}", name, dict(inp))


def test_a_turn_with_files_bash_checks_mcp_and_agents_lists_one_line_a_kind() -> None:
    msgs = turn(
        (use(1, "Update", path="src/a.py"), "Updated a.py (+3 -1)", False),
        (use(2, "Write", path="notes/x.md"), "Created x.md (12 lines)", False),
        (use(3, "Bash", command="make check"), "485 passed", False),
        (use(4, "Bash", command="docker compose up -d"), "Started", False),
        (use(5, "Bash", command="docker compose build"), "Built", False),
        (use(6, "mcp__telegram__send_telegram", text="hi"), "sent", False),
        (use(7, "mcp__telegram__send_telegram", text="again"), "sent", False),
        (use(8, "Agent", description="survey"), "found 3", False),
        (use(9, "Read", path="src/b.py"), "contents", False),
        (use(10, "Update", path="src/c.py"), "Updated c.py (no changes)", False),
    )
    from metro.recap import recap_lines

    assert recap_lines(msgs) == [
        "files: src/a.py (+3 -1), notes/x.md (+12)",
        "checks: ✓ make check",
        "bash: docker ×2",  # noqa: RUF001 — the count glyph is intentional
        "mcp: telegram 2",
        "agents: 1",
    ]
    # past three files the names give way to a count: a list of ten paths is no recap (the user)
    more = [*msgs, *turn(*[(use(10 + n, "Write", path=f"src/m{n}.py"), f"Created m{n}.py (1 line)", False) for n in (3, 4, 5)])]
    assert recap_lines(more)[0] == "files: 5 files"


def test_errors_are_marked_and_counted_and_a_talking_turn_has_no_recap() -> None:
    from metro.recap import recap_lines

    msgs = turn(
        (use(1, "Bash", command="pytest -q"), "1 failed", True),
        (use(2, "Bash", command="ls"), "a b", False),
    )
    assert recap_lines(msgs) == ["checks: ✗ pytest -q", "bash: ls", "errors: 1"]
    assert recap_lines([user_message("hi"), Message(role=Role.ASSISTANT, content=[])]) == []


def test_the_recap_sits_on_the_turn_s_answer_once_never_on_a_call() -> None:
    """A turn's recap is keyed by its *answer* — the assistant message without a tool use — so an
    open turn (a call made, its result back, no answer yet) shows none: it was drawn under every
    call while the turn ran (the user: "recap is being shown after every tool invocation",
    2026-12-04). A write whose summary names no file is no file (`files: Wrote`)."""
    from metro.recap import turn_recaps
    from metro.types import TextBlock

    call = Message(role=Role.ASSISTANT, content=[use(1, "Write", path="src/a.py")])
    results = Message(
        role=Role.USER, content=[ToolResultBlock(tool_use_id="toolu_1", content="ok", summary="Updated a.py (+2 -1)", is_error=False)]
    )
    answer = Message(role=Role.ASSISTANT, content=[TextBlock("done")])
    assert turn_recaps([user_message("go"), call, results]) == {}  # open: no recap under the call
    assert list(turn_recaps([user_message("go"), call, results, answer])) == [3]  # closed: on the answer
    unnamed = Message(
        role=Role.ASSISTANT,
        content=[ToolUseBlock("toolu_9", "Write", {"file_path": "x"})],
    )
    unnamed_res = Message(role=Role.USER, content=[ToolResultBlock(tool_use_id="toolu_9", content="Wrote", summary="Wrote")])
    assert 3 not in turn_recaps([user_message("go"), unnamed, unnamed_res, answer])  # no path named: no file, no entry
