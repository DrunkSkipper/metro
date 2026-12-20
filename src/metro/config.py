"""Configuration: defaults <- ~/.metro/config.toml <- --config <file> <- CLI overrides.

${VAR} references in string values are expanded from the environment, so secrets never
live in the file. Each config file's `themes/` directory holds theme files (`<name>.toml`),
read before the file's own `[themes.*]` tables.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from metro.prune import DEFAULT_KEEP_INPUT_TURNS, DEFAULT_KEEP_RESULTS_TURNS, DEFAULT_KEEP_THINKING_TURNS
from metro.sound import Sound, from_toml
from metro.status import StatusTheme
from metro.theme import Theme, default_theme, resolve_theme, themes_from_dir
from metro.types import Prices


class ConfigError(Exception):
    pass


def metro_dir() -> Path:
    """metro's home (`METRO_DIR`, default `~/.metro`): the sessions and logs, and the user-level
    setup — `METRO.md` (metro's own instructions file), `settings.json` (hooks, enabled plugins,
    `env`), `mcp.json`, `skills/`, `plugins/`, `memory/` (the global one; a project's is its own
    `.metro/memory`, 2026-12-11), `projects/` (the trust markers), and metro's own `config.toml`
    with its `themes/` (2026-12-03: everything metro owns under the one roof — the XDG directory was
    the odd one out). The layout is Claude Code's, the files are metro's own: nothing of another
    tool's is read (2026-12-05, the user). An absolute path; `~` is expanded (the `allow_paths`
    patterns built from it are matched against resolved targets)."""
    return Path(os.environ.get("METRO_DIR") or Path.home() / ".metro").expanduser()


def project_dirs(cwd: Path) -> list[Path]:
    """A project's config dirs: `<cwd>/.metro` alone — its `METRO.md`, `skills/`, `rules/`,
    `settings.json`, `mcp.json`. Another tool's `.claude/` is not read (2026-12-05, the user: metro
    does not concern itself with it)."""
    return [cwd / ".metro"]


@functools.lru_cache(maxsize=64)
def repo_home(cwd: Path) -> Path:
    """The working tree a directory belongs to as a repository's home: `cwd` itself — unless it is a linked git
    worktree (2026-12-08, `--worktree`), whose `.git` is a file pointing at the main tree's: then that tree.
    Trust, memory and the project's slug are the repository's, not the checkout's. No git, not a repository, a
    bare one, a directory below either: `cwd`."""
    cwd = Path(cwd).expanduser().resolve()
    if not (cwd / ".git").exists():
        return cwd
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return cwd
    common = Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None
    if common is None or common.name != ".git" or common.parent == cwd:
        return cwd
    return common.parent if (common.parent / ".git").is_dir() else cwd


@functools.lru_cache(maxsize=256)
def repo_root(cwd: Path) -> Path:
    """The repository's top directory: where a project's `.metro/` lives (its memory, its scratch), so a
    session in a subdirectory finds the project's and grows none of its own. A linked worktree's is the
    main tree's (`repo_home`); no git or not a repository: `cwd` — a plain directory is its own project."""
    cwd = Path(cwd).expanduser().resolve()
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return cwd
    if out.returncode != 0 or not out.stdout.strip():
        return cwd
    top = repo_home(Path(out.stdout.strip()))
    return top if top.is_dir() else cwd


def project_slug(path: Path) -> str:
    """The project-directory slug (Claude Code's): the absolute path with / and . replaced by '-' — of the
    repository's main tree when the path is a linked worktree (`repo_home`)."""
    return str(repo_home(Path(path))).replace("/", "-").replace(".", "-")


def session_label(cwd: Path, session_id: str) -> str:
    """What a Telegram reader sees as the instance's name (the first line of every message the
    container sends, and the `/sessions` list): the project's directory name, a middle dot, the
    session id's first eight — `metro · 20261203T1`, two instances of one project told apart by
    the id. Plain text; the container bolds it."""
    return f"{Path(cwd).resolve().name} · {session_id[:13]}"


def trust_file(cwd: Path, home: Path | None = None) -> Path:
    """The marker that a project directory is trusted (`/trust`): what lets its own executable
    config load — `<cwd>/.mcp.json` servers and the project's settings hooks, which no permission
    mode starts without it. Under metro's home, never in the directory (a cloned repo cannot ship
    its own trust) and outside `allow_paths` (the model cannot grant it); read per call, like
    `metro_dir()`."""
    return (home or metro_dir()) / "projects" / project_slug(cwd) / "trusted"


def cwd_trusted(cwd: Path, home: Path | None = None) -> bool:
    return trust_file(cwd, home).is_file()


def default_config_path() -> Path:
    """metro's own config file: `config.toml` in its home, with its `themes/` next to it."""
    return metro_dir() / "config.toml"


def expand_path(p: str | Path) -> Path:
    return Path(os.path.expanduser(str(p)))


