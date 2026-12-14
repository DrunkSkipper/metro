"""Telegram: markdown→HTML, 3800-char parts, the MCP server (send/edit/poll/callback) on mocks."""

from __future__ import annotations

import json
from pathlib import Path

import httpx2
import pytest
from mcp import Client

import metro.telegram_mcp as tm
from metro.telegram_api import (
    TelegramAPI,
    TelegramError,
    code_span,
    markdown_to_html,
    redact,
    resolve_proxy,
    resolve_token,
    split_parts,
)


def test_markdown_to_html() -> None:
    md = "# Title\n\nSome **bold** and `code <x>` and [link](https://a.b/c).\n```py\nif a < b:\n    pass\n```\n__it__"
    html = markdown_to_html(md)
    assert html.startswith("<b>Title</b>")
    assert "<b>bold</b>" in html and "<code>code &lt;x&gt;</code>" in html
    assert '<a href="https://a.b/c">link</a>' in html
    assert '<pre><code class="language-py">if a &lt; b:\n    pass</code></pre>' in html
    assert "<i>it</i>" in html and "**" not in html


@pytest.mark.asyncio
async def test_a_transport_error_never_carries_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Bot API URL has the token in it. A transport failure's message quotes the URL (httpx2's
    ConnectError does) — the API wraps it as `TelegramError(method: ErrorName)` with no URL, and
    `redact` strips `/bot<token>/` from anything that still might quote one (a logger at INFO prints
    request lines: the container's log held the token on a 409, 2026-12-03)."""
    import httpx2

    def boom(request: object) -> object:
        raise httpx2.ConnectError("cannot connect to https://api.telegram.org/bot123:ABC/getUpdates", request=request)  # type: ignore[arg-type]

    api = TelegramAPI("123:ABC", transport=httpx2.MockTransport(boom))
    try:
        await api.get_me()
    except TelegramError as e:
        assert str(e) == "getMe: ConnectError" and "123:ABC" not in str(e)
    else:
        raise AssertionError("no error")
    assert redact("GET https://api.telegram.org/bot123:ABC/getUpdates 409") == "GET https://api.telegram.org/bot…/getUpdates 409"
    assert redact("nothing here") == "nothing here"


def test_markdown_to_html_bolds_questions_to_the_user() -> None:
    """A line ending in `?` goes out as one bold span — inner bold flattened, Telegram rejects a
    nested `<b>`; a heading is bold already and code stays as it is."""
    assert markdown_to_html("Added it.\n\nWant more?") == "Added it.\n\n<b>Want more?</b>"
    assert markdown_to_html("Keep **this**?") == "<b>Keep this?</b>"
    assert markdown_to_html("## Which?") == "<b>Which?</b>"
    assert markdown_to_html("```sh\necho hi?\n```") == '<pre><code class="language-sh">echo hi?</code></pre>'


def test_markdown_to_html_renders_tables_as_aligned_pre_blocks() -> None:
    """A GFM table (the model writes them; Telegram has none) is one `<pre>` of aligned rows — cells
    padded to the widest — with the markdown around it still converted; a `|` row without a rule is
    text, as before."""
    text = "before **x**\n| a | longer |\n|---|---|\n| 1 | 22 |\nafter"
    assert markdown_to_html(text) == "before <b>x</b>\n<pre>  a       longer\n  1       22</pre>\nafter"
    assert markdown_to_html("| 1 | 2 |\nno rule") == "| 1 | 2 |\nno rule"
    assert markdown_to_html("a | b\n---") == "a | b\n---"  # not a table: no pipes on the rule


def test_markdown_to_html_italics_strike_quotes_and_literal_tags() -> None:
    """`*italic*` (a lone `*` of arithmetic or a list bullet stays text), `~~strike~~`, a blockquote in
    italics (Telegram's HTML has none); a tag written in the text is shown literally — the text is
    markdown, never HTML — and a line that happens to start with `<pre>` too (the table pass used to
    let one through as a real tag)."""
    assert markdown_to_html("*it* and ~~gone~~") == "<i>it</i> and <s>gone</s>"
    assert markdown_to_html("2*3*4 * item\n**/*.py a*b*c") == "2*3*4 * item\n**/*.py a*b*c"
    assert markdown_to_html("> quoted **x**\n>\nafter") == "<i>quoted <b>x</b></i>\n&gt;\nafter"
    assert markdown_to_html("<b>not html</b> & <pre>x</pre>\n<pre>literal</pre>") == (
        "&lt;b&gt;not html&lt;/b&gt; &amp; &lt;pre&gt;x&lt;/pre&gt;\n&lt;pre&gt;literal&lt;/pre&gt;"
    )


def test_code_span_holds_any_text() -> None:
    """A permission ask's preview is a shell command: backticks inside need a longer fence with
    CommonMark's padding, which the conversion strips back."""
    assert code_span("ls -la") == "`ls -la`"
    assert code_span("echo `date`") == "`` echo `date` ``"
    assert markdown_to_html(f"⚠ **Bash**\n{code_span('echo `date`')}") == "⚠ <b>Bash</b>\n<code>echo `date`</code>"


def test_split_parts_header_and_numbering() -> None:
    assert split_parts("short", "H") == ["<b>H</b>\nshort"]
    paras = "\n\n".join(f"paragraph {i} " + "word " * 400 for i in range(6))
    parts = split_parts(paras, "**s**")
    assert len(parts) > 1
    for i, p in enumerate(parts, 1):
        assert len(p) <= 3800 and p.startswith("<b>**s**</b>\n")
        assert f"<b>({i}/{len(parts)})</b>" in p
    huge = "x" * 9000
    parts = split_parts(huge)
    assert (
        len(parts) >= 3 and all(len(p) <= 3800 for p in parts) and "".join(parts).replace("<b>", "").replace("</b>", "").count("x") == 9000
    )


def test_resolve_token_and_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("METRO_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(Exception, match="no bot token"):
        resolve_token()
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fallback")
    assert resolve_token() == "fallback"
    monkeypatch.setenv("METRO_BOT_TOKEN", "main")
    assert resolve_token() == "main"
    monkeypatch.delenv("TELEGRAM_HTTP_PROXY", raising=False)
    for var in ("https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://p:1")
    assert resolve_proxy() == "http://p:1"
    assert resolve_proxy("none") is None and resolve_proxy("socks5://x") == "socks5://x"


class FakeTelegram:
    """MockTransport-backed Bot API: records posts, answers from a queue."""

    def __init__(self, updates: list | None = None) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.updates = list(updates or [])
        self.next_message_id = 100
        self.transport = httpx2.MockTransport(self)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "sendDocument":  # the one multipart call: the parts as the wire carries them
            body = request.content.decode("utf-8", "replace")
            self.posts.append((method, {"content_type": request.headers.get("content-type", ""), "body": body}))
            self.next_message_id += 1
            return httpx2.Response(200, json={"ok": True, "result": {"message_id": self.next_message_id}})
        payload = json.loads(request.content or b"{}")
        self.posts.append((method, payload))
        if method == "getUpdates":
            upd = self.updates.pop(0) if self.updates else []
            return httpx2.Response(200, json={"ok": True, "result": upd})
        if method == "sendMessage" and payload.get("chat_id") == "bad":
            return httpx2.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})
        result: dict | bool = True
        if method in ("sendMessage", "editMessageText"):
            self.next_message_id += 1
            result = {"message_id": self.next_message_id, "chat": {"id": payload["chat_id"]}}
        return httpx2.Response(200, json={"ok": True, "result": result})


