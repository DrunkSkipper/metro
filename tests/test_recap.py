"""The turn's recap (`metro.recap`): the question asked, a count of the tool calls, then the summary —
the fast model's line since 2026-12-06 (the user's "2"), the answer's own opening before it and
beneath it. No tool names, no commands, no checks (the user, 2026-12-05)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from metro.types import Message, Role, StopReason, TextBlock, ToolResultBlock, ToolUseBlock, user_message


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


# -- the summary row: the fast model's line (the user's choice, 2026-12-06: "2") -------------------------


class Completer:
    """A provider's `complete`: scripted answers, a record of what it was asked."""

    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.asked: list[dict] = []

    async def complete(self, *, model: str, system: str, messages: list[Message], max_tokens: int) -> Message:
        self.asked.append({"model": model, "system": system, "messages": messages, "max_tokens": max_tokens})
        first = self.answers.pop(0) if self.answers else ""
        if isinstance(first, Exception):
            raise first
        return Message(role=Role.ASSISTANT, content=[TextBlock(first)], stop_reason=StopReason.END_TURN)


def test_the_line_is_asked_for_in_the_recap_s_own_words_and_cleaned() -> None:
    """The fast model, the recap's prompt, the turn's prompt and answer as the request; the answer's
    markdown gone, one row."""
    from metro.prompts import RECAP_PROMPT
    from metro.recap import clean_line, summarise

    provider = Completer("## **Git tool shipped**\n\nShipped. Not pushed.")
    line = asyncio.run(summarise(provider, "fast-model", "do the git tool", "long answer…"))
    assert line == "Git tool shipped"
    (asked,) = provider.asked
    assert asked["model"] == "fast-model" and asked["system"] == RECAP_PROMPT.strip() and asked["max_tokens"] == 120
    assert "do the git tool" in asked["messages"][0].text and "long answer…" in asked["messages"][0].text
    assert clean_line("- `Push` **asks** always.") == "Push asks always."


