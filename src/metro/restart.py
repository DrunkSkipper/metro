"""What a restart's successor is handed across the `exec` — the one place that knows the names.

`/restart` and the auto-restart replace the process (`os.execve`, `Repl._restart`): the state a flag or a setting
cannot carry goes in the environment for the successor, which pops it in `Repl.__init__`. Until 2026-12-12 the seven
names were written by hand in `_restart` and read by hand 2,300 lines earlier, the two lists kept equal by review;
now `RestartCarry.to_env()` and `RestartCarry.from_env()` are the only writer and reader (the REPL's architecture
sweep, R5).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

RESTART_ENV = "METRO_RESTART"  # set by a restarting metro for its successor: it skips drawing the transcript again
RESTART_DRAFT_ENV = "METRO_RESTART_DRAFT"  # … and the draft that was on the line, seeded into the successor's buffer
RESTART_EFFORT_ENV = "METRO_RESTART_EFFORT"  # … and the effort the user picked live (Ctrl-T, /effort): the successor starts there
RESTART_TG_ENV = "METRO_RESTART_TG"  # … and the Telegram mirror's state (`/tg` on: the successor mirrors as the predecessor did)
RESTART_MODE_ENV = "METRO_RESTART_MODE"  # … and the permission mode picked live (Shift+Tab, /plan, /mode): the successor starts in it
RESTART_MCP_ENV = "METRO_RESTART_MCP_OFF"  # … and the servers switched off for the session (`/mcp off`): the successor starts without them
RESTART_TG_RUN_ENV = "METRO_RESTART_TG_RUN"  # … and, `chat:id,…`, the last Telegram message it ran per chat: what ran is not run twice
# … and the key its inbox polled under, when that is not the session resumed (a `/clear` leaves it the first one's).
# The daemon's default for the chat is that key, kept while it counts the session live (600 s idle): a successor
# polling under a new one cannot displace it, and the chat's messages are swept meanwhile (2026-12-18).
RESTART_TG_SESSION_ENV = "METRO_RESTART_TG_SESSION"
RESTART_TASKS_ENV = "METRO_RESTART_TASKS"  # … and, `container;command;seconds,…`, the sandboxed tasks still running


@dataclass(slots=True)
class CarriedTask:
    """A sandboxed task still running at a restart: the container is the daemon's, not the process's, so it
    outlives the `exec` and the successor re-attaches to it by name. A host task is a process group of the
    process that left: stopped before the exec, its row said (the design's choice, `notes/reviews/background-tasks-2026-12-11.md`)."""

    container: str
    command: str
    seconds: float  # how long it had run when the predecessor left


def _tasks_of(text: str) -> list[CarriedTask]:
    """`container;command;seconds` records joined by `,` (a command's own commas are percent-encoded)."""
    from urllib.parse import unquote

    out = []
    for part in text.split(",") if text else []:
        fields = [unquote(x) for x in part.split(";")]
        if len(fields) == 3:
            try:
                out.append(CarriedTask(fields[0], fields[1], float(fields[2])))
            except ValueError:
                pass  # a record without a number is dropped: the successor starts whatever the predecessor managed to write
    return out


def _tg_run_of(text: str) -> dict[str, int]:
    """`chat:id,…` → `{chat: id}`; a part without a colon or without a number is dropped, never an error."""
    out: dict[str, int] = {}
    for part in text.split(","):
        chat, sep, mid = part.partition(":")
        if chat and sep and mid.isdigit():  # an empty chat (`:7`) is not one: the predecessor's own keys are never empty
            out[chat] = int(mid)
    return out


@dataclass(slots=True)
class RestartCarry:
    """The carry across a restart. A successor reads it once, at its start (`from_env` pops: nothing of the
    predecessor's is carried twice); a restarting process writes it once, at its end (`to_env` — only what
    differs from what the successor would start with, as the flags say). `tg_run` is live state, not a
    start's: per chat, the last Telegram message this process ran, kept current by the inbox."""

    restarted: bool = False
    draft: str | None = None  # what was on the line when the predecessor exec'd
    effort: str | None = None  # the predecessor's live effort, when the user had moved it
    tg_mirror: bool = False  # … and its Telegram mirror, when it was on
    mode: str | None = None  # … and its live permission mode
    mcp_off: list[str] = field(default_factory=list)  # … and its `/mcp off`
    tg_run: dict[str, int] = field(default_factory=dict)  # … and, per chat, the last Telegram message it ran
    tg_session: str | None = (
        None  # … and its inbox's routing key, when a `/clear` left it another session's than the one resumed (`RESTART_TG_SESSION_ENV`)
    )
    tasks: list[CarriedTask] = field(default_factory=list)  # … and its sandboxed tasks still running: re-attached by the successor

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> RestartCarry:
        """The carry in the environment, taken out of it (`env` is `os.environ` by default: a caller passing
        its own mapping pops from that)."""
        env = os.environ if env is None else env
        return cls(
            restarted=bool(env.pop(RESTART_ENV, None)),
            draft=env.pop(RESTART_DRAFT_ENV, None),
            effort=env.pop(RESTART_EFFORT_ENV, None),
            tg_mirror=env.pop(RESTART_TG_ENV, None) == "1",
            mode=env.pop(RESTART_MODE_ENV, None),
            mcp_off=[x for x in env.pop(RESTART_MCP_ENV, "").split(",") if x],
            tg_run=_tg_run_of(env.pop(RESTART_TG_RUN_ENV, "")),
            tg_session=env.pop(RESTART_TG_SESSION_ENV, None) or None,
            tasks=_tasks_of(env.pop(RESTART_TASKS_ENV, "")),
        )

    def to_env(self, *, default_mode: str, default_effort: str, valid_modes: tuple[str, ...] | None = None) -> dict[str, str]:
        """The environment a restart hands its successor: `RESTART_ENV`, and each carried value only when it
        differs from what the successor would start with on its own — a live mode or effort that is the
        configured one is not carried (the successor finds it by itself)."""
        out = {RESTART_ENV: "1"}
        if self.mode is not None and self.mode != default_mode:
            out[RESTART_MODE_ENV] = self.mode
        if self.draft:
            out[RESTART_DRAFT_ENV] = self.draft
        if self.effort is not None and self.effort != default_effort:
            out[RESTART_EFFORT_ENV] = self.effort
        if self.tg_mirror:
            out[RESTART_TG_ENV] = "1"
        if self.mcp_off:
            out[RESTART_MCP_ENV] = ",".join(sorted(self.mcp_off))
        if self.tg_run:
            out[RESTART_TG_RUN_ENV] = ",".join(f"{chat}:{mid}" for chat, mid in sorted(self.tg_run.items()))
        if self.tg_session:
            out[RESTART_TG_SESSION_ENV] = self.tg_session
        if self.tasks:
            from urllib.parse import quote

            out[RESTART_TASKS_ENV] = ",".join(f"{t.container};{quote(t.command, safe='')};{t.seconds:.3f}" for t in self.tasks)
        return out