@dataclass
class ProviderConfig:
    name: str
    base_url: str | None = None  # None = Anthropic's own (api.anthropic.com)
    api_version: str = "2023-06-01"  # the `anthropic-version` header (`provider.transport.DEFAULT_API_VERSION`)
    auth: str = "api_key"  # api_key -> x-api-key header | bearer -> Authorization: Bearer
    key_env: str = ""
    key_file: str | None = None
    model: str = ""
    fast_model: str = ""
    context_limit: int = 200_000
    max_tokens: int = 64_000
    cache_control: bool = True
    thinking: dict[str, Any] | None = None
    auto_mode_model: str = ""  # classifier model for -p auto; empty = the provider's fast_model, else the main model
    # reasoning effort sent as output_config.effort (EFFORT_LEVELS). `medium`: thinking was 64 % of
    # all output tokens over the 44 sessions of 2026-11-28..12-03 at `high`, ~6.7 h of 10.5 h of API time
    effort: str = "medium"
    # the request's name for the output cap on the `openai` wire: the API's `max_completion_tokens`, since the
    # reasoning models — which a server that predates them ignores silently (ollama 0.40: 2,862 completion tokens
    # under a cap of 300, and the cut stream saying `stop`; recorded 2026-12-19) — or the older `max_tokens`,
    # which it honours (`length` at 300)
    max_tokens_name: str = "max_completion_tokens"
    # the provider's own server-side tools, declared in the request and run by the endpoint (Z.ai's
    # `web_fetch` / `web_search`: a page and a search with no key but the provider's, nothing fetched
    # or installed on this side — the user: "z.ai has built in fetch tool - try that", 2026-12-05)
    server_tools: tuple[str, ...] = ()
    # the wire the endpoint speaks (`anthropic`: the Messages API; `openai`: `chat/completions` — ollama, vLLM,
    # LM Studio, OpenAI). `build_provider` picks the class; a knob the wire has no place for (`thinking`,
    # `cache_control`, `api_version`, `server_tools`) is silently not sent there (2026-12-18)
    wire: str = "anthropic"

    def __post_init__(self) -> None:
        if self.wire not in WIRES:
            raise ConfigError(f"[providers.{self.name}] wire must be one of {', '.join(WIRES)}")

    def resolve_key(self) -> str:
        if self.wire == "openai" and not self.key_env and not self.key_file:  # a server on localhost asks none
            return ""
        if self.key_env and os.environ.get(self.key_env, "").strip():
            return os.environ[self.key_env].strip()
        if self.key_file:
            p = expand_path(self.key_file)
            if p.is_file():
                return p.read_text().strip()
        # the same credential Claude Code injects for this endpoint, then the one metro's
        # settings.json carries in its `env` (Claude Code's shape)
        alt = "ANTHROPIC_AUTH_TOKEN" if self.auth == "bearer" else "ANTHROPIC_API_KEY"
        if os.environ.get(alt, "").strip():
            return os.environ[alt].strip()
        settings = metro_dir() / "settings.json"
        try:
            token = str(json.loads(settings.read_text()).get("env", {}).get(alt, "")).strip()
        except (OSError, ValueError, AttributeError):
            token = ""
        if token:
            return token
        hint = f"set {self.key_env}" + (f" or create {self.key_file}" if self.key_file else "")
        raise ConfigError(f"no API key for provider '{self.name}': {hint}")


EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")  # the API's own set
WIRES = ("anthropic", "openai")  # `ProviderConfig.wire`: the wire an endpoint speaks
MAX_TOKENS_NAMES = ("max_completion_tokens", "max_tokens")  # `ProviderConfig.max_tokens_name`: the cap's name on the `openai` wire
PERMISSION_MODES = ("auto", "ask", "yolo", "read-only", "plan")  # `permission_mode`'s and `-p`'s; a restart carries the live one


DEFAULT_PROVIDERS: dict[str, ProviderConfig] = {
    "zai": ProviderConfig(
        name="zai",
        base_url="https://api.z.ai/api/anthropic",
        auth="bearer",
        key_env="ZAI_API_KEY",
        key_file="~/.zai_key",
        # Claude Code's "[1m]" suffix is a client-side alias marker, not part of the id
        model="glm-5.4",
        fast_model="glm-5.3-flash",
        context_limit=1_000_000,
        # the endpoint caches automatically and reports the reads (a live session: 15 of 15 requests served,
        # hundreds of thousands of tokens each) — the marker changes nothing there (doctor, 2026-12-09:
        # hits and misses alike with and without it), so none is sent. `False` since 2026-11-29, on a probe
        # that was wrong for another reason: it read 0 once and called the cache "ignored".
        cache_control=False,
        # without it GLM writes its reasoning into the text channel (doctor: accepted, signed)
        thinking={"type": "adaptive", "display": "summarized"},
        # the endpoint runs these itself: the tool block comes back as a `mcp_tool_use` /
        # `mcp_tool_result` pair in the same message (probe, 2026-12-05) — metro carries them as
        # RawBlocks and never answers them (they are not its calls: `tool_uses()` sees no ToolUseBlock)
        server_tools=("web_fetch", "web_search"),
    ),
    "anthropic": ProviderConfig(
        name="anthropic",
        auth="api_key",
        key_env="ANTHROPIC_API_KEY",
        model="claude-opus-5-5",
        fast_model="claude-haiku-5-5",
        context_limit=1_000_000,
    ),
    # a local server (ollama on its default port): no key, the OpenAI-compatible wire, a small context
    "ollama": ProviderConfig(
        name="ollama",
        wire="openai",
        base_url="http://127.0.0.1:11434/v1",
        model="qwen3:4b",
        context_limit=40_960,
        effort="",
        max_tokens_name="max_tokens",
    ),
}

SCRATCH = Path("/tmp")  # the system's scratch dir: a write root, allowed without asking
# the shell `Bash` runs (`Config.shell`): zsh where the machine has it — a Mac, whose quirks the docs and
# the user's habits assume — else bash, else sh. A fact of the machine, read once per process; until
# 2026-12-10 it was `/bin/zsh` whoever ran it, and on the sandbox image (bash alone) every call was
# "cannot start /bin/zsh"
SHELL = next((s for s in ("/bin/zsh", "/bin/bash", "/bin/sh") if Path(s).is_file()), "/bin/zsh")
DEFAULT_MAX_TURNS = 60  # steps a sub-agent (the Agent tool) may take before it must answer: `max_agent_turns`' default
DEFAULT_MAX_TOOL_CALLS = 32  # `max_tool_calls`' default: `loop.DEFAULT_MAX_TOOL_CALLS` is the same number, a layer apart

