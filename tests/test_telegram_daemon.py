"""The dockerised Telegram daemon's logic, without network or Docker: `docker/telegram/server.py`'s
`Router`, `Whitelist`, `Sessions`, `Store` and `Daemon.shape` — the plan of 2026-12-03."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("tg_server", _HERE.parent / "docker" / "telegram" / "server.py")
tg = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("tg_server", tg)
_spec.loader.exec_module(tg)


class FakeAPI:
    """What the daemon may call on the Bot API in these tests: every call recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.next_id = 100

    async def get_updates(self, offset, long_poll):
        self.calls.append(("getUpdates", {"offset": offset, "long_poll": long_poll}))
        await asyncio.sleep(3600)  # a long poll that never returns: the tests drive the router themselves
        return []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.calls.append(("send", {"chat": chat_id, "text": text, "markup": reply_markup}))
        self.next_id += 1
        return {"message_id": self.next_id}

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.calls.append(("edit", {"chat": chat_id, "id": message_id}))
        return {"message_id": message_id}

    async def send_document(self, chat_id, name, content, caption=""):
        self.calls.append(("document", {"chat": chat_id, "name": name, "bytes": content}))
        self.next_id += 1
        return self.next_id

    async def answer_callback_query(self, callback_id, text=None):
        self.calls.append(("answer", {"id": callback_id, "text": text}))
        return True

    async def set_message_reaction(self, chat_id, message_id, emoji):
        self.calls.append(("react", {"chat": chat_id, "id": message_id, "emoji": emoji}))
        return True

    async def send_chat_action(self, chat_id, action="typing"):
        self.calls.append(("typing", {"chat": chat_id}))
        return True

    async def get_file(self, file_id):
        self.calls.append(("getFile", {"file_id": file_id}))
        return {"file_path": f"photos/{file_id}.jpg"}

    async def download(self, path):
        self.calls.append(("download", {"path": path}))
        return b"\xff\xd8jpeg-bytes"

    async def set_my_commands(self, commands, scope="", chat_id=None):
        self.calls.append(("menu", {"commands": commands, "scope": scope, "chat_id": chat_id}))
        return True

    async def delete_my_commands(self, scope, chat_id=None):
        self.calls.append(("unmenu", {"scope": scope, "chat_id": chat_id}))
        return True


def wire(update_id: int, *, user: int, chat: int, text: str = "hi", reply_to: int | None = None, username: str = "u") -> dict:
    msg = {"message_id": update_id * 10, "chat": {"id": chat}, "from": {"id": user, "username": username}, "text": text, "date": 0}
    if reply_to is not None:
        msg["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": update_id, "message": msg}


def callback(update_id: int, *, user: int, chat: int, data: str) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {"id": f"cb{update_id}", "from": {"id": user}, "message": {"message_id": 5, "chat": {"id": chat}}, "data": data},
    }


# -- Router ----------------------------------------------------------------------------------


def test_router_sends_replies_to_the_session_that_sent_the_message_and_the_rest_to_the_default() -> None:
    r = tg.Router()
    r.record_send(500, "A")
    r.register("A", "1")
    r.register("B", "1")  # the first registered is the default until /sessions says otherwise
    assert r.route({"kind": "message", "reply_to": 500}, "1") == "A"
    assert r.route({"kind": "message"}, "1") == "A"  # not a reply: the chat's default
    r.set_default("1", "B")
    assert r.route({"kind": "message"}, "1") == "B" and r.route({"kind": "message", "reply_to": 500}, "1") == "A"
    assert r.route({"kind": "message", "reply_to": 999}, "2") is None  # another chat, no default, unknown reply
    assert r.route({"kind": "callback", "data": "B:yes"}, "1") == "B"  # a button of B's ask: B's


def test_router_take_claims_unrouted_updates_once_and_hands_each_session_its_own() -> None:
    r = tg.Router()
    r.record_send(500, "A")
    a_reply = {"kind": "message", "reply_to": 500}
    fresh = {"kind": "message"}
    b_msg = {"kind": "callback", "data": "B:yes"}
    for upd, chat in ((a_reply, "1"), (fresh, "1"), (b_msg, "1")):
        r.push(upd, chat)
    assert r.take("A") == [a_reply, fresh] and fresh["session"] == "A"  # A's reply, and the fresh one — A asked first
    assert r.take("B") == [b_msg] and r.take("A") == [] and r.take("B") == []  # nothing twice
    # A asked twice in a row: the second ask does not re-claim
    r.push({"kind": "message"}, "1")
    assert len(r.take("A")) == 1 and r.take("A") == []


def test_router_keeps_what_a_client_took_until_it_asks_again_and_hands_it_to_a_new_one() -> None:
    """The user, 2026-12-05: "you did not get last tg message because of restart". A record was off the
    queue the moment it was handed out, so a process that restarted between the taking and the running
    lost it ("Why not max effort?", taken 16 s before). Now what a named client takes is pending until
    the same client asks again — it is alive and ran it — and a *new* client for that session (the
    successor) gets it first."""
    r = tg.Router()
    r.push({"kind": "message", "text": "why not max effort?"}, "1")
    first = r.take("A", client="conn-1")
    assert [u["text"] for u in first] == ["why not max effort?"] and not r.queue
    assert r.take("A", client="conn-1") == []  # the same client: the first take is acknowledged, nothing twice
    r.push({"kind": "message", "text": "second"}, "1")
    assert [u["text"] for u in r.take("A", client="conn-1")] == ["second"]
    r.push({"kind": "message", "text": "third"}, "1")
    # conn-1 took the second and never came back (it restarted): the successor polls with its own id
    assert [u["text"] for u in r.take("A", client="conn-2")] == ["second", "third"]
    assert r.take("A", client="conn-2") == [] and not r.pending.get("A")  # acknowledged by the asking


def test_router_returns_a_silent_session_s_pending_to_the_queue() -> None:
    """The instance that took them is gone (past the TTL, `orphaned`'s truth): its pending ones are
    queued again, unrouted — the next receiver's empty-session poll takes them, as a fresh message's."""
    r = tg.Router()
    r.push({"kind": "message", "text": "held"}, "1")
    r.take("A", client="conn-1")
    assert r.orphaned(live=set()) == [] and len(r.queue) == 1  # not swept: back on the queue
    held = r.queue[0]
    assert "session" not in held and held["text"] == "held"
    assert [u["text"] for u in r.take("B", client="conn-2")] == ["held"]


def test_router_forgets_old_sends_beyond_the_cap() -> None:
    r = tg.Router()
    for i in range(tg.SENT_MAX + 10):
        r.record_send(i, "A")
    assert len(r.sent) == tg.SENT_MAX and 0 not in r.sent and tg.SENT_MAX + 9 in r.sent


def test_router_defaults_come_back_from_the_volume(tmp_path: Path) -> None:
    store = tg.Store(tmp_path)
    tg.Router(store.read("sessions.json", {"1": "A"}))  # a restart: the default survives
    store.write("sessions.json", {"1": "B"})
    assert tg.Router(store.read("sessions.json", {})).defaults == {"1": "B"}
    assert store.read("nothing.json", [1]) == [1]  # a missing file: the default


def test_a_default_whose_instance_is_gone_does_not_hold_the_chats_messages() -> None:
    """The default names a session that is not live: the chat's messages go unclaimed — a fresh
    receiver's empty-session poll takes them — instead of waiting 120 s for an orphan answer.
    The default stays in the table (the instance may come back); once it is live, it routes again.
    A stale `probe` default ate an evening of messages this way (2026-12-03)."""
    live: set[str] = set()
    r = tg.Router({"1": "probe"}, live=lambda: live)
    r.push({"kind": "message", "text": "hi"}, "1")
    assert r.queue[0].get("session") is None and [u["text"] for u in r.take("")] == ["hi"]  # unclaimed
    live.add("probe")
    r.push({"kind": "message", "text": "again"}, "1")
    assert r.queue[0]["session"] == "probe" and r.take("") == [] and [u["text"] for u in r.take("probe")] == ["again"]
    assert tg.Router({"1": "probe"}).route({"kind": "message"}, "1") == "probe"  # no live fact: every default counts (the tests')


