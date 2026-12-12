"""What the API is shown of an old transcript (`prune.wire_messages`): pure message arithmetic."""

from __future__ import annotations

from metro.loop import assert_pairing
from metro.prune import INPUT_OMITTED, OMITTED, turn_numbers, wire_messages
from metro.types import (
    Message,
    Role,
    StopReason,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    summary_message,
    user_message,
)


def assistant(*blocks: object, **kw: object) -> Message:
    return Message(role=Role.ASSISTANT, content=list(blocks), **kw)  # type: ignore[arg-type]


def transcript() -> list[Message]:
    """Two finished turns and a third under way. Turn 1 thought at length and read a big file; turn 2
    thought, read a small one and got a prompt injected with the results; turn 3's read is answered."""
    return [
        user_message("q1"),
        assistant(ThinkingBlock("t" * 300), TextBlock("a"), ToolUseBlock("r1", "Read", {"path": "big"})),
        user_message(blocks=[ToolResultBlock("r1", "x" * 2000)]),
        assistant(TextBlock("done")),
        user_message("q2"),
        assistant(ThinkingBlock("t2"), ToolUseBlock("r2", "Read", {"path": "small"})),
        user_message(blocks=[ToolResultBlock("r2", "y" * 100), TextBlock("The user sent this while you were working: more")]),
        assistant(TextBlock("done 2")),
        user_message("q3"),
        assistant(ThinkingBlock("t3"), ToolUseBlock("r3", "Read", {"path": "big"})),
        user_message(blocks=[ToolResultBlock("r3", "z" * 1000)]),
    ]


def test_turn_numbers_count_prompts_not_results() -> None:
    assert turn_numbers(transcript()) == [0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2]
    assert turn_numbers([]) == []
    # a results message before any prompt (a repaired tail) is before the first turn
    assert turn_numbers([user_message(blocks=[ToolResultBlock("r", "x")])]) == [-1]


def test_the_wire_keeps_the_current_turn_whole_and_trims_the_earlier_ones() -> None:
    full = transcript()
    wire = wire_messages(full)
    assert [m.role for m in wire] == [m.role for m in full] and wire[0] is full[0]  # a new list, the untouched messages themselves
    assert_pairing(wire)
    # turn 1: the thinking is gone, the big result is its head and a note; the text and the call stay
    assert wire[1].content == [TextBlock("a"), ToolUseBlock("r1", "Read", {"path": "big"})]
    stub = wire[2].tool_results()[0]
    assert stub.content == "x" * 200 + "…\n" + OMITTED.format(n=1799) and not stub.is_error
    assert wire[2].tool_results()[0].tool_use_id == "r1" and wire[1].id == full[1].id
    # turn 2 (the previous one): its thinking is left out too, its small result and the injected prompt stay
    assert wire[5].content == [ToolUseBlock("r2", "Read", {"path": "small"})]
    assert wire[6].content == full[6].content
    # turn 3: everything as it is
    assert wire[8:] == full[8:] and all(a is b for a, b in zip(wire[8:], full[8:], strict=True))
    # the transcript itself is untouched
    assert isinstance(full[1].content[0], ThinkingBlock) and full[2].tool_results()[0].content == "x" * 2000


def test_the_keep_counts_say_how_many_recent_turns_stay_whole_and_zero_keeps_all() -> None:
    full = transcript()
    wire = wire_messages(full, keep_thinking_turns=2)
    assert isinstance(wire[5].content[0], ThinkingBlock) and wire[1].content[0] == TextBlock("a")
    wire = wire_messages(full, keep_results_turns=3)
    assert wire[2].tool_results()[0].content == "x" * 2000 and wire[1].content[0] == TextBlock("a")
    everything = wire_messages(full, keep_thinking_turns=0, keep_results_turns=0)
    assert everything == full and [m is f for m, f in zip(everything, full, strict=True)] == [True] * len(full)


def test_a_cut_step_is_one_stand_in_pair_on_the_wire_whatever_the_keeps() -> None:
    """A response cut at max_tokens, its calls answered as cut (2026-12-05: 4,648 calls in one step, and
    the errors rode on the session's next 815 steps): the wire carries one pair — the first call's id and
    name, an empty input, a result saying how many were cut — in the current turn too and with both keeps
    off. The transcript keeps every call; a prompt riding on the results stays."""

    def cut(n: int, **extra: object) -> list[Message]:
        calls = [ToolUseBlock(f"c{i}", "Bash", {"command": "x" * 50}) for i in range(n)]
        return [
            user_message("q"),
            assistant(ThinkingBlock("half a thought"), TextBlock("Cut short."), *calls, stop_reason=StopReason.MAX_TOKENS),
            user_message(
                blocks=[ToolResultBlock(f"c{i}", "tool input truncated at max_tokens; re-issue with smaller args", True) for i in range(n)]
                + list(extra.get("blocks", []))  # type: ignore[arg-type]
            ),
            assistant(TextBlock("re-issued")),
        ]

    full = cut(40)
    wire = wire_messages(full)
    assert_pairing(wire)
    assert wire[1].content == [ThinkingBlock("half a thought"), TextBlock("Cut short."), ToolUseBlock("c0", "Bash", {})]
    (r,) = wire[2].tool_results()
    assert r.tool_use_id == "c0" and r.is_error and r.content == "[40 tool calls cut at max_tokens — none ran; re-issue with smaller args]"
    assert wire_messages(full, keep_thinking_turns=0, keep_results_turns=0)[1:3] == wire[1:3]
    assert len(full[1].tool_uses()) == 40 and len(full[2].tool_results()) == 40  # the transcript's own
    (one,) = wire_messages(cut(1))[2].tool_results()
    assert one.content == "[1 tool call cut at max_tokens — none ran; re-issue with smaller args]"
    prompt = TextBlock("The user sent this while you were working: more")
    assert wire_messages(cut(2, blocks=[prompt]))[2].content == [
        ToolResultBlock("c0", "[2 tool calls cut at max_tokens — none ran; re-issue with smaller args]", True),
        prompt,
    ]