# metro's own setup under its home: what a session may change without the ask — write roots
# (`app.project_roots`) and `allow_paths` (`default_permissions`). The instructions file, the
# settings (hooks, plugins, the key's `env`), the MCP servers, the skills, the hook scripts, the
# plugins, the CA cert — by name, so the sessions, the history and the logs under the same home
# stay out of the roots: the transcript is the audit log. (name, a directory?)
METRO_CONFIG: tuple[tuple[str, bool], ...] = (
    ("METRO.md", False),  # metro's own instructions file
    ("settings.json", False),
    ("mcp.json", False),
    ("skills", True),
    ("hooks", True),
    ("plugins", True),
    ("certs", True),
)
# the same for the checkout metro runs from (`prompts.own_checkout`, already a write root): its
# sources, tests, notes and build files — not `.git/`, `.venv/` or the dist
OWN_SOURCE: tuple[tuple[str, bool], ...] = (
    ("src", True),
    ("tests", True),
    ("notes", True),
    ("METRO.md", False),  # metro's own instructions file: the edit target
    ("METRO.brief.md", False),  # its distillate, what the context carries (2026-12-19)
    ("README.md", False),
    ("CHANGELOG.md", False),  # the decisions log since 2026-12-18 (the user's yes): a row written to it asks nothing
    ("Makefile", False),
    ("pyproject.toml", False),
    ("metro.spec", False),
    ("docker", True),  # the Telegram daemon's source: metro's own, as much as src/ (the user, 2026-12-04)
)


def _entries(base: Path, entries: tuple[tuple[str, bool], ...]) -> list[Path]:
    return [base / name for name, _ in entries]


def metro_config_paths() -> list[Path]:
    """`METRO_CONFIG` under `METRO_DIR`: write roots, so the tools can write there at all (the
    checkout's root is `prompts.own_checkout` whole; its allowed entries are `allow_paths` only)."""
    return _entries(metro_dir(), METRO_CONFIG)


def _allow_patterns(base: Path, entries: tuple[tuple[str, bool], ...]) -> list[str]:
    """The entries as `allow_paths` patterns: a directory's whole tree (`*` crosses `/` in fnmatch),
    a file as itself."""
    return [str(base / name) + ("/*" if is_dir else "") for name, is_dir in entries]


def default_permissions() -> dict[str, list[str]]:
    """The default rule lists. `allow_paths`: the memory dir (under `METRO_DIR`, read per Config),
    metro's own config and its own sources (above), and `/tmp` — a write there never asks. `scratch_paths`:
    the checkout's `notes/scratch`, where an `rm`/`mv` never asks either (`permissions.scratch_write_targets`)."""
    from metro.prompts import own_checkout  # lazy: the self-modification block's helper

    perms = {k: list(v) for k, v in DEFAULT_PERMISSIONS.items()}
    home = metro_dir()
    own = own_checkout()
    perms["allow_paths"] = [
        f"{home}/memory/*",  # the global memory (`~/.metro/memory`); the project's joins per session (`build_permissions`)
        *_allow_patterns(home, METRO_CONFIG),
        *(_allow_patterns(own, OWN_SOURCE) if own is not None else []),
        *perms["allow_paths"],
    ]
    if own is not None:
        perms["scratch_paths"] = [str(own / "notes" / "scratch"), *perms["scratch_paths"]]
    return perms


DEFAULT_PERMISSIONS: dict[str, list[str]] = {
    "allow_tools": ["Read", "List_dir", "Glob", "Grep", "Skill"],
    "ask_tools": ["Write", "Update", "Bash", "mcp__*"],
    "deny_tools": [],
    # paths kept from the model — refused before the mode, a sweep leaves them out (`permissions.denied_path`).
    # Empty by default: a guard is built on a recorded sample, and of 4,650 recorded reads none named a key file
    # (2026-12-10); `~/.ssh`, `~/.aws/credentials`, a configured key file are the user's to name
    "deny_paths": [],
    # the memory dir and /tmp never ask: notes and scratch files (both write roots, `app.project_roots`);
    # the memory dir's pattern depends on `METRO_DIR`, so `default_permissions` adds it per Config
    "allow_paths": [f"{SCRATCH}/*"],
    # trees the session may empty without the ask — an `rm`/`mv` whole inside one (`permissions.scratch_write_targets`);
    # the checkout's `notes/scratch` joins per Config (`default_permissions`): the throwaway scripts' ground
    "scratch_paths": [str(SCRATCH)],
    "allow_bash": [
        "git status",
        "git diff",
        "git log",
        "git show",
        "ls",
        "cat",
        "head",
        "tail",
        "rg",
        "grep",
        "which",
        "make test",
        "make fast",
        "uv run pytest",
        "uv run ruff",
        "docker compose",  # the daemon's rebuild: `up -d --build` recreates the running container; a grant the user made (2026-12-04)
        # docker's read-only queries: they change nothing, and a daemon-rebuild session runs each of
        # them several times (the user, 2026-12-05). A redirection still asks — the rule's own design
        "docker ps",
        "docker logs",
        "docker images",
        "docker inspect",
    ],
    # find is deliberately absent: -delete/-exec run arbitrary commands under a plain prefix
    "deny_bash": [
        "sudo ",
        "rm -rf /",
        "git push --force",
        "git push -f",
        "git reset --hard",
        "shutdown",
        "reboot",
    ],
    # allow/deny rules that are regexes (N16, 2026-12-19): matched whole against each shell segment, an allow
    # only on a simple command, as a prefix is (`permissions._decide_bash`). Empty by default — a rule is built on
    # a recorded sample: the user's own `^ssh sbx …`, `^clab deploy …` go in `~/.metro/config.toml`.
    "allow_bash_re": [],
    "deny_bash_re": [],
}


