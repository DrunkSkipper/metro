"""The Question tool's contract with the loop: asked first, one at a time, the answer is the result."""

from __future__ import annotations

from pathlib import Path

from conftest import Call, Calls, FakeProvider, FakeTool, Say, collect, make_loop
from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.tools import ToolContext, read_only_call
from metro.tools.question import INVALID, Question
from metro.types import (
    DISMISSED,
    NOT_ANSWERED,
    Message,
    QuestionRequest,
    Role,
    ToolResultBlock,
    ToolUseBlock,
    preview_of,
    user_message,
)

SPEC = {
    "question": "Which design?",
    "options": [
        {"label": "Unbounded", "description": "waits for the user"},
        {"label": "Bounded", "description": "300 s, then the default"},
    ],
    "default": "Unbounded",
}


def answers(loop) -> list[ToolResultBlock]:
    """The turn's tool results in order, as the model got them."""
    return [b for m in loop.messages for b in m.content if isinstance(b, ToolResultBlock)]


def test_the_box_keeps_the_sentence_whole_wraps_each_option_and_pages_them() -> None:
    """`question_box`: the sentence wraps and is never cut; an option is its label on a line of its own and its
    description under it — a long one carried on over more lines, never cut (the user, 2026-12-08: "long lines in
    question mode can't be read, variants should be able to span multiple lines, explanation of the options should
    be present"); the options page by rows under the sentence, `…` where they are cut, the picked one always on its
    page; `0 · Type something` is always the last row; `●` on the default, the picked option's rows in reverse
    video, a description dim; every row of one width."""
    from metro.types import QuestionOption, QuestionSpec
    from metro.widgets import QUESTION_ROWS, question_box

    spec = QuestionSpec(
        "Which " + "very long question " * 12 + "?", [QuestionOption(f"option {n}", f"what {n} does") for n in range(1, 21)], "option 3"
    )
    frags = question_box(spec, 2, 0, "dim-style", width=64)
    lines = fragment_list_to_text(frags).split("\n")
    rows = [r.strip(" │") for r in lines]
    assert len({len(r) for r in lines}) == 1 and len(lines[0]) <= 64  # one width, as wide as its widest row
    first = rows.index("1 · option 1")
    assert first > 3 and " ".join(rows[1:first]) == spec.question  # the sentence, whole, over three rows or more
    assert (rows[first + 1], rows[first + 4], rows[first + 5]) == ("what 1 does", "● 3 · option 3", "what 3 does")
    assert rows[first + QUESTION_ROWS - 2] == "…" and rows[first + QUESTION_ROWS - 1] == "0 · Type something"  # five options, two rows each
    assert "enter choose" in rows[-1]
    assert [t for s, t in frags if s == "reverse"] == ["● 3 · option 3", "      what 3 does"]  # the pick is the default: both its rows
    assert "      what 1 does" in [t for s, t in frags if s == "dim-style"]  # a description, dim
    # the pick on the eighth from a page that starts at the first: the page moves to hold it — five options a page — `…` above and below
    rows = [r.strip(" │") for r in fragment_list_to_text(question_box(spec, 7, 0, "", width=64)).split("\n")]
    assert rows[rows.index("…") + 1] == "4 · option 4" and rows[rows.index("…") + 11 : rows.index("…") + 13] == ["…", "0 · Type something"]
    # the pick on the sixteenth, the page asked to start there
    rows = [r.strip(" │") for r in fragment_list_to_text(question_box(spec, 15, 15, "", width=64)).split("\n")]
    assert rows[rows.index("…") + 1] == "16 · option 16" and rows[-2] == "0 · Type something"
    # a long label and a long explanation are carried on over lines, not cut: every character still there
    long = QuestionSpec("Which?", [QuestionOption("x" * 200, "word " * 12), QuestionOption("short", "fits")])
    text = fragment_list_to_text(question_box(long, 0, 0, "", width=40))
    assert len({len(r) for r in text.split("\n")}) == 1 and "".join(text.split()).count("x") == 200 and "x" * 29 + "…" not in text

    # the context above the sentence, dim, in the same box — a blank row between; its room is what the sentence and the
    # options leave, never less than half the sentence's (2026-12-20 — until then half was the most): the options still show
    with_context = QuestionSpec("Which?", [QuestionOption("a", ""), QuestionOption("b", "")], "", "Why: " + "fact " * 60)
    rows = [r.strip(" │") for r in fragment_list_to_text(question_box(with_context, 0, 0, "dim-style", width=64)).split("\n")]
    first_opt = rows.index("1 · a")
    whole = fragment_list_to_text(question_box(with_context, 0, 0, "dim-style", width=64))
    assert rows[1].startswith("Why: fact") and whole.split().count("fact") == 60  # the context first, whole over its rows
    assert rows[rows.index("Which?") - 1] == "" and rows[first_opt - 1] == "Which?"  # a blank row, then the sentence, then the options
    assert "0 · Type something" in rows and "more lines" not in whole  # under the cap: nothing cut
    huge = QuestionSpec("Which?", [QuestionOption("a", ""), QuestionOption("b", "")], "", "fact " * 400)
    text = fragment_list_to_text(question_box(huge, 0, 0, "dim-style", width=64))
    assert text.count("more lines)") == 1 and "0 · Type something" in text  # over half the room: cut once, the options still shown
    # a plan is a long context with two options (2026-12-20): it gets what they leave — the cap less the sentence, the
    # options and the frame's own rows — and reads further than half; with options enough to fill the page, half stands
    plan = "\n".join(f"- step {n}" for n in range(60))
    two = QuestionSpec("Which?", [QuestionOption("a", ""), QuestionOption("b", "")], "", plan)
    drawn = fragment_list_to_text(question_box(two, 0, 0, "", width=64, height=40))
    assert sum("step" in row for row in drawn.split("\n")) == 21 and "… (39 more lines)" in drawn  # cap 28: 28 - 1 - 2 - 4
    twelve = QuestionSpec("Which?", [QuestionOption(f"o{n}", "") for n in range(12)], "", plan)
    drawn = fragment_list_to_text(question_box(twelve, 0, 0, "", width=64, height=40))
    assert sum("step" in row for row in drawn.split("\n")) == 14  # cap // 2: the options need the page
    # the context, the sentence and the labels in the theme's text colour, the sentence bold — as the REPL's own
    # text (the user, 2026-12-12: white, not grey); a description stays dim
    styled = question_box(spec, 0, 0, "dim-style", width=64, fg="fg-style")
    labels = [t for s, t in styled if s == "fg-style"]
    sentence = [t for s, t in styled if s == "bold fg-style"]
    assert len(sentence) >= 3 and sentence[0].startswith("Which") and "  2 · option 2" in labels and labels[-1] == "0 · Type something"
    styled = question_box(with_context, 0, 0, "dim-style", width=64, fg="fg-style")
    # the context is the model's markdown: its plain words carry no style of their own — the box's text colour shows through
    assert [t for s, t in styled if t.startswith("Why: fact")] and not any(s for s, t in styled if t.startswith("Why: fact"))