def test_a_runaway_input_step_is_the_same_stand_in_pair() -> None:
    """The guard's cut of a runaway input (`AgentLoop._guard_input`, 2026-12-11) is a cut step on the wire too:
    one pair, its note saying what cut it."""
    from metro.loop import RUNAWAY_INPUT_NOTE

    msgs = [
        user_message("q"),
        assistant(ToolUseBlock("c0", "Update", {"_raw": " " * 1000}), stop_reason=StopReason.DEGENERATE),
        user_message(blocks=[ToolResultBlock("c0", RUNAWAY_INPUT_NOTE, True)]),
    ]
    wire = wire_messages(msgs)
    assert wire[1].content == [ToolUseBlock("c0", "Update", {})]
    (r,) = wire[2].tool_results()
    assert r.content == "[1 tool call cut — its input ran away into whitespace; none ran; re-issue the call]"
    assert wire_messages(msgs, keep_thinking_turns=0, keep_results_turns=0)[1:3] == wire[1:3]
    assert msgs[1].tool_uses()[0].input == {"_raw": " " * 1000}  # the transcript's own
    # a step that stopped ordinarily keeps its calls, cut-sized or not
    plain = transcript()
    assert wire_messages(plain)[1].tool_uses() == plain[1].tool_uses()


def test_a_stub_keeps_whole_head_lines_and_never_empties_a_message() -> None:
    text = "line one\nline two\nline three\n" + "x" * 1000
    m = wire_messages(
        [
            user_message("q"),
            assistant(ToolUseBlock("r", "Bash", {"command": "ls"})),
            user_message(blocks=[ToolResultBlock("r", text)]),
            user_message("next"),
        ],
        keep_results_turns=1,  # two turns only: the current one keeps its results, the earlier one not
    )[2]
    stub = m.tool_results()[0].content
    # whole head lines only, at most PRUNE_HEAD_LINES of them (a long one is cut at PRUNE_HEAD_CHARS:
    # the first test's 200 x's); the note counts exactly what is gone
    head = stub[: stub.rindex("\n… [")]
    assert head == "line one\nline two\nline three"
    assert stub.endswith(OMITTED.format(n=len(text) - len(head)))
    # a message of thinking alone in an old turn goes as it was: empty content is not a shape the API takes
    old = wire_messages([user_message("q"), assistant(ThinkingBlock("only")), user_message("next")])[1]
    assert old.content == [ThinkingBlock("only")]


def test_an_error_result_is_stubbed_like_any_other_and_the_frontends_fields_are_dropped() -> None:
    """A failed command's output is old like any other; the stub carries none of the record's fields."""
    big = ToolResultBlock("r", "e" * 900, is_error=True, summary="s", diff="@@ -1 +1 @@", truncated=True)
    wire = wire_messages(
        [user_message("q"), assistant(ToolUseBlock("r", "Bash", {})), user_message(blocks=[big]), user_message("next")],
        keep_results_turns=1,
    )
    stub = wire[2].tool_results()[0]
    assert stub.is_error and stub.content == "e" * 200 + "…\n" + OMITTED.format(n=699)  # the cut line's … is kept, and counted
    assert stub.summary == stub.diff == "" and not stub.truncated
    assert (big.summary, big.diff, big.truncated) == ("s", "@@ -1 +1 @@", True)  # the transcript's block untouched


def test_a_summary_and_a_stop_hook_continuation_start_turns_like_a_prompt() -> None:
    """A compaction summary and a Stop hook's continuation are user messages without results: each
    starts a turn on the wire, as `is_prompt` draws the renderers' — and the summary itself carries
    nothing to prune."""
    messages = [
        *transcript()[:4],
        summary_message("earlier"),
        user_message("A Stop hook blocked the end of the turn — continue: more"),
        assistant(ThinkingBlock("t4"), ToolUseBlock("r4", "Read", {})),
        user_message(blocks=[ToolResultBlock("r4", "z" * 900)]),
    ]
    assert turn_numbers(messages)[4:] == [1, 2, 2, 2]
    wire = wire_messages(messages)
    assert not any(isinstance(b, ThinkingBlock) for b in wire[1].content)  # turn 0's thinking is gone
    assert wire[2].tool_results()[0].content.endswith(OMITTED.format(n=1799))
    assert isinstance(wire[6].content[0], ThinkingBlock) and wire[7].tool_results()[0].content == "z" * 900