DEFAULT_TELEGRAM: dict[str, Any] = {
    "token_env": "METRO_BOT_TOKEN",
    "fallback_token_env": "TELEGRAM_BOT_TOKEN",
    "chat_id_file": "",  # filled per Config under `METRO_DIR` (`default_telegram`): <home>/telegram_chat_id
    "chat_id": None,
    "allowed_chats": [],
    "allowed_dirs": [],
    "url": "",  # the dockerised daemon's MCP endpoint; empty = the private stdio child. TELEGRAM_MCP_URL too
    "status_interval": 2.0,
    "permission_timeout": 300.0,
}


def default_telegram() -> dict[str, Any]:
    """`[telegram]`'s defaults; the chat-id file lives under `METRO_DIR`, read per Config — the
    same path the standalone server (`metro mcp telegram`) falls back to."""
    return {**DEFAULT_TELEGRAM, "chat_id_file": str(metro_dir() / "telegram_chat_id")}


# Z.ai's list prices, USD per million tokens (docs.z.ai/guides/overview/pricing, 2026-12-20). Until this table every
# cost was $0.0000 — the toolbar's, every `turn_end` record's, `metro stats`' — on the provider metro is built
# around: an empty table and `prices_for`'s silent zero. The user's `[prices."<model>"]` overrides an entry.
DEFAULT_PRICES: dict[str, Prices] = {
    "glm-5.4": Prices(1.40, 4.40, 0.26),
    "glm-5.3": Prices(1.40, 4.40, 0.26),
    "glm-5.2": Prices(1.40, 4.40, 0.26),
    "glm-5.3-flash": Prices(0.15, 0.50, 0.03),  # the cached figure is the family's ratio: the page quotes none for Flash
    "glm-5": Prices(1.00, 3.20, 0.20),
    "glm-4.7": Prices(0.60, 2.20, 0.11),
    "glm-4.6": Prices(0.60, 2.20, 0.11),
}