def test_the_question_box_renders_its_context_as_markdown() -> None:
    """The user, 2026-12-18: "text inside question box is not markdown rendered - raw symblos". The context is
    the model's text as the transcript draws it: bold, inline code on its ground, a list's markers — never `**`
    or a backtick on show; its blank rows left out (every row of the box counts), the one before the sentence
    kept; the whole box one width, never past the one it was given."""
    from metro.theme import MONOKAI
    from metro.types import QuestionOption, QuestionSpec
    from metro.widgets import question_box

    spec = QuestionSpec("Which?", [QuestionOption("a", ""), QuestionOption("b", "")], "", "**Bold lead.** And `code`.\n\n1. one\n2. two")
    box = question_box(spec, 0, 0, "dim-style", width=64, fg="fg-style", color="truecolor", theme=MONOKAI)
    text = fragment_list_to_text(box)
    assert "**" not in text and "`" not in text
    flat = [(s, t) for s, t, *_ in box]
    assert ("bold", "Bold lead.") in flat  # strong: bold, no colour of its own
    assert (f"{MONOKAI.code} bg:{MONOKAI.prompt_bg}", "code") in flat  # inline code: the scheme's blue on the prompt's ground
    assert ("bold fg-style", "Which?") in flat and ("fg-style", "0 · Type something") in flat  # the rest as before
    rows = [r.strip(" │") for r in text.split("\n")]
    assert rows[1 : rows.index("Which?")] == [
        "Bold lead. And code.",
        "1 one",
        "2 two",
        "",
    ]  # no blank row inside the context, one before the sentence
    lines = text.split("\n")
    assert len({len(r) for r in lines}) == 1 and len(lines[0]) <= 64


def test_the_transcript_lists_what_was_offered_under_the_call_and_the_result_under_it() -> None:
    from metro.transcript import render_transcript_lines

    msgs = [Message(Role.ASSISTANT, [ToolUseBlock("t1", "Question", SPEC)]), user_message(blocks=[ToolResultBlock("t1", "Bounded")])]
    rows = [fragment_list_to_text(r) for r in render_transcript_lines(msgs)]
    call = rows.index("● Question (Which design?)")
    assert rows[call + 1 : call + 4] == [
        "    ● 1 · Unbounded — waits for the user",
        "      2 · Bounded — 300 s, then the default",
        "⎿ Bounded",
    ]


