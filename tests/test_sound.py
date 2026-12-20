"""Sound as the harness's own: the cues, the mute that outlives the session, the watched-turn rule."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from metro import sound as snd
from metro.config import load_config
from metro.sound import Sound, from_toml, muted, play, set_muted

_REAL_PLAY = snd._play  # taken at import, before `silent_cues` (conftest, autouse) makes the player a no-op for a test
_REAL_NOTIFY = snd._notify  # …and the notification's sink, stubbed there too: a test of it wants the real one


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The mute file lives under metro's home; each test gets its own, and no task ever spawns a real
    player: `_play` is replaced by a recorder, so nothing reaches a speaker."""
    calls: list[str] = []

    async def record(name: str, *args: object, **kw: object) -> None:
        calls.append(name)

    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    monkeypatch.setattr(snd, "_play", record)
    return tmp_path  # type: ignore[return-value]  # the recorder is reached through `played`


def played() -> list[str]:
    return []


def _drain() -> None:
    async def once() -> None:
        await asyncio.sleep(0)

    asyncio.run(once())


@pytest.fixture
def real_player(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite makes the player a no-op (`silent_cues`, conftest): a test of the player itself wants the real one."""
    monkeypatch.setattr(snd, "_play", _REAL_PLAY)


def test_the_mute_is_a_file_and_outlives_the_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`/sound off` writes `~/.metro/sound-muted`; its presence is the mute — a new process, a restart,
    reads the same file (the user, 2026-12-06: "together with mute ability")."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    assert not muted()
    assert set_muted(True) and muted() and (tmp_path / "sound-muted").exists()
    assert not set_muted(False) and not muted() and not (tmp_path / "sound-muted").exists()  # the value after: unmuted
    set_muted(True)
    assert set_muted(True) and muted()  # idempotent
    assert muted()


def test_a_muted_or_disabled_or_watched_turn_makes_no_task(home: Path) -> None:
    """`play` answers None — nothing spawns — when muted, when `[sound] enabled = false`, for an event
    the config does not name, and for a turn the user watched to its end. An error sounds whatever
    the watching: it is news even at the keyboard."""
    sound = Sound(last_key=0.0)  # long ago: unwatched

    import time

    async def main() -> list:
        on = play("turn_end", sound)
        fresh = time.monotonic()
        watched = play("turn_end", replace(sound, last_key=fresh))
        off = play("turn_end", replace(sound, enabled=False))
        unknown = play("nope", sound)
        error_watched = play("error", replace(sound, last_key=fresh))
        set_muted(True)
        silent = play("error", sound)
        set_muted(False)
        tasks = [t for t in (on, watched, off, unknown, error_watched, silent) if t is not None]
        for t in tasks:
            await t
        return [t is not None for t in (on, watched, off, unknown, error_watched, silent)]

    got = asyncio.run(main())
    assert got == [True, False, False, False, True, False]


def test_a_watched_turn_is_one_answered_soon_after_the_prompt_returned() -> None:
    """`ATTENDED_S`: a turn that ends within it of the last key is being watched — a beep would be
    noise. The clock is the prompt's return (`Repl._prompt`), so a long turn is unwatched at its end."""
    import time

    now = time.monotonic()
    assert snd._watched(Sound(last_key=now))  # a key this moment
    assert not snd._watched(Sound(last_key=now - 60))  # a minute-old key


def test_a_missing_file_is_the_bell_not_silence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A path the config names but the disk has not: the terminal bell, so a cue is never lost to a
    wrong path. An empty name is the bell by contract."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    run: list[str] = []

    async def record(name: str, *args: object, **kw: object) -> None:
        run.append(name)

    monkeypatch.setattr(snd, "_play", record)
    gone = Sound(files={**snd.DEFAULT_SOUNDS, "turn_end": "/no/such/sound.aiff"}, last_key=0.0)

    async def main() -> None:
        for t in filter(None, (play("turn_end", gone), play("turn_end", replace(gone, files={**gone.files, "turn_end": ""})))):
            await t

    asyncio.run(main())
    assert run == ["", ""]  # the missing file and the empty name both reach `_play` as the bell


def test_the_bell_writes_a_bel_and_a_player_is_awaited(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], real_player: None
) -> None:
    """`_play`'s two halves: the bell is a BEL on stdout; a real file is the platform player, awaited
    and cut at `PLAY_TIMEOUT_S`."""
    seen: dict[str, object] = {}

    class Proc:
        returncode = 0

        async def wait(self) -> int:
            seen["waited"] = True
            return 0

        def kill(self) -> None: ...

    async def spawn(*args: str, **kw: object) -> Proc:
        seen["args"] = args
        return Proc()

    monkeypatch.setattr(snd.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(snd.shutil, "which", lambda name: "/usr/bin/afplay")  # whichever player this platform asks for

    async def main() -> None:
        await snd._play("/sounds/a.aiff")
        await snd._play("")

    asyncio.run(main())
    assert seen["args"] == ("/usr/bin/afplay", "/sounds/a.aiff") and seen["waited"]
    assert capsys.readouterr().out == "\a"


def test_the_config_section_and_today_s_sounds_carried_forward(tmp_path: Path) -> None:
    """`[sound]`: `enabled`, and a file per event (`bell` or `""` = the bell). The defaults are the
    sounds the two `afplay` hooks played before the feature (Glass on `Stop`, Submarine on
    `PermissionRequest`) — nothing changes until the user says so. An unknown key is refused."""
    s = from_toml({})
    assert s.enabled and s.files["turn_end"].endswith("Glass.aiff") and s.files["ask"].endswith("Submarine.aiff")
    s = from_toml({"enabled": False, "ask": "bell", "error": ""})
    assert not s.enabled and s.files["ask"] == "" and s.files["error"] == "" and s.files["turn_end"].endswith("Glass.aiff")
    with pytest.raises(ValueError, match="unknown keys"):
        from_toml({"volume": 3})
    with pytest.raises(ValueError, match="enabled"):
        from_toml({"enabled": "yes"})


def test_the_config_file_section_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[sound]\nenabled = false\nturn_end = "/tmp/ding.aiff"\n')
    monkeypatch.setenv("METRO_DIR", str(tmp_path))
    cfg = load_config([cfg_file])
    assert cfg.sound.enabled is False and cfg.sound.files["turn_end"] == "/tmp/ding.aiff"


def test_a_notification_is_the_cues_second_sink_under_the_same_lever(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """H28 (2026-12-20, the user: "Plus controlled by the same lever as mute"): with `[sound] notify` on the
    task that plays the sound notifies too — and the decision is `play`'s alone: muted, disabled or watched
    means neither. The notifier is probed at run time; none, and the sound is alone."""
    seen: dict[str, object] = {}

    class Proc:
        async def wait(self) -> int:
            return 0

        def kill(self) -> None: ...

    async def spawn(*args: str, **kw: object) -> Proc:
        seen["args"] = args
        return Proc()

    monkeypatch.setattr(snd, "_play", _REAL_PLAY)
    monkeypatch.setattr(snd.shutil, "which", lambda name: "/usr/bin/osascript" if name == "osascript" else "/usr/bin/afplay")
    monkeypatch.setattr(snd.asyncio, "create_subprocess_exec", spawn)
    on = Sound(notify=True)
    calls: list[tuple[str, str]] = []
    seen_notify: list[tuple[str, str, str]] = []

    async def record_notify(event: str, title: str, body: str) -> None:
        seen_notify.append((event, title, body))

    monkeypatch.setattr(snd, "_notify", record_notify)

    async def main() -> None:
        task = play("turn_end", on, title="metro · x", body="the answer's opening")
        calls.append(("task", "made" if task else "none"))
        await task
        for dead in (Sound(notify=True, last_key=__import__("time").monotonic()), replace(on, enabled=False)):
            calls.append(("task", "made" if play("turn_end", dead) else "none"))
        set_muted(True)
        calls.append(("task", "made" if play("turn_end", on) else "none"))
        set_muted(False)

    asyncio.run(main())
    assert calls == [("task", "made"), ("task", "none"), ("task", "none"), ("task", "none")]
    assert seen_notify == [("turn_end", "metro · x", "the answer's opening")]


def test_the_notifier_is_osascript_with_a_quoted_string_else_notify_send(monkeypatch: pytest.MonkeyPatch) -> None:
    """The argv the two notifiers take: an AppleScript string literal a quote or a backslash cannot end
    (an answer's `"` is text, never script), a body cut to one line of `NOTIFY_CHARS`; `notify-send`
    takes its two arguments as they are. A notifier that is not there shows nothing and raises nothing."""
    seen: list[tuple[str, ...]] = []

    class Proc:
        async def wait(self) -> int:
            return 0

        def kill(self) -> None: ...

    async def spawn(*args: str, **kw: object) -> Proc:
        seen.append(args)
        return Proc()

    monkeypatch.setattr(snd.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(snd, "_notify", _REAL_NOTIFY)
    monkeypatch.setattr(snd, "_notifier", lambda: ["/usr/bin/osascript", "-e"])
    long = 'He said "stop" \\ now\nand the rest ' + "word " * 80

    async def main() -> None:
        await _REAL_NOTIFY("ask", "metro · x", long)
        monkeypatch.setattr(snd, "_notifier", lambda: ["/usr/bin/notify-send"])
        await _REAL_NOTIFY("ask", "metro · x", "a permission ask")
        monkeypatch.setattr(snd, "_notifier", lambda: None)
        await _REAL_NOTIFY("ask", "metro · x", "never shown")

    asyncio.run(main())
    assert seen[0][:2] == ("/usr/bin/osascript", "-e") and len(seen) == 2
    script = seen[0][2]
    assert script.startswith('display notification "') and script.endswith('with title "metro · x"')
    body = script[len('display notification "') : script.index('" with title')]
    shown = body.replace('\\"', '"').replace("\\\\", "\\")  # the escape is the transport's; the text shown is what was cut
    assert shown.startswith('He said "stop" \\ now and the rest') and "\n" not in shown and len(shown) <= snd.NOTIFY_CHARS
    assert seen[1] == ("/usr/bin/notify-send", "metro · x", "a permission ask")


def test_the_config_section_takes_notify_and_nothing_else_changed(tmp_path: Path) -> None:
    assert from_toml({}).notify is False and from_toml({"notify": True}).notify is True
    with pytest.raises(ValueError, match='notify must be true, false, or "asks"'):
        from_toml({"notify": "yes"})


async def test_asks_only_is_the_notification_lever_s_third_position(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """The user (2026-12-20, while H27 was being built): "for tg/notifications lever - add third option - asks
    only". `[sound] notify = "asks"`: a notification on the ask's cue alone — a turn's end and an error still
    sound, as configured, and show nothing. The decision is `play`'s one place, so the mute covers it as ever;
    `all` / `on` are true, a TOML `1` is refused (it is not a true the user wrote)."""
    from metro import sound as snd

    monkeypatch.setattr(snd, "muted", lambda: False)
    monkeypatch.setattr(snd, "_watched", lambda sound: False)
    made: dict[str, bool] = {}

    async def record(name: str, notify: bool = False, *args: object, **kw: object) -> None:
        made[name] = notify

    monkeypatch.setattr(snd, "_play", record)  # the real `play` runs; only the sink is recorded
    for event in ("turn_end", "ask", "error"):
        for value in (True, False, "asks"):
            made.clear()
            task = snd.play(event, Sound(notify=value, enabled=True))
            assert task is not None  # the sound itself is never the notify flag's to silence
            await task
            assert made == {Sound().files[event]: value is True or (value == "asks" and event == "ask")}, (event, value)
    assert from_toml({"notify": "all"}).notify is True and from_toml({"notify": "on"}).notify is True
    for refused in (1, 0, "yes", None):
        with pytest.raises(ValueError):
            from_toml({"notify": refused})