def test_a_live_instance_takes_over_a_dead_default() -> None:
    """The user, two days running (2026-12-05/06): the chat's default was yesterday's session, today's
    REPL was mid-turn, a plain message was routed to nobody and the 120 s sweep answered "No metro
    instance took …". `register` was a `setdefault`: the first of a chat stayed its default for the
    table's life. A live session's heartbeat now takes a dead default over — the chat's unrouted
    messages waiting in the queue with it — and never displaces a live one (`/sessions` is the user's)."""
    live = {"today"}
    r = tg.Router({"1": "yesterday"}, live=lambda: live)
    r.push({"kind": "message", "text": "also: tg feels unresponsive", "chat_id": "1"}, "1")
    assert r.queue[0].get("session") is None  # arrived while the chat had no live default
    r.register("today", "1")
    assert r.defaults == {"1": "today"} and r.queue[0]["session"] == "today"  # routed from here on, and retroactively
    r.queue[0]["queued_at"] -= tg.ROUTED_TIMEOUT_S + 1
    assert r.expired() == []  # routed: it waits for the turn, never the sweep's
    r.push({"kind": "message", "text": "and again", "chat_id": "1"}, "1")
    assert r.queue[-1]["session"] == "today"
    live.add("other")
    r.register("other", "1")
    assert r.defaults["1"] == "today"
    assert [u["text"] for u in r.take("today", client="c1")] == ["also: tg feels unresponsive", "and again"]


@pytest.mark.asyncio
async def test_a_plain_message_mid_turn_reaches_the_live_repl_however_the_default_began(tmp_path: Path) -> None:
    """End to end on the daemon, the morning of 2026-12-06: `sessions.json` names yesterday's session,
    today's REPL heartbeats in a turn, a plain message arrives — routed to today's, still queued past
    the sweep's 120 s, nothing answered as lost. Since 2026-12-19 its next heartbeat takes it and the
    REPL injects it into the turn (the user: "why does this message not being added to running queue,
    like it does from repl?") — until then it waited for the turn's end, and the chat was told."""
    store = tg.Store(tmp_path)
    store.write("sessions.json", {"1": "20261205T014402"})
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "20261206T030005", "metro", "1", busy=True)  # the REPL's heartbeat
    await d._command_or_queue(d.daemon.shape(wire(1, user=1, chat=1, text="Tg connectivity is up"))[0])
    (queued,) = d.router.queue
    assert queued["session"] == "20261206T030005"
    queued["queued_at"] -= tg.ROUTED_TIMEOUT_S + 200
    assert d.router.expired() == []  # not the sweep's: its session is live and takes it
    assert api.calls == []  # nothing said: a plain message does not wait — it joins the turn
    taken = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "20261206T030005", "busy": True}))
    assert [u["text"] for u in taken] == ["Tg connectivity is up"] and not d.router.queue