async def test_send_telegram_tool_matches_old_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeTelegram()
    server, _ = tm.build_server(api=TelegramAPI("TOK", transport=fake.transport), chat_id="42")
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {"send_telegram", "edit_telegram"}  # no poll tools without --poll
        schema = tools["send_telegram"].input_schema
        assert schema["required"] == ["text"] and set(schema["properties"]) == {"text", "header"}
        r = await client.call_tool("send_telegram", {"text": "**hi** there", "header": "report"})
        assert not r.is_error and r.content[0].text == "sent 1/1 part(s)"
        method, payload = fake.posts[-1]
        assert method == "sendMessage" and payload["chat_id"] == "42" and payload["parse_mode"] == "HTML"
        assert payload["text"].startswith("<b>report</b>\n<b>hi</b> there")
        r = await client.call_tool("send_telegram", {"text": "   "})
        assert r.is_error and "error: empty text" in r.content[0].text
        r = await client.call_tool("edit_telegram", {"message_id": 7, "text": "edited"})
        assert not r.is_error and fake.posts[-1][1]["message_id"] == 7
    # no chat known -> the old hint
    fake2 = FakeTelegram()
    server2, _ = tm.build_server(api=TelegramAPI("TOK", transport=fake2.transport), chat_id_file=tmp_path / "none")
    async with Client(server2) as client:
        r = await client.call_tool("send_telegram", {"text": "x"})
        assert r.is_error and "message the bot once" in r.content[0].text


