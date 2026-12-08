"""Images, carried (2026-12-08): an `ImageBlock` is the model's to see — `Read` of a picture file, an MCP tool's
image result, a prompt's picture — on the result, the wire and the record; the record names a file beside the
session, never the bytes; an older turn's result loses its pictures on the wire; every surface shows a line,
never the bytes. (The endpoint describes a picture in a prompt and in a tool result alike — probed that day.)"""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import Call, FakeProvider, FakeTool, Say, make_loop
from prompt_toolkit.formatted_text import fragment_list_to_text

from metro.loop import assert_pairing
from metro.mcp_client import format_content, images_of
from metro.provider.anthropic_provider import to_sdk_messages
from metro.prune import wire_messages
from metro.session import SessionStore, images_dir, read_records, replay
from metro.tools import ToolContext, ToolOutput
from metro.tools.files import ReadFile
from metro.transcript import render_transcript_lines
from metro.types import ImageBlock, Message, Role, TextBlock, ToolResultBlock, ToolUseBlock, block_from_dict, block_to_dict, user_message

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(range(60))).decode()  # not a real picture: nothing here decodes one but to count


def assistant(*blocks: object) -> Message:
    return Message(role=Role.ASSISTANT, content=list(blocks))  # type: ignore[arg-type]


def test_the_wire_takes_a_picture_as_the_endpoint_does_and_the_record_names_a_file() -> None:
    """A picture in a prompt is the endpoint's image block; in a result the content becomes a list — the text, then the
    pictures. The record never carries the bytes: a file's name and size; a replayed picture reads the file back."""
    shot = ImageBlock("image/png", PNG, file="0001.png", bytes=63)
    assert block_to_dict(shot) == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
    assert block_to_dict(shot, for_wire=False) == {"type": "image", "media_type": "image/png", "file": "0001.png", "bytes": 63}
    result = ToolResultBlock("r", "shot.png: an image", images=(shot,))
    assert block_to_dict(result)["content"] == [{"type": "text", "text": "shot.png: an image"}, block_to_dict(shot)]
    record = block_to_dict(result, for_wire=False)
    assert record["content"] == "shot.png: an image"
    assert record["images"] == [{"type": "image", "media_type": "image/png", "file": "0001.png", "bytes": 63}]
    back = block_from_dict(record)
    assert (
        isinstance(back, ToolResultBlock) and back.images == (ImageBlock("image/png", "", "0001.png", 63),) and back.images[0].load() == ""
    )
    # a result without one is the shape it always was
    assert block_to_dict(ToolResultBlock("r", "plain"))["content"] == "plain" and "images" not in block_to_dict(
        ToolResultBlock("r", "plain"), for_wire=False
    )


def test_a_picture_s_bytes_go_to_a_file_beside_the_transcript_and_replay_reads_them_back(tmp_path: Path) -> None:
    """The user's choice, 2026-12-08: not base64 in a JSONL line. Numbered on from what the directory holds; a file
    that is gone loads as nothing, never a crash."""
    store = SessionStore.create(cwd=tmp_path, model="m", provider="p", system_prompt="s", metro_root=tmp_path)
    shot = ImageBlock("image/png", PNG)
    store.append_message(user_message(blocks=[TextBlock("look"), shot]))
    store.append_message(Message(role=Role.USER, content=[ToolResultBlock("r", "a picture", images=(ImageBlock("image/jpeg", PNG),))]))
    lines = read_records(store.path)
    assert PNG not in store.path.read_text() and shot.file == "0001.png"  # the record names, never carries
    folder = images_dir(store.path)
    assert sorted(p.name for p in folder.iterdir()) == ["0001.png", "0002.jpg"] and (folder / "0001.png").read_bytes() == base64.b64decode(
        PNG
    )
    store.close()
    again = replay(lines, images=folder)
    assert again[0].content[1].load() == PNG and again[1].tool_results()[0].images[0].load() == PNG
    gone = replay(lines, images=tmp_path / "nowhere")
    assert gone[0].content[1].load() == ""  # a file gone: an empty picture
    assert to_sdk_messages(gone[:1], cache_last=False)[0]["content"][1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": ""},
    }


def test_an_older_turn_s_result_leaves_its_pictures_on_the_wire() -> None:
    """Paid for once: the turn that read a picture carries it, the next one too, and then the wire shows the text and
    a note — the transcript keeps it."""
    shot = ImageBlock("image/png", PNG)
    full = [
        user_message("q1"),
        assistant(ToolUseBlock("r1", "Read", {"path": "a.png"})),
        user_message(blocks=[ToolResultBlock("r1", "a.png: an image", images=(shot,))]),
        assistant(TextBlock("done")),
        user_message("q2"),
        assistant(ToolUseBlock("r2", "Read", {"path": "b.png"})),
        user_message(blocks=[ToolResultBlock("r2", "b.png: an image", images=(shot,))]),
        assistant(TextBlock("done 2")),
        user_message("q3"),
        assistant(TextBlock("done 3")),
    ]
    wire = wire_messages(full)
    assert_pairing(wire)
    old, last = wire[2].tool_results()[0], wire[6].tool_results()[0]
    assert old.images == () and "0 chars and 1 image from an earlier turn omitted" in old.content
    assert last.images == (shot,) and full[2].tool_results()[0].images == (shot,)