@dataclass
class Config:
    provider: str = "zai"
    providers: dict[str, ProviderConfig] = field(default_factory=lambda: {k: replace(v) for k, v in DEFAULT_PROVIDERS.items()})
    model: str | None = None  # overrides the provider's model
    auto_mode_model: str = ""  # the auto-mode classifier's model; empty = the provider's auto_mode_model, else its fast_model
    auto_mode_shadow: str = ""  # a second provider's name (e.g. `ollama`): every call the classifier judges is also sent
    # to a classifier on that provider, after the verdict — never waited on, never deciding. Its verdicts are
    # recorded (`shadow_verdict`) and appended as learning samples (`~/.metro/shadow/<session>.jsonl`) (2026-12-18)
    auto_mode_shadow_json: bool = False  # with it: the shadow's answer forced to the verdict's JSON schema and no
    # thinking before it (`reasoning_effort: none`) — qwen3:4b answers in 1.3 s where it thinks for 70 s and reaches
    # no verdict; the openai wire alone (`notes/tools/ollama_speed_probe.py`, 2026-12-19)
    base_url: str | None = None  # overrides the provider's base_url
    max_tokens: int | None = None
    effort: str | None = None  # overrides the provider's effort
    permission_mode: str = "auto"  # auto | ask | yolo | read-only | plan (read-only with a way out: `ExitPlanMode`)
    max_turns: int | None = None  # None = no cap on API turns per user turn (Ctrl-C is the brake)
    # On, both channels (the user's choice, 2026-12-08): a stream repeating a line or phrase back to back, or
    # whose text's last 200 lines draw on fewer than 40 distinct ones, ends the turn (`degenerate output`)
    # with the sound text before the loop kept. "text": the answer text alone; "off". Measured over the
    # record first (`guard_level`): the vocabulary rule fires on the 2026-12-07 runaway alone; the phrase
    # rule on one real text loop and on seven thoughts, all one session quoting fixtures. A call's input that
    # runs away into whitespace is cut under every level but "off", and the turn goes on (`loop.INPUT_WHITESPACE_RUN`).
    degenerate_guard: str = "both"
    # A response with more tool calls than this ends the turn as degenerate output, none of them run — cut as
    # the (cap + 1)-th call starts: nothing a parallel batch does (of 10,162 recorded responses the largest
    # holds 12) and what a burst does (4,648 calls, 2026-12-05 — answered one by one, their errors on the
    # session's next 815 steps; 1,134, 2026-12-10 — 8 minutes in streaming before the finished response
    # could be counted). 0 = off.
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS
    check: str | None = None  # a project's check command where its own settings name none (`project_check`)
    diagnostics: str | None = None  # …and its diagnostics command, `{file}` in it (`project_diagnostics`)
    sandbox: dict[str, Any] = field(default_factory=dict)  # `[sandbox]`: the Bash container's image, network, volumes (`metro.sandbox`)
    max_agents: int = 4  # sub-agents (the Agent tool) running at a time; more wait their turn
    max_agent_turns: int = DEFAULT_MAX_TURNS  # steps a sub-agent may take at most: the ceiling on its `max_turns`
    no_mcp: bool = False
    no_hooks: bool = False  # do not load the lifecycle hooks from the settings files
    no_sandbox: bool = False  # Bash runs on the host as before (no container); `[sandbox] enabled = false` is the setting's way
    no_telegram: bool = False  # REPL: do not receive Telegram messages, even with the daemon configured
    no_status: bool = False
    prices: dict[str, Prices] = field(default_factory=lambda: dict(DEFAULT_PRICES))  # the table, the user's `[prices.<model>]` over it
    spend_warn_tokens: int = 0  # `[spend] warn_tokens`: a row each time a turn re-sends this much context (input + cache reads); 0 = off
    compact_at: float = 0.8
    compact_turn_end: int = 250_000  # the soft ceiling: a turn that ends above it is compacted before the next prompt (tokens; 0 = off)
    keep_turns: int = 2
    keep_thinking_turns: int = DEFAULT_KEEP_THINKING_TURNS  # the wire keeps the last N turns' thinking (`prune.py`); 0 = all of it
    keep_results_turns: int = DEFAULT_KEEP_RESULTS_TURNS  # …and the last N turns' tool results whole
    keep_input_turns: int = DEFAULT_KEEP_INPUT_TURNS  # …and the last N turns' call inputs whole; an older big one keeps its head
    thinking_last_step: bool = False  # the wire sends the last assistant message's thinking alone, as the API allows
    # 9 % fewer tokens, but each step then re-sends one message and its result uncached — a loss at Z.ai's prices (2026-12-12)
    permissions: dict[str, list[str]] = field(default_factory=default_permissions)
    write_roots: list[Path] = field(default_factory=list)  # extra roots beyond cwd + memory dir
    shell: str = SHELL
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    mcp_disabled: list[str] = field(default_factory=list)
    mcp_defer: bool = True  # `[mcp] defer_tools`: a heavy MCP tool's input schema waits for `LoadArguments` (on since 2026-12-12)
    mcp_defer_floor: int = 300  # …a tool whose whole schema is lighter than this (chars) is never deferred
    mcp_full: list[str] = field(default_factory=list)  # …and a server named here keeps every tool whole
    telegram: dict[str, Any] = field(default_factory=default_telegram)
    status: StatusTheme = field(default_factory=StatusTheme)  # REPL toolbar colours
    theme: Theme = field(default_factory=default_theme)  # the colours ([ui] theme, [themes.*])
    themes: dict[str, Theme] = field(default_factory=dict)  # user themes, for `/theme`
    themes_dir: Path = field(default_factory=lambda: default_config_path().parent / "themes")  # <name>.toml files, next to the config file
    theme_files: dict[str, Path] = field(default_factory=dict)  # the themes that came from a file: `/theme` reads one again
    code_theme: str = "monokai"  # markdown code blocks: the theme's unless [markdown] sets one
    editing_mode: str = "vi"  # REPL keys: vi (Esc → normal mode, j/k history) or emacs
    sound: Sound = field(default_factory=Sound)  # the cues (turn end, ask, error) and the mute's settings half
    clear_screen: bool = True  # REPL: the shell's page into the scrollback at start, the screen metro's
    auto_restart: bool = True  # REPL: restart itself (`--resume`, the session kept) after a turn that changed its own sources
    scroll: str = "metro"  # REPL: who scrolls the conversation — metro (a window over the message list), or the terminal's scrollback
    startup_offer: bool = (
        True  # REPL: a folder with no instructions file is offered, once, `/init` and `/trust` (a menu on the first prompt)
    )
    collapse_tools: bool = (
        True  # REPL (`scroll = metro`): a finished turn's tool rows fold into one line under its usage line; Ctrl-O keeps every row
    )
    debug: bool = (
        False  # `--debug`: every provider request one line in <home>/logs/wire.log — its shape, time and usage (`provider/debug.py`)
    )
    config_paths: list[Path] = field(default_factory=list)

    def active_provider(self) -> ProviderConfig:
        if self.provider not in self.providers:
            raise ConfigError(f"unknown provider '{self.provider}' (known: {', '.join(sorted(self.providers))})")
        pc = self.providers[self.provider]
        return replace(
            pc,
            model=self.model or pc.model,
            # the classifier is a utility call like a compaction summary: the fast model's job unless
            # a config or --auto-mode-model names one
            auto_mode_model=self.auto_mode_model or pc.auto_mode_model or pc.fast_model or pc.model,
            base_url=self.base_url or pc.base_url,
            max_tokens=self.max_tokens or pc.max_tokens,
            effort=self.effort or pc.effort,
        )


_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_vars(value: Any) -> Any:
    """Recursively expand ${VAR} in strings (missing vars -> empty string, like the shell)."""
    if isinstance(value, str):
        return _VAR_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: expand_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_vars(v) for v in value]
    return value


def _merge_provider(pc: ProviderConfig, data: dict[str, Any]) -> ProviderConfig:
    kwargs = dict(data)
    if "base_url" in kwargs and not kwargs["base_url"]:
        kwargs["base_url"] = None
    allowed = {f.name for f in pc.__dataclass_fields__.values()}
    unknown = set(kwargs) - allowed
    if unknown:
        raise ConfigError(f"[providers.{pc.name}] unknown keys: {', '.join(sorted(unknown))}")
    if kwargs.get("effort") is not None and kwargs["effort"] not in EFFORT_LEVELS and kwargs["effort"] != "":
        raise ConfigError(f"[providers.{pc.name}] effort must be one of {', '.join(EFFORT_LEVELS)} (or empty: none sent)")
    if "wire" in kwargs and kwargs["wire"] not in WIRES:
        raise ConfigError(f"[providers.{pc.name}] wire must be one of {', '.join(WIRES)}")
    if kwargs.get("max_tokens_name") not in (None, *MAX_TOKENS_NAMES):
        raise ConfigError(f"[providers.{pc.name}] max_tokens_name must be one of {', '.join(MAX_TOKENS_NAMES)}")
    return replace(pc, **kwargs)


