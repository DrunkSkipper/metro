"""Telegram Bot API over httpx2, with the proxy rules of ~/.claude/telegram_lib.py, markdown→HTML
and 3800-char parts (Telegram's hard limit is 4096 after HTML conversion).
"""

from __future__ import annotations

import html
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2

from metro.text import is_question

API = "https://api.telegram.org/bot{token}/{method}"
FILE_API = "https://api.telegram.org/file/bot{token}/{path}"  # a file's bytes: the URL carries the token too
MAX_PART = 3800


class TelegramError(Exception):
    """A Bot API failure, described without the URL: `{method}: {description} (HTTP n)` — the URL
    carries the token, so it never reaches a message."""


def redact(text: str, token: str = "") -> str:
    """For anything that might quote a URL: `/bot<token>/` → `/bot…/`. Belt and braces beside
    `TelegramError`'s own discipline — a third-party logger (httpx2's at INFO) prints request lines."""
    return re.sub(r"/bot[^/]+/", "/bot…/", text) if "/bot" in text else text


def resolve_token(env: str = "METRO_BOT_TOKEN", fallback: str = "TELEGRAM_BOT_TOKEN") -> str:
    token = os.environ.get(env, "").strip() or os.environ.get(fallback, "").strip()
    if not token:
        raise TelegramError(f"no bot token: set {env}" + (f" or {fallback}" if fallback else ""))
    return token


def resolve_proxy(explicit: str | None = None) -> str | None:
    """1. explicit TELEGRAM_HTTP_PROXY (`none` forces direct) 2. HTTPS_PROXY/ALL_PROXY env."""
    proxy = (explicit if explicit is not None else os.environ.get("TELEGRAM_HTTP_PROXY", "")).strip()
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
# Every tool takes Markdown and `markdown_to_html` is the one conversion (`parse_mode: HTML`); no
# caller writes HTML. The contract used to be split — `send_telegram` took markdown, `post_status`
# and `ask_permission` HTML — and a `<b>` typed into the former reached the chat literally
# (2026-12-04, twice in a day). The structure too is the chat's own (2026-12-19, the user: "tg supports
# rich markdown … better readability"; 234 bullet lines and 12 headings in 86 real answers, a quote in
# italics on a premise gone stale): a list's markers `•` / `◦`, a task box, a real quote bar, a spoiler.