async def test_a_tool_s_picture_rides_its_result_and_a_prompt_can_carry_one(tmp_path: Path) -> None:
    """Through the loop: `ToolOutput.images` onto the result (the record's file beside the session), and a prompt
    given pictures sends them with its words."""

    class Look(FakeTool):
        def __init__(self) -> None:
            super().__init__("Look")

        async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
            return ToolOutput("a red disc", images=[ImageBlock("image/png", PNG, bytes=63)])

    loop = make_loop(FakeProvider([Call("Look", {"text": "a"}), Say("a red disc")]), tmp_path, tools=[Look()])
    events = [e async for e in loop.run_turn("what is this?", images=[ImageBlock("image/jpeg", PNG, bytes=63)])]
    assert not any(type(e).__name__ == "LoopError" for e in events) and assert_pairing(loop.messages) is None
    assert isinstance(loop.messages[0].content[1], ImageBlock) and loop.messages[2].tool_results()[0].images[0].media_type == "image/png"
    sent = to_sdk_messages(loop.messages, cache_last=False)
    assert sent[0]["content"][1]["type"] == "image" and sent[2]["content"][0]["content"][1]["type"] == "image"
    (record,) = [
        b for r in read_records(loop.session.path) if r.get("role") == "user" for b in r["content"] if b.get("type") == "tool_result"
    ]
    assert (
        record["images"] == [{"type": "image", "media_type": "image/png", "file": "0002.png", "bytes": 63}]
        and (images_dir(loop.session.path) / "0002.png").exists()
    )


async def test_read_sends_a_picture_file_as_a_picture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`Read` of a png: the picture attached to the result, a line of text beside it; one too large is named."""
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    (tmp_path / "shot.png").write_bytes(base64.b64decode(PNG))
    out = await ReadFile().run({"path": "shot.png"}, ctx)
    assert not out.is_error and [i.media_type for i in out.images] == ["image/png"] and "you see it" in out.content
    assert out.summary == "shot.png: image png, 68 bytes"
    monkeypatch.setattr("metro.tools.files.MAX_IMAGE_B64", 10)
    big = await ReadFile().run({"path": "shot.png"}, ctx)
    assert big.is_error and "too large" in big.content and big.images == []


def test_an_mcp_result_s_pictures_are_taken_out_of_its_content() -> None:
    """An image content block, or an embedded resource whose blob is one (a browser server's screenshot); one too large
    is left out and named."""
    image = SimpleNamespace(type="image", data=PNG, mime_type="image/png")
    blob = SimpleNamespace(type="resource", resource=SimpleNamespace(uri="x", mimeType="image/jpeg", blob=PNG, text=None))
    page = SimpleNamespace(type="resource", resource=SimpleNamespace(uri="y", mimeType="text/html", blob=None, text="<p>hi</p>"))
    text = SimpleNamespace(type="text", text="a page")
    assert [i.media_type for i in images_of([text, page, image, blob])] == ["image/png", "image/jpeg"]
    assert "attached to this result" in format_content([image], None) and "<p>hi</p>" in format_content([page], None)
    huge = SimpleNamespace(type="image", data="A" * 20, mime_type="image/gif")
    assert len(images_of([huge])) == 1 and "too large to attach" not in format_content([huge], None)  # 20 chars is under the cap
    assert (
        "too large" in format_content([SimpleNamespace(type="image", data="A" * (5 * 1024 * 1024 + 1), mime_type="image/gif")], None)[-60:]
    )


def test_every_surface_shows_a_picture_s_line_never_its_bytes() -> None:
    """The window, the viewer, a replay: a prompt's picture is a line under its words, a result's under its call — the
    type and the size, said when the file is gone; never the bytes."""
    shot = ImageBlock("image/png", PNG, bytes=20_480)
    lost = ImageBlock("image/png", "", "0009.png", 20_480, path=Path("/nonexistent-xyz"))
    msgs = [
        user_message(blocks=[TextBlock("[from telegram] look at this"), shot]),
        assistant(ToolUseBlock("r", "Read", {"path": "a.png"})),
        user_message(blocks=[ToolResultBlock("r", "a.png: an image", summary="a.png: an image", images=(shot, lost))]),
    ]
    rows = render_transcript_lines(msgs)
    text = fragment_list_to_text([frag for row in rows for frag in row])
    assert (
        text.count("[image png, 20.0 kB") == 3 and "[image png, 20.0 kB — file missing]" in text
    )  # the prompt's, the result's, the lost one's
    assert "> look at this" in text and "⎿ [image png, 20.0 kB" in text and PNG not in text