async def test_poll_tools_filter_and_learn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chat_file = tmp_path / "telegram_chat_id"
    updates = [
        [
            {
                "update_id": 10,
                "message": {"message_id": 1, "chat": {"id": 111}, "text": "hello", "date": 1},
            }
        ],
        [
            {
                "update_id": 11,
                "message": {"message_id": 2, "chat": {"id": 999}, "text": "intruder"},
            },
            {
                "update_id": 12,
                "callback_query": {
                    "id": "cb1",
                    "data": "allow",
                    "message": {"message_id": 5, "chat": {"id": 111}},
                },
            },
        ],
    ]
    fake = FakeTelegram(updates=updates)
    server, state = tm.build_server(
        api=TelegramAPI("TOK", transport=fake.transport),
        poll=True,
        chat_id_file=chat_file,
        learn_first_chat=True,
    )
    async with Client(server) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        assert tools == {
            "send_telegram",
            "edit_telegram",
            "poll_telegram",
            "answer_callback",
            "post_status",
            "ask_permission",
        }
        r = await client.call_tool("poll_telegram", {"poll_seconds": 5})
        batch = json.loads(r.content[0].text)
        assert batch == [{"kind": "message", "chat_id": "111", "message_id": 1, "text": "hello", "date": 1}]
        assert chat_file.read_text().strip() == "111"  # first contact learned, like the old bridge
        assert state.offset == 11 and fake.posts[-1][1]["offset"] is None
        r = await client.call_tool("poll_telegram", {"poll_seconds": 5})
        batch = json.loads(r.content[0].text)
        assert [b["kind"] for b in batch] == ["callback"] and batch[0]["data"] == "allow" and batch[0]["chat_id"] == "111"
        assert fake.posts[-1][1]["offset"] == 11 and state.offset == 13
        r = await client.call_tool("answer_callback", {"callback_id": "cb1", "text": "ok"})
        assert not r.is_error and fake.posts[-1][0] == "answerCallbackQuery"
        r = await client.call_tool("poll_telegram", {"poll_seconds": 5})
        assert json.loads(r.content[0].text) == []
        # the permission keyboard is a list of rows: the [label, data] pairs are one row's columns.
        # A flat list of buttons is Telegram's 400 "expected an Array of InlineKeyboardButton" — the
        # live daemon's ask never worked until 2026-12-03, and no fake had noticed.
        r = await client.call_tool("ask_permission", {"text": "⚠ **Bash** (ls)", "buttons": [["Allow", "allow"], ["Deny", "deny"]]})
        assert not r.is_error and fake.posts[-1][0] == "sendMessage"
        assert fake.posts[-1][1]["text"] == "⚠ <b>Bash</b> (ls)"  # Markdown in, as every tool: converted here
        kb = fake.posts[-1][1]["reply_markup"]["inline_keyboard"]
        assert kb == [[{"text": "Allow", "callback_data": "allow"}, {"text": "Deny", "callback_data": "deny"}]]
        r = await client.call_tool("post_status", {"text": "⏳ glm · **turn 2**"})
        assert not r.is_error and fake.posts[-1][1]["text"] == "⏳ glm · <b>turn 2</b>"  # converted, no header
        # a menu (`one_a_row`): each button its own row; a typed reply awaited (`force_reply`): no keyboard
        r = await client.call_tool("ask_permission", {"text": "❓ Which?", "buttons": [["● A", "0:c1"], ["B", "1:c1"]], "one_a_row": True})
        assert not r.is_error and [[b["text"] for b in row] for row in fake.posts[-1][1]["reply_markup"]["inline_keyboard"]] == [
            ["● A"],
            ["B"],
        ]
        r = await client.call_tool("ask_permission", {"text": "❓ Which?\n⌨ Type your answer:", "buttons": [], "force_reply": True})
        assert not r.is_error and fake.posts[-1][1]["reply_markup"] == {"force_reply": True}
    # a reply to a message of ours carries what it replies to — how a typed answer finds the question
    fake3 = FakeTelegram(
        updates=[
            [
                {
                    "update_id": 30,
                    "message": {
                        "message_id": 3,
                        "chat": {"id": 42},
                        "from": {"id": 7},
                        "text": "my answer",
                        "date": 0,
                        "reply_to_message": {"message_id": 101},
                    },
                }
            ]
        ]
    )
    server3, _ = tm.build_server(api=TelegramAPI("TOK", transport=fake3.transport), poll=True, allowed_chats=("42",))
    async with Client(server3) as client:
        r = await client.call_tool("poll_telegram", {"poll_seconds": 5})
    assert json.loads(r.content[0].text) == [
        {"kind": "message", "chat_id": "42", "message_id": 3, "text": "my answer", "date": 0, "reply_to": 101}
    ]
    # explicit allow list: no learning, others dropped
    fake2 = FakeTelegram(updates=[[{"update_id": 1, "message": {"message_id": 1, "chat": {"id": 5}, "text": "x"}}]])
    server2, _ = tm.build_server(
        api=TelegramAPI("TOK", transport=fake2.transport),
        poll=True,
        chat_id_file=tmp_path / "f2",
        allowed_chats=("7",),
    )
    async with Client(server2) as client:
        r = await client.call_tool("poll_telegram", {})
        assert json.loads(r.content[0].text) == [] and not (tmp_path / "f2").exists()


