"""Telegram Bot API over httpx2, with the proxy rules of ~/.claude/telegram_lib.py, markdown→HTML
and 3800-char parts (Telegram's hard limit is 4096 after HTML conversion).
"""

from __future__ import annotations

import html
import os
import re
from pathlib import Path
from typing import Any

import httpx2

from metro.render import is_question

API = "https://api.telegram.org/bot{token}/{method}"
MAX_PART = 3800


class TelegramError(Exception):
    pass


def resolve_token(env: str = "METRO_BOT_TOKEN", fallback: str = "TELEGRAM_BOT_TOKEN") -> str:
    token = os.environ.get(env, "").strip() or os.environ.get(fallback, "").strip()
    if not token:
        raise TelegramError(f"no bot token: set {env}" + (f" or {fallback}" if fallback else ""))
    return token


def resolve_proxy(explicit: str | None = None) -> str | None:
    """1. explicit TELEGRAM_HTTP_PROXY (`none` forces direct) 2. HTTPS_PROXY/ALL_PROXY env."""
    proxy = (
        explicit if explicit is not None else os.environ.get("TELEGRAM_HTTP_PROXY", "")
    ).strip()
    if proxy.lower() == "none":
        return None
    if proxy:
        return proxy
    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        if os.environ.get(var):
            return os.environ[var]
    return None


def read_chat_id(path: Path | None) -> str | None:
    try:
        return path.read_text().strip() or None  # type: ignore[union-attr]
    except OSError:
        return None


# --- markdown -> Telegram HTML --------------------------------------------------------


def markdown_to_html(text: str) -> str:
    """Fenced blocks become <pre><code class="language-…">; everything else is inline markdown."""
    out: list[str] = []
    for i, segment in enumerate(text.split("```")):
        if i % 2 == 0:
            out.append("\n".join(_inline(line) for line in segment.split("\n")))
        else:
            lang, _, code = segment.partition("\n")
            lang = html.escape(lang.strip())
            open_tag = f'<pre><code class="language-{lang}">' if lang else "<pre><code>"
            out.append(f"{open_tag}{html.escape(code.rstrip('\n'))}</code></pre>")
    return "".join(out)


def _inline(line: str) -> str:
    s = html.escape(line)
    m = re.match(r"^(#{1,6})\s+(.*)$", s)
    if m:
        return f"<b>{_rest(m.group(2))}</b>"
    out = _rest(s)
    if is_question(line):  # a question to the user is bold; nested <b> is rejected, so flattened
        out = f"<b>{out.replace('<b>', '').replace('</b>', '')}</b>"
    return out


def _rest(s: str) -> str:
    spans: list[str] = []

    def code(m: re.Match[str]) -> str:
        spans.append(f"<code>{m.group(1)}</code>")
        return f"\x00{len(spans) - 1}\x00"

    s = re.sub(r"`([^`\n]+)`", code, s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<![\w_])__(.+?)__(?![\w_])", r"<i>\1</i>", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', s)
    return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], s)


def _hard_cut(text: str, limit: int) -> int:
    if len(text) <= limit:
        return len(text)
    cut = text.rfind("\n", 0, limit)
    return cut if cut > limit // 2 else limit


def split_parts(text: str, header: str | None = None, max_len: int = MAX_PART) -> list[str]:
    """Split markdown on paragraph boundaries, convert, stamp the header; numbered when > 1 part."""
    reserve = len(html.escape(header)) + len(header or "") + 24 if header else 24
    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        candidate = f"{current}\n\n{para}" if current else para
        if current and len(markdown_to_html(candidate)) + reserve > max_len:
            chunks.append(current)
            current = para
        else:
            current = candidate
        while len(markdown_to_html(current)) + reserve > max_len:
            cut = _hard_cut(current, max_len - reserve)
            chunks.append(current[:cut])
            current = current[cut:].lstrip("\n")
    if current:
        chunks.append(current)
    total = len(chunks)
    head = f"<b>{html.escape(header)}</b>\n" if header else ""
    return [
        head + (f"<b>({i}/{total})</b> " if total > 1 else "") + markdown_to_html(chunk)
        for i, chunk in enumerate(chunks, 1)
    ]


# --- Bot API --------------------------------------------------------------------------


class TelegramAPI:
    def __init__(
        self,
        token: str,
        *,
        proxy: str | None = None,
        timeout: float = 30.0,
        transport: Any = None,
    ) -> None:
        self._token = token
        self._client = httpx2.AsyncClient(proxy=proxy or None, timeout=timeout, transport=transport)

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        r = await self._client.post(
            API.format(token=self._token, method=method), json=payload or {}
        )
        try:
            data = r.json()
        except ValueError:
            raise TelegramError(f"{method}: HTTP {r.status_code}") from None
        if not data.get("ok"):
            desc = data.get("description") or data.get("error_code") or "unknown error"
            raise TelegramError(f"{method}: {desc} (HTTP {r.status_code})")
        return data.get("result")

    async def get_me(self) -> dict[str, Any]:
        return await self._call("getMe")

    async def get_updates(self, offset: int | None, long_poll: int) -> list[dict[str, Any]]:
        return await self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": long_poll,  # server-side long-poll duration
                "allowed_updates": ["message", "edited_message", "callback_query"],
            },
        )

    async def send_message(
        self, chat_id: str, text: str, reply_markup: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return await self._call("sendMessage", payload)

    async def edit_message_text(
        self, chat_id: str, message_id: int, text: str, reply_markup: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return await self._call("editMessageText", payload)

    async def delete_message(self, chat_id: str, message_id: int) -> bool:
        return bool(
            await self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        )

    async def answer_callback_query(self, callback_id: str, text: str | None = None) -> bool:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        return bool(await self._call("answerCallbackQuery", payload))

    async def send_chat_action(self, chat_id: str, action: str = "typing") -> bool:
        try:
            return bool(await self._call("sendChatAction", {"chat_id": chat_id, "action": action}))
        except TelegramError:
            return False  # informational only
