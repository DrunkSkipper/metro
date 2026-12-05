"""The turn's recap (`metro.recap`): a count of the tool calls, then the answer's own opening — two dim
`↳` rows under the usage line. No tool names, no commands, no checks (the user, 2026-12-05)."""

from __future__ import annotations

from metro.types import Message, Role, TextBlock, ToolResultBlock, ToolUseBlock, user_message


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


def test_the_ledger_is_a_count_of_the_calls_and_the_failures_nothing_else() -> None:
    """The user, 2026-12-05: "cut all the verbose data - only number of tool calls without tool names,
    no checks". Every call counts alike — a write, a shell command, an MCP tool, a sub-agent, a read —
    and a failed one is the one fact the count alone would hide."""
    from metro.recap import count_line

    msgs = turn(
        (use(1, "Update", path="src/a.py"), "Updated a.py (+3 -1)", False),
        (use(2, "Write", path="notes/x.md"), "Created x.md (12 lines)", False),
        (use(3, "Bash", command="make check"), "485 passed", False),
        (use(4, "Bash", command="docker compose up -d"), "Started", False),
        (use(5, "mcp__telegram__send_telegram", text="hi"), "sent", False),
        (use(6, "Agent", description="survey"), "found 3", False),
        (use(7, "Read", path="src/b.py"), "contents", False),
        (use(8, "Bash", command="pytest -q"), "1 failed", True),
    )
    assert count_line(msgs) == "8 tool calls · 1 failed"
    assert count_line(turn((use(1, "Bash", command="ls"), "a b", False))) == "1 tool call"
    assert count_line([user_message("hi"), Message(role=Role.ASSISTANT, content=[])]) is None  # a turn that only talked


def test_the_summary_is_the_answer_s_opening_verbatim_cut_at_a_sentence() -> None:
    """Measured over the sessions: the answer's first sentence already says what is done and what stands
    open, so the recap quotes it — up to three lines of the first paragraph, 360 characters — and a
    line past the budget is cut at a sentence's end, else at a word with an ellipsis. No second model
    call, nothing restated in the harness's own words."""
    from metro.recap import summary_lines

    answer = (
        "Done in the tree — `make check` green (538 passed).\n"
        "**Nothing is deployed yet**: the daemon is still the 12:51 build.\n\nThe detail follows.\n"
    )
    assert summary_lines(answer) == [
        "Done in the tree — `make check` green (538 passed).",
        "**Nothing is deployed yet**: the daemon is still the 12:51 build.",
    ]  # the first paragraph only, verbatim
    assert summary_lines("Fixed.") == ["Fixed."]  # a quote keeps its full stop
    assert summary_lines("  \n") == []
    long = "First sentence stands. " + "x" * 400
    cut = summary_lines(long)[0]
    assert cut == "First sentence stands."  # a line over the budget: the sentence's end, not mid-word
    runaway = "y" * 500 + "."
    assert summary_lines(runaway)[0].endswith("…") and len(summary_lines(runaway)[0]) <= 361  # no sentence to cut at
    third = "one\ntwo\nthree\nfour"
    assert summary_lines(third) == ["one", "two", "three"]  # three lines at most


def test_the_recap_sits_on_the_turn_s_answer_once_never_on_a_call() -> None:
    """A turn's recap is keyed by its *answer* — the assistant message without a tool use — so an
    open turn (a call made, its result back, no answer yet) shows none: it was drawn under every
    call while the turn ran (the user: "recap is being shown after every tool invocation",
    2026-12-04). The rows are the count, then the answer's opening."""
    from metro.recap import recap_lines, turn_recaps

    call = Message(role=Role.ASSISTANT, content=[use(1, "Write", path="src/a.py")])
    results = Message(role=Role.USER, content=[ToolResultBlock(tool_use_id="toolu_1", content="ok", summary="Updated a.py (+2 -1)")])
    answer = Message(role=Role.ASSISTANT, content=[TextBlock("Committed as `abc1234`. Not pushed.\n\nMore.")])
    assert turn_recaps([user_message("go"), call, results]) == {}  # open: no recap under the call
    assert turn_recaps([user_message("go"), call, results, answer]) == {
        3: ["asked: go", "1 tool call", "Committed as `abc1234`. Not pushed."]
    }
    assert recap_lines([user_message("go"), answer], "go") == []  # no calls: no count, and no rows at all


def test_the_question_is_the_turn_s_prompt_the_user_s_words() -> None:
    """The user, 2026-12-05: "what was the question being answered should be included". The recap's
    first row is the prompt that started the turn — the first non-empty line of it, verbatim, cut at a
    sentence past 200 characters; a `> ` quote and a slash command are kept as written."""
    from metro.recap import question_line, turn_recaps

    assert question_line("rework the recap — cut the verbose data") == "asked: rework the recap — cut the verbose data"
    assert question_line("\n\n  status  \n") == "asked: status"  # the first non-empty line, stripped
    assert question_line("/effort high") == "asked: /effort high"
    assert question_line("> a prompt quoted from elsewhere\n> second line") == "asked: > a prompt quoted from elsewhere"
    long = "First thing. " + "detail " * 50
    assert question_line(long) == "asked: First thing."  # the sentence's end, not the 1,200-char line
    assert question_line("   ") is None
    call = Message(role=Role.ASSISTANT, content=[use(1, "Read", path="a.py")])
    back = Message(role=Role.USER, content=[ToolResultBlock(tool_use_id="toolu_1", content="x", summary="x")])
    done = Message(role=Role.ASSISTANT, content=[TextBlock("It is a.py.")])
    assert turn_recaps([user_message("what is in a.py?"), call, back, done]) == {
        3: ["asked: what is in a.py?", "1 tool call", "It is a.py."]
    }


def test_a_turn_whose_only_tools_were_the_endpoint_s_has_the_summary_and_no_count() -> None:
    """Z.ai's server-side `web_search` comes back as a `RawBlock` pair in the answer (2026-12-05): not a
    `ToolUseBlock`, so there is no count — but the turn did work, and its answer is worth its line."""
    from metro.recap import recap_lines
    from metro.types import RawBlock

    answer = Message(
        role=Role.ASSISTANT,
        content=[
            RawBlock("mcp_tool_use", {"type": "mcp_tool_use", "id": "s1", "name": "webReader"}),
            RawBlock("mcp_tool_result", {"type": "mcp_tool_result", "tool_use_id": "s1"}),
            TextBlock("3.14.10 was released on October 25, 2026.\n\nThe detail."),
        ],
    )
    assert recap_lines([user_message("latest python?"), answer], "latest python?") == [
        "asked: latest python?",
        "3.14.10 was released on October 25, 2026.",
    ]
    talk = Message(role=Role.ASSISTANT, content=[TextBlock("Just talking.")])
    assert recap_lines([user_message("hi"), talk], "hi") == []  # no work of any kind: no rows, as before