def test_main_without_token(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("METRO_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert tm.main(["--poll"]) == 2
    assert "no bot token" in capsys.readouterr().err


_ = pytest


async def test_no_learning_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chat_file = tmp_path / "telegram_chat_id"
    updates = [[{"update_id": 1, "message": {"message_id": 1, "chat": {"id": 5}, "text": "hi"}}]]
    fake = FakeTelegram(updates=updates)
    server, _ = tm.build_server(api=TelegramAPI("TOK", transport=fake.transport), poll=True, chat_id_file=chat_file)
    async with Client(server) as client:
        r = await client.call_tool("poll_telegram", {})
    # a stranger messaging first must not become the trusted chat
    assert json.loads(r.content[0].text) == [] and not chat_file.exists()


async def test_send_document_is_multipart_with_the_text_as_the_file() -> None:
    """`TelegramAPI.send_document` — the one request that is not JSON (2026-12-12, `/diff` to the chat): a
    multipart body whose file part carries the name and the bytes as sent, the chat id as a form field; a
    non-200 is a `TelegramError` naming the method and the status, never the token-bearing URL."""
    fake = FakeTelegram()
    api = TelegramAPI("TOK", transport=fake.transport)
    try:
        mid = await api.send_document("42", "metro-diff-ab12.patch", b"diff --git a/a b/a\n-1\n+2\n", caption="the last turn's diff")
        assert mid == fake.next_message_id
        method, sent = fake.posts[-1]
        assert method == "sendDocument" and sent["content_type"].startswith("multipart/form-data; boundary=")
        body = sent["body"]
        for part in (
            'name="chat_id"',
            "42",
            'name="caption"',
            "the last turn's diff",
            'name="document"; filename="metro-diff-ab12.patch"',
            "Content-Type: text/plain; charset=utf-8",
            "diff --git a/a b/a",
        ):
            assert part in body, part
        assert "TOK" not in body

        async def gateway(request: object) -> object:
            return httpx2.Response(502, text="bad gateway")

        broken = TelegramAPI("123:ABC", transport=httpx2.MockTransport(gateway))
        try:
            await broken.send_document("42", "x.patch", b"x")
        except TelegramError as e:
            assert str(e) == "sendDocument: HTTP 502" and "123:ABC" not in str(e)
        else:
            raise AssertionError("no error")
        await broken.close()
    finally:
        await api.close()