@pytest.mark.asyncio
async def test_a_tap_on_a_button_from_before_a_restart_reaches_its_session(tmp_path: Path) -> None:
    """The sends are the daemon's state, not its memory: `ask_permission` writes `sent.json`, a rebuilt
    daemon reads it back — and a tap on the old ask's button routes to the session that posted it. Until
    2026-12-06 `sent` was memory-only, so every button from before a restart was dead for good."""
    api = FakeAPI()
    tg.Store(tmp_path).write("chats.json", {"1": "1"})  # the chat the daemon answers in, as its first message teaches it
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "today", "metro", "1")
    asked = await d.mcp.call_tool("ask_permission", {"text": "Write x?", "buttons": [["Allow", "allow:call_1"]], "session": "today"})
    msg_id = asked.structured_content["result"]  # the SDK's result envelope: the tool's string under `result`
    assert msg_id.isdigit() and d.router.sent == {int(msg_id): "today"}
    stored = json.loads((tmp_path / "sent.json").read_text())
    assert stored == {msg_id: "today"}  # string keys on disk: JSON's
    rebuilt = tg.TelegramDaemon(FakeAPI(), store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    assert rebuilt.router.sent == {int(msg_id): "today"}
    tap = {"kind": "callback", "data": "allow:call_1", "message_id": int(msg_id), "chat_id": "1"}
    assert rebuilt.router.route(tap, "1") == "today"  # the old button works


# -- Whitelist -------------------------------------------------------------------------------


def test_whelist_serves_listed_users_only_and_seeds_from_env_and_the_old_chat_file(tmp_path: Path) -> None:
    (tmp_path / "old_chat").write_text("4242\n")
    store = tg.Store(tmp_path / "state")
    wl = tg.Whitelist(store, seed=("7", "@alice"), chat_id_file=tmp_path / "old_chat")
    assert wl.admin == "7" and set(wl.users) == {"7"}  # @alice: not seen yet — not added; the chat file only seeds an empty list
    assert wl.allows("7") and not wl.allows("9")
    wl.remember("11", "alice")
    assert wl.add("@alice", added_by="7") == "11" and wl.allows("11")  # now resolvable through seen
    assert wl.add("@nobody", added_by="7") is None
    assert json.loads((tmp_path / "state" / "whitelist.json").read_text()).keys() == {"7", "11"}
    assert wl.revoke("alice") == "11" and not wl.allows("11")  # by name too
    again = tg.Whitelist(tg.Store(tmp_path / "state"))
    assert again.users.keys() == {"7"}  # what was written is what is read back


def test_whitelist_seeds_an_empty_list_from_the_chat_id_file(tmp_path: Path) -> None:
    (tmp_path / "old_chat").write_text("4242\n")
    wl = tg.Whitelist(tg.Store(tmp_path / "state"), chat_id_file=tmp_path / "old_chat")
    assert wl.admin == "4242" and wl.allows("4242")


# -- Sessions --------------------------------------------------------------------------------


def test_sessions_expire_after_the_ttl() -> None:
    s = tg.Sessions(ttl=100)
    s.beat("A", "metro · a", "1")
    s.beat("B", "metro · b", "1")
    s.beat("C", "other", "2")
    assert [x for x, _ in s.live("1")] == ["A", "B"] and [x for x, _ in s.live()] == ["A", "B", "C"]
    s.table["A"]["last_seen"] -= 101
    assert [x for x, _ in s.live("1")] == ["B"] and "A" not in s.table


def test_a_busy_session_outlives_the_idle_ttl() -> None:
    """The user, 2026-12-05: a message sent mid-turn was answered "no session" two minutes later. The
    daemon had aged the session out at the idle TTL while its turn still ran — its beats had stopped
    for over ten minutes — so the chat's default no longer counted, the message was routed to nobody,
    and the 120 s sweep answered it. A session that said it is in a turn is kept for BUSY_TTL_S: the
    turn is not the daemon's to time out."""
    s = tg.Sessions(ttl=100)
    s.beat("A", "metro · a", "1", busy=True)
    s.table["A"]["last_seen"] -= 101
    assert [x for x, _ in s.live()] == ["A"]  # past the idle TTL, in a turn: still live
    s.table["A"]["last_seen"] -= tg.BUSY_TTL_S
    assert s.live() == [] and "A" not in s.table  # an hour without a beat: gone
    s.beat("B", "metro · b", "1")
    s.idle("B")
    s.table["B"]["last_seen"] -= 101
    assert s.live() == []  # an idle one goes at the idle TTL, as before


def test_a_mid_turn_message_reaches_a_session_whose_beats_stopped() -> None:
    """End to end on the router: the session is the chat's default, in a turn, its last beat over the
    idle TTL ago — the message is routed to it, not to nobody; only a session the daemon has forgotten
    (never seen, or gone past the busy TTL) lets the chat's messages go unclaimed."""
    sessions = tg.Sessions(ttl=100)
    sessions.beat("A", "metro · a", "1", busy=True)
    live = lambda: {s for s, _ in sessions.live()}  # noqa: E731
    r = tg.Router({"1": "A"}, live=live)
    sessions.table["A"]["last_seen"] -= 500  # a long turn, no beat for minutes
    r.push({"kind": "message", "text": "also, tg bot feels unresponsive"}, "1")
    assert r.queue[0]["session"] == "A" and [u["text"] for u in r.take("A", client="c1")] == ["also, tg bot feels unresponsive"]
    sessions.table["A"]["last_seen"] -= tg.BUSY_TTL_S
    r.push({"kind": "message", "text": "is anyone there"}, "1")
    assert r.queue[0].get("session") is None  # forgotten: unclaimed, for a fresh receiver


# -- Daemon.shape: the user filter -----------------------------------------------------------


def test_daemon_shapes_only_whitelisted_users_and_remembers_everyone(tmp_path: Path) -> None:
    store = tg.Store(tmp_path)
    wl = tg.Whitelist(store, seed=("1",))
    d = tg.Daemon(FakeAPI(), store, wl, tg.Router(), tg.Sessions())
    assert d.shape(wire(1, user=1, chat=1, text="/sessions")) == [
        {
            "kind": "message",
            "chat_id": "1",
            "from": "1",
            "message_id": 10,
            "text": "/sessions",
            "date": 0,
            "update_id": 1,
        }  # the id rides the record (N10's log line)
    ]
    assert d.shape(wire(2, user=2, chat=2, username="stranger")) == []  # dropped: not whitelisted
    assert d.whitelist.seen == {"1": "u", "2": "stranger"}  # both remembered, for /allow @stranger
    assert d.shape(callback(3, user=1, chat=1, data="A:yes"))[0]["data"] == "A:yes"
    assert d.current_chat_id() == "1"  # the whitelisted user's chat is where sends go
    rec = d.shape(wire(4, user=1, chat=1, reply_to=77))[0]
    assert rec["reply_to"] == 77


# -- the daemon's own commands ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_sessions_command_offers_the_live_instances_as_a_keyboard_and_a_tap_sets_the_default(tmp_path: Path) -> None:
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1")  # what a live instance's poll does
    tg._touch(d.router, d.sessions, "B", "metro · b", "1")
    assert await d._command({"chat_id": "1", "from": "1"}, "/sessions") is True
    kind, call = api.calls[-1]
    rows_ = call["markup"]["inline_keyboard"]
    # a list of rows, one button each: the shape Telegram accepts (a flat list is a 400, 2026-12-03)
    assert kind == "send" and [[b["text"] for b in row] for row in rows_] == [["metro · a  (default)"], ["metro · b"]]
    assert [row[0]["callback_data"] for row in rows_] == ["sess:A", "sess:B"]
    await d._command_or_queue(d.daemon.shape(callback(1, user=1, chat=1, data="sess:B"))[0])
    assert d.router.defaults == {"1": "B"} and json.loads((tmp_path / "sessions.json").read_text()) == {"1": "B"}
    assert api.calls[-2][0] == "answer" and "metro · b" in api.calls[-1][1]["text"]
    assert d.router.queue == []  # the tap was the daemon's: nothing queued for an instance
    # a /sessions with nothing live
    d.sessions.table.clear()
    assert await d._command({"chat_id": "1", "from": "1"}, "/sessions") and api.calls[-1][1]["text"] == "No metro instance is live."


@pytest.mark.asyncio
async def test_allow_and_revoke_are_the_admin_s_and_a_command_of_an_instance_passes_through(tmp_path: Path) -> None:
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    d.daemon.shape(wire(1, user=2, chat=2, username="bob"))
    assert (
        await d._command({"chat_id": "2", "from": "2", "text": "/allow 2"}, "/allow 2") is True and api.calls == []
    )  # not the admin: silence
    assert await d._command({"chat_id": "1", "from": "1"}, "/allow @bob") is True
    assert "allow 2" in api.calls[-1][1]["text"] and d.whitelist.allows("2")
    assert await d._command({"chat_id": "1", "from": "1"}, "/revoke 2") is True and not d.whitelist.allows("2")
    assert await d._command({"chat_id": "1", "from": "1"}, "/allow <x>") is True  # the daemon's own words: Markdown, converted
    assert api.calls[-1][1]["text"] == "Unknown user: <code>&lt;x&gt;</code>. They must have written to the bot once."
    assert await d._command({"chat_id": "1", "from": "1"}, "/new") is False  # an instance's command: on to the default session
    assert await d._command({"chat_id": "1", "from": "1"}, "/sessions@mybot") is True  # the group form


@pytest.mark.asyncio
async def test_send_records_every_part_for_routing_and_stamps_the_instance_name(tmp_path: Path) -> None:
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    d.daemon.shape(wire(1, user=1, chat=1))
    # long enough to split into three parts (split_parts cuts at 3800 chars of HTML, not at paragraphs)
    out = await d.daemon.send("\n\n".join(f"part {i} " + "x" * 2000 for i in (1, 2, 3)), "metro · a", session="A")
    assert out == "sent 3/3 part(s)" and api.calls[0][1]["text"].startswith("<b>metro · a</b>")
    first_id = api.next_id - 2  # the three parts' ids: next_id - 2, - 1, next_id
    assert sorted(d.router.sent.values()) == ["A", "A", "A"] and len(d.router.sent) == 3
    before = dict(d.router.sent)
    assert (await d.daemon.send("x", None, session="")).startswith("sent 1/1") and d.router.sent == before  # anonymous: not recorded
    d.router.push({"kind": "message", "reply_to": first_id}, "1")
    assert d.router.take("A")[0]["session"] == "A"  # a reply to any part comes back


@pytest.mark.asyncio
async def test_a_tap_goes_to_the_session_whose_ask_posted_it(tmp_path: Path) -> None:
    """The button data is the caller's `<decision>:<call id>` — what the tap's reader parses — and
    never a session name: read as one, every tap was routed to a session called `allow` and answered
    "No metro instance took a button press" (2026-12-04). The ask's message is the key, as a reply's."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    d.daemon.shape(wire(1, user=1, chat=1))
    msg_id = await _tool(d, "ask_permission", {"text": "⚠ Bash\nAllow?", "buttons": [["Allow", "allow:c1"]], "session": "A"})
    assert msg_id.isdigit() and d.router.sent[int(msg_id)] == "A"
    assert [b["callback_data"] for b in api.calls[-1][1]["markup"]["inline_keyboard"][0]] == ["allow:c1"]  # the data as given
    tap = d.daemon.shape(callback(2, user=1, chat=1, data="allow:c1"))[0]
    tap["message_id"] = int(msg_id)
    await d._command_or_queue(tap)
    assert [u["session"] for u in d.router.queue] == ["A"]  # never `allow`
    assert [u["data"] for u in await d.poll_for("A", 1)] == ["allow:c1"] and d.router.queue == []
    # a tap on a message the daemon does not remember (a restart: `sent` is memory only): the data's prefix, as before
    assert d.router.route({"kind": "callback", "message_id": 5, "data": "B:yes"}, "1") == "B"


@pytest.mark.asyncio
async def test_poll_for_waits_for_this_session_and_leaves_the_others(tmp_path: Path) -> None:
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1")  # A: live, and chat 1's default
    d.router.push({"kind": "message"}, "1")  # routed to A, the default
    assert [u.get("session") for u in await d.poll_for("B", 0.05)] == []  # B: nothing of B's, and not claimable — it is A's
    assert len(await d.poll_for("A", 0.05)) == 1
    assert await d.poll_for("A", 0.05) == []  # drained: an empty wait ends at its bound, whatever the bound


@pytest.mark.asyncio
@pytest.mark.slow  # its last poll is an empty idle one: the daemon's one-second floor
async def test_a_message_taken_before_a_restart_reaches_the_successor(tmp_path: Path) -> None:
    """End to end through the tool: the daemon hands "Why not max effort?" to client `old`, the REPL
    restarts before running it, the successor polls as `new` — and gets it; the reaction (a taking's
    receipt) is sent again for the taking that stood."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1")
    await d._command_or_queue({"kind": "message", "chat_id": "1", "message_id": 501, "text": "Why not max effort?"})
    first = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 1, "session": "A", "client": "old"}))
    assert [m["text"] for m in first] == ["Why not max effort?"]
    again = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 1, "session": "A", "client": "new"}))
    assert [m["text"] for m in again] == ["Why not max effort?"]  # the successor gets it first
    assert json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 1, "session": "A", "client": "new"})) == []
    # the receipt (a reaction) needs the chat a user last wrote from: a record queued by hand has none,
    # so none is sent here — the taking itself is what this test is about


@pytest.mark.asyncio
async def test_a_receiver_before_its_first_message_polls_without_a_session(tmp_path: Path) -> None:
    """`metro telegram` polls with an empty session until its first message gives it a runtime: it
    claims the *unclaimed* updates (none routed yet), registers no default in `/sessions`, and a
    message routed to a live session stays for it. (The guard used to refuse it — the receiver
    could never take its first message, 2026-12-03.)"""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1")
    d.router.push({"kind": "message", "text": "for A"}, "1")  # routed: A is chat 1's default
    d.router.push({"kind": "message", "text": "anyone", "chat_id": "7"}, "7")  # unclaimed: no default in chat 7
    out = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 0}))
    assert [u["text"] for u in out] == ["anyone"]  # the unclaimed one is taken — that is how a first message arrives
    assert [u["text"] for u in d.router.queue] == ["for A"]  # A's routed one stays for A
    assert [s for s, _ in d.sessions.live()] == ["A"] and "" not in d.router.defaults  # an anonymous poll registers nothing