def _settings_tables(cwd: Path, *, trusted: bool) -> list[dict[str, Any]]:
    """The project's settings files as objects, in the hooks' order (`<dir>/.metro/settings.json`, then
    `settings.local.json`): nothing from an untrusted directory, an unreadable file skipped. The readers below
    each take the last word among them."""
    if not trusted:
        return []
    project = project_dirs(cwd)
    tables: list[dict[str, Any]] = []
    for path in [*(d / "settings.json" for d in project), *(d / "settings.local.json" for d in project)]:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            tables.append(data)
    return tables


def project_check(cfg: Config, cwd: Path, *, trusted: bool) -> str | None:
    """What "a check" is in this project: the last `check` among its settings files (`<dir>/.metro/settings.json`,
    then `settings.local.json` — the hooks' files, in the hooks' order), else `cfg.check`. Read only in a trusted
    directory, as the hooks are: the name goes into the system prompt, and a cloned repo can carry the file
    (the user's choice, 2026-12-08)."""
    declared = None
    for data in _settings_tables(cwd, trusted=trusted):
        named = data.get("check")
        if isinstance(named, str) and named.strip():
            declared = " ".join(named.split())  # the last one wins: a local file over the shared one
    return declared or (" ".join(cfg.check.split()) if cfg.check and cfg.check.strip() else None)


def project_diagnostics(cfg: Config, cwd: Path, *, trusted: bool) -> str | None:
    """What "diagnostics" are in this project: the last `diagnostics` among its settings files, else
    `cfg.diagnostics` — a shell command with `{file}` in it (and `{root}`: the tree's directory), run for one
    file by the `Diagnostics` tool (N8, 2026-12-19). Read only in a trusted directory, as the check is: it is a
    command. Measured on sbx before it was built: `clangd --check` answers in 0.13 s (a small header) to 8.7 s
    (a file that pulls in half of pt-ngfw); a live LSP session was the slower shape (12.8 s a `didChange`)."""
    declared = None
    for data in _settings_tables(cwd, trusted=trusted):
        named = data.get("diagnostics")
        if isinstance(named, str) and named.strip():
            declared = " ".join(named.split())  # the last one wins: a local file over the shared one
    return declared or (" ".join(cfg.diagnostics.split()) if cfg.diagnostics and cfg.diagnostics.strip() else None)


def project_sandbox(cfg: Config, cwd: Path, *, trusted: bool) -> dict[str, Any]:
    """The project's `[sandbox]` table as a mapping (`settings_of` merges it over `cfg.sandbox`): the last
    one among its settings files, read as the `check` is — only in a trusted directory, since it names
    volumes and the network (a cloned repo must not mount the home directory into the container)."""
    found: dict[str, Any] = {}
    for data in _settings_tables(cwd, trusted=trusted):
        table = data.get("sandbox")
        if isinstance(table, dict):
            found = {**found, **table}
    return found


def project_mcp_disabled(cwd: Path, *, trusted: bool) -> list[str]:
    """The servers a project switches off: the last `mcp.disabled` among its settings files, read as the
    `check` is — only in a trusted directory, since a project file must not silence the user's servers (a
    cloned repo could carry it). `cfg.mcp_disabled` is the user's, for every directory; the two add up. Why a
    project has a say: the tool list is the largest part of a request (2026-12-10, measured: 98 GitLab tools
    rode every step of a checkout that never called one)."""
    found: list[str] = []
    for data in _settings_tables(cwd, trusted=trusted):
        table = data.get("mcp")
        named = table.get("disabled") if isinstance(table, dict) else None
        if isinstance(named, list):
            found = [str(x) for x in named]  # the last one wins: a local file over the shared one
    return found


def project_deny_paths(cwd: Path, *, trusted: bool) -> list[str]:
    """The paths a project keeps from the model, beside the user's own (`[permissions] deny_paths`): its
    settings files' `permissions.deny_paths`, only in a trusted directory — and only ever to deny more: a
    project file cannot allow what the user denied."""
    found: list[str] = []
    for data in _settings_tables(cwd, trusted=trusted):
        table = data.get("permissions")
        named = table.get("deny_paths") if isinstance(table, dict) else None
        if isinstance(named, list):
            found += [str(x) for x in named]
    return found


GUARD_LEVELS = ("off", "text", "both")


def guard_level(value: Any) -> str:
    """`degenerate_guard` as written — "off", "text" or "both"; a bool reads as its nearest (`true`: both)."""
    if value is True:
        return "both"
    if value is False:
        return "off"
    if value in GUARD_LEVELS:
        return str(value)
    raise ConfigError(f"degenerate_guard must be one of {', '.join(GUARD_LEVELS)}")