def test_an_old_call_keeps_the_head_of_a_big_input() -> None:
    """An old turn's call inputs are the largest thing the wire carries (2026-12-12: 28 % of what five sessions
    re-sent — a `Write`'s or an `Update`'s body on every later request until compaction): from before the
    previous turn, an input over INPUT_MIN_CHARS keeps the head of each of its strings and a note, through
    the lists and dicts it nests; the short fields, the id, the name and the pairing stay."""
    body = "w" * 5000
    edits = [{"old_string": "o" * 3000, "new_string": "n" * 3000}, {"old_string": "small", "new_string": "tiny"}]
    full = [
        user_message("q1"),
        assistant(ToolUseBlock("w1", "Write", {"path": "a.md", "content": body})),
        user_message(blocks=[ToolResultBlock("w1", "wrote")]),
        assistant(TextBlock("done")),
        user_message("q2"),
        assistant(ToolUseBlock("u2", "Update", {"path": "a.md", "edits": edits})),
        user_message(blocks=[ToolResultBlock("u2", "updated")]),
        assistant(TextBlock("done 2")),
        user_message("q3"),
        assistant(ToolUseBlock("r3", "Read", {"path": "a.md", "offset": 1, "limit": 20})),
        user_message(blocks=[ToolResultBlock("r3", "text")]),
    ]
    wire = wire_messages(full)
    assert_pairing(wire)
    old = wire[1].tool_uses()[0]
    assert (old.id, old.name) == ("w1", "Write")
    assert old.input == {"path": "a.md", "content": "w" * 200 + INPUT_OMITTED.format(n=4800)}
    # the previous turn's and the current one's stay whole, and the transcript is untouched
    assert wire[5].tool_uses()[0] is full[5].tool_uses()[0] and wire[8:] == full[8:]
    assert full[1].tool_uses()[0].input == {"path": "a.md", "content": body}
    # one turn kept: the previous turn's input goes too, each nested string to its own head
    (cut,) = wire_messages(full, keep_input_turns=1)[5].tool_uses()
    head = INPUT_OMITTED.format(n=2800)
    assert cut.input == {
        "path": "a.md",
        "edits": [{"old_string": "o" * 200 + head, "new_string": "n" * 200 + head}, edits[1]],
    }
    # 0 sends every input whole, the other keeps as they are; an input under the floor is never touched
    whole = wire_messages(full, keep_input_turns=0)
    assert [m is f for m, f in zip(whole, full, strict=True)] == [True] * len(full)
    small = [
        user_message("q"),
        assistant(ToolUseBlock("s", "Write", {"content": "w" * 1500})),
        user_message(blocks=[ToolResultBlock("s", "wrote")]),
        user_message("next"),
    ]
    assert wire_messages(small, keep_input_turns=1)[1].tool_uses()[0] is small[1].tool_uses()[0]


def test_the_last_assistant_message_s_thinking_alone_is_a_setting_off_by_default() -> None:
    """`thinking_last_step`: a kept turn sends the last assistant message's thinking alone — the API asks for no
    more (doctor, 2026-12-12) and it is 9 % of what a session re-sent. Off by default, the user's choice: a block
    removed from a message already sent breaks the cache prefix there, and each step then re-sends one message
    uncached — a loss at Z.ai's prices."""
    steps = [
        user_message("q"),
        assistant(ThinkingBlock("t1"), TextBlock("one"), ToolUseBlock("a", "Read", {"path": "a"})),
        user_message(blocks=[ToolResultBlock("a", "a")]),
        assistant(ThinkingBlock("t2"), ToolUseBlock("b", "Read", {"path": "b"})),
        user_message(blocks=[ToolResultBlock("b", "b")]),
    ]
    default = wire_messages(steps)  # the turn's whole thinking stays
    assert [m is s for m, s in zip(default, steps, strict=True)] == [True] * len(steps)
    wire = wire_messages(steps, thinking_last_step=True)
    assert [m.role for m in wire] == [m.role for m in steps]
    assert wire[1].content == [TextBlock("one"), ToolUseBlock("a", "Read", {"path": "a"})]
    assert wire[3] is steps[3]  # the last step's message goes as it is
    assert steps[1].content[0] == ThinkingBlock("t1")  # the transcript is untouched
    ended = [*steps, assistant(ThinkingBlock("t3"), TextBlock("done")), user_message("next")]
    left_out = wire_messages(ended, thinking_last_step=True)
    assert left_out[1].content[0] == TextBlock("one") and left_out[5].content == [TextBlock("done")]  # a prompt start: gone
    kept = wire_messages(ended, keep_thinking_turns=2, thinking_last_step=True)
    assert kept[5] is ended[5] and kept[1].content[0] == TextBlock("one")  # two turns kept: each turn's last step's stays