@pytest.mark.asyncio
async def test_the_chat_survives_a_restart(tmp_path: Path) -> None:
    """A whitelisted user's chat is kept on the volume with the offset: a daemon restarted after
    the user wrote (a rebuild, a reboot) answers to the same chat without a fresh message — the
    first restart after a rebuild lost it, and every send said "message it once" (2026-12-03)."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    await d._command_or_queue(d.daemon.shape(wire(1, user=1, chat=1, text="hi"))[0])
    assert json.loads((tmp_path / "chats.json").read_text()) == {"1": "1"}
    again = tg.TelegramDaemon(FakeAPI(), store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    assert again.daemon.current_chat_id() == "1" and await again.daemon.send("report") == "sent 1/1 part(s)"
    stranger = tg.TelegramDaemon(FakeAPI(), store_dir=tmp_path / "other", seed_users=("1",))  # type: ignore[arg-type]
    assert stranger.daemon.shape(wire(2, user=7, chat=7, text="hi")) == []  # dropped in shape: a stranger's chat is never learnt
    assert stranger.daemon.current_chat_id() is None and not (tmp_path / "other" / "chats.json").exists()  # never a stranger's


# -- the menu, /help, the receipt, the typing indicator, the messages nobody takes, the refused commands ------


def test_the_menu_and_help_come_from_one_list_and_name_the_instances_commands(tmp_path: Path) -> None:
    """`setMyCommands` at start from `BOT_COMMANDS`, the `/` menu of the client: nothing set it, so an
    older bridge's list stayed there and `/mode` was not in it (2026-12-04). `/help` is the same list
    — the instance's commands included (`/mode`, `/new`), where it said only the latter's before."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    assert asyncio.run(d.set_menu()) is True
    menu = next(c for c in api.calls if c[0] == "menu")[1]["commands"]
    assert [c["command"] for c in menu] == [
        "start",
        "new",
        "cd",
        "mode",
        "stop",
        "metro_status",
        "status",
        "usage",
        "sessions",
        "resume",
        "oneshot",
        "help",
    ]
    assert all(c["description"] and len(c["description"]) <= 256 for c in menu)
    # then the narrower scopes' lists dropped: a private chat reads `all_private_chats` before the default
    # scope, and the old claude-tg list there (`/sessions — List running Claude sessions`) is what the
    # client kept showing after our menu was set (2026-12-05)
    assert [c for c in api.calls if c[0] in ("menu", "unmenu")] == [
        ("menu", {"commands": menu, "scope": "", "chat_id": None}),
        *[("unmenu", {"scope": s, "chat_id": None}) for s in ("all_private_chats", "all_group_chats", "all_chat_administrators")],
    ]
    text = tg.help_text()
    assert "`/mode`" in text and "`/sessions`" in text and "read-only" in text and "`/usage`" in text
    # `/status` is the session's own answer since 2026-12-19; the harness's one line kept under `/metro_status`
    assert "`/metro_status`" in text and "`/status` the current status, answered from the session" in text


@pytest.mark.asyncio
async def test_the_per_chat_command_lists_are_dropped_too(tmp_path: Path) -> None:
    """The old claude-tg bridge set its list per chat (`scope: chat`), the narrowest scope — read before
    every other, so the client kept showing `/sessions — List running Claude sessions` after the three
    `all_*` lists were dropped (2026-12-05). A known chat's list goes at `set_menu`; a chat newly
    remembered (`note_user`) gets its own drop at once."""
    api = FakeAPI()
    (tmp_path / "chats.json").write_text(json.dumps({"7": "99"}))  # a chat the daemon already answers in
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1", "7", "5"))  # type: ignore[arg-type]
    assert await d.set_menu() is True
    per_chat = [c[1] for c in api.calls if c[0] == "unmenu" and c[1]["scope"] == "chat"]
    assert per_chat == [{"scope": "chat", "chat_id": "99"}]
    d.daemon.note_user({"id": 5, "username": "v"}, "55")  # a new chat: its list dropped now, not at the next start
    await asyncio.sleep(0.01)  # the drop is fire-and-forget: one tick for the task
    assert api.calls[-1] == ("unmenu", {"scope": "chat", "chat_id": "55"})


@pytest.mark.asyncio
@pytest.mark.slow  # six idle polls, and the daemon floors an idle one at a second (server.py: `max(1, …)`)
async def test_the_chat_s_menu_lists_the_default_session_s_prompts_and_follows_sessions(tmp_path: Path) -> None:
    """2026-12-09: an MCP prompt is `/server_prompt` in Telegram — typed in full it ran, and the `/` menu
    knew nothing of it. A session says its commands on every poll (`commands=`); the daemon sets the
    chat's own list — `scope: chat`, the narrowest, what a private chat reads before every other — to
    the bot's commands and its *default* session's prompts, once, and again only when they change. A
    `/sessions` tap moves the menu to the new default; a default with no prompts gets its list dropped,
    so the global one is what it reads."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    d.daemon.chats["1"] = "1"  # the whitelisted user's chat
    gitlab = [("gitlab_review_merge_request", "Review a merge request"), ("gitlab_triage_pipeline_failure", "Triage a failed pipeline")]
    for _ in range(2):  # the first poll pushes, the second says the same and sends nothing
        await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "client": "c1", "commands": gitlab})
    menus = [c[1] for c in api.calls if c[0] == "menu"]
    assert len(menus) == 1 and menus[0]["scope"] == "chat" and menus[0]["chat_id"] == "1"
    names = [c["command"] for c in menus[0]["commands"]]
    bot = [c["command"] for c in tg.chat_menu(tg.BOT_COMMANDS, [])]  # the table's own count: twelve since `/metro_status`
    assert names[-2:] == ["gitlab_review_merge_request", "gitlab_triage_pipeline_failure"] and names[: len(bot)] == bot
    assert len(names) == len(bot) + 2  # the bot's, then the prompts

    # a second session of the chat, other prompts: not the default, its list is not the chat's
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "B", "client": "c2", "commands": [("codegraph_start", "CodeGraph")]})
    assert len([c for c in api.calls if c[0] == "menu"]) == 1
    await d._command_or_queue(d.daemon.shape(callback(1, user=1, chat=1, data="sess:B"))[0])
    menus = [c[1] for c in api.calls if c[0] == "menu"]
    assert len(menus) == 2 and [c["command"] for c in menus[1]["commands"]][-1] == "codegraph_start"

    # the default changes its prompts (`/mcp reload`): pushed on its next beat
    await _tool(
        d,
        "poll_telegram",
        {
            "poll_seconds": 0,
            "session": "B",
            "client": "c2",
            "commands": [("codegraph_start", "CodeGraph"), ("wiki_search", "Search the wiki")],
        },
    )
    menus = [c[1] for c in api.calls if c[0] == "menu"]
    assert len(menus) == 3 and [c["command"] for c in menus[2]["commands"]][-2:] == ["codegraph_start", "wiki_search"]

    # a default that says no commands: its list dropped, the global menu is what the chat reads
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "client": "c1", "commands": []})
    await d._command_or_queue(d.daemon.shape(callback(2, user=1, chat=1, data="sess:A"))[0])
    # the tap is answered and said too (`_pick_session`): the drop is among the calls it made, not the last
    assert ("unmenu", {"scope": "chat", "chat_id": "1"}) in api.calls and "1" not in d.daemon.chat_menus
    n = len(api.calls)
    assert await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "client": "c1", "commands": []}) == "[]"
    assert len(api.calls) == n  # nothing to push: no call


def test_a_menu_entry_is_what_telegram_accepts_and_a_bad_name_is_dropped_never_the_list() -> None:
    """A command is `a-z0-9_`, 1 to 32 characters, its description 3 to 256 on one line: `setMyCommands`
    rejects a whole list over one entry, so one Telegram would refuse is left out."""
    ok = tg.menu_command("/GitLab_Review", f"Review{chr(10)}it   now")
    assert ok == {"command": "gitlab_review", "description": "Review it now"}
    assert tg.menu_command("a:b", "x") is None and tg.menu_command("x" * 33, "x") is None and tg.menu_command("", "x") is None
    assert tg.menu_command("ab", "x") == {"command": "ab", "description": "x —"}
    assert tg.menu_command("ab", "y" * 400)["description"] == "y" * 256
    long = tg.chat_menu(tg.BOT_COMMANDS, [(f"p{i}", "d") for i in range(200)])
    assert len(long) == len(tg.BOT_COMMANDS) + tg.MENU_MAX_PROMPTS < tg.MENU_MAX_CMDS


@pytest.mark.asyncio
async def test_help_is_answered_by_the_daemon_and_goes_to_no_instance(tmp_path: Path) -> None:
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    await d._command_or_queue(d.daemon.shape(wire(1, user=1, chat=1, text="/help"))[0])
    assert d.router.queue == []  # the daemon's own: never queued for an instance
    assert api.calls[-1][0] == "send" and api.calls[-1][1]["text"].startswith("<code>/start</code> bind this chat")
    assert "<code>/mode</code>" in api.calls[-1][1]["text"]  # Markdown through the one conversion


@pytest.mark.asyncio
async def test_the_menu_is_set_in_a_task_of_its_own_and_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hung or failing `setMyCommands` never holds the start: the lifespan spawns it and yields at
    once (awaited, it held the bind for the client's whole 30 s timeout — the probe daemon, 2026-12-04);
    a failure is retried with a backoff, five times."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    monkeypatch.setattr(tg, "MENU_RETRY_S", 0.0)
    calls: list[int] = []
    real_sleep = asyncio.sleep  # bound before any fixture could make it instant

    async def flaky(commands):
        calls.append(len(commands))
        await real_sleep(0)  # a real call yields to the loop; so must the fake
        return len(calls) >= 3  # fails twice, then takes

    api.set_my_commands = flaky  # type: ignore[method-assign]
    async with d._lifespan(None):
        for _ in range(200):
            if len(calls) >= 3:
                break
            await real_sleep(0.01)
        assert len(calls) == 3  # yielded before the menu: the retries ran beside the start
    assert not [t for t in asyncio.all_tasks() if t.get_name() == "telegram-menu"]  # cancelled with the lifespan


@pytest.mark.asyncio
async def _tool(d: Any, name: str, args: dict[str, Any]) -> str:
    """Call one of the daemon's registered tools in-process: the text it returns."""
    result = await d.mcp.call_tool(name, args)
    assert not result.is_error, result
    return result.content[0].text  # type: ignore[attr-defined, union-attr]