_TABLE_ROW = re.compile(r"^\s*\|(.+)\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_QUOTE = re.compile(r"^\s*>+\s?(.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_TASK = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s*(.*)$")
_HEADING = re.compile(r"^#{1,6}\s+\S")
BULLETS = ("\u2022", "\u25e6", "\u25aa")  # • ◦ ▪ by nesting; a deeper level keeps the last
TASK_BOX = {" ": "\u2610", "x": "\u2611"}  # ☐ ☑
EXPAND_AT = 400  # a quote past this many chars arrives collapsed, a tap opens it
INDENT = "\u00a0\u00a0"  # a level's indent: a no-break space, where a run of spaces may fold on a client


def _tables(segment: str, hold: Callable[[str], str]) -> str:
    """GFM tables to one `<pre>` each: Telegram has no tables, and a wide one wrapped into soup.
    A table is a `| a | b |` row, a `|---|---|` rule, then rows; cells are padded to the widest so
    the rows line up in a monospace block. The `<pre>` goes through `hold` (a placeholder that
    `markdown_to_html` restores after the inline pass). Lines that are not a table pass through."""
    lines = segment.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if i + 1 < len(lines) and _TABLE_ROW.match(lines[i]) and _TABLE_RULE.match(lines[i + 1]):
            rows = [lines[i]]
            j = i + 2
            while j < len(lines) and _TABLE_ROW.match(lines[j]):
                rows.append(lines[j])
                j += 1
            cells = [[c.strip() for c in _TABLE_ROW.match(r).group(1).split("|")] for r in rows]
            width = max(len(c) for r in cells for c in r)
            body = "\n".join("  " + "  ".join(c.ljust(width) for c in r).rstrip() for r in cells)
            out.append(hold(f"<pre>{html.escape(body)}</pre>"))
            i = j
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def markdown_to_html(text: str) -> str:
    """Markdown → Telegram HTML: fenced blocks and GFM tables (`_tables`) become `<pre>`s, held out
    of the inline pass (a placeholder, restored at the end — a stray backtick or `*` around one
    must not swallow it); a run of `>` lines is one quote (`_block`), a list line gets its marker
    (`_marks`); every other line is inline markdown (`_inline`). A `<tag>` written in the text is
    shown literally: the text is markdown, never HTML."""
    held: list[str] = []

    def hold(block: str) -> str:
        held.append(block)
        return f"\x01{len(held) - 1}\x01"

    out: list[str] = []
    for i, segment in enumerate(text.split("```")):
        if i % 2 == 0:
            out.append(_block(segment, hold))
        else:
            lang, _, code = segment.partition("\n")
            lang = html.escape(lang.strip())
            open_tag = f'<pre><code class="language-{lang}">' if lang else "<pre><code>"
            out.append(hold(f"{open_tag}{html.escape(code.rstrip(chr(10)))}</code></pre>"))
    return re.sub(r"\x01(\d+)\x01", lambda m: held[int(m.group(1))], "".join(out))


def _block(segment: str, hold: Callable[[str], str]) -> str:
    """The lines of a non-code segment, its tables held (`_tables`). A run of `>` lines is one quote —
    Telegram's own (`<blockquote>`, Bot API 7.0; until 2026-12-19 italics stood in for it), collapsed
    by default when long — each line through `_marks` and the inline marks. A quote line that holds a
    table (held, or still under its `>`, which `_tables` does not see) or a code block cannot be one
    (the quote takes no `<pre>`): that run stays as it was, a line at a time. Every other line: its list marker, then `_inline`."""
    lines = _tables(segment, hold).split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if not _QUOTE.match(lines[i]):
            out.append(_inline(_marks(lines[i])))
            i += 1
            continue
        j = i
        while j < len(lines) and _QUOTE.match(lines[j]):
            j += 1
        run = lines[i:j]
        held_or_table = any("\x01" in ln or _TABLE_ROW.match(_QUOTE.match(ln).group(1)) for ln in run)  # type: ignore[union-attr]
        if held_or_table:  # a table under a `>` is no table to `_tables`: kept out of a quote, a line at a time
            out.extend(_inline(ln) for ln in run)
        else:
            body = "\n".join(_quoted(_QUOTE.match(ln).group(1)) for ln in run)  # type: ignore[union-attr]
            expanded = " expandable" if len(re.sub(r"<[^>]+>", "", body)) > EXPAND_AT else ""
            out.append(hold(f"<blockquote{expanded}>{body}</blockquote>"))
        i = j
    return "\n".join(out)


def _quoted(content: str) -> str:
    """One line of a quote: a heading in it is bold, the rest the inline marks."""
    if m := re.match(r"#{1,6}\s+(.*)$", content):
        return f"<b>{_rest(html.escape(_marks(m.group(1))))}</b>"
    return _rest(html.escape(_marks(content)))


def _marks(line: str) -> str:
    """A list line with the marker the chat shows: `- x` → `• x`, one level deeper → `◦ x` (a
    no-break indent), `- [ ] x` → `☐ x`. The raw line, before escaping — the markers are text. A
    `**bold**` or `*italic*` lead is not a bullet: the marker is one character before a space."""
    if m := _TASK.match(line):
        return f"{INDENT * _level(m.group(1))}{TASK_BOX[m.group(2).lower()]} {m.group(3)}"
    if m := _BULLET.match(line):
        level = min(_level(m.group(1)), len(BULLETS) - 1)
        return f"{INDENT * _level(m.group(1))}{BULLETS[level]} {m.group(2)}"
    return line


def _level(indent: str) -> int:
    return indent.replace("\t", "    ").count(" ") // 2


def _inline(line: str) -> str:
    s = html.escape(line)
    if m := re.match(r"^(#{1,6})\s+(.*)$", s):
        return f"<b>{_rest(m.group(2))}</b>"
    if m := re.match(r"^\s*>+\s?(.*)$", line):  # the raw line: a `>` is `&gt;` once escaped
        if not m.group(1).strip():
            return s  # a bare `>` is text
        return f"<i>{_rest(html.escape(m.group(1)))}</i>"  # a quote that could not be one (`_block`): italics
    out = _rest(s)
    if is_question(line):  # a question to the user is bold; nested <b> is rejected, so flattened
        out = f"<b>{out.replace('<b>', '').replace('</b>', '')}</b>"
    return out


def _rest(s: str) -> str:
    """The inline marks of one escaped line: code spans (`code_span`'s fence rule), an image as its
    link, `||spoiler||`, `**bold**`, `__italic__` / `*italic*` (a lone `*` of arithmetic or a list
    bullet is text), `~~strike~~`, links."""
    spans: list[str] = []

    def code(m: re.Match[str]) -> str:
        body = m.group(2)
        if body.startswith(" ") and body.endswith(" "):
            body = body[1:-1]  # CommonMark's padding (`code_span` adds it around a backtick)
        spans.append(f"<code>{body}</code>")
        return f"\x00{len(spans) - 1}\x00"

    s = re.sub(r"(?<!`)(`+)(?!`)((?:(?!\x01).)+?)(?<!`)\1(?!`)", code, s)
    s = re.sub(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)", lambda m: f"[{m.group(1)}]({m.group(2)})" if m.group(1) else m.group(2), s)
    s = re.sub(r"\|\|(?!\s)(.+?)(?<!\s)\|\|", r"<tg-spoiler>\1</tg-spoiler>", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<![\w_])__(.+?)__(?![\w_])", r"<i>\1</i>", s)
    s = re.sub(r"(?<![\w*\\])\*(?![\s*])(.+?)(?<![\s\\])\*(?![\w*])", r"<i>\1</i>", s)
    s = re.sub(r"~~(?!\s)(.+?)(?<!\s)~~", r"<s>\1</s>", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', s)
    return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], s)


def code_span(text: str) -> str:
    """`text` as one markdown code span whatever it holds — a permission ask's preview is a shell
    command, backticks included: a fence one backtick longer than the text's longest run, with the
    CommonMark padding when an edge is a backtick or a space (`_rest` strips that padding back)."""
    text = text or " "
    fence = "`" * (max((len(m.group(0)) for m in re.finditer(r"`+", text)), default=0) + 1)
    padded = text.startswith("`") or text.endswith("`") or text != text.strip()
    return f"{fence} {text} {fence}" if padded else f"{fence}{text}{fence}"


def _hard_cut(text: str, limit: int) -> int:
    if len(text) <= limit:
        return len(text)
    cut = text.rfind("\n", 0, limit)
    return cut if cut > limit // 2 else limit


def split_parts(text: str, header: str | None = None, max_len: int = MAX_PART) -> list[str]:
    """Split markdown on paragraph boundaries, convert, stamp the header; numbered when > 1 part.
    A new section (a paragraph opening on a heading) starts a new part once the current one is half
    full (2026-12-19): a part that opens on a heading reads whole, where one that opens mid-list
    resumes the last part's."""
    reserve = len(html.escape(header)) + len(header or "") + 24 if header else 24
    room = max_len - reserve
    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        candidate = f"{current}\n\n{para}" if current else para
        if current and (
            len(markdown_to_html(candidate)) + reserve > max_len
            or (_HEADING.match(para) and len(markdown_to_html(current)) + reserve > room // 2)
        ):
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
    return [head + (f"<b>({i}/{total})</b> " if total > 1 else "") + markdown_to_html(chunk) for i, chunk in enumerate(chunks, 1)]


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
        try:
            r = await self._client.post(API.format(token=self._token, method=method), json=payload or {})
        except httpx2.HTTPError as e:
            # a transport error's message carries the request URL — the token in it. Never let one
            # out raw: the daemon's poller logs what it catches, and a logger at INFO prints every
            # request line with `/bot<token>/…` (2026-12-03, seen in the container's log on a 409)
            raise TelegramError(f"{method}: {type(e).__name__}") from None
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

    async def get_file(self, file_id: str) -> str | None:
        """A file's path on Telegram's file server (`getFile`); None when the Bot API has none."""
        result = await self._call("getFile", {"file_id": file_id})
        return result.get("file_path") if isinstance(result, dict) else None

    async def download(self, file_path: str) -> bytes:
        """The file's bytes (a photo sent to the chat, 2026-12-08). An error names the method and the type only."""
        try:
            r = await self._client.get(FILE_API.format(token=self._token, path=file_path))
        except httpx2.HTTPError as e:
            raise TelegramError(f"file: {type(e).__name__}") from None
        if r.status_code != 200:
            raise TelegramError(f"file: HTTP {r.status_code}")
        return r.content

    async def get_updates(self, offset: int | None, long_poll: int) -> list[dict[str, Any]]:
        return await self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": long_poll,  # server-side long-poll duration
                "allowed_updates": ["message", "edited_message", "callback_query"],
            },
        )

    async def send_message(self, chat_id: str, text: str, reply_markup: dict[str, Any] | None = None) -> dict[str, Any]:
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
        return bool(await self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}))

    async def answer_callback_query(self, callback_id: str, text: str | None = None) -> bool:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        return bool(await self._call("answerCallbackQuery", payload))

    async def set_my_commands(self, commands: list[dict[str, str]], scope: str = "", chat_id: str | int | None = None) -> bool:
        """The bot's menu (the `/` list in the client): the default scope when `scope` is empty, else that
        scope's list — `chat` + `chat_id` is the narrowest, the one a private chat reads before every
        other (`delete_my_commands`). Replaced whole. False on a failure — the menu is a convenience,
        never worth a start."""
        payload: dict[str, Any] = {"commands": commands}
        if scope:
            payload["scope"] = {"type": scope, **({"chat_id": chat_id} if chat_id is not None else {})}
        try:
            return bool(await self._call("setMyCommands", payload))
        except TelegramError:
            return False

    async def delete_my_commands(self, scope: str, chat_id: str | int | None = None) -> bool:
        """One scope's list, dropped whole. A client reads the narrowest scope that has a list before the
        default one — the list an older bridge left in `all_private_chats` is what a private chat showed
        while ours sat unseen in the default scope (2026-12-05), and its per-chat list (`chat` + the
        `chat_id`) outranks them all. False on a failure: the next start tries."""
        target: dict[str, Any] = {"type": scope}
        if chat_id is not None:
            target["chat_id"] = chat_id
        try:
            return bool(await self._call("deleteMyCommands", {"scope": target}))
        except TelegramError:
            return False

    async def send_chat_action(self, chat_id: str, action: str = "typing") -> bool:
        try:
            return bool(await self._call("sendChatAction", {"chat_id": chat_id, "action": action}))
        except TelegramError:
            return False  # informational only

    async def send_document(self, chat_id: str, name: str, content: bytes, caption: str = "") -> int:
        """A file to the chat, as a document (a turn's diff, 2026-12-12): multipart — the one request that is
        not JSON — with the same error shape as `_call`. Returns the message's id."""
        data: dict[str, Any] = {"chat_id": chat_id, "disable_web_page_preview": "true"}
        if caption:
            data["caption"] = caption
        try:
            r = await self._client.post(
                API.format(token=self._token, method="sendDocument"),
                data=data,
                files={"document": (name, content, "text/plain; charset=utf-8")},
            )
        except httpx2.HTTPError as e:
            raise TelegramError(f"sendDocument: {type(e).__name__}") from None
        if r.status_code != 200:
            raise TelegramError(f"sendDocument: HTTP {r.status_code}")
        answer = r.json()
        if not answer.get("ok"):
            raise TelegramError(f"sendDocument: {answer.get('description') or 'unknown error'}")
        return int((answer.get("result") or {}).get("message_id") or 0)

    async def set_message_reaction(self, chat_id: str, message_id: int, emoji: str) -> bool:
        """A reaction on a message — the bot's receipt. Bots may use a fixed emoji set (🫡 is on it,
        ✅ is not); an old or already-reacted message answers 4xx, which is only worth a False."""
        try:
            return bool(
                await self._call(
                    "setMessageReaction", {"chat_id": chat_id, "message_id": message_id, "reaction": [{"type": "emoji", "emoji": emoji}]}
                )
            )
        except TelegramError:
            return False
