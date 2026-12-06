"""Sound as the harness's own: a short audio cue on the moments a user waits through — a turn that
ends, a permission ask — and a mute that outlives the session.

Until 2026-12-06 this was two `afplay` hooks in `~/.metro/settings.json` (on `Stop` and
`PermissionRequest`): a shell command per event, in a settings file, with no mute but editing it
(the user: "rework sound capability from hook to harness natural feature, together with mute
ability"). Now the events are metro's own — `Repl` already has the turn's end and the ask — and the
mute is a file: `~/.metro/sound-muted`, so a restart keeps it and a `/sound` can say it in one word.

Three sources, in order: the config (`[sound]` — `enabled`, and a file per event), the mute file,
and "was the user here" — a turn answered within `ATTENDED_S` of the last keystroke is being watched,
and a watched turn does not beep (the comfortable part).
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

ATTENDED_S = 5.0  # a turn answered this soon after the last keystroke is being watched: no sound
MUTE_FILE = "sound-muted"  # under metro's home; its presence is the mute — a restart keeps it
EVENTS = ("turn_end", "ask", "error")  # the moments a user waits through
PLAY_TIMEOUT_S = 4.0

# the sounds a Mac has; on another system the terminal bell (an `\a` — a BEL, no file)
DEFAULT_SOUNDS: dict[str, str] = {
    "turn_end": "/System/Library/Sounds/Glass.aiff",
    "ask": "/System/Library/Sounds/Submarine.aiff",
    "error": "/System/Library/Sounds/Basso.aiff",
}


@dataclass
class Sound:
    """`[sound]`: `enabled` (off = nothing is played, whatever the files), and a file per event — an
    empty name is the terminal bell, a path is played by the platform's player (`afplay` on a Mac)."""

    enabled: bool = True
    files: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SOUNDS))
    last_key: float = 0.0  # monotonic: when the user last pressed a key (`Repl.attended()`)


def mute_path() -> Path:
    from metro.config import metro_dir  # lazy: config imports Sound from here

    return metro_dir() / MUTE_FILE


def muted() -> bool:
    """The mute outlives the session: the file's presence. A missing directory is not muted."""
    return mute_path().exists()


def set_muted(on: bool) -> bool:
    """Mute or unmute; the value after the change."""
    path = mute_path()
    if on:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    else:
        with contextlib.suppress(OSError):
            path.unlink()
    return path.exists()


def _bell() -> None:
    with contextlib.suppress(Exception):
        sys.stdout.write("\a")
        sys.stdout.flush()


def play(event: str, sound: Sound | None) -> asyncio.Task[None] | None:
    """The cue for `event`, in a task of its own (never on the turn's path); None when nothing is to
    sound: muted, disabled, unknown event, or a watched turn. The path is probed here, before the task —
    one `stat`, on the caller's thread."""
    if sound is None or not sound.enabled or event not in EVENTS or muted():
        return None
    if event != "error" and _watched(sound):
        return None  # the user is here: a beep would be noise, not news
    name = sound.files.get(event, "")
    if name and not Path(name).expanduser().is_file():
        name = ""  # a file gone: the bell, so a cue is never silent for a wrong path
    return asyncio.create_task(_play(name))


def _watched(sound: Sound) -> bool:
    import time

    return time.monotonic() - sound.last_key < ATTENDED_S


async def _play(name: str) -> None:
    if not name:
        _bell()
        return
    player = (
        shutil.which("afplay") if sys.platform == "darwin" else shutil.which("paplay") or shutil.which("aplay") or shutil.which("ffplay")
    )
    if player is None:
        _bell()
        return
    args = [player, name] + (["-nodisp", "-autoexit", "-loglevel", "quiet"] if player.endswith("ffplay") else [])
    with contextlib.suppress(Exception, asyncio.CancelledError):
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc.wait(), PLAY_TIMEOUT_S)
        except TimeoutError:
            with contextlib.suppress(Exception):
                proc.kill()


def from_toml(section: dict) -> Sound:
    """`[sound]`: `enabled`, and `turn_end` / `ask` / `error` — a path, or `bell`, or `""` (off for
    that event alone)."""
    unknown = set(section) - {"enabled", *EVENTS}
    if unknown:
        raise ValueError(f"[sound] unknown keys: {', '.join(sorted(unknown))}")
    enabled = section.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("[sound] enabled must be true or false")
    files = dict(DEFAULT_SOUNDS)
    for event in EVENTS:
        if event in section:
            name = section[event]
            if not isinstance(name, str):
                raise ValueError(f"[sound] {event} must be a path, `bell`, or an empty string")
            files[event] = "" if name in ("", "bell") else name
    return Sound(enabled=enabled, files=files)