@pytest.mark.asyncio
async def test_a_taken_message_gets_its_reaction_and_a_busy_heartbeat_takes_its_taps_and_its_plain_messages(tmp_path: Path) -> None:
    """The receipt: the poll that takes a message reacts to it (🫡). A busy heartbeat (`busy=True`)
    keeps the session live and marked busy and takes a tap on its own ask — the ask waits on it
    (2026-12-04, an instance could not allow its own ask from the chat while its turn ran) — and a plain
    message, since 2026-12-19: the REPL injects it into the turn, as a typed one is injected. A command
    waits for the turn's end, and is said."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    rec = d.daemon.shape(wire(1, user=1, chat=1, text="run it"))[0]
    await d._command_or_queue(rec)
    assert [u["text"] for u in json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 1, "session": "A"}))] == ["run it"]
    assert api.calls[-1] == ("react", {"chat": "1", "id": 10, "emoji": "🫡"})
    assert d.sessions.table["A"]["busy"] is False
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "busy": True})
    d.router.push({"kind": "message", "text": "a clarification"}, "1")  # plain: joins the turn
    d.router.push({"kind": "message", "text": "/effort low"}, "1")  # a command: nothing of it can be injected
    d.router.record_send(77, "A")
    d.router.push({"kind": "callback", "message_id": 77, "data": "allow:c1", "callback_id": "cb1"}, "1")
    out = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "busy": True}))
    assert [(u["kind"], u.get("data") or u["text"]) for u in out] == [("message", "a clarification"), ("callback", "allow:c1")]
    assert [u["text"] for u in d.router.queue] == ["/effort low"]  # the command waits for the turn's end
    assert d.sessions.table["A"]["busy"] is True
    out = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 1, "session": "A"}))  # the turn over: an idle poll
    assert d.sessions.table["A"]["busy"] is False
    assert [u["text"] for u in out] == ["/effort low"] and not d.router.queue  # the command runs now, and only now


@pytest.mark.asyncio
async def test_a_busy_session_takes_its_status_and_no_other_command(tmp_path: Path) -> None:
    """2026-12-19, the user: "make /status be sent out-of-band". A heartbeat under a running turn takes the
    session's `/status` (`/status@bot focus` too) with its taps, typed replies and plain messages (2026-12-19)
    — the instance answers it beside the turn — but no other command: that waits for the turn's end."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1", busy=True)
    texts = ("/status@mybot the tests", "/metro_status", "a follow-up")
    recs = [d.daemon.shape(wire(n, user=1, chat=1, text=text))[0] for n, text in enumerate(texts, 1)]
    for rec in recs:
        d.router.push(rec, rec["chat_id"])
    out = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "busy": True}))
    assert [u["text"] for u in out] == ["/status@mybot the tests", "a follow-up"]  # the status beside the turn; the message joins it
    assert {c[1]["id"] for c in api.calls if c[0] == "react"} >= {recs[0]["message_id"], recs[2]["message_id"]}  # each take's receipt
    assert [u["text"] for u in d.router.queue] == ["/metro_status"]  # the other command waits for the turn's end


@pytest.mark.asyncio
async def test_a_photo_is_fetched_and_rides_its_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A photo in the chat (2026-12-08): fetched from the Bot API's file server with the daemon's own token, the
    largest size Telegram kept, and carried on the record as base64 — the client's prompt holds it as a picture. One
    too large is named in the words; a photo without a caption gets words of its own."""
    import base64

    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    sizes = [{"file_id": "small", "width": 10}, {"file_id": "big", "width": 1280}]

    async def shaped(caption: str) -> dict:
        upd = {
            "update_id": len(api.calls),
            "message": {"message_id": 7, "chat": {"id": 1}, "from": {"id": 1}, "date": 0, "photo": sizes, "caption": caption},
        }
        (rec,) = d.daemon.shape(upd)
        await d._photo(rec, upd)
        return rec

    with_caption = await shaped("look at this")
    assert with_caption["image"] == {"media_type": "image/jpeg", "data": base64.b64encode(b"\xff\xd8jpeg-bytes").decode()}
    assert with_caption["text"] == "look at this" and api.calls[-2][0] == "getFile" and api.calls[-2][1] == {"file_id": "big"}
    bare = await shaped("")
    assert bare["text"] == "(a photo)" and "image" in bare
    monkeypatch.setattr(tg, "MAX_IMAGE_B64", 4)
    (large,) = d.daemon.shape(
        {"update_id": 9, "message": {"message_id": 8, "chat": {"id": 1}, "from": {"id": 1}, "date": 0, "photo": sizes}}
    )
    await d._photo(large, {"message": {"photo": sizes}})
    assert "image" not in large and large["text"] == "(📷 a photo too large to attach)"


@pytest.mark.asyncio
async def test_a_closed_question_awaits_nothing_and_a_reply_to_it_is_said_never_routed(tmp_path: Path) -> None:
    """The loser's answer of a both-sides menu (2026-12-08: the question was answered at the terminal, and the
    chat's typed reply came back as the next prompt): a message edited with its buttons cleared awaits nothing —
    a later reply to it is answered in the chat once, never queued; a command is a command still."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    d.daemon.shape(wire(1, user=1, chat=1))
    tg._touch(d.router, d.sessions, "A", "metro · a", "1", busy=True)
    bar = await _tool(
        d, "ask_permission", {"text": "❓ Which design?\n⌨ Type your answer:", "buttons": [], "session": "A", "force_reply": True}
    )
    reply = {"kind": "message", "chat_id": "1", "reply_to": int(bar), "text": "too late"}
    assert int(bar) in d.router.awaiting and not await d._closed_reply(reply)  # open: the reply is the answer's
    await _tool(d, "edit_telegram", {"message_id": int(bar), "text": "❓ Which design?\n→ Bounded", "clear_keyboard": True})
    assert int(bar) not in d.router.awaiting and d.router.is_closed(int(bar))
    sends = [c for c in api.calls if c[0] == "send"]
    assert await d._closed_reply(reply)
    assert "already closed" in api.calls[-1][1]["text"] and len([c for c in api.calls if c[0] == "send"]) == len(sends) + 1
    assert not await d._closed_reply({**reply, "text": "/stop"})  # a command is a command
    assert not await d._closed_reply({**reply, "reply_to": 999})  # a reply to any other message: the next prompt, as ever