# the top level's tables, each read by its own block of `apply_toml`; `[artifactory]` is `artifactory_mcp.settings`'s,
# read around Config
TOP_LEVEL_TABLES = frozenset(
    {
        "sandbox",
        "providers",
        "prices",
        "permissions",
        "tools",
        "mcp",
        "telegram",
        "markdown",
        "ui",
        "themes",
        "repl",
        "sound",
        "status",
        "artifactory",
    }
)
# `Config` fields a table (or the loader) sets: every other field is a top-level scalar key, derived — a field
# added to the dataclass is a key at once, never a name forgotten in a list by hand (2026-12-19, the review's A5)
TABLE_FIELDS = frozenset(
    {
        "providers",
        "sandbox",
        "prices",
        "permissions",
        "write_roots",
        "mcp_servers",
        "mcp_disabled",
        "mcp_defer",
        "mcp_defer_floor",
        "mcp_full",
        "telegram",
        "status",
        "theme",
        "themes",
        "themes_dir",
        "theme_files",
        "code_theme",
        "editing_mode",
        "sound",
        "clear_screen",
        "auto_restart",
        "scroll",
        "startup_offer",
        "collapse_tools",
        "config_paths",
    }
)
SCALARS = frozenset(f.name for f in fields(Config)) - TABLE_FIELDS - TOP_LEVEL_TABLES
# where a key the user wrote at the top level really lives: the refusal's hint
TABLE_OF = {
    **{f.name: "[providers.<name>]" for f in fields(ProviderConfig) if f.name != "name"},
    **{k: "[permissions]" for k in DEFAULT_PERMISSIONS},
    "write_roots": "[tools] write_roots",
    "theme": "[ui] theme",
    "code_theme": "[markdown] code_theme",
    **{k: "[mcp]" for k in ("servers", "disabled", "defer_tools", "defer_floor", "full")},
    **{k: "[repl]" for k in ("editing_mode", "clear_screen", "auto_restart", "scroll", "startup_offer", "collapse_tools")},
}


def apply_toml(cfg: Config, data: dict[str, Any]) -> Config:
    data = expand_vars(data)
    if unknown := set(data) - SCALARS - TOP_LEVEL_TABLES:
        hints = " · ".join(f"`{k}` is {TABLE_OF[k]}" for k in sorted(unknown) if k in TABLE_OF)
        raise ConfigError(f"unknown top-level key(s): {', '.join(sorted(unknown))}" + (f" — {hints}" if hints else ""))
    scalars: dict[str, Any] = {}
    for key in SCALARS:
        if key in data:
            scalars[key] = data[key]
    if scalars:
        if scalars.get("effort") is not None and scalars["effort"] not in EFFORT_LEVELS:
            raise ConfigError(f"effort must be one of {', '.join(EFFORT_LEVELS)}")
        if "degenerate_guard" in scalars:
            scalars["degenerate_guard"] = guard_level(scalars["degenerate_guard"])
        for key in ("keep_thinking_turns", "keep_results_turns", "keep_input_turns", "max_tool_calls", "spend_warn_tokens"):
            if key in scalars and (isinstance(scalars[key], bool) or not isinstance(scalars[key], int) or scalars[key] < 0):
                raise ConfigError(f"{key} must be an integer >= 0 (0 = off)")
        if "thinking_last_step" in scalars and not isinstance(scalars["thinking_last_step"], bool):
            raise ConfigError("thinking_last_step must be a boolean")
        if "debug" in scalars and not isinstance(scalars["debug"], bool):
            raise ConfigError("debug must be a boolean")
        cfg = replace(cfg, **scalars)
    if "sandbox" in data:
        table = data["sandbox"]
        if not isinstance(table, dict):
            raise ConfigError("[sandbox] must be a table")
        if table.get("docker", "read") not in ("read", "off"):
            raise ConfigError("[sandbox] docker must be `read` (the daemon behind the gate) or `off`")
        cfg = replace(cfg, sandbox={**cfg.sandbox, **table})
    providers = dict(cfg.providers)
    for name, pdata in (data.get("providers") or {}).items():
        base = providers.get(name) or ProviderConfig(name=name)
        providers[name] = _merge_provider(base, dict(pdata))
    cfg = replace(cfg, providers=providers)
    prices = dict(cfg.prices)
    for model, pr in (data.get("prices") or {}).items():
        prices[model] = Prices(
            input=float(pr.get("input", 0.0)),
            output=float(pr.get("output", 0.0)),
            cache_read=float(pr.get("cache_read", 0.0)),
        )
    cfg = replace(cfg, prices=prices)
    perms = {k: list(v) for k, v in cfg.permissions.items()}
    for key, val in (data.get("permissions") or {}).items():
        if key == "mode":
            cfg = replace(cfg, permission_mode=str(val))
        elif key in perms:
            perms[key] = [str(x) for x in val]
            if key.endswith("_re"):  # a broken regex is met here, with the file and the table — not at the first decision
                for pat in perms[key]:
                    try:
                        re.compile(pat)
                    except re.error as e:
                        raise ConfigError(f"[permissions] {key}: not a regex: {pat!r} — {e}") from e
        else:
            raise ConfigError(f"[permissions] unknown key: {key}")
    cfg = replace(cfg, permissions=perms)
    tools = data.get("tools") or {}
    if tools:
        if unknown := set(tools) - {"write_roots"}:  # `read_roots` was accepted and never enforced; `shell` is a top-level key
            hint = " — `shell` is a top-level key" if "shell" in unknown else ""
            raise ConfigError(f"[tools] unknown keys: {', '.join(sorted(unknown))}{hint}")
        cfg = replace(
            cfg,
            write_roots=[expand_path(p) for p in tools.get("write_roots", cfg.write_roots)],
        )
    mcp = data.get("mcp") or {}
    if mcp:
        cfg = replace(
            cfg,
            mcp_servers={**cfg.mcp_servers, **(mcp.get("servers") or {})},
            mcp_disabled=[str(x) for x in mcp.get("disabled", cfg.mcp_disabled)],
            mcp_defer=bool(mcp.get("defer_tools", cfg.mcp_defer)),
            mcp_defer_floor=int(mcp.get("defer_floor", cfg.mcp_defer_floor)),
            mcp_full=[str(x) for x in mcp.get("full", cfg.mcp_full)],
        )
    if "telegram" in data:
        cfg = replace(cfg, telegram={**cfg.telegram, **(data["telegram"] or {})})
    if "markdown" in data:
        theme = (data["markdown"] or {}).get("code_theme", cfg.code_theme)
        try:
            if theme not in ("ansi_dark", "ansi_light"):
                from pygments.styles import get_style_by_name

                get_style_by_name(str(theme))  # a Pygments style name (monokai, dracula, ...)
        except Exception as e:
            raise ConfigError(f"[markdown] code_theme {theme!r}: {e}") from e
        cfg = replace(cfg, code_theme=str(theme))
    if "ui" in data or "themes" in data:
        ui = data.get("ui") or {}
        user = data.get("themes") or {}
        if not isinstance(ui, dict) or not isinstance(user, dict):
            raise ConfigError("[ui] and [themes] must be tables")
        if unknown := set(ui) - {"theme"}:
            raise ConfigError(f"[ui] unknown keys: {', '.join(sorted(unknown))}")
        name = ui.get("theme", cfg.theme.name)
        if not isinstance(name, str):
            raise ConfigError("[ui] theme must be a string")
        try:
            theme, themes = resolve_theme(name, user, cfg.themes)
        except ValueError as e:
            raise ConfigError(str(e)) from e
        cfg = replace(
            cfg,
            theme=theme,
            themes=themes,
            # a table of the same name overrides the file's theme: no file to read again
            theme_files={n: p for n, p in cfg.theme_files.items() if n not in user},
            # a changed theme brings its code-block style along, unless the layer sets one
            code_theme=(cfg.code_theme if "markdown" in data or theme == cfg.theme else theme.code_theme),
        )
    if "repl" in data:
        repl = data["repl"] or {}
        if not isinstance(repl, dict):
            raise ConfigError("[repl] must be a table")
        if unknown := set(repl) - {"editing_mode", "clear_screen", "auto_restart", "scroll", "startup_offer", "collapse_tools"}:
            raise ConfigError(f"[repl] unknown keys: {', '.join(sorted(unknown))}")
        mode = repl.get("editing_mode", cfg.editing_mode)
        if mode not in ("vi", "emacs"):
            raise ConfigError("[repl] editing_mode must be vi or emacs")
        clear = repl.get("clear_screen", cfg.clear_screen)
        if not isinstance(clear, bool):
            raise ConfigError("[repl] clear_screen must be true or false")
        auto = repl.get("auto_restart", cfg.auto_restart)
        if not isinstance(auto, bool):
            raise ConfigError("[repl] auto_restart must be true or false")
        scroll = repl.get("scroll", cfg.scroll)
        if scroll not in ("metro", "terminal"):
            raise ConfigError("[repl] scroll must be metro or terminal")
        offer = repl.get("startup_offer", cfg.startup_offer)
        if not isinstance(offer, bool):
            raise ConfigError("[repl] startup_offer must be true or false")
        collapse = repl.get("collapse_tools", cfg.collapse_tools)
        if not isinstance(collapse, bool):
            raise ConfigError("[repl] collapse_tools must be true or false")
        cfg = replace(
            cfg,
            editing_mode=str(mode),
            clear_screen=clear,
            auto_restart=auto,
            scroll=str(scroll),
            startup_offer=offer,
            collapse_tools=collapse,
        )
    if "sound" in data:
        section = data["sound"] or {}
        if not isinstance(section, dict):
            raise ConfigError("[sound] must be a table")
        try:
            sound = from_toml(section)
        except ValueError as e:
            raise ConfigError(f"[sound] {e}") from e
        cfg = replace(cfg, sound=sound)
    if "status" in data:
        section = data["status"] or {}
        if not isinstance(section, dict):
            raise ConfigError("[status] must be a table")
        try:
            theme = StatusTheme.from_toml(section)
        except ValueError as e:
            raise ConfigError(f"[status] {e}") from e
        # merge like the other tables: a layer that sets only `green` keeps an earlier `bg`
        cfg = replace(
            cfg,
            status=replace(
                cfg.status,
                bg=theme.bg if "bg" in section else cfg.status.bg,
                styles={**cfg.status.styles, **theme.styles},
                segments=theme.segments if "segments" in section else cfg.status.segments,
            ),
        )
    return cfg


