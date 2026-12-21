"""metro's Telegram MCP server as a long-lived HTTP daemon (the dockerised one).

    docker compose up -d telegram            # 127.0.0.1:8765/mcp, streamable HTTP

One process, one bot token, any number of metro instances and Claude Code sessions as clients:

- **sending** is per call: `send_telegram(text, header, session)` goes to the user's chat, the first
  line always the instance's name (`header`), markdown converted (`telegram_api.markdown_to_html`,
  GFM tables as aligned blocks, 3800-char parts).
- **the poll** is the daemon's: Telegram allows one long-poller per bot token, so the poller task
  here is the only one, and `poll_telegram(session)` reads from an in-memory queue — filtered by
  the router. A second poller (`metro mcp telegram --poll` beside this container) would be a 409:
  `telegram_ui` starts none when `TELEGRAM_MCP_URL` is set.
- **routing** (`Router`): a reply to a message an instance sent goes to that instance (the daemon
  sees every send: `sent: {message_id → session}`); a message that replies to nothing goes to the
  *default* session of its chat (the first to appear, or the one `/sessions` picked); a callback
  goes to the session whose `ask_permission` posted the message it taps (that send is recorded
  too — the button data stays the caller's `<decision>:<call id>`). A session is *live* while it
  polls (a heartbeat on every `poll_telegram`); silent for `SESSION_TTL_S`, it leaves the list. A busy
  poll — a heartbeat — takes the session's taps and nothing else: an ask waits on its tap, its
  messages wait for the turn — the chat is told (`_say_queued`), and `/sessions` marks it.
- **the bot's own commands** are answered here, not by any instance: `/sessions` (an inline keyboard
  of the live ones; a tap makes it the default), `/allow <id|@name>` and `/revoke <id|@name>` —
  admin-only: the first whitelisted user is the admin.
- **the whitelist**: only Telegram *users* in `whitelist.json` (the volume) are served; anyone else
  is dropped without a reply — the offset still advances, so nothing piles up. Seeded on first
  start from `TELEGRAM_ALLOWED_USERS` and from today's `~/.metro/telegram_chat_id` (a private
  chat's id is its user's id), so the current user is never locked out. `@name` resolves through
  the users the bot has *seen* (Telegram does not resolve arbitrary usernames).
- **state on the volume** (`~/.metro/telegram/` by default): `offset.json` (the poller's, saved
  after every batch `poll_telegram` returns — a restart replays at most that batch, never a day),
  `whitelist.json`, `sessions.json` (the default per chat), `sent.json` (the sends: a tap on an old
  button reaches the session that posted it, across a restart).

The token is the environment's (`METRO_BOT_TOKEN`), never in the image or on disk here.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from metro import __version__
from metro.telegram_api import TelegramAPI, TelegramError, code_span, markdown_to_html, redact, resolve_proxy, resolve_token, split_parts
from metro.telegram_mcp import ASK_DESCRIPTION, CLOSED_NOTE, POST_STATUS_DESCRIPTION, TelegramState
from metro.types import MAX_IMAGE_B64

log = logging.getLogger("metro.telegram")

SESSION_TTL_S = 600  # a session silent for this long leaves /sessions
BUSY_TTL_S = 3600  # a busy one is kept this long: its turn is not the daemon's to time out
SENT_MAX = 4000  # message ids remembered for reply-to routing; older replies fall to the default
ROUTED_TIMEOUT_S = 120  # an update nobody claims for this long is answered in the chat: no instance picked it up
# `getUpdates`' timeout: how long Telegram holds a poll with nothing to deliver. It is the worst-case
# delivery latency too (the user, 2026-12-06: "The sweep is too long, it took about 20 seconds between
# tg delivery & repl response" — a message landing just after a 25 s poll began waited it out). 3 s:
# the poll re-issues at once when a batch comes back, and an idle second costs nothing.
LONG_POLL_S = 3
MENU_ATTEMPTS = 5  # `setMyCommands` at start: retried with a backoff, in a task of its own
MENU_RETRY_S = 2.0
MENU_MAX_PROMPTS = 64  # Telegram keeps at most 100 commands a scope: the bot's twelve, then this many prompts
MENU_MAX_CMDS = 100
# The scopes an older bridge may have left its list in: a client reads the narrowest scope with a list
# before the default one, so the old claude-tg menu (`/sessions — List running Claude sessions`) is what a
# private chat showed while ours sat unseen in the default scope (2026-12-05). Dropped at start, and the
# per-chat lists too (`chat` + each known chat): that scope outranks every other, and it was where the
# old bridge's list actually was — the first fix dropped the three `all_*` and the chat kept showing it.
MENU_SCOPES = ("all_private_chats", "all_group_chats", "all_chat_administrators")
TYPING_EVERY_S = 4.0  # `sendChatAction(typing)` lives ~5 s on the client: refreshed while a session is busy
# The commands that without an argument open a picker, a float or a TTY-only viewer in the REPL: over
# Telegram there is nothing to show them in, and the instance would sit waiting on a prompt nobody
# sees. Refused by the daemon before they are routed (claude-tg's BLOCKED_COMMANDS, 2026-12-03);
# with an argument they set directly and go through (`/effort low`, `/theme monokai`, `/keys vi`).
BLOCKED_COMMANDS = frozenset({"permissions", "agents", "mcp", "hooks", "doctor", "export", "queue"})
BLOCKED_BARE = frozenset({"effort", "theme", "keys"})

# The bot's own commands: `setMyCommands` at start (the `/` menu of the client), `/help`, and the
# dispatch of the ones the daemon answers itself. The instance's (`/new`, `/cd`, `/mode`…) go on to
# it untouched — they are its front-end's to run (`telegram_ui.TelegramFrontend._command`), but
# listed here so the menu and `/help` name them. `(name, description, handled-here)`. `/status` is the
# session's own answer since 2026-12-19 (the user: "rebuild daemon to use new /status. rename previous tg
# /status command to /metro_status"): the harness's one line kept under the new name.
BOT_COMMANDS: tuple[tuple[str, str, bool], ...] = (
    ("start", "bind this chat to a metro session and show its commands", False),
    ("new", "a fresh session in the same directory", False),
    ("cd", "work in another allowed directory (next prompt: a new session)", False),
    ("mode", "permission mode: auto | ask | yolo | read-only (bare: a keyboard)", False),
    ("stop", "cancel the running turn", False),
    ("metro_status", "the harness's one line: the running turn, model and cost", False),
    ("status", "the current status, answered from the session's transcript — a side question, nothing kept", False),
    ("usage", "this session's turns, tokens and cost", False),
    ("sessions", "the live instances — pick which one gets new messages", True),
    ("resume", "resume a saved session of this directory (id, or the latest)", False),
    ("oneshot", "ask outside the session; nothing is kept", False),
    ("help", "the commands", True),
)


def help_text() -> str:
    """The bot's commands, one a line: the daemon's and the instance's alike — `/help` said only the
    instance's and a user looking for `/sessions` found nothing (2026-12-04). The instance's own
    `/help` (`telegram_ui.HELP`) says the same, built from this list: one source for both texts."""
    lines = [f"`/{name}` {desc}" for name, desc, _ in BOT_COMMANDS]
    lines.append("anything else is a prompt to the instance")
    return "\n".join(lines)


def is_status(text: str) -> bool:
    """A `/status` message (`/status@bot focus` too): the one command a busy session takes under its turn —
    answered beside it, never waiting for it (2026-12-19, the user: "make /status be sent out-of-band")."""
    head = text.strip().split(maxsplit=1)[0].lower() if text.strip() else ""
    return head.split("@")[0] == "/status"


def turn_age(seconds: float | None) -> str:
    """How long a session has been in a turn, as the chat reads it (`7 h 50 min`, `48 min`, `under a minute`);
    empty when the daemon cannot know — its row was born busy, the daemon restarted under the turn."""
    if seconds is None:
        return ""
    if seconds < 60:
        return "under a minute"
    hours, minutes = int(seconds // 3600), int(seconds % 3600 // 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h" + (f" {minutes} min" if hours < 10 and minutes else "")


def menu_command(name: str, description: str) -> dict[str, str] | None:
    """A bot-command entry as Telegram takes it: the name lowercase `a-z0-9_`, 1 to 32 characters; the
    description on one line, 3 to 256. None for a name it would refuse: a command is lost, never the
    list (`setMyCommands` rejects a whole list over one entry)."""
    name = name.lstrip("/").lower()
    if not 1 <= len(name) <= 32 or not all(c.isascii() and (c.isalnum() or c == "_") for c in name):
        return None
    desc = " ".join(description.split())[:256]
    return {"command": name, "description": desc if len(desc) >= 3 else f"{desc} —".ljust(3)}


def chat_menu(commands: tuple[tuple[str, str, bool], ...], prompts: list[tuple[str, str]]) -> list[dict[str, str]]:
    """A chat's `/` menu: the bot's commands, then the default session's MCP prompts as commands
    (`server_prompt`, `McpPrompt.flat`: the spelling Telegram's names are made of). The first
    `MENU_MAX_PROMPTS` prompts, in the order the session listed them; a name Telegram would refuse is
    left out, never the list. Empty `prompts`: the bot's alone, the default scope's list, unchanged."""
    entries = [e for e in (menu_command(n, d) for n, d, _ in commands) if e is not None]
    entries += [e for e in (menu_command(f"/{n}", d) for n, d in prompts[:MENU_MAX_PROMPTS]) if e is not None]
    return entries


class Store:
    """JSON files on the volume, written atomically (a temp file and a rename)."""

    def __init__(self, dir_: Path) -> None:
        self.dir = dir_
        dir_.mkdir(parents=True, exist_ok=True)

    def read(self, name: str, default: Any) -> Any:
        try:
            return json.loads((self.dir / name).read_text())
        except (OSError, ValueError):
            return default

    def write(self, name: str, data: Any) -> None:
        tmp = self.dir / f"{name}.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        tmp.replace(self.dir / name)


class Whitelist:
    """The Telegram users the bot serves: `{id: {username, name, added_by, at}}` on the volume,
    seeded from the env (`TELEGRAM_ALLOWED_USERS`: ids or @names, comma-separated) and from the old
    chat-id file on first start. The first id is the admin. Non-whitelisted users are dropped
    silently. `seen` remembers every user who wrote (id → username), so `/allow @name` resolves."""

    def __init__(self, store: Store, *, seed: tuple[str, ...] = (), chat_id_file: Path | None = None) -> None:
        self.store = store
        self.users: dict[str, dict[str, Any]] = {str(k): v for k, v in (store.read("whitelist.json", {}) or {}).items()}
        self.seen: dict[str, str] = {}
        for entry in seed:
            self.add(entry, added_by="env")
        if chat_id_file is not None and not self.users:
            try:
                chat_id = chat_id_file.read_text().strip()
            except OSError:
                chat_id = ""
            if chat_id:
                self.add(chat_id, added_by="chat-id file")

    @property
    def admin(self) -> str | None:
        return next(iter(self.users), None)

    def allows(self, user_id: str) -> bool:
        return user_id in self.users

    def add(self, who: str, *, added_by: str, name: str = "") -> str | None:
        """`who`: an id, or `@name`/`name` resolved through `seen`. The id, or None when unknown."""
        user_id = who.strip().lstrip("@")
        if not user_id.isdigit():
            user_id = next((i for i, u in self.seen.items() if u.lower() == user_id.lower()), "")
        if not user_id.isdigit():
            return None
        self.users.setdefault(user_id, {"username": self.seen.get(user_id, ""), "name": name, "added_by": added_by, "at": int(time.time())})
        self.store.write("whitelist.json", self.users)
        return user_id

    def revoke(self, who: str) -> str | None:
        user_id = who.strip().lstrip("@")
        if not user_id.isdigit():
            user_id = next((i for i, u in self.seen.items() if u.lower() == user_id.lower()), "")
        if user_id in self.users:
            del self.users[user_id]
            self.store.write("whitelist.json", self.users)
            return user_id
        return None

    def remember(self, user_id: str, username: str) -> None:
        if username:
            self.seen[str(user_id)] = username.lstrip("@")


class Router:
    """Who gets an update. Pure logic over the daemon's tables; no I/O.

    `sent` maps a message id to the session that sent it (the daemon records every send); a reply
    to one of those goes to that session. Anything else goes to the chat's default session — the
    first to register there, or the one `/sessions` picked — and, with no default yet, to whoever
    claims it first (the first reader that asks). A callback goes by its message first: the ask
    that posted it is a recorded send. Only a tap on a message the daemon does not remember falls
    back to a session named in the data (`<session>:<data>`) — a button's own `<decision>:<call
    id>` read that way went to a session called `allow` (2026-12-04).
    """

    def __init__(
        self, defaults: dict[str, str] | None = None, live: Callable[[], set[str]] | None = None, sent: dict[int, str] | None = None
    ) -> None:
        self.sent: dict[int, str] = dict(sent or {})  # what a restart remembered (`sent.json`): old buttons work
        self.defaults: dict[str, str] = dict(defaults or {})
        self.queue: list[dict[str, Any]] = []  # shaped updates, routed or not yet
        self.claimed: set[int] = set()  # update ids handed out
        self.live = live  # which sessions are live, or None: every default counts (the tests')
        self.persist: Callable[[dict[int, str]], None] | None = None  # the daemon's: `sent.json` after every send
        self.pending: dict[str, list[dict[str, Any]]] = {}  # session -> what it took and has not acknowledged
        self.taken_by: dict[str, str] = {}  # session -> the client (a connection's id) that took it
        self.awaiting: dict[int, str] = {}  # the messages that await a typed reply (`force_reply`): id -> session
        self.taken: dict[tuple[str, int], str] = {}  # (chat, message id) -> the session that took it: an edit of it goes there
        self.closed: dict[int, None] = {}  # the question messages edited with their buttons cleared: a reply to one is said, never routed

    def record_send(self, message_id: int, session: str) -> None:
        self.sent[message_id] = session
        if len(self.sent) > SENT_MAX:
            for key in list(self.sent)[: len(self.sent) - SENT_MAX]:
                del self.sent[key]
        if self.persist is not None:
            self.persist(self.sent)

    def await_reply(self, message_id: int, session: str) -> None:
        """A message was sent that awaits a typed reply (the Question tool's `Type something`): the reply
        to it is the session's under a running turn too (`take_callbacks`). Memory only: after a restart
        no question waits, and a late reply to such a message routes as any message and is the next prompt."""
        self.awaiting[message_id] = session
        for key in list(self.awaiting)[: max(0, len(self.awaiting) - SENT_MAX)]:
            del self.awaiting[key]

    def close(self, message_id: int) -> None:
        """A question's message was edited with its buttons cleared: it awaits nothing from now on, and a reply
        to it is answered in the chat, never routed (2026-12-08: the other side's answer of a both-sides menu
        came back as the next prompt). The last `SENT_MAX` only, as the routing table."""
        self.awaiting.pop(message_id, None)
        self.closed[message_id] = None
        for key in list(self.closed)[: max(0, len(self.closed) - SENT_MAX)]:
            del self.closed[key]

    def is_closed(self, message_id: int | None) -> bool:
        return message_id is not None and message_id in self.closed

    def register(self, session: str, chat_id: str) -> None:
        """A live session of a chat is its default when the chat has none — or has one whose instance
        is gone: what arrived unrouted meanwhile is its too. Until 2026-12-06 the first of a chat stayed
        the default for the table's life (`setdefault`): a new day's metro was a new session, the chat's
        plain messages kept going to yesterday's, unrouted — and while today's REPL sat mid-turn (its
        heartbeat takes taps, never unrouted messages) the 120 s sweep answered "No metro instance took
        …" (the user, two days running). A live default is never displaced: `/sessions` is the user's word."""
        current = self.defaults.get(chat_id)
        if current is not None and (self.live is None or current in self.live()):
            return
        self.defaults[chat_id] = session
        for upd in self.queue:
            if upd.get("chat_id") == chat_id and upd["kind"] == "message" and "session" not in upd:
                upd["session"] = session

    def set_default(self, chat_id: str, session: str) -> None:
        self.defaults[chat_id] = session

    def route(self, upd: dict[str, Any], chat_id: str) -> str | None:
        """The session an update is for, or None: unrouted (claimed by the first reader)."""
        if upd["kind"] == "callback":
            owner = self.sent.get(upd.get("message_id"))
            if owner is not None:
                return owner
            if ":" in upd.get("data", ""):
                return upd["data"].split(":", 1)[0]
        reply_to = upd.get("reply_to")
        if reply_to is not None and reply_to in self.sent:
            return self.sent[reply_to]
        default = self.defaults.get(chat_id)
        # a default whose instance is gone must not hold the chat's messages hostage: they go
        # unclaimed, for a fresh receiver's empty-session poll to take (a stale `probe` default
        # answered every message with "No metro instance took …" for an evening, 2026-12-03)
        if default is not None and self.live is not None and default not in self.live():
            return None
        return default

    def push(self, upd: dict[str, Any], chat_id: str) -> None:
        session = self.route(upd, chat_id)
        if session is not None:
            upd["session"] = session
        upd["queued_at"] = time.monotonic()
        self.queue.append(upd)

    def replace_queued(self, rec: dict[str, Any]) -> dict[str, Any] | None:
        """The user edited a message still waiting on the queue (N10, 2026-12-19): its record takes the new
        words and its place in line — the model reads one message, not the old and the new. None when no
        queued message has that id: taken already, or a message sent before the daemon's start."""
        for u in self.queue:
            if u.get("kind") == "message" and u.get("chat_id") == rec.get("chat_id") and u.get("message_id") == rec.get("message_id"):
                u["text"] = rec.get("text", "")
                return u
        return None

    def taker_of(self, rec: dict[str, Any]) -> str | None:
        """The session that took the message `rec` edits — None when none did that the daemon remembers."""
        return self.taken.get((rec.get("chat_id"), rec.get("message_id")))

    def expired(self, now: float | None = None, timeout: float = ROUTED_TIMEOUT_S) -> list[dict[str, Any]]:
        """The updates nobody claimed within `timeout`: off the queue, for the daemon to answer.
        Only the unclaimed — a routed one whose session is gone is `orphaned`'s."""
        now = time.monotonic() if now is None else now
        gone = [u for u in self.queue if "session" not in u and now - u["queued_at"] > timeout]
        self.queue = [u for u in self.queue if u not in gone]
        return gone

    def orphaned(self, live: set[str]) -> list[dict[str, Any]]:
        """The updates routed to a session that is no longer live: off the queue. A busy instance keeps
        beating (its poll ends every 50 s), so `live` is the truth about who can still take them.
        A session's pending ones go back on the queue first: its instance was last seen alive when it
        took them, and never came back — they are queued, unrouted, for whoever is next."""
        gone_pending = [dict(u, session=None) for s, pend in self.pending.items() if s not in live for u in pend]
        for u in gone_pending:
            u.pop("session", None)
            u.pop("queued_at", None)
            u["queued_at"] = time.monotonic()
        self.queue = gone_pending + self.queue
        for s in [s for s in self.pending if s not in live]:
            self.pending.pop(s, None)
            self.taken_by.pop(s, None)
        gone = [u for u in self.queue if u.get("session") and u["session"] not in live]
        self.queue = [u for u in self.queue if u not in gone]
        return gone

    def take(self, session: str, client: str = "") -> list[dict[str, Any]]:
        """This session's updates: routed to it, or unclaimed ones — claimed here, once.

        What it takes is kept as pending until the same client asks again (it is alive and has run
        them); a *different* client for the session — the successor of a process that restarted
        between the taking and the running ("Why not max effort?", taken 16 s before a restart,
        2026-12-05) — gets the pending back first. No client named (a client from before, the tests'):
        taken and done, as it was."""
        mine = []
        if client and self.pending.get(session) and self.taken_by.get(session) != client:
            mine += self.pending.pop(session)  # the one that took them never came back to say so
        elif client:
            self.pending.pop(session, None)  # the same client asks again: what it took before was run
        for upd in self.queue:
            if upd.get("session") == session:
                mine.append(upd)
            elif "session" not in upd and id(upd) not in self.claimed:
                upd["session"] = session
                self.claimed.add(id(upd))
                mine.append(upd)
        self.queue = [u for u in self.queue if u not in mine]
        for u in mine:
            if u.get("kind") == "message":  # remembered, so an edit of it finds the instance that holds it (`taker_of`)
                self.taken[(u.get("chat_id"), u.get("message_id"))] = session
        for key in list(self.taken)[: max(0, len(self.taken) - SENT_MAX)]:
            del self.taken[key]
        if client:
            self.pending[session] = (self.pending.get(session) or []) + mine
            self.taken_by[session] = client
        return mine

    def under_a_turn(self, u: dict[str, Any], session: str) -> bool:
        """What a busy session's heartbeat takes now (`take_callbacks`): its taps, the typed reply to a message
        that awaits one, its `/status` — and its plain messages (2026-12-19, the user: "why does this message not
        being added to running queue, like it does from repl?"). The REPL's rule since 12-09 is that a plain message
        under a turn joins it (`inject`); until now the daemon kept it for the turn's end, so the rule never ran:
        the user typed at a phone and watched a 108-minute turn end before the words reached the model. A
        `/command` or `! shell` still waits: nothing of them can be injected, as at the terminal."""
        if u["kind"] != "message":
            return u["kind"] == "callback"
        if u.get("edited"):
            return True  # the edit of a message the session took: it says where that one waits (`_command_or_queue`)
        text = str(u.get("text") or "")
        if self.awaiting.get(u.get("reply_to")) == session or is_status(text):
            return True
        return bool(text) and not text.startswith(("/", "!"))  # a plain message joins the turn, as a typed one does

    def take_callbacks(self, session: str) -> list[dict[str, Any]]:
        """The taps routed to a *busy* session, the replies to its messages that await one (a question's
        `Type something`, 2026-12-07) and its `/status` (2026-12-19: out-of-band, answered beside the turn):
        its ask waits on the first two, so a heartbeat takes them and leaves the rest (the turn is not
        reading). Never an unclaimed one. Only those: a reply to any other message of the session's — a
        follow-up quoting the turn's answer — stays queued, the next prompt."""

        mine = [u for u in self.queue if u.get("session") == session and self.under_a_turn(u, session)]
        self.queue = [u for u in self.queue if u not in mine]
        return mine


class Sessions:
    """The live instances: `{session: {name, chat_id, last_seen, busy}}`, a heartbeat on every poll."""

    def __init__(self, ttl: float = SESSION_TTL_S) -> None:
        self.ttl = ttl
        self.table: dict[str, dict[str, Any]] = {}

    def beat(
        self,
        session: str,
        name: str,
        chat_id: str,
        *,
        busy: bool = False,
        commands: list[tuple[str, str]] | None = None,
        chosen: bool = False,
    ) -> None:
        row = self.table.get(session)
        was_busy = bool(row and row.get("busy"))
        busy = busy or was_busy
        # when its turn began, as the daemon can know it: the beat that first found it busy — `/sessions` and
        # the queue notice say how long (`turn_seconds`). Kept across the beats; a row born busy knows nothing
        # (the daemon restarted under the turn): None, never a number that undersays the turn's age
        if not busy:
            since = None
        elif was_busy:
            since = (row or {}).get("busy_since")
        else:
            since = None if row is None else time.monotonic()
        self.table[session] = {
            "name": name,
            "chosen": bool(chosen),  # a send's header chose it; False: offered by a poll, or a fallback
            "chat_id": chat_id,
            "last_seen": time.monotonic(),
            "busy": busy,
            "busy_since": since,
            # the session's commands, as its instance reports them on every beat (`commands=`: an MCP
            # prompt a `server_prompt`); None until it said — an older client, or one with none
            "commands": list(commands) if commands is not None else (row or {}).get("commands"),
        }

    def idle(self, session: str) -> None:
        if session in self.table:
            self.table[session]["busy"] = False

    def turn_seconds(self, session: str) -> float | None:
        """How long the session has been in a turn; None when it is idle, or when the daemon cannot know."""
        row = self.table.get(session)
        if not row or not row.get("busy") or row.get("busy_since") is None:
            return None
        return time.monotonic() - row["busy_since"]

    def live(self, chat_id: str | None = None) -> list[tuple[str, dict[str, Any]]]:
        # a busy session's liveness outlives the idle TTL: it is in a turn, and a turn can be long — its
        # heartbeat keeps it fresh, but one missed beat past 600 s must not make its chat's messages
        # "routed to nobody" (2026-12-05: a mid-turn message was swept as unclaimed after two minutes
        # because the daemon had aged its session out). A busy row is kept for BUSY_TTL_S.
        now = time.monotonic()
        for s in [s for s, v in self.table.items() if now - v["last_seen"] > (BUSY_TTL_S if v.get("busy") else self.ttl)]:
            del self.table[s]
        return [(s, v) for s, v in self.table.items() if chat_id is None or v["chat_id"] == chat_id]


def _touch(
    router: Router,
    sessions: Sessions,
    session: str,
    name: str,
    chat: str,
    *,
    busy: bool = False,
    commands: list[tuple[str, str]] | None = None,
    chosen: bool = False,
) -> None:
    """A session is live in a chat: its heartbeat, and — the first of a chat — its default (until
    `/sessions` says otherwise). What every tool with a `session` does first."""
    router.register(session, chat)
    sessions.beat(session, name, chat, busy=busy, commands=commands, chosen=chosen)


def named(sessions: Sessions, session: str, offered: str) -> str:
    """The name a session is touched under when the touch has none of its own (a poll's, a send with no
    header): what the row has, unless that is a fallback — its raw id, the daemon's default — then the
    offered one. A name a send *chose* is kept by its caller (`chosen=True`), never through here. Until
    2026-12-21 a row born from a poll (the first touch of every terminal session, which carries no header)
    stayed its raw id in `/sessions`, and one born from an unnamed send stayed "metro"."""
    current = sessions.table.get(session, {}).get("name") or ""
    return current if current and current not in (session, "metro") else offered


class Daemon(TelegramState):
    """The tools over the daemon's tables instead of one chat id: the user is the whitelist's, the
    chat is the one a whitelisted user last wrote from (a private chat per user; groups: the
    chat itself), the header is always the instance's name, every send is recorded for routing."""

    def __init__(self, api: TelegramAPI, store: Store, whitelist: Whitelist, router: Router, sessions: Sessions) -> None:
        super().__init__(api)
        self.store = store
        self.whitelist = whitelist
        self.router = router
        self.sessions = sessions
        self.chats: dict[str, str] = store.read("chats.json", {})  # user id → the chat to answer in; kept across restarts
        self._fire: set[asyncio.Future[Any]] = set()  # fire-and-forget sends, kept so none is collected mid-flight
        self.offset: int | None = store.read("offset.json", None)
        self.store = store
        self.busy_chats: dict[str, float] = {}  # chat → when `typing` was last sent there (a busy session's)
        self.chat_menus: dict[str, str] = {}  # chat → the command list last pushed to its scope (as JSON): sent again only when it changes

    # -- the user -------------------------------------------------------------------------------

    def note_user(self, user: dict[str, Any], chat_id: str) -> None:
        uid = str(user.get("id", ""))
        self.whitelist.remember(uid, user.get("username") or "")
        if uid and self.whitelist.allows(uid) and self.chats.get(uid) != chat_id:
            self.chats[uid] = chat_id
            self.store.write("chats.json", self.chats)  # a restart must not forget where to answer (2026-12-03)
            # its own command list dropped — the narrowest scope, where an older bridge left its list
            # (2026-12-05); from a sync caller with no loop (the tests) the next start's set_menu does it
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return  # no loop here (a sync caller, the tests): the next start's set_menu drops it
            task = loop.create_task(self.drop_chat_menu(chat_id))
            self._fire.add(task)  # kept so none is collected mid-flight
            task.add_done_callback(self._fire.discard)

    async def drop_chat_menu(self, chat_id: str) -> None:
        """A chat just remembered: its own command list dropped — the narrowest scope, read before every
        other; the old claude-tg bridge left its list exactly there (2026-12-05)."""
        try:
            await self.api.delete_my_commands("chat", chat_id)
        except TelegramError:
            pass  # the next start's set_menu tries again
        self.chat_menus.pop(chat_id, None)  # what Telegram holds there is unknown now: the next push sends

    def chat_prompts(self, chat_id: str) -> list[tuple[str, str]]:
        """The commands of a chat's default session — its MCP prompts, `server_prompt` — as its instance
        reported them on its last beat; none without a default, or from an instance that said nothing
        yet. The chat's menu follows `/sessions`: the default is the session new messages go to."""
        default = self.router.defaults.get(chat_id)
        row = self.sessions.table.get(default or "")
        return list(row.get("commands") or []) if row else []

    async def refresh_chat_menu(self, chat_id: str) -> bool:
        """The chat's own command list (`scope: chat`, the narrowest — what a private chat reads before
        every other): the bot's commands and its default session's prompts. Sent when it differs from
        the last one pushed; with no prompts nothing is sent and the default scope's list is what the
        chat reads. A failure forgets what was pushed: the next beat sends again."""
        prompts = self.chat_prompts(chat_id)
        if not prompts:
            return True
        commands = chat_menu(BOT_COMMANDS, prompts)
        if len(commands) > MENU_MAX_CMDS:
            commands = commands[:MENU_MAX_CMDS]
        shown = json.dumps(commands, ensure_ascii=False, sort_keys=True)
        if self.chat_menus.get(chat_id) == shown:
            return True
        if await self.api.set_my_commands(commands, "chat", chat_id):
            self.chat_menus[chat_id] = shown
            log.info("menu: %d command(s) for chat %s, %d of them the default session's prompts", len(commands), chat_id, len(prompts))
            return True
        self.chat_menus.pop(chat_id, None)
        return False

    async def drop_stale_chat_menu(self, chat_id: str) -> None:
        """A chat whose default session has no prompts any more (a `/sessions` tap, the session gone): its
        own list dropped, so the default scope's is what it reads again."""
        if chat_id in self.chat_menus:
            self.chat_menus.pop(chat_id, None)
            await self.drop_chat_menu(chat_id)

    def current_chat_id(self) -> str | None:  # the write tools' "where to": the newest whitelisted user's chat
        return next(reversed(self.chats.values()), None)

    async def say(self, chat_id: str, markdown: str) -> dict[str, Any]:
        """The daemon's own words to a chat: Markdown through the one conversion, as every tool's. Sent
        raw before, a `<` in a `/allow <x>` argument was an unsupported tag to Telegram — a 400 that
        lost the reply (2026-12-04)."""
        return await self.api.send_message(chat_id, markdown_to_html(markdown))

    def _allow(self, chat_id: str) -> bool:
        return chat_id in self.chats.values()  # the poller filters by user, see `shape`

    def shape(self, upd: dict[str, Any]) -> list[dict[str, Any]]:
        """The poller's filter: whitelisted users only, dropped silently otherwise; the shaped
        record carries `from`, `reply_to`, and, for a callback, the session its data names."""
        msg = upd.get("message") or upd.get("edited_message")
        cb = upd.get("callback_query")
        user = (msg or cb or {}).get("from") or {}
        chat_id = str(((msg or {}).get("chat") or (cb or {}).get("message", {}).get("chat") or {}).get("id", ""))
        self.note_user(user, chat_id)
        uid = str(user.get("id", ""))
        if not uid or not self.whitelist.allows(uid):
            # silent to the sender (a stranger learns nothing), said to the admin: the old bridge
            # dropped a whole evening of messages this way with nothing in its log (2026-12-03)
            log.info("dropped update %s from user %s (@%s): not whitelisted", upd.get("update_id"), uid or "?", user.get("username") or "-")
            return []
        log.info(
            "update %s from %s: %s",
            upd.get("update_id"),
            uid,
            (msg or {}).get("text") or (cb or {}).get("data") or (msg or {}).get("caption") or "?",
        )
        if msg:
            rec = {
                "kind": "message",
                "chat_id": chat_id,
                "from": uid,
                "message_id": msg["message_id"],
                "text": msg.get("text") or "",
                "date": msg.get("date"),
            }
            if (reply := msg.get("reply_to_message")) is not None:
                rec["reply_to"] = reply.get("message_id")
            if upd.get("edited_message") is msg:
                rec["edited"] = True  # the user changed a message: its queued record is replaced, never a second one (N10)
            rec["update_id"] = upd.get("update_id")
            return [rec]
        if cb:
            return [
                {
                    "kind": "callback",
                    "callback_id": str(cb["id"]),
                    "chat_id": chat_id,
                    "from": uid,
                    "message_id": (cb.get("message") or {}).get("message_id"),
                    "data": cb.get("data") or "",
                }
            ]
        return []

    async def react(self, message_id: int | None, emoji: str = "🫡") -> None:
        """The receipt: a reaction on the message the daemon took (🫡 is on Telegram's bot whitelist).
        Informational — a failure (an old message, a reaction already set) is not worth a word."""
        if message_id is None:
            return
        chat = self.current_chat_id()
        if chat:
            with contextlib.suppress(TelegramError):
                await self.api.set_message_reaction(chat, message_id, emoji)

    # -- the tools' bodies ----------------------------------------------------------------------

    def header_for(self, user_header: str | None) -> str | None:
        return (user_header or "metro").strip()  # plain text: split_parts bolds it; always the instance's name

    async def send(self, text: str, header: str | None = None, session: str = "") -> str:
        """The base `send`'s parts, each one's message id recorded for routing: a reply to any of
        them goes back to `session`. `session` empty: an anonymous sender (no replies routed)."""
        text = (text or "").strip()
        if not text:
            raise ToolError("error: empty text")
        chat_id = self.current_chat_id()
        if not chat_id:
            raise ToolError("error: no whitelisted user has written to the bot yet — message it once")
        parts = split_parts(text, self.header_for(header))
        sent, errors = 0, []
        for part in parts:
            try:
                msg = await self.api.send_message(chat_id, part)
                sent += 1
                if session and msg.get("message_id") is not None:
                    self.router.record_send(int(msg["message_id"]), session)
            except TelegramError as e:
                errors.append(str(e))
        summary = f"sent {sent}/{len(parts)} part(s)" + ("; " + "; ".join(errors) if errors else "")
        if errors:
            raise ToolError(summary)
        return summary

    async def send_file(self, name: str, text: str, session: str = "") -> str:
        """One file as a document (a turn's diff, 2026-12-12): never split — a diff in parts is unreadable. Its
        message id is recorded for routing as a send's is, so a reply to the file comes back to `session`."""
        if not (text or "").strip():
            raise ToolError("error: empty file")
        chat_id = self.current_chat_id()
        if not chat_id:
            raise ToolError("error: no whitelisted user has written to the bot yet — message it once")
        try:
            mid = await self.api.send_document(chat_id, name, text.encode("utf-8"))
        except TelegramError as e:
            raise ToolError(f"error: {redact(str(e))}") from None
        if session and mid:
            self.router.record_send(mid, session)
        return f"sent as {name} (message {mid})"


class TelegramDaemon:
    """The HTTP app: the SDK's `MCPServer` over streamable HTTP, its tools over a `Daemon`, and the
    poller task in the server's lifespan."""

    def __init__(
        self,
        api: TelegramAPI,
        *,
        store_dir: Path,
        seed_users: tuple[str, ...] = (),
        chat_id_file: Path | None = None,
        ttl: float = SESSION_TTL_S,
        long_poll: int = LONG_POLL_S,
    ) -> None:
        from mcp.server import MCPServer

        self.store = Store(store_dir)
        self.whitelist = Whitelist(self.store, seed=seed_users, chat_id_file=chat_id_file)
        self.sessions = Sessions(ttl)
        # what a restart remembered: the sends — a tap on an old ask's button routes to the session that
        # posted it, across a rebuild (the user, 2026-12-06: "got another no metro instance took a button
        # press" — the map was memory-only, so every button from before a restart was dead). JSON keys are
        # strings: back to the ints the router reads
        sent = {int(k): v for k, v in self.store.read("sent.json", {}).items()}
        self.router = Router(self.store.read("sessions.json", {}), live=lambda: {s for s, _ in self.sessions.live()}, sent=sent)
        self.router.persist = lambda sends: self.store.write("sent.json", {str(k): v for k, v in sends.items()})
        self.daemon = Daemon(api, self.store, self.whitelist, self.router, self.sessions)
        self.long_poll = long_poll
        self.wake: asyncio.Event = asyncio.Event()  # set when the poller queues something
        self.mcp = MCPServer("telegram", version=__version__, lifespan=self._lifespan)
        self._tools()

    @contextlib.asynccontextmanager
    async def _lifespan(self, _server: Any) -> AsyncIterator[None]:
        tasks = [asyncio.create_task(self._poller(), name="telegram-poller"), asyncio.create_task(self._typer(), name="telegram-typer")]
        # not awaited: the menu is a call to Telegram, and with the network down it would hold the
        # lifespan — the bind — for the client's whole timeout (the probe daemon's start, 2026-12-04)
        menu = asyncio.create_task(self.set_menu(), name="telegram-menu")
        try:
            yield
        finally:
            for task in (*tasks, menu):
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self.store.write("sessions.json", self.router.defaults)

    async def set_menu(self) -> bool:
        """The client's `/` menu: our list, replaced whole (an older bridge's was still showing, 2026-12-04),
        then the lists left in the other scopes dropped — the `all_*` ones (`MENU_SCOPES`; the default
        scope's is not what a private chat reads while one of those has its own) and each known chat's
        own list, the narrowest scope of all (2026-12-05: the old claude-tg list lived exactly there
        after the first fix). Retried while the set fails — a task of its own, so it never holds the start."""
        for attempt in range(MENU_ATTEMPTS):
            if await self.daemon.api.set_my_commands([e for e in (menu_command(n, d) for n, d, _ in BOT_COMMANDS) if e]):
                for scope in MENU_SCOPES:
                    await self.daemon.api.delete_my_commands(scope)
                self.daemon.chat_menus.clear()  # what the chats' scopes hold is unknown after a restart: pushed again on the next beat
                for chat_id in set(self.daemon.chats.values()):
                    await self.daemon.api.delete_my_commands("chat", chat_id)
                return True
            await asyncio.sleep(MENU_RETRY_S * 2**attempt)
        return False

    async def _poller(self) -> None:
        """The one long-poller per bot token. Errors back off; the offset advances past everything
        received (whitelisted or not), and is saved after every batch a client took. Between polls:
        the messages nobody will take, answered in the chat. A short poll (`LONG_POLL_S`): the worst-case
        delivery latency is its timeout."""
        backoff = 1.0
        while True:
            await self._sweep()
            try:
                updates = await self.daemon.api.get_updates(self.daemon.offset, self.long_poll)
            except TelegramError as e:
                # said, not hidden: a 409 is another poller on the token (the daemon backed off in
                # silence for an hour beside the old bridge, 2026-12-03). The message has no URL.
                log.warning("getUpdates failed (%s); retrying in %.0f s", redact(str(e)), backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 1.0
            for upd in updates:
                self.daemon.offset = int(upd["update_id"]) + 1
                for rec in self.daemon.shape(upd):
                    await self._photo(rec, upd)
                    if not await self._closed_reply(rec):
                        await self._command_or_queue(rec)
            self.wake.set()

    async def _typer(self) -> None:
        """`typing` in every chat with a busy session, every `TYPING_EVERY_S` — its own task: the poller
        sits in a 25 s long poll, and the indicator lives ~5 s on the client."""
        while True:
            try:
                now = time.monotonic()
                for chat in {v["chat_id"] for _, v in self.sessions.live() if v.get("busy")}:
                    if now - self.daemon.busy_chats.get(chat, 0.0) >= TYPING_EVERY_S:
                        await self.daemon.api.send_chat_action(chat)
                        self.daemon.busy_chats[chat] = time.monotonic()
            except TelegramError as e:
                log.warning("typing: %s", redact(str(e)))
            await asyncio.sleep(TYPING_EVERY_S)

    async def _sweep(self) -> None:
        """Between polls (every `long_poll`, at most): the messages that will not be taken — to a
        session that is gone, or claimed by nobody in time — answered in the chat instead of left
        in the void."""
        now = time.monotonic()
        try:
            gone = self.router.orphaned({s for s, _ in self.sessions.live()})
            gone += self.router.expired(now)
            for rec in gone:
                self.store.write("offset.json", self.daemon.offset)
                what = " ".join((rec.get("text") or "a button press").split())[:80]
                # said, not only answered in the chat: which session it was routed to tells a dead
                # inbox (routed, no longer live) from a message nobody wanted (unrouted) — the log
                # could not say which on 2026-12-05
                why = "its session is no longer live" if rec.get("session") else "it was routed to nobody"
                log.info("unclaimed, answered in the chat (%s): %r", why, what)
                # said as each is (the user, 2026-12-18: "there are two running instances"): a message whose
                # session left is not "is one running?" — another instance did not take it either
                tail = (
                    "the session it was sent to is no longer live. `/sessions` lists what runs."
                    if rec.get("session")
                    else "is one running? `/sessions` lists them."
                )
                await self.daemon.say(rec["chat_id"], f"⚠ No metro instance took {code_span(what)} — {tail}")
        except TelegramError as e:
            log.warning("sweep: %s", redact(str(e)))

    async def _photo(self, rec: dict[str, Any], upd: dict[str, Any]) -> None:
        """A photo in the chat is fetched — the Bot API's file server, the daemon's own token, the largest size
        Telegram kept — and rides the record as base64: the client's prompt carries it as a picture (2026-12-08).
        One past `MAX_IMAGE_B64` is named in the words, not carried; a photo without a caption gets words of its
        own — a prompt is words, the picture rides beside them."""
        msg = upd.get("message") or {}
        photo = msg.get("photo")
        if rec.get("kind") != "message" or not photo:
            return
        rec["text"] = " ".join((rec.get("text") or msg.get("caption") or "").split())  # a photo's words are its caption
        raw = b""
        try:
            path = await self.daemon.api.get_file(photo[-1]["file_id"])
            raw = await self.daemon.api.download(path) if path else b""
        except TelegramError as e:
            log.warning("photo: %s", redact(str(e)))
        data = base64.b64encode(raw).decode()
        if data and len(data) <= MAX_IMAGE_B64:
            rec["image"] = {"media_type": "image/jpeg", "data": data}
        elif raw:
            rec["text"] = f"{rec.get('text') or ''} (📷 a photo too large to attach)".strip()
        if not rec.get("text"):
            rec["text"] = "(a photo)" if raw else "(📷 a photo that could not be fetched)"

    async def _closed_reply(self, rec: dict[str, Any]) -> bool:
        """A typed reply to a question that is already closed (its message edited with its buttons cleared —
        answered from the other side): said once in the chat, never routed (2026-12-08: the loser's answer of a
        both-sides menu came back as the next prompt). A command is a command still."""
        if rec["kind"] != "message" or not self.router.is_closed(rec.get("reply_to")) or (rec.get("text") or "").startswith("/"):
            return False
        log.info("reply to a closed question, answered in the chat: %r", " ".join(rec.get("text") or "").split()[:80])
        await self.daemon.say(rec["chat_id"], CLOSED_NOTE)
        return True

    async def _command_or_queue(self, rec: dict[str, Any]) -> None:
        text = rec.get("text", "")
        if rec["kind"] == "message" and text.startswith("/"):
            if await self._command(rec, text) or await self._refuse(rec, text):
                return
        if rec["kind"] == "callback" and rec.get("data", "").startswith("sess:"):
            await self._pick_session(rec)  # a /sessions tap: the daemon's, answered here
            return
        if rec.get("edited"):
            if self.router.replace_queued(rec) is not None:
                log.info("update %s: an edited message replaced the queued one", rec.get("update_id"))
                await self.daemon.react(rec["message_id"], "✏️")  # the edit took: the new words are what will run
                return
            taker = self.router.taker_of(rec)
            if taker is not None:
                # taken by an instance: it holds the message or ran it. Sent on with `edited`, to that instance —
                # under a turn its heartbeat takes it (`under_a_turn`): the instance replaces the message where it
                # waits, or says it ran already (2026-12-19)
                rec["session"] = taker
                self.router.push(rec, rec["chat_id"])
                self.wake.set()
                return
            # not on the queue, and no live instance took it (sent before the daemon's start, its taker gone)
            await self.daemon.say(rec["chat_id"], "✏️ that message is not waiting anywhere — send the new words as a new message.")
            return
        self.router.push(rec, rec["chat_id"])
        self.wake.set()
        await self._say_queued(rec)

    async def _say_queued(self, rec: dict[str, Any]) -> None:
        """A message routed to a session in a turn waits there until the turn ends — said in the chat at once:
        for whom, for how long it has been turning, and that `/sessions` moves new messages elsewhere. Until
        2026-12-19 nothing said so: four messages of an evening sat behind another instance's eight-hour turn
        (the chat's default) and ran there, one by one, when it ended — the first a prompt "Push" to a session
        it was never meant for (the user: "this message was not delivered to repl via tg"). What comes back
        under the turn — a tap, the reply a question awaits, `/status`, a plain message (it joins the turn) —
        is no waiting message: only a `/command` or `! shell` waits, and is said."""
        session = rec.get("session")
        row = self.sessions.table.get(session or "")
        if not row or not row.get("busy") or self.router.under_a_turn(rec, session or ""):
            return
        what = " ".join((rec.get("text") or "").split())[:80] or "a photo"
        age = turn_age(self.sessions.turn_seconds(session or ""))
        note = (
            f"⏳ {code_span(what)} is queued for {code_span(row.get('name') or session)} — in a turn"
            + (f" for {age}" if age else "")
            + ". "
        )
        note += "It runs when the turn ends"
        if any(s != session for s, _ in self.sessions.live(rec["chat_id"])):
            note += "; `/sessions` sends new messages to another instance"
        try:
            await self.daemon.say(rec["chat_id"], note + ".")
        except TelegramError as e:  # the notice is the daemon's courtesy: a Telegram fault is said here, never fatal to the queue
            log.warning("queued: %s", redact(str(e)))

    async def _refuse(self, rec: dict[str, Any], text: str) -> bool:
        """A REPL command that needs the terminal (`/model`'s picker, `/theme`'s…): refused here, said
        once in the chat — the instance would open a prompt nobody sees."""
        cmd, _, arg = text[1:].partition(" ")
        cmd = cmd.split("@")[0]
        if rec["kind"] != "message" or cmd not in BLOCKED_COMMANDS | BLOCKED_BARE:
            return False
        if cmd in BLOCKED_BARE and arg.strip():
            return False  # sets directly: on to the instance
        await self.daemon.say(rec["chat_id"], f"`/{cmd}` needs the terminal — not available over Telegram.")
        return True

    async def _pick_session(self, rec: dict[str, Any]) -> None:
        session = rec["data"][len("sess:") :]
        self.router.set_default(rec["chat_id"], session)
        self.store.write("sessions.json", self.router.defaults)
        # the menu follows the default: the new one's prompts pushed, the old list dropped when it has none
        if await self.daemon.refresh_chat_menu(rec["chat_id"]):
            await self.daemon.drop_stale_chat_menu(rec["chat_id"])
        name = self.sessions.table.get(session, {}).get("name", session)
        await self.daemon.api.answer_callback_query(rec["callback_id"], f"→ {name}")
        await self.daemon.say(rec["chat_id"], f"New messages go to {code_span(name)}.")

    async def _command(self, rec: dict[str, Any], text: str) -> bool:
        """The bot's own commands, answered here. False when it is not one (an instance's `/new`,
        `/cd`… go on to the default session)."""
        cmd, _, arg = text[1:].partition(" ")
        cmd = cmd.split("@")[0]  # `/sessions@botname` in a group
        chat = rec["chat_id"]
        if cmd == "sessions":
            live = self.sessions.live(chat)
            if not live:
                await self.daemon.say(chat, "No metro instance is live.")
                return True

            # a list of rows: one session a row (the flat list was a 400 from Telegram, 2026-12-03); a row says
            # what waits there — in a turn, for how long, how many messages queued (2026-12-19)
            def marks(session: str, v: dict[str, Any]) -> str:
                parts: list[str] = []
                if self.router.defaults.get(chat) == session:
                    parts.append("default")
                if v.get("busy"):
                    age = turn_age(self.sessions.turn_seconds(session))
                    parts.append("in a turn" + (f" {age}" if age else ""))
                waiting = sum(1 for u in self.router.queue if u.get("session") == session)
                if waiting:
                    parts.append(f"{waiting} queued")
                return f"  ({' · '.join(parts)})" if parts else ""

            keyboard = {"inline_keyboard": [[{"text": f"{v['name']}{marks(s, v)}", "callback_data": f"sess:{s}"}] for s, v in live]}
            await self.daemon.api.send_message(chat, "Send new messages to:", reply_markup=keyboard)
            return True
        if cmd == "help":
            await self.daemon.say(chat, help_text())
            return True
        if cmd in ("allow", "revoke"):
            if rec["from"] != self.whitelist.admin:
                return True  # silently: not yours to do
            uid = self.whitelist.add(arg, added_by=rec["from"]) if cmd == "allow" else self.whitelist.revoke(arg)
            reply = f"{cmd} {uid}." if uid else f"Unknown user: {code_span(arg)}. They must have written to the bot once."
            await self.daemon.say(chat, reply)
            return True
        return False

    def _tools(self) -> None:
        from mcp.server.mcpserver.exceptions import ToolError

        from metro.telegram_mcp import POLL_DESCRIPTION, SEND_DESCRIPTION

        daemon, router, sessions = self.daemon, self.router, self.sessions

        @self.mcp.tool(name="send_telegram", description=SEND_DESCRIPTION)
        async def send_telegram(text: str, header: str | None = None, session: str = "") -> str:
            """`header` is the instance's name (always the first line); `session` records the send
            so a reply to it comes back to this instance."""
            summary = await daemon.send(text, header)
            if session:
                # a header the sender chose is the row's name, over whatever a poll offered; none, and the row
                # keeps its name (until 2026-12-21 an unheaded send named it "metro" again)
                _touch(
                    router,
                    sessions,
                    session,
                    daemon.header_for(header) if header else named(sessions, session, "metro"),
                    daemon.current_chat_id() or "",
                    chosen=bool(header),
                )
            return summary

        @self.mcp.tool(name="send_file", description="Send a file to the chat as a document (a turn's diff): its name, its text.")
        async def send_file(name: str, text: str, session: str = "") -> str:
            summary = await daemon.send_file(name, text, session=session)
            if session:  # as `send_telegram`'s: the session is live, under the name it gave — a file has no header, and
                # until 2026-12-18 this renamed every named session back to the default
                _touch(
                    router,
                    sessions,
                    session,
                    named(sessions, session, daemon.header_for(None) or "metro"),
                    daemon.current_chat_id() or "",
                )
            return summary

        @self.mcp.tool(name="edit_telegram", description="Edit a sent message in place (one part); `clear_keyboard` drops its buttons.")
        async def edit_telegram(message_id: int, text: str, header: str | None = None, clear_keyboard: bool = False) -> str:
            out = await daemon.edit(message_id, text, header, clear_keyboard=clear_keyboard)
            if clear_keyboard:
                router.close(message_id)  # a decided ask, a closed question: nothing awaits a reply to it any more
            return out

        @self.mcp.tool(name="poll_telegram", description=POLL_DESCRIPTION)
        async def poll_telegram(
            poll_seconds: int = 50,
            session: str = "",
            busy: bool = False,
            client: str = "",
            commands: list[list[str]] | None = None,
            name: str = "",
        ) -> str:
            """`client`: the caller's own id, one per connection (a process that restarts is a new one) —
            what a poll takes is kept until the same client asks again, and given to a new one.
            `commands`: the session's commands for the chat's `/` menu, `[[name, description], …]` — its
            MCP prompts as `server_prompt` — said on every poll; left out, the last said ones stand.
            `name`: what the caller is called in `/sessions` — taken for a row that has none, or a fallback
            (its raw id, the daemon's default); never over a name a send chose."""
            chat = daemon.current_chat_id() or ""
            if session:  # an empty session is a receiver before its first message: it claims unclaimed
                # updates only (`Router.take`), registers no default, and binds itself on the first one
                _touch(
                    router, sessions, session, named(sessions, session, name or session), chat, busy=busy, commands=commands, chosen=False
                )
                # the chat's `/` menu follows its default session's prompts: pushed when they changed
                # (`Daemon.refresh_chat_menu`); a failure is retried on a later beat, never said to the poller
                if router.defaults.get(chat) == session:
                    try:
                        await daemon.refresh_chat_menu(chat)
                    except TelegramError as e:
                        log.warning("menu: %s", redact(str(e)))
            if busy:
                # a heartbeat: the turn is not reading, its messages stay queued — but a tap on its own ask
                # is taken now (the ask waits on it; until 2026-12-04 nothing came back before the turn
                # ended, so an instance could not allow its own ask from the chat while its turn ran).
                # A long one: it waits for the tap, up to `poll_seconds` — until 2026-12-05 it returned
                # at once and the inbox slept a pulse (30 s) between heartbeats, so a tap waited that long.
                # A reply to a message that awaits one is taken the same way (`Router.take_callbacks`):
                # the Question tool's typed answer arrives under a running turn, whose messages stay queued
                taps = await self.wait_callbacks(session, max(0, min(int(poll_seconds), 50))) if session else []
                for rec in taps:
                    if rec["kind"] == "message":
                        await daemon.react(rec.get("message_id"))  # a `/status` taken under the turn: the receipt, as any taken message
                return json.dumps(taps, ensure_ascii=False)
            if session:
                sessions.idle(session)
            out = await self.poll_for(session, max(1, min(int(poll_seconds), 50)), client)
            self.store.write("offset.json", daemon.offset)
            for rec in out:
                if rec["kind"] == "message":
                    await daemon.react(rec.get("message_id"))  # the receipt: this one was taken
            return json.dumps(out, ensure_ascii=False)

        @self.mcp.tool(name="post_status", description=POST_STATUS_DESCRIPTION)
        async def post_status(text: str) -> str:
            return await daemon.post_status(text)

        @self.mcp.tool(name="ask_permission", description=ASK_DESCRIPTION)
        async def ask_permission(
            text: str, buttons: list[list[str]], session: str = "", one_a_row: bool = False, force_reply: bool = False
        ) -> str:
            chat = daemon.current_chat_id()
            if not chat:
                raise ToolError("error: no whitelisted chat known yet")
            msg_id = await daemon.ask(text, buttons, one_a_row=one_a_row, force_reply=force_reply)
            # the data stays the caller's: the tap's reader parses `<decision>:<call id>`. The message
            # is what routes the tap (`Router.route` reads `sent`) — read as a session, the data sent
            # every tap to one called `allow` (2026-12-04)
            if session and msg_id.isdigit():
                router.record_send(int(msg_id), session)  # a typed reply to a `force_reply` message routes by it too
                if force_reply:
                    router.await_reply(int(msg_id), session)  # …and a busy poll hands that reply over
            return msg_id

        @self.mcp.tool(name="answer_callback", description="Acknowledge an inline-keyboard press; optional text.")
        async def answer_callback(callback_id: str, text: str | None = None) -> str:
            return await daemon.answer(callback_id, text)

    async def wait_callbacks(self, session: str, seconds: int) -> list[dict[str, Any]]:
        """A busy session's taps, waiting up to `seconds` for the first of them (0: none of the waiting).
        Woken by the poller's `wake`, as an idle poll is."""
        deadline = time.monotonic() + seconds
        while True:
            taps = self.router.take_callbacks(session)
            if taps or time.monotonic() >= deadline:
                return taps
            self.wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), deadline - time.monotonic())

    async def poll_for(self, session: str, seconds: int, client: str = "") -> list[dict[str, Any]]:
        """This session's updates, waiting up to `seconds`; the callback ids are the daemon's."""
        deadline = time.monotonic() + seconds
        while True:
            mine = self.router.take(session, client)
            if mine:
                return mine
            left = deadline - time.monotonic()
            if left <= 0:
                return []
            self.wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.wake.wait(), left)

    def app(self) -> Any:
        return self.mcp.streamable_http_app()


def load_env_file(path: Path) -> dict[str, str]:
    """`KEY=value` lines (`export ` allowed, quotes stripped, `#` comments) into the environment — the
    keys already set win, so a shell's value beats the file's. The file lives in metro's MCP
    secrets store, `~/.metro/mcp/telegram.env` (0700 dir, 0600 file; the old bridge's format):
    `TELEGRAM_BOT_TOKEN` (or `METRO_BOT_TOKEN`), `TELEGRAM_HTTP_PROXY`,
    `ALLOWED_TELEGRAM_USER_IDS` (comma-separated; the daemon's whitelist seed). Its values are
    never logged."""
    loaded: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        loaded[key.strip()] = value
        os.environ.setdefault(key.strip(), value)
    return loaded


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="metro-telegram")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--state", default=os.environ.get("TELEGRAM_STATE_DIR") or str(Path.home() / ".metro" / "telegram"))
    p.add_argument(
        "--env-file",
        default=os.environ.get("TELEGRAM_ENV_FILE") or str(Path.home() / ".metro" / "mcp" / "telegram.env"),
        help="KEY=value file: the token, the proxy, the allowed users (default: ~/.metro/mcp/telegram.env, when it exists)",
    )
    args = p.parse_args(argv)
    import uvicorn

    # the log discipline of a process whose requests carry a secret in the URL: httpx2 (and the MCP
    # SDK's transport) log every request line at INFO — `/bot<token>/getUpdates` was in the
    # container's log on a 409 (2026-12-03). They stay at WARNING; uvicorn's access log is off.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for name in ("httpx2", "httpx2._client", "httpcore", "mcp", "mcp.client"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("metro.telegram").setLevel(logging.INFO)

    if args.env_file and Path(args.env_file).exists():
        env = load_env_file(Path(args.env_file))
        if "TELEGRAM_BOT_TOKEN" in env and "METRO_BOT_TOKEN" not in env:
            os.environ["METRO_BOT_TOKEN"] = env["TELEGRAM_BOT_TOKEN"]  # resolve_token's name; the fallback reads TELEGRAM_BOT_TOKEN too
        allowed = env.get("TELEGRAM_ALLOWED_USERS") or env.get("ALLOWED_TELEGRAM_USER_IDS") or ""
    else:
        allowed = os.environ.get("TELEGRAM_ALLOWED_USERS") or os.environ.get("ALLOWED_TELEGRAM_USER_IDS") or ""
    api = TelegramAPI(resolve_token(), proxy=resolve_proxy())  # TELEGRAM_HTTP_PROXY: the file's, the shell's, or none
    chat_file = Path.home() / ".metro" / "telegram_chat_id"
    daemon = TelegramDaemon(
        api,
        store_dir=Path(args.state),
        seed_users=tuple(u.strip() for u in allowed.split(",") if u.strip()),
        chat_id_file=chat_file if chat_file.exists() else None,
    )
    log.info(
        "metro-telegram %s listening on %s:%d · %d whitelisted user(s)", __version__, args.host, args.port, len(daemon.whitelist.users)
    )
    uvicorn.run(daemon.app(), host=args.host, port=args.port, log_level="warning", access_log=False, lifespan="on")
    return 0


__all__ = ["Daemon", "Router", "Sessions", "Store", "TelegramDaemon", "Whitelist", "load_env_file", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
