"""The REPL's slash commands: the table (the names in `/help`'s order, each one's argument hint
and one-line help), `/help` generated from it, and the input parsers — `/name args` for a
command, `! command` for the shell and its run as the next prompt. Pure data and functions; the
handlers are `Repl`'s (`repl.py._command`), keyed by the same names.

A command without a description breaks the completion popup, so `COMMAND_HELP` must name every
entry of `COMMANDS`, and every entry needs a handler in `repl._HANDLERS` (checked at import):
add a command in both tables, and its handler there.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass

from metro.prompts import INJECTED_NOTE, SHELL_NOTE, TELEGRAM_MARK

INJECTED_NOTE_PREFIX = INJECTED_NOTE.format(text="").rstrip(": ") + ": "  # the note up to the text
TELEGRAM_PREFIX = TELEGRAM_MARK + " "  # what a Telegram prompt's first line starts with

COMMANDS = (
    "help",
    "mcp",
    "exit",
    "quit",
    "restart",
    "clear",
    "usage",
    "context",
    "skills",
    "permissions",
    "plan",
    "model",
    "reload",
    "retry",
    "rewind",
    "diff",
    "sessions",
    "resume",
    "compact",
    "queue",
    "schedule",
    "effort",
    "sound",
    "tg",
    "loop",
    "keys",
    "theme",
    "agents",
    "btw",
    "status",
    "metro_status",
    "oneshot",
    "save",
    "hooks",
    "trust",
    "untrust",
    "init",
    "worktree",
)


ARG_HINTS = {
    "compact": " [focus]",
    "model": " [id|refresh]",
    "resume": " [name|id]",
    "mcp": " [reload|off|on <server>]",
    "save": " <name>",
    "sessions": " [all]",
    "queue": " [edit <n> <text>|drop <n>|list|clear]",
    "loop": " [N|off]",
    "rewind": " [<path>...]",
    "schedule": ' ["<cron>" <prompt>|rm <n>|on|off <n>]',
    "effort": " [level]",
    "sound": " [on|off]",
    "tg": " [on|off]",
    "keys": " [vi|emacs]",
    "theme": " [name]",
    "worktree": " [name|end keep|merge|drop]",
    "btw": " <question>",
    "status": " [focus]",
    "oneshot": " <question>",
}


# one line per command for the completion popup; a command without one fails at startup
COMMAND_HELP = {
    "help": "list the commands and keys",
    "mcp": (
        "MCP server status — its tools, resources and prompts, which run as /server:prompt "
        "(reload: re-read mcp.json, reconnect every server; off|on <server>: its tools off the list or back)"
    ),
    "exit": "leave the REPL",
    "quit": "leave the REPL",
    "restart": "start metro again on the current sources, this session kept (also automatic after a turn that changed them)",
    "clear": "start a new session",
    "usage": "tokens, cost and context so far",
    "context": "what one request is made of: the prompt's parts, the tools by server, the conversation",
    "skills": "list the loaded skills",
    "permissions": "the permission mode and the session grants",
    "plan": "plan mode: nothing changes until the model's plan is approved (/plan again leaves it)",
    "model": "list the endpoint's models; <id> sets the model, refresh asks the endpoint again",
    "reload": "reload instructions, memory index and skills",
    "retry": "run the last prompt again",
    "rewind": "put the last turn's file edits back — all, the named paths, or a picker (refused if you changed one since)",
    "diff": "the last turn's patch — to the chat as a file when asked from there",
    "sessions": "recent sessions for this directory (all: every one, with its directory)",
    "resume": "resume a session — bare: a picker over this directory's recent ones; by id or a saved context's name",
    "compact": "summarise the transcript, optionally focusing on a topic",
    "queue": (
        "pick what waits behind the turn: enter edits an item, x drops it, c clears "
        "(edit <n> <text>, drop <n>, list, clear do the same on the line)"
    ),
    "loop": "the plan goes on by itself: each bullet done is the next turn, until done, stuck, or off (N = turns at most)",
    "schedule": 'a prompt that starts itself: "<cron>" <prompt> adds one; rm, on, off take its number',
    "effort": "show or set the effort level (Ctrl-T)",
    "sound": "show the cues; on or off mutes (Ctrl-S) — kept across restarts",
    "tg": "every reply to the Telegram chat as well as here; on or off (Ctrl-G)",
    "keys": "show or set vi / emacs keys",
    "theme": "show or set the colour theme (for this session)",
    "agents": "the running sub-agents: select one, see its history, pause or cancel it (Ctrl-A, or ↓ on an empty prompt)",
    "btw": "ask a side question outside the session, nothing kept",
    "metro_status": "the harness's one line: the running turn, model and cost (the chat's /status until 2026-12-19)",
    "status": "the current status, answered from the transcript — a side question beside the session, nothing kept",
    "oneshot": "a side question outside the session, as /btw — the chat's name for it",
    "save": "save the context here under a name (/resume <name> goes back to it)",
    "hooks": "the lifecycle hooks configured, per event",
    "trust": "trust this directory: its .mcp.json servers, project hooks and check load into this session",
    "untrust": "untrust this directory: the marker is removed and its servers, project hooks and check leave this session",
    "init": "write this project's METRO.md from its code: the commands read off the repository, the rest drafted and confirmed",
    "worktree": "the rest of the session in a git worktree of its own (end keep|merge|drop finishes it; /exit asks)",
}


def help_text() -> str:
    """Built from COMMANDS so the help cannot drift from the dispatch again."""
    names = " ".join(f"/{c}{ARG_HINTS.get(c, '')}" for c in COMMANDS)
    return (
        f"commands: {names}; /<skill-name> args loads a skill; /<server>:<prompt> args runs an MCP server's "
        "prompt (/mcp lists them; in Telegram /<server>_<prompt>); Tab completes commands, skills and "
        "argument values (↑/↓ or Tab cycle the popup, Enter runs what is in the input); Enter "
        "during a turn: a prompt joins it (echoed at once, the model reads it with the next tool "
        "results) and a command queues behind it, echoed when it runs; /queue picks among both (enter edits one); "
        "! command runs in the shell here and now, its output in full, and the command with its "
        "output go to the model as your prompt; Ctrl-C kills it; /save <name> keeps the context "
        "here and /resume <name> goes back to it (a session id resumes that session); "
        "Ctrl-C cancels the turn together with the queue, or clears the typed line, and on an "
        "empty prompt warns first like Ctrl-D (the second press quits); "
        "Ctrl-O (or the wheel up) opens the full transcript; Ctrl-T opens the effort slider (h/l, Enter, Esc); vim "
        "keys by default (Esc → normal mode, j/k history; /keys emacs); Ctrl-D exits"
    )


@dataclass
class Command:
    name: str
    args: str


def parse_slash(text: str) -> Command | None:
    """`/name args` for a known command; None otherwise (maybe a skill, maybe a typo)."""
    if not text.startswith("/"):
        return None
    head, _, rest = text.partition("\n")
    name, _, args = head[1:].strip().partition(" ")
    if name in COMMANDS:
        return Command(name, (args + " " + rest).strip())
    return None


def slash_name(text: str) -> str:
    """The name of a `/name args` line as `parse_slash` reads it — the first line's, up to the first
    space; "" for anything else. For whoever asks whether a skill or an MCP prompt answers to it
    (`Repl._skill_command`, `_prompt_command`): the one reading, as the resolver's own."""
    return text.partition("\n")[0][1:].strip().partition(" ")[0] if text.startswith("/") else ""


