"""Block/message/usage round trips and the serialization used for transcripts and the wire."""

from __future__ import annotations

from metro.types import (
    Block,
    Message,
    Prices,
    RawBlock,
    Role,
    StopReason,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    Usage,
    block_from_dict,
    block_to_dict,
    preview_of,
)


def test_block_round_trip() -> None:
    blocks: list[Block] = [
        TextBlock("hi"),
        ThinkingBlock("hmm", signature="sig"),
        ToolUseBlock("t1", "echo", {"text": "x"}),
        ToolResultBlock("t1", "ok"),
        ToolResultBlock("t1", "bad", is_error=True),
        RawBlock("redacted_thinking", {"type": "redacted_thinking", "data": "abc"}),
    ]
    for b in blocks:
        assert block_from_dict(block_to_dict(b)) == b


def test_tool_result_is_error_only_when_true() -> None:
    assert "is_error" not in block_to_dict(ToolResultBlock("t", "ok"))
    assert block_to_dict(ToolResultBlock("t", "bad", True))["is_error"] is True


def test_partial_tool_input_is_wrapped() -> None:
    b = block_from_dict({"type": "tool_use", "id": "1", "name": "echo", "input": "not-a-dict"})
    assert isinstance(b, ToolUseBlock) and b.input == {"_raw": "not-a-dict"}


def test_a_cut_inputs_raw_is_bounded_new_and_old() -> None:
    """A partial input is kept under `_raw`, to its head and tail; a record written before the bound is read
    back bounded too — the one real one is 32.5M chars of whitespace (2026-12-11)."""
    from metro.types import RAW_KEEP, cut_input

    assert cut_input('{"a": 1}') == {"a": 1}
    assert cut_input('{"a": "x' + " " * 1000) == {"_raw": '{"a": "x' + " " * 1000}  # under the bound: whole
    raw = cut_input("y" * (2 * RAW_KEEP + 500))["_raw"]
    assert raw.startswith("y" * RAW_KEEP) and "[500 chars omitted …]" in raw and len(raw) < 2 * RAW_KEEP + 60
    again = block_from_dict(block_to_dict(ToolUseBlock("c", "Update", {"_raw": raw})))
    assert again.input == {"_raw": raw}  # its own fixed point: the record's read-back bounds nothing again
    old = block_from_dict({"type": "tool_use", "id": "1", "name": "Update", "input": {"_raw": " " * 32_478_584}})
    assert len(old.input["_raw"]) < 2 * RAW_KEEP + 60 and old.input["_raw"].endswith(" " * RAW_KEEP)


def test_message_round_trip_and_helpers() -> None:
    m = Message(
        role=Role.ASSISTANT,
        content=[TextBlock("a"), ToolUseBlock("t", "echo", {}), TextBlock("b")],
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=3, output_tokens=2),
        api_turn=4,
    )
    m2 = Message.from_dict(m.to_dict())
    assert m2 == m
    assert m.text == "ab"
    assert [u.id for u in m.tool_uses()] == ["t"]
    assert m.api_turn == 4


def test_usage_total_add_cost() -> None:
    u = Usage(input_tokens=10, output_tokens=5, cache_read_input_tokens=20, cache_creation_input_tokens=2)
    assert u.total_input == 32
    assert (u + u).total_input == 64
    assert Usage.from_dict(None) == Usage()
    assert u.cost_usd(Prices(input=2.0, output=8.0, cache_read=0.2)) == (10 * 2 + 5 * 8 + 20 * 0.2) / 1e6


def test_stop_reason_parse() -> None:
    assert StopReason.parse("tool_use") is StopReason.TOOL_USE
    assert StopReason.parse(None) is StopReason.UNKNOWN
    assert StopReason.parse("weird") is StopReason.UNKNOWN


def test_preview_of_bash_and_path_tools() -> None:
    assert preview_of("Bash", {"command": "ls  -la"}) == "ls -la"
    assert preview_of("Write", {"path": "a.txt", "content": "x" * 50}) == "a.txt"
    assert len(preview_of("Bash", {"command": "x" * 500})) <= 200