async def test_a_question_is_asked_before_the_step_s_other_tools_start(tmp_path: Path) -> None:
    slow = FakeTool("slow", is_read_only=True)
    script = [Calls(("Question", SPEC), ("slow", {"text": "x"})), Say("done")]
    loop = make_loop(FakeProvider(script), tmp_path, tools=[Question(), slow])
    asked: list[QuestionRequest] = []
    async for ev in loop.run_turn("go"):
        if isinstance(ev, QuestionRequest):
            assert slow.calls == []  # asked first: the sibling has not started
            asked.append(ev)
            ev.future.set_result("Bounded")
    assert len(asked) == 1 and asked[0].spec.question == "Which design?" and asked[0].spec.default == "Unbounded"
    assert [b.content for b in answers(loop)] == ["Bounded", "ok"]  # model order: the answer is the call's result
    assert slow.calls == [{"text": "x"}]


async def test_two_questions_are_asked_one_at_a_time_in_model_order(tmp_path: Path) -> None:
    script = [Calls(("Question", SPEC), ("Question", {**SPEC, "question": "And the timeout?"})), Say("done")]
    loop = make_loop(FakeProvider(script), tmp_path, tools=[Question()])
    pending: list[QuestionRequest] = []
    asked = 0
    async for ev in loop.run_turn("go"):
        if isinstance(ev, QuestionRequest):
            assert not pending, "the second came before the first was answered"
            pending.append(ev)
            asked += 1
            ev.future.set_result(f"answer {asked}")
            pending.clear()
    assert [b.content for b in answers(loop)] == ["answer 1", "answer 2"]


async def test_a_typed_answer_that_is_no_option_is_the_result_verbatim(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Call("Question", SPEC), Say("done")]), tmp_path, tools=[Question()])
    await collect(loop, "go", reply="unbounded, but say so in the footer")
    (block,) = answers(loop)
    assert block.content == "unbounded, but say so in the footer" and not block.is_error


async def test_nobody_could_ask_takes_the_default_and_says_so(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Call("Question", SPEC), Say("done")]), tmp_path, tools=[Question()])
    await collect(loop, "go", reply="")
    (block,) = answers(loop)
    assert block.content.startswith("Unbounded") and "the default" in block.content and not block.is_error


async def test_nobody_could_ask_and_no_default_is_an_error(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Call("Question", {**SPEC, "default": None}), Say("done")]), tmp_path, tools=[Question()])
    await collect(loop, "go")
    (block,) = answers(loop)
    assert block.is_error and block.content == NOT_ANSWERED


async def test_a_dismissed_question_is_an_error(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Call("Question", SPEC), Say("done")]), tmp_path, tools=[Question()])
    await collect(loop, "go", reply=None)
    (block,) = answers(loop)
    assert block.is_error and block.content == DISMISSED


async def test_arguments_that_make_no_question_are_not_asked_and_say_why(tmp_path: Path) -> None:
    loop = make_loop(FakeProvider([Call("Question", {**SPEC, "options": SPEC["options"][:1]}), Say("done")]), tmp_path, tools=[Question()])
    events = await collect(loop, "go")
    assert not [e for e in events if isinstance(e, QuestionRequest)]
    (block,) = answers(loop)
    assert block.is_error and block.content == INVALID


async def test_the_tool_run_outside_the_loop_takes_the_default(tmp_path: Path) -> None:
    out = await Question().run(SPEC, ToolContext(root=tmp_path))
    assert out.content.startswith("Unbounded") and not out.is_error
    bad = await Question().run({"question": "q"}, ToolContext(root=tmp_path))
    assert bad.is_error and bad.content == INVALID


def test_a_question_is_read_only_and_previews_as_its_sentence() -> None:
    assert read_only_call(Question(), SPEC)
    assert preview_of("Question", SPEC) == "Which design?"


async def test_a_sub_agent_is_not_offered_the_tool(tmp_path: Path) -> None:
    from test_agent import OUTER, ByPrompt, _runtime

    script = [Call("Agent", {"description": "ask", "prompt": "try asking"}), Say("done")]
    fake = ByPrompt(script, {"try asking": Say("nothing to ask with")})
    rt = _runtime(tmp_path, fake)
    assert "Question" in rt.loop.tools.names()
    await collect(rt.loop, OUTER)
    offered = [t.name for t in fake.inner_requests[0]["tools"]]
    assert "Question" not in offered and "Read" in offered