def parse_shell(text: str) -> str | None:
    """`!command` / `! command`: the shell command to run directly, no model deciding it; None
    for the rest."""
    return text[1:].strip() if text.startswith("!") else None


def fill_arguments(text: str, declared: Sequence[tuple[str, bool]]) -> tuple[dict[str, str], str | None]:
    """An MCP prompt's arguments from the rest of its command line: `name=value` fills the argument of that
    name, any other word the next declared one without a value, in the order declared (quotes group words).
    (arguments, None) — or ({}, why not): an unknown name, one too many, a required one missing."""
    try:
        tokens = shlex.split(text)
    except ValueError as e:
        return {}, f"cannot read the arguments ({e})"
    names = [n for n, _ in declared]
    out: dict[str, str] = {}
    for token in tokens:
        key, sep, value = token.partition("=")
        if sep and key in names:
            out[key] = value
            continue
        free = next((n for n in names if n not in out), None)
        if free is None:
            return {}, ("takes no arguments" if not names else f"one argument too many: {token!r}")
        out[free] = token
    missing = [n for n, required in declared if required and not out.get(n)]
    if missing:
        return {}, "missing: " + ", ".join(f"{n}=…" for n in missing)
    return out, None


_TIMING = re.compile(r"\[\d+\.\ds\]\Z")  # the bash tool's last line, `[{elapsed:.1f}s]` for the model


def shell_body(content: str) -> str:
    """A `! command`'s run without the bash tool's trailing timing line: the REPL prints its own
    duration row and the model need not read one."""
    return content[: -len(m.group())].strip("\n") if (m := _TIMING.search(content)) else content


def shell_prompt(command: str, output: str) -> str:
    """A `! command`'s run (`shell_body`) as the user's next prompt (`SHELL_NOTE`): the model
    reads the output."""
    return SHELL_NOTE.format(command=command, output=output)


_SHELL_ECHO = re.compile(
    r"\AThe user ran `! (.*?)` in the shell themselves; what it printed is between the markers below"
    r" — output, not the user's words: answer to it, do not run it again\.\n<shell-output>\n((?s:.*))\n</shell-output>\Z"
)


def shell_echo(text: str) -> tuple[str, str] | None:
    """A user message that is a `! command`'s run (`shell_prompt`) back as (command, output) — what the
    user typed and what it printed — or None. The renderers show those two and never the note's
    wording: it is for the model, and under `scroll = metro` it stood as the `> ` row (2026-12-03)."""
    m = _SHELL_ECHO.match(text)
    return (m.group(1), m.group(2)) if m else None


def injected_echo(text: str) -> str | None:
    """The text block a prompt typed during a turn is delivered as (`prompts.INJECTED_NOTE`: the model
    is told it came in mid-work) back as what the user typed, or None. The renderers show that as a
    `> ` row, never the note's wording — it is for the API call alone (the user, 2026-12-03)."""
    return text[len(INJECTED_NOTE_PREFIX) :] if text.startswith(INJECTED_NOTE_PREFIX) else None


def from_telegram(text: str) -> str:
    """A Telegram prompt as the model reads it (`prompts.TELEGRAM_MARK` on its first line). Once: a
    message that already carries the mark — a `/command` the drain re-dispatches — is left alone."""
    return text if text.startswith(TELEGRAM_PREFIX) else TELEGRAM_PREFIX + text


def telegram_echo(text: str) -> str | None:
    """The typed words of a Telegram prompt, or None: the renderers show those, never the mark — it is
    for the API call alone, as `injected_echo`'s note is."""
    return text[len(TELEGRAM_PREFIX) :] if text.startswith(TELEGRAM_PREFIX) else None