@pytest.mark.asyncio
async def test_a_menu_is_a_button_a_row_and_a_busy_heartbeat_takes_the_reply_to_a_message_that_awaits_one(tmp_path: Path) -> None:
    """The Question tool's menu in the chat (2026-12-07): `one_a_row` lays each button on its own row; a
    `force_reply` message has no keyboard — it awaits a typed reply, which routes by the message it
    answers (`sent`). A busy heartbeat hands that reply over: the turn is not reading, the question waits
    on it. A follow-up quoting the turn's answer is a plain message, and joins the turn (2026-12-19); a
    command would stay queued for the turn's end."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    d.daemon.shape(wire(1, user=1, chat=1))  # the whitelisted user's chat: where the daemon answers
    tg._touch(d.router, d.sessions, "A", "metro · a", "1", busy=True)
    ask = {"text": "❓ Which design?", "buttons": [["● Unbounded", "0:c1"], ["Bounded", "1:c1"]], "session": "A"}
    await _tool(d, "ask_permission", {**ask, "one_a_row": True})
    assert api.calls[-1][0] == "send"
    assert api.calls[-1][1]["markup"] == {
        "inline_keyboard": [[{"text": "● Unbounded", "callback_data": "0:c1"}], [{"text": "Bounded", "callback_data": "1:c1"}]]
    }
    bar = await _tool(
        d, "ask_permission", {"text": "❓ Which design?\n⌨ Type your answer:", "buttons": [], "session": "A", "force_reply": True}
    )
    assert api.calls[-1][1]["markup"] == {"force_reply": True}
    assert d.router.sent[int(bar)] == "A"  # recorded like any send: the reply to it routes by it
    assert d.router.route({"kind": "message", "reply_to": int(bar)}, "1") == "A"
    d.router.record_send(500, "A")  # one of the session's answers: a follow-up may quote it under the turn
    d.router.push({"kind": "message", "reply_to": 500, "text": "follow-up"}, "1")
    d.router.push({"kind": "message", "reply_to": int(bar), "text": "my own words"}, "1")
    d.router.push({"kind": "message", "text": "/effort low"}, "1")  # a command: the turn's end
    out = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "busy": True}))
    assert [(u["kind"], u.get("text")) for u in out] == [
        ("message", "follow-up"),
        ("message", "my own words"),
    ]  # both plain: under the running turn
    assert [u["text"] for u in d.router.queue] == ["/effort low"]  # the command alone waits


@pytest.mark.asyncio
@pytest.mark.slow  # a real bound measured on the clock: "it waits as long as it was asked"
async def test_a_busy_heartbeat_waits_for_a_tap_and_returns_the_moment_one_is_queued(tmp_path: Path) -> None:
    """Until 2026-12-05 a heartbeat returned at once and the inbox slept a pulse (30 s) between them: a
    tap on the turn's own ask waited up to 30 s. `poll_seconds` bounds a wait for the tap now, woken by
    the poller's `wake` as an idle poll is; 0 keeps the answer-at-once (a client from before)."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    d.router.record_send(77, "A")
    beat = asyncio.ensure_future(_tool(d, "poll_telegram", {"poll_seconds": 5, "session": "A", "busy": True}))
    await asyncio.sleep(0.05)
    assert not beat.done()  # no tap yet: the heartbeat waits
    await d._command_or_queue({"kind": "callback", "chat_id": "1", "message_id": 77, "data": "allow:c1", "callback_id": "cb1"})
    assert [u["data"] for u in json.loads(await asyncio.wait_for(beat, 1))] == ["allow:c1"]  # the moment it is queued
    clock = asyncio.get_running_loop().time
    t0 = clock()
    assert json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 1, "session": "A", "busy": True})) == []
    assert clock() - t0 >= 0.9  # none coming: it waits as long as it was asked
    t0 = clock()
    assert json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "busy": True})) == []
    assert clock() - t0 < 0.5  # 0: at once


@pytest.mark.asyncio
async def test_the_typer_types_in_a_busy_session_s_chat_and_stops_when_idle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    typed = asyncio.Event()
    real_typing = api.send_chat_action

    async def typing(chat_id, action="typing"):
        await real_typing(chat_id, action)
        typed.set()
        return True

    api.send_chat_action = typing  # type: ignore[method-assign]
    monkeypatch.setattr(tg, "TYPING_EVERY_S", 0.05)
    tg._touch(d.router, d.sessions, "A", "metro · a", "1", busy=True)
    typer = asyncio.create_task(d._typer())
    await asyncio.wait_for(typed.wait(), 5)
    assert api.calls[-1] == ("typing", {"chat": "1"})
    d.sessions.idle("A")
    await asyncio.sleep(0.2)
    typer.cancel()
    n = len([c for c in api.calls if c[0] == "typing"])
    await asyncio.sleep(0.2)
    assert len([c for c in api.calls if c[0] == "typing"]) == n  # idle: no more typing


@pytest.mark.asyncio
async def test_messages_nobody_takes_are_answered_not_lost(tmp_path: Path) -> None:
    """A message routed to a session that left the TTL (its instance died) is answered in the chat at
    the next sweep; one nobody claimed within the timeout too; a live session's are left alone."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1")
    d.router.push({"kind": "message", "chat_id": "1", "text": "for A"}, "1")  # routed to A
    d.router.push({"kind": "message", "chat_id": "7", "text": "anyone"}, "7")  # no default there: unclaimed
    await d._sweep()
    assert api.calls == [] and len(d.router.queue) == 2  # A is live and 120 s have not passed
    d.sessions.table.clear()  # A's instance died: the TTL took it
    for u in d.router.queue:
        u["queued_at"] -= tg.ROUTED_TIMEOUT_S + 1
    await d._sweep()
    assert d.router.queue == []
    texts = [c[1]["text"] for c in api.calls]
    assert len(texts) == 2 and all("No metro instance took" in t for t in texts)
    assert "for A" in texts[0] and "anyone" in texts[1]  # the orphan first (its session is gone), then the expired unclaimed one
    assert (
        "no longer live" in texts[0] and "is one running?" in texts[1]
    )  # said as each is: a session that left is not "nobody runs" (2026-12-18)


@pytest.mark.asyncio
async def test_terminal_only_commands_are_refused_before_routing(tmp_path: Path) -> None:
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    for rec in d.daemon.shape(wire(2, user=1, chat=1, text="/theme")) + d.daemon.shape(wire(3, user=1, chat=1, text="/effort@mybot")):
        await d._command_or_queue(rec)
    assert d.router.queue == []  # nothing reached an instance
    assert [c[1]["text"] for c in api.calls] == [
        "<code>/theme</code> needs the terminal — not available over Telegram.",
        "<code>/effort</code> needs the terminal — not available over Telegram.",
    ]
    await d._command_or_queue(d.daemon.shape(wire(4, user=1, chat=1, text="/effort low"))[0])  # with an argument: sets directly
    await d._command_or_queue(d.daemon.shape(wire(5, user=1, chat=1, text="/status"))[0])
    await d._command_or_queue(d.daemon.shape(wire(6, user=1, chat=1, text="/theme"))[0])  # bare: the picker
    await d._command_or_queue(d.daemon.shape(wire(7, user=1, chat=1, text="/metro_status"))[0])  # the old /status: on to the instance too
    assert [u["text"] for u in d.router.queue] == ["/effort low", "/status", "/metro_status"] and len(api.calls) == 3
    assert "/theme" in api.calls[2][1]["text"] and "/effort" in api.calls[1][1]["text"]  # the third refusal, the second


@pytest.mark.asyncio
async def test_a_bare_model_goes_through_to_the_instance(tmp_path: Path) -> None:
    """`/model` bare is the instance's, not refused: its own fetch of the list with a button a model,
    a tap routed back to it (`Repl._post_telegram_models`) — the daemon has no provider key, so a
    picker of its own could never list anything (the user, 2026-12-06)."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    await d._command_or_queue(d.daemon.shape(wire(1, user=1, chat=1, text="/model"))[0])
    assert [u["text"] for u in d.router.queue] == ["/model"] and api.calls == []  # routed, nothing said by the daemon


def test_store_writes_atomically_and_reads_back(tmp_path: Path) -> None:
    s = tg.Store(tmp_path / "x")
    s.write("a.json", {"k": "v"})
    assert json.loads((tmp_path / "x" / "a.json").read_text()) == {"k": "v"} and not (tmp_path / "x" / "a.json.tmp").exists()