def load_config(paths: Sequence[str | Path] = ()) -> Config:
    """Defaults, then the user's file when there is one, then each of `paths` in order — a missing
    `--config` file is an error, the user's own may be absent."""
    cfg = Config()
    extra = [expand_path(p) for p in paths]
    files = [default_config_path(), *extra]
    for f in files:
        if not f.is_file() and f in extra:
            raise ConfigError(f"config file not found: {f}")
        # the theme files come first, so the config's own [themes.*] may extend and override them;
        # read even without a config file — a theme needs no config
        themes_dir = f.parent / "themes"
        try:
            found = themes_from_dir(themes_dir, cfg.themes)
        except ValueError as e:
            raise ConfigError(str(e)) from e
        cfg = replace(
            cfg,
            themes_dir=themes_dir,
            themes={**cfg.themes, **found},
            theme_files={**cfg.theme_files, **{name: themes_dir / f"{name}.toml" for name in found}},
        )
        if cfg.theme.name in found:  # a file named like the active theme overrides it, as a table would
            theme = found[cfg.theme.name]
            cfg = replace(cfg, theme=theme, code_theme=(cfg.code_theme if theme == cfg.theme else theme.code_theme))
        if not f.is_file():
            continue
        try:
            data = tomllib.loads(f.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{f}: {e}") from e
        cfg = apply_toml(cfg, data)
        cfg.config_paths.append(f)
    return cfg