def test_a_dash_a_failure_or_a_hang_leaves_no_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model's `-` (nothing to recap), a provider error, a hang past `RECAP_TIMEOUT_S`: all an empty
    line — nothing is recorded, the recap row falls back to the answer's own opening, and nothing here
    is ever a turn's error. Until 2026-12-06 the dash was written as the summary, and a resumed
    session's recap had no third row. The hang waits its timeout for real: 0.3 s here, not the 8 s of
    `RECAP_TIMEOUT_S` (the suite's second-longest test for one assertion, 2026-12-07)."""
    from metro import recap
    from metro.provider import ProviderError
    from metro.recap import summarise

    assert asyncio.run(summarise(Completer("-"), "m", "q", "a")) == ""
    assert asyncio.run(summarise(Completer(ProviderError("down")), "m", "q", "a")) == ""

    class Hang(Completer):
        async def complete(self, **kw: object) -> Message:
            await asyncio.sleep(60)
            raise AssertionError

    monkeypatch.setattr(recap, "RECAP_TIMEOUT_S", 0.3)
    t0 = time.monotonic()
    assert asyncio.run(summarise(Hang(), "m", "q", "a")) == ""
    assert 0.3 <= time.monotonic() - t0 < 0.3 + 5  # it was the timeout that ended it


def test_the_kind_rides_the_reply_s_second_line() -> None:
    """What the prompt asked to be is the recap reply's second line — one request for both (2026-12-08: a
    second request a turn would put a third call on an endpoint that tolerates two): `(kind, size)` from the
    JSON, each in its vocabulary, the size `medium` when missing; nothing from a reply without it, and a dash
    still carries its kind. Where the prompt came from is read off its mark."""
    from metro.recap import origin_of, parse_kind, summarise_turn

    summary = asyncio.run(
        summarise_turn(
            Completer('Bullet green.\n{"kind": "change", "size": "small"}'), "m", "[from telegram] make the bullet green", "done"
        )
    )
    assert (summary.line, summary.kind, summary.size) == ("Bullet green.", "change", "small")
    dash = asyncio.run(summarise_turn(Completer('-\n{"kind": "chat", "size": "enormous"}'), "m", "hi", "hello"))
    assert (dash.line, dash.kind, dash.size) == ("", "chat", "medium")
    plain = asyncio.run(summarise_turn(Completer("Just a line."), "m", "q", "a"))
    assert (plain.line, plain.kind, plain.size) == ("Just a line.", "", "")
    assert parse_kind("no kind here") is None and parse_kind('{"kind": "refactor"}') is None
    assert (origin_of("[from telegram] go"), origin_of("go"), origin_of("  [from telegram] go")) == ("telegram", "terminal", "telegram")


def test_the_recap_reads_the_kept_line_and_falls_back_to_the_opening() -> None:
    """`Message.recap` is the row when the answer carries one; an answer without one (recorded before the
    feature, or a summary that never landed) shows its own opening, as before. A kept dash is an old
    record's way of saying nothing: no row. A long line is cut at a sentence's end."""
    from metro.recap import recap_lines

    answer = Message(Role.ASSISTANT, [TextBlock("Opening paragraph.\n\nMore.")])
    msgs = [user_message("q"), *turn((use(1, "Bash", command="ls"), "a b", False)), answer]  # a turn that worked: it has rows
    assert recap_lines(msgs, "q") == ["asked: q", "1 tool call", "Opening paragraph."]
    answer.recap = "The result, in one line."
    assert recap_lines(msgs, "q") == ["asked: q", "1 tool call", "The result, in one line."]
    answer.recap = "-"
    assert recap_lines(msgs, "q") == ["asked: q", "1 tool call"]
    answer.recap = "word " * 80 + "The end."
    (row,) = recap_lines(msgs, "q")[2:]
    assert len(row) <= 201 and row.endswith("…")  # no sentence's end within the budget: a word, an ellipsis


def test_a_telegram_prompt_s_mark_is_not_in_the_asked_row() -> None:
    """`[from telegram]` is the model's (`prompts.TELEGRAM_MARK`), never the recap's (2026-12-06)."""
    from metro.recap import recap_lines

    worked = turn((use(1, "Read", path="a.py"), "x", False))
    assert recap_lines([user_message("q"), *worked], "[from telegram] Go") == ["asked: Go", "1 tool call"]


def test_the_line_survives_the_record_and_comes_back_on_a_replay(tmp_path: Path) -> None:
    """`recap` is a new record type, keyed by its answer's id: written once at the turn's end, read back by
    `replay` onto that message — a resumed session's recap is the line, not the opening."""
    from metro.recap import turn_recaps
    from metro.session import SessionStore, dump, read_records, replay

    store = SessionStore.create(cwd=tmp_path, model="m", provider="fake", system_prompt="s")
    answer = Message(Role.ASSISTANT, [TextBlock("the answer")])
    call, results = turn((use(1, "Bash", command="make"), "ok", False))  # a turn that worked: it has rows
    store.append_message(user_message("q"))
    store.append_message(call)
    store.append_message(results)
    store.append_message(answer)
    store.append("recap", message_id=answer.id, recap="What was done, and what is open.")
    store.close()
    records = read_records(store.path)
    replayed = replay(records)
    (back,) = [m for m in replayed if m.role is Role.ASSISTANT and not m.tool_uses()]
    assert back.recap == "What was done, and what is open."
    assert turn_recaps(replayed)[3] == ["asked: q", "1 tool call", "What was done, and what is open."]
    assert "--- recap: What was done, and what is open." in dump(records)


def test_an_edit_no_passed_check_followed_is_one_warning_row_and_a_checked_one_is_silence() -> None:
    """N3 of the gap list (2026-12-18): 80 of 159 recorded code-editing turns ended with the last edit
    unchecked, and nothing said so. One `⚠` row closes such a turn's ledger — never a `✓` for a checked one
    (the user, 2026-12-05: no checks in the ledger) — and nothing at all where the project names no check.
    Read off the transcript, so a resumed session says it as a live one does."""
    from metro.recap import UNCHECKED, recap_lines, turn_recaps, unchecked_edit

    edit = turn((use(1, "Update", path="a.py"), "Updated a.py", False))
    created = turn((use(1, "Write", path="new.py"), "Created new.py", False))  # no hunks: still an edit
    refused = turn((use(1, "Update", path="a.py"), "has not been read in this session", True))
    read = turn((use(1, "Read", path="a.py"), "contents", False))
    passed = turn((use(2, "Bash", command="make check"), "ok", False))
    failed = turn((use(2, "Bash", command="make check"), "[exit 1]", True))
    check = "make check"
    assert unchecked_edit([*edit, *passed], check) is False  # the check came after the edit…
    assert unchecked_edit([*passed, *edit], check) is True  # …and an edit after it opens it again
    assert unchecked_edit([*edit, *failed], check) is True  # a failed check checks nothing
    assert unchecked_edit([*created], check) is True
    assert unchecked_edit([*refused], check) is False and unchecked_edit([*read], check) is False
    assert unchecked_edit([*edit], None) is False and unchecked_edit([*edit], "") is False  # no check named: nothing claimed
    # prose is no code edit (2026-12-19: every docs-only turn after a green check raised the row)
    doc = turn((use(1, "Update", path="README.md"), "Updated README.md", False))
    assert unchecked_edit([*passed, *doc], check) is False  # the check still stands: nothing it runs was changed
    assert unchecked_edit([*doc, *passed, *doc], check) is False
    assert unchecked_edit([*doc, *passed, *edit], check) is True  # a code edit after it, as ever
    assert unchecked_edit([*doc], check) is False  # a docs-only turn claims nothing
    answer = Message(Role.ASSISTANT, [TextBlock("done")])
    assert recap_lines([user_message("fix it"), *edit, answer], "fix it", check=check) == [
        "asked: fix it",
        "1 tool call",
        "done",
        UNCHECKED,
    ]
    assert recap_lines([user_message("fix it"), *edit, answer], "fix it") == ["asked: fix it", "1 tool call", "done"]
    checked = [user_message("fix it"), *edit, *passed, answer]
    assert recap_lines(checked, "fix it", check=check) == ["asked: fix it", "2 tool calls", "done"]
    assert turn_recaps([user_message("fix it"), *edit, answer], check=check)[3][-1] == UNCHECKED
    assert turn_recaps(checked, check=check) == {5: ["asked: fix it", "2 tool calls", "done"]}


def test_a_turn_cancelled_on_a_tool_step_carries_its_warning_alone_under_the_results() -> None:
    """The warning matters most for a turn that never answered — a Ctrl-C on a tool step: nothing will check
    it now. With no answer to carry a ledger, the row goes alone under the turn's last message, where the
    usage line is; while the turn still runs it waits for the close (`open_`), as the usage line does."""
    from metro.recap import UNCHECKED, turn_recaps

    edit = turn((use(1, "Update", path="a.py"), "Updated a.py", False))
    check = "make check"
    cut = [user_message("fix it"), *edit]  # cancelled after the result: no answer
    assert turn_recaps(cut, check=check) == {2: [UNCHECKED]} and turn_recaps(cut) == {}
    assert turn_recaps(cut, check=check, open_=True) == {}  # still running: withheld
    assert turn_recaps([*cut, user_message("and?")], check=check) == {2: [UNCHECKED]}  # the next prompt closes it
    answered = [*cut, Message(Role.ASSISTANT, [TextBlock("cut")])]
    assert turn_recaps(answered, check=check) == {3: ["asked: fix it", "1 tool call", "cut", UNCHECKED]}
    assert turn_recaps(answered, check=check, open_=True) == {
        3: ["asked: fix it", "1 tool call", "cut"]
    }  # the answer's rows stand; the warning waits


def test_a_loop_hand_over_s_asked_row_is_the_bullet() -> None:
    """`/loop`'s prompt is the harness's wording for the model (2026-12-20): the recap's row quotes the
    bullet it handed over, never that wording — as a Telegram prompt's mark is not the row's."""
    from metro.recap import question_line
    from metro.repl import LOOP_PROMPT

    assert question_line(LOOP_PROMPT.format(step="write the record")) == 'asked: loop → "write the record"'