def test_load_env_file_reads_the_old_bridge_s_format_and_the_shell_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`~/.claude/telegram.env`'s shape — `KEY=value`, `export`, quotes, comments — into the
    environment, a key already set keeping its value (the shell beats the file). The file the
    container mounts; the values are never logged (the loader returns them, main prints nothing)."""
    f = tmp_path / "telegram.env"
    f.write_text(
        "# the old bridge's\n"
        "TELEGRAM_BOT_TOKEN='123:abc'\n"
        "export TELEGRAM_HTTP_PROXY=http://proxy:3128\n"
        'ALLOWED_TELEGRAM_USER_IDS="1, 2"\n'
        "BROKEN LINE\n"
        "=novalue\n"
    )
    monkeypatch.setenv("TELEGRAM_HTTP_PROXY", "http://from-shell:1")
    for k in ("TELEGRAM_BOT_TOKEN", "ALLOWED_TELEGRAM_USER_IDS"):
        monkeypatch.delenv(k, raising=False)
    loaded = tg.load_env_file(f)
    assert loaded == {
        "TELEGRAM_BOT_TOKEN": "123:abc",
        "TELEGRAM_HTTP_PROXY": "http://proxy:3128",
        "ALLOWED_TELEGRAM_USER_IDS": "1, 2",
    }  # parsed, quotes stripped, the broken lines skipped
    import os

    assert os.environ["TELEGRAM_HTTP_PROXY"] == "http://from-shell:1"  # the shell's kept
    assert os.environ["TELEGRAM_BOT_TOKEN"] == "123:abc" and os.environ["ALLOWED_TELEGRAM_USER_IDS"] == "1, 2"


@pytest.mark.asyncio
async def test_the_poller_holds_a_short_poll(tmp_path: Path) -> None:
    """`getUpdates`' timeout is the worst-case delivery latency (the user, 2026-12-06: "it took about 20
    seconds between tg delivery & repl response" — a message landing just after a 25 s poll began waited
    it out). The daemon asks Telegram for `LONG_POLL_S`, not the 25 s it used to."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    poller = asyncio.ensure_future(d._poller())
    await asyncio.sleep(0.05)
    poller.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await poller
    (call,) = [c for c in api.calls if c[0] == "getUpdates"]
    assert call[1]["long_poll"] == tg.LONG_POLL_S == 3  # the daemon's default, and a short one


@pytest.mark.asyncio
async def test_a_file_keeps_the_name_its_session_gave(tmp_path: Path) -> None:
    """`send_file` has no header, so it re-registered its session under the daemon's default — a REPL that had
    named itself "pt-ngfw · 2026…" was "metro" again after a `/diff` (until 2026-12-18). The name it gave
    stands; a session that never named itself still gets the default."""
    api = FakeAPI()
    tg.Store(tmp_path).write("chats.json", {"1": "1"})
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    await _tool(d, "send_telegram", {"text": "hi", "header": "pt-ngfw · 20261218T1443", "session": "today"})
    await _tool(d, "send_file", {"name": "metro-diff-ab12cd34.patch", "text": "diff", "session": "today"})
    assert d.sessions.table["today"]["name"] == "pt-ngfw · 20261218T1443"
    await _tool(d, "send_file", {"name": "metro-diff-ab12cd34.patch", "text": "diff", "session": "unnamed"})
    assert d.sessions.table["unnamed"]["name"] == "metro"


@pytest.mark.asyncio
async def test_a_poll_names_the_session_the_daemon_never_heard_of(tmp_path: Path) -> None:
    """A terminal session's first touch of the daemon is its inbox's poll, which carries no header: until
    2026-12-21 the row was born as its raw id (or "metro", when an unnamed send got there first) and stayed so
    until the session sent something. The poll's `name` is taken for a nameless row and replaces a fallback;
    a name a send chose is never overwritten (the user: a frr session listed as "metro")."""
    api = FakeAPI()
    tg.Store(tmp_path).write("chats.json", {"1": "1"})
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "frr-1", "client": "c", "name": "frr · 20261221T1720"})
    assert d.sessions.table["frr-1"]["name"] == "frr · 20261221T1720"  # born from the poll, under its name
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "bare", "client": "c"})  # an older client: no name
    assert d.sessions.table["bare"]["name"] == "bare"  # what it always was
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "bare", "client": "c", "name": "pt-ngfw · 20261221T1719"})
    assert d.sessions.table["bare"]["name"] == "pt-ngfw · 20261221T1719"  # the fallback replaced at the next beat
    await _tool(d, "send_telegram", {"text": "hi", "session": "unnamed"})  # a send that named itself nothing
    assert d.sessions.table["unnamed"]["name"] == "metro"
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "unnamed", "client": "c", "name": "metro · a"})
    assert d.sessions.table["unnamed"]["name"] == "metro · a"  # "metro" is a fallback too, not a choice
    await _tool(d, "send_telegram", {"text": "hi", "header": "chosen by the sender", "session": "frr-1"})
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "frr-1", "client": "c", "name": "late poll's name"})
    assert d.sessions.table["frr-1"]["name"] == "chosen by the sender"  # a send's name stands
    await _tool(d, "send_telegram", {"text": "hi", "session": "frr-1"})  # the model's own send, no header: was "metro" again
    assert d.sessions.table["frr-1"]["name"] == "chosen by the sender"  # the fallback no longer over a chosen name
    await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "poll-born", "client": "c", "name": "frr · poll"})
    await _tool(d, "send_telegram", {"text": "hi", "session": "poll-born"})
    assert d.sessions.table["poll-born"]["name"] == "frr · poll"  # nor over the name the poll gave


@pytest.mark.asyncio
async def test_send_file_is_one_document_and_a_reply_to_it_routes_home(tmp_path: Path) -> None:
    """`send_file` (2026-12-12, `/diff` to the chat): the text as one document — never a message in parts — with
    its name; `session` records the send as `send_telegram` does, so a reply to the file comes back to the
    instance that sent it. A failure on the wire is the tool's error, the token never in it."""
    api = FakeAPI()
    tg.Store(tmp_path).write("chats.json", {"1": "1"})
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    out = await _tool(d, "send_file", {"name": "metro-diff-ab12cd34.patch", "text": "diff --git a/a b/a\n-1\n+2\n", "session": "today"})
    (kind, sent), *rest = [c for c in api.calls if c[0] == "document"]
    assert not rest and kind == "document" and sent["chat"] == "1" and sent["name"] == "metro-diff-ab12cd34.patch"
    assert sent["bytes"] == b"diff --git a/a b/a\n-1\n+2\n"  # the text, as bytes: a file, not Markdown
    assert "sent as metro-diff-ab12cd34.patch (message" in out
    assert d.router.sent == {api.next_id: "today"} and json.loads((tmp_path / "sent.json").read_text()) == {str(api.next_id): "today"}

    async def down(chat_id, name, content, caption=""):
        raise tg.TelegramError("sendDocument: HTTP 502")

    api.send_document = down  # type: ignore[method-assign]
    with pytest.raises(tg.ToolError, match="sendDocument: HTTP 502"):  # in-process the SDK raises the tool's error
        await d.mcp.call_tool("send_file", {"name": "x.patch", "text": "x"})
    empty = tg.TelegramDaemon(FakeAPI(), store_dir=tmp_path / "none", seed_users=("9",))  # type: ignore[arg-type]
    with pytest.raises(tg.ToolError, match="message it once"):
        await empty.mcp.call_tool("send_file", {"name": "x.patch", "text": "x"})


# -- a message parked for a session in a turn (2026-12-19) ------------------------------------


def test_a_session_remembers_when_its_turn_began() -> None:
    """`busy_since`: the beat that first finds a session busy — `/sessions` and the queue notice say how long it
    has been turning. Kept across the beats, gone when it is idle. A row born busy knows nothing (the daemon
    restarted under the turn): None, never a number that undersays the turn's age."""
    s = tg.Sessions(ttl=100)
    s.beat("A", "metro · a", "1")
    assert s.turn_seconds("A") is None and s.table["A"]["busy_since"] is None  # idle
    s.beat("A", "metro · a", "1", busy=True)
    first = s.turn_seconds("A")
    assert first is not None and first < 1
    s.table["A"]["busy_since"] -= 8 * 3600 + 50 * 60
    s.beat("A", "metro · a", "1", busy=True)
    assert s.turn_seconds("A") == pytest.approx(8 * 3600 + 50 * 60, abs=5)  # the beats do not restart the clock
    assert [tg.turn_age(x) for x in (None, 30, 48 * 60, 8 * 3600 + 50 * 60, 12 * 3600 + 40 * 60)] == [
        "",
        "under a minute",
        "48 min",
        "8 h 50 min",
        "12 h",
    ]
    s.idle("A")
    s.beat("A", "metro · a", "1")
    assert s.table["A"]["busy"] is False and s.turn_seconds("A") is None
    s.beat("B", "metro · b", "1", busy=True)  # born busy: the daemon restarted under the turn
    assert s.table["B"]["busy"] is True and s.table["B"]["busy_since"] is None and s.turn_seconds("B") is None


