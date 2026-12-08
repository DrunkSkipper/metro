"""The Telegram MCP server: the tools over stdio (`metro mcp telegram [--poll]`) and, through
`TelegramState`, the bodies the dockerised HTTP server (`docker/telegram/server.py`) reuses.

`send_telegram` keeps the schema and reply text of the old ~/.claude/telegram-mcp/server.py, so a
client written for it keeps working (the schema is a contract; Claude Code's session registry is not
read — metro concerns itself with its own files only, the user, 2026-12-05). `--poll` adds the
receive side used only by `metro telegram` — Telegram allows one long-poller per bot token, and where
the container runs, its poller is the one.

The tool bodies are `TelegramState`'s methods: a server is the state plus a transport.

Every text a tool takes is Markdown, converted once here (`markdown_to_html`; Telegram's `parse_mode`
is HTML). No tool takes HTML: `post_status` and `ask_permission` did, beside the markdown
`send_telegram`, and a `<b>` typed into the latter reached the chat literally (2026-12-04).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from metro import __version__
from metro.config import metro_dir
from metro.telegram_api import (
    TelegramAPI,
    TelegramError,
    markdown_to_html,
    read_chat_id,
    resolve_proxy,
    resolve_token,
    split_parts,
)

SEND_DESCRIPTION = (
    "Send a markdown-formatted message to the user's Telegram chat. "
    "Use for mid-turn progress updates, results, and questions while "
    "working. Do NOT send the final answer of a Telegram-initiated "
    "task — the bridge delivers it automatically at turn end (a "
    "tool send would duplicate it). Long texts are split into "
    "numbered parts automatically. This session's name is always "
    "stamped first in the header; an explicit header is appended "
    "after it — don't repeat the session name yourself. "
    "Markdown only, converted here: **bold**, *italic*, `code`, "
    "fenced blocks, links, lists — an HTML tag would show literally. "
    "No wide tables (labeled lists instead)."
)
POLL_DESCRIPTION = (
    "Long-poll Telegram for the next updates (messages and callback queries) as a JSON list; "
    "empty when nothing arrives within `poll_seconds` seconds. Only allowed chats are delivered. "
    "With `busy=true` it waits that long for a tap on the session's own ask instead (its messages "
    "stay queued for an idle poll)."
)
POST_STATUS_DESCRIPTION = "Post a plain status line (Markdown, no header stamp); returns its message id."
# the loser's answer of a both-sides menu: said, never a prompt
CLOSED_NOTE = "⚠ That question is already closed — answered from the other side. Nothing was run."
ASK_DESCRIPTION = (
    "Post a question with inline buttons ([[label, callback_data], ...] — a list of rows); "
    "returns its message id. Markdown in. The tap arrives on poll_telegram as a callback record with "
    "that data — while busy too. `one_a_row`: a menu, each button its own row. `force_reply`: no "
    "buttons, the message awaits a typed reply (the client opens its reply bar), and a reply to it "
    "arrives on poll_telegram as a message record with `reply_to` — while busy too."
)


def reply_keyboard(buttons: list[list[str]], *, one_a_row: bool = False, force_reply: bool = False) -> dict[str, Any]:
    """The `reply_markup` of an ask. Buttons are `[label, data]` pairs — one row's columns (Allow | Deny),
    or a menu's (`one_a_row`), each its own row. A flat list of buttons is a 400 from Telegram
    ("expected an Array of InlineKeyboardButton") — the shape every fake accepted and the live daemon
    never got right until 2026-12-03. `force_reply`: a reply the client types over this message, its bar
    opened at once (and kept open once the user starts typing)."""
    if force_reply:
        return {"force_reply": True}
    row = [{"text": str(b[0]), "callback_data": str(b[1])} for b in buttons]
    return {"inline_keyboard": [[button] for button in row] if one_a_row else [row]}


def combined_header(user_header: str | None) -> str | None:
    """The first line of a sent message as plain text: `split_parts` escapes and bolds it — a `**`
    here reached Telegram literally, in every header since the stamping was added (2026-12-03).
    The stamp is the caller's alone: the instance's name comes from each server's own `header_for`
    (the daemon's is `config.session_label`), never from another tool's session registry."""
    return (user_header or "").strip() or None


class TelegramState:
    """The tools' one shared fact — which chat is the user's — and the tool bodies over `api`.
    The stdio server and the dockerised HTTP server both build on it; a subclass decides who
    the user is (`_allow`) and where the chat id comes from."""

    def __init__(
        self,
        api: TelegramAPI,
        *,
        chat_id_file: Path | None = None,
        chat_id: str | None = None,
        allowed_chats: tuple[str, ...] = (),
        learn_first_chat: bool = False,
    ) -> None:
        self.api = api
        self.chat_id_file = chat_id_file
        self.chat_id = chat_id
        self.allowed = {str(c) for c in allowed_chats if str(c).strip()}
        # off by default: a bot is reachable by anyone who finds it, so the first stranger must not
        # become the trusted chat; the shared ~/.metro/telegram_chat_id covers the usual case
        self.learn_first_chat = learn_first_chat
        self.offset: int | None = None

    def current_chat_id(self) -> str | None:
        if self.chat_id:
            return self.chat_id
        return read_chat_id(self.chat_id_file) if self.chat_id_file else None

    def _allow(self, chat_id: str) -> bool:
        if chat_id in self.allowed:
            return True
        if not self.allowed and self.chat_id_file is not None and self.learn_first_chat:
            if self.current_chat_id() is None:  # first contact with --learn: trust this chat and remember it
                try:
                    self.chat_id_file.parent.mkdir(parents=True, exist_ok=True)
                    self.chat_id_file.write_text(chat_id + "\n")
                    self.chat_id_file.chmod(0o600)
                except OSError:
                    pass
                return True
            return chat_id == self.current_chat_id()
        return False

    # -- the tool bodies ----------------------------------------------------------------------

    def header_for(self, user_header: str | None) -> str | None:
        return combined_header(user_header)

    async def send(self, text: str, header: str | None = None) -> str:
        text = (text or "").strip()
        if not text:
            raise ToolError("error: empty text")
        chat_id = self.current_chat_id()
        if not chat_id:
            raise ToolError(
                "error: no Telegram chat known yet — message the bot once from Telegram so it can "
                "learn the chat id (~/.metro/telegram_chat_id)"
            )
        parts = split_parts(text, self.header_for(header))
        sent, errors = 0, []
        for part in parts:
            try:
                await self.api.send_message(chat_id, part)
                sent += 1
            except TelegramError as e:
                errors.append(str(e))
        summary = f"sent {sent}/{len(parts)} part(s)" + ("; " + "; ".join(errors) if errors else "")
        if errors:
            raise ToolError(summary)
        return summary

    async def edit(self, message_id: int, text: str, header: str | None = None, *, clear_keyboard: bool = False) -> str:
        chat_id = self.current_chat_id()
        if not chat_id:
            raise ToolError("error: no Telegram chat known yet")
        try:
            # `clear_keyboard` drops a permission ask's buttons with its answer: a decided ask is not
            # tappable again (Telegram keeps the old reply_markup on an edit that sends none)
            await self.api.edit_message_text(
                chat_id, int(message_id), split_parts(text, self.header_for(header))[0], {"inline_keyboard": []} if clear_keyboard else None
            )
        except TelegramError as e:
            if "message is not modified" in str(e):
                return "unchanged"  # a status ticker may rewrite the same line
            raise ToolError(f"error: {e}") from e
        return f"edited message {message_id}"

    async def poll(self, poll_seconds: int = 50) -> list[dict[str, Any]]:
        """The next updates from the wire, filtered; the offset advances past everything received."""
        try:
            updates = await self.api.get_updates(self.offset, max(1, min(int(poll_seconds), 50)))
        except TelegramError as e:
            raise ToolError(f"error: {e}") from e
        out: list[dict[str, Any]] = []
        for upd in updates:
            self.offset = int(upd["update_id"]) + 1
            out += self.shape(upd)
        return out

    def shape(self, upd: dict[str, Any]) -> list[dict[str, Any]]:
        """One wire update as the bridge's record, or nothing: not allowed, or nothing in it."""
        msg = upd.get("message") or upd.get("edited_message")
        cb = upd.get("callback_query")
        if msg:
            chat = str(msg["chat"]["id"])
            if not self._allow(chat):
                return []
            rec = {
                "kind": "message",
                "chat_id": chat,
                "message_id": msg["message_id"],
                "text": msg.get("text") or "",
                "date": msg.get("date"),
            }
            if (reply := msg.get("reply_to_message")) is not None:
                rec["reply_to"] = reply.get("message_id")  # a reply to a message of ours: how a typed answer finds the question
            return [rec]
        if cb:
            chat = str((cb.get("message") or {}).get("chat", {}).get("id", ""))
            if chat and not self._allow(chat):
                return []
            return [
                {
                    "kind": "callback",
                    "callback_id": str(cb["id"]),
                    "chat_id": chat,
                    "message_id": (cb.get("message") or {}).get("message_id"),
                    "data": cb.get("data") or "",
                }
            ]
        return []

    async def post_status(self, text: str) -> str:
        chat_id = self.current_chat_id()
        if not chat_id:
            raise ToolError("error: no Telegram chat known yet")
        try:
            msg = await self.api.send_message(chat_id, markdown_to_html(text))
        except TelegramError as e:
            raise ToolError(f"error: {e}") from e
        return str(msg.get("message_id"))

    async def ask(self, text: str, buttons: list[list[str]], *, one_a_row: bool = False, force_reply: bool = False) -> str:
        chat_id = self.current_chat_id()
        if not chat_id:
            raise ToolError("error: no Telegram chat known yet")
        try:
            msg = await self.api.send_message(
                chat_id, markdown_to_html(text), reply_markup=reply_keyboard(buttons, one_a_row=one_a_row, force_reply=force_reply)
            )
        except TelegramError as e:
            raise ToolError(f"error: {e}") from e
        return str(msg.get("message_id"))

    async def answer(self, callback_id: str, text: str | None = None) -> str:
        try:
            await self.api.answer_callback_query(str(callback_id), text)
        except TelegramError as e:
            raise ToolError(f"error: {e}") from e
        return "ok"


def build_server(
    *,
    api: TelegramAPI | None = None,
    poll: bool = False,
    chat_id_file: Path | None = None,
    chat_id: str | None = None,
    allowed_chats: tuple[str, ...] = (),
    learn_first_chat: bool = False,
) -> tuple[MCPServer, TelegramState]:
    api = api or TelegramAPI(resolve_token(), proxy=resolve_proxy())
    mcp = MCPServer("telegram", version=__version__)
    state = TelegramState(
        api,
        chat_id_file=chat_id_file,
        chat_id=chat_id,
        allowed_chats=allowed_chats,
        learn_first_chat=learn_first_chat,
    )

    @mcp.tool(name="send_telegram", description=SEND_DESCRIPTION)
    async def send_telegram(text: str, header: str | None = None) -> str:
        return await state.send(text, header)

    @mcp.tool(
        name="edit_telegram",
        description="Edit a sent Telegram message in place (one part, same markdown handling).",
    )
    async def edit_telegram(message_id: int, text: str, header: str | None = None, clear_keyboard: bool = False) -> str:
        return await state.edit(message_id, text, header, clear_keyboard=clear_keyboard)

    if poll:

        @mcp.tool(name="poll_telegram", description=POLL_DESCRIPTION)
        async def poll_telegram(poll_seconds: int = 50) -> str:
            return json.dumps(await state.poll(poll_seconds), ensure_ascii=False)

        @mcp.tool(name="post_status", description=POST_STATUS_DESCRIPTION)
        async def post_status(text: str) -> str:
            return await state.post_status(text)

        @mcp.tool(name="ask_permission", description=ASK_DESCRIPTION)
        async def ask_permission(text: str, buttons: list[list[str]], one_a_row: bool = False, force_reply: bool = False) -> str:
            return await state.ask(text, buttons, one_a_row=one_a_row, force_reply=force_reply)

        @mcp.tool(
            name="answer_callback",
            description="Acknowledge an inline-keyboard press (stops the spinner); optional text.",
        )
        async def answer_callback(callback_id: str, text: str | None = None) -> str:
            return await state.answer(callback_id, text)

    return mcp, state


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="metro mcp telegram")
    p.add_argument("--poll", action="store_true", help="also expose poll_telegram/answer_callback")
    p.add_argument("--chat-id", help="explicit chat id (default: ~/.metro/telegram_chat_id)")
    p.add_argument("--chat-id-file", help="chat-id file (default: ~/.metro/telegram_chat_id)")
    p.add_argument("--allow", action="append", default=[], help="allowed chat id (repeatable)")
    p.add_argument(
        "--learn",
        action="store_true",
        help="trust the first chat that messages the bot (writes the chat-id file)",
    )
    args = p.parse_args(argv)
    try:
        api = TelegramAPI(resolve_token(), proxy=resolve_proxy())
    except TelegramError as e:
        print(f"metro mcp telegram: {e}", file=sys.stderr)
        return 2
    chat_file = Path(args.chat_id_file) if args.chat_id_file else metro_dir() / "telegram_chat_id"
    mcp, _ = build_server(
        api=api,
        poll=args.poll,
        chat_id_file=chat_file,
        chat_id=args.chat_id,
        allowed_chats=tuple(args.allow),
        learn_first_chat=args.learn,
    )
    mcp.run(transport="stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