@pytest.mark.asyncio
async def test_a_message_queued_for_a_session_in_a_turn_is_said_in_the_chat(tmp_path: Path) -> None:
    """A `/command` sent to a session in a turn waits for the turn's end — and the chat is told at once (the user,
    2026-12-19: "this message was not delivered to repl via tg" — four messages of an evening sat behind another
    instance's eight-hour turn, the chat's default, and ran there when it ended; nothing said so). Said for whom
    and for how long it has been turning; `/sessions` is named where another instance is live to take new
    messages. A tap, the reply a question awaits, a `/status` and a plain message (it joins the turn, since the
    same day) come back under the turn, and an idle session takes anything at once: no word for any of them."""
    api = FakeAPI()
    tg.Store(tmp_path).write("chats.json", {"1": "1"})
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1")  # the chat's default…
    tg._touch(d.router, d.sessions, "A", "metro · a", "1", busy=True)  # …and its turn began: eight hours ago
    d.sessions.table["A"]["busy_since"] -= 8 * 3600 + 50 * 60
    said = len(api.calls)
    rec = d.daemon.shape(wire(1, user=1, chat=1, text="/effort low"))[0]
    await d._command_or_queue(rec)
    kind, call = api.calls[said]
    assert kind == "send" and rec["session"] == "A"  # still its own: parked, not re-routed
    text = call["text"]
    assert "<code>/effort low</code>" in text and "<code>metro · a</code>" in text and "in a turn for 8 h 50 min" in text
    assert "/sessions" not in text and "when the turn ends" in text  # the only instance: nowhere else to send
    assert [u["text"] for u in d.router.queue] == ["/effort low"]  # parked for it, as before
    said = len(api.calls)
    await d._command_or_queue(d.daemon.shape(wire(7, user=1, chat=1, text="a plain one"))[0])
    assert len(api.calls) == said  # a plain message is not said: it joins the turn at the next heartbeat
    tg._touch(d.router, d.sessions, "B", "metro · b", "1")  # another instance is live: the way out is named
    said = len(api.calls)
    await d._command_or_queue(d.daemon.shape(wire(2, user=1, chat=1, text="/usage"))[0])
    assert "/sessions" in api.calls[said][1]["text"]  # a command is said; a plain message would join the turn, unsaid
    # what comes back under the turn, and what an idle session takes at once: no word
    d.router.record_send(5, "A")  # the message the callback helper taps (`message_id` 5): the tap is A's
    d.router.await_reply(78, "A")
    d.router.record_send(79, "B")
    said = len(api.calls)
    await d._command_or_queue(d.daemon.shape(callback(3, user=1, chat=1, data="allow:c1"))[0])
    await d._command_or_queue(d.daemon.shape(wire(4, user=1, chat=1, text="42", reply_to=78))[0])
    await d._command_or_queue(d.daemon.shape(wire(5, user=1, chat=1, text="/status"))[0])
    await d._command_or_queue(d.daemon.shape(wire(6, user=1, chat=1, text="hi b", reply_to=79))[0])
    assert len(api.calls) == said
    out = json.loads(await _tool(d, "poll_telegram", {"poll_seconds": 0, "session": "A", "busy": True}))
    assert [(u["kind"], u.get("data") or u["text"]) for u in out] == [
        ("message", "a plain one"),  # from the step above: plain, so it waited on the daemon for this heartbeat
        ("callback", "allow:c1"),
        ("message", "42"),
        ("message", "/status"),
    ]
    assert [u["text"] for u in d.router.queue] == ["/effort low", "/usage", "hi b"]  # A's two commands wait; hi b is B's


@pytest.mark.asyncio
async def test_sessions_rows_say_which_instance_is_in_a_turn_and_what_waits_for_it(tmp_path: Path) -> None:
    """`/sessions`: a row says the default, an instance in a turn and for how long, and how many messages wait
    for it — the picker is where a user learns why the chat seems deaf (2026-12-19). A row born busy (the
    daemon restarted under the turn) says "in a turn" and no age it cannot know."""
    api = FakeAPI()
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1")
    tg._touch(d.router, d.sessions, "B", "metro · b", "1")
    tg._touch(d.router, d.sessions, "A", "metro · a", "1", busy=True)
    d.sessions.table["A"]["busy_since"] -= 8 * 3600
    tg._touch(d.router, d.sessions, "C", "metro · c", "2", busy=True)
    d.router.push({"kind": "message", "text": "Push"}, "1")  # the chat's default (A): parked behind its turn
    d.router.push({"kind": "message", "text": "and this"}, "1")
    assert await d._command({"chat_id": "1", "from": "1"}, "/sessions")
    rows_ = api.calls[-1][1]["markup"]["inline_keyboard"]
    assert [row[0]["text"] for row in rows_] == ["metro · a  (default · in a turn 8 h · 2 queued)", "metro · b"]
    assert await d._command({"chat_id": "2", "from": "1"}, "/sessions")
    assert [row[0]["text"] for row in api.calls[-1][1]["markup"]["inline_keyboard"]] == ["metro · c  (default · in a turn)"]


@pytest.mark.asyncio
async def test_an_edited_message_replaces_its_queued_record_or_goes_to_the_instance_that_took_it(tmp_path: Path) -> None:
    """N10 (2026-12-19): a message edited in the chat was shaped as a second one — the model read both texts. Still
    on the queue: its record takes the new words and keeps its place, said with a ✏️. Taken by an instance: the edit
    goes on to that one (`edited`, under a turn taken by its heartbeat), which replaces the message where it waits
    or says it ran. Neither — sent before the daemon's start, or its taker is gone: said in the chat."""
    api = FakeAPI()
    tg.Store(tmp_path).write("chats.json", {"1": "1"})
    d = tg.TelegramDaemon(api, store_dir=tmp_path, seed_users=("1",))  # type: ignore[arg-type]
    tg._touch(d.router, d.sessions, "A", "metro · a", "1", busy=True)  # in a turn: a plain message waits on the queue

    def edit(update_id: int, message_id: int, text: str) -> dict[str, Any]:
        return {"update_id": update_id, "edited_message": {"message_id": message_id, "chat": {"id": 1}, "from": {"id": 1}, "text": text}}

    await d._command_or_queue(d.daemon.shape(wire(1, user=1, chat=1, text="Push"))[0])
    rec = d.daemon.shape(edit(2, 10, "Push, the wraptop branch only"))[0]
    assert rec["edited"] is True and rec["message_id"] == 10
    said = len(api.calls)
    await d._command_or_queue(rec)
    assert [(u["text"], u.get("edited")) for u in d.router.queue] == [
        ("Push, the wraptop branch only", None)
    ]  # one record, the old words gone
    assert api.calls[said:] == [("react", {"chat": "1", "id": 10, "emoji": "✏️"})]
    # taken by A (its idle poll after the turn), then edited: on to A — the busy heartbeat carries it, nothing said here
    assert [u["text"] for u in d.router.take("A", client="c1")] == ["Push, the wraptop branch only"]
    rec = d.daemon.shape(edit(3, 10, "Push everything"))[0]
    said = len(api.calls)
    await d._command_or_queue(rec)
    assert api.calls[said:] == [] and d.router.queue[-1] == {**rec, "session": "A", "queued_at": d.router.queue[-1]["queued_at"]}
    assert d.router.under_a_turn(d.router.queue[-1], "A") and [u["text"] for u in d.router.take_callbacks("A")] == ["Push everything"]
    # a message nobody took that the daemon remembers: said, never queued twice
    said = len(api.calls)
    await d._command_or_queue(d.daemon.shape(edit(4, 99, "hello?"))[0])
    assert len(d.router.queue) == 0 and "not waiting anywhere" in api.calls[said][1]["text"]
