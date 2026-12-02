"""Configuration: defaults <- ~/.config/metro/config.toml <- --config <file> <- CLI overrides.

${VAR} references in string values are expanded from the environment, so secrets never
live in the file. Each config file's `themes/` directory holds theme files (`<name>.toml`),
read before the file's own `[themes.*]` tables.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from metro.status import StatusTheme
from metro.theme import Theme, default_theme, resolve_theme, themes_from_dir
from metro.types import Prices


class ConfigError(Exception):
    pass


def metro_dir() -> Path:
    return Path(os.environ.get("METRO_DIR") or Path.home() / ".metro")


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def default_config_path() -> Path:
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return xdg / "metro" / "config.toml"


def expand_path(p: str | Path) -> Path:
    return Path(os.path.expanduser(str(p)))


@dataclass
class ProviderConfig:
    name: str
    base_url: str | None = None  # None = SDK default (api.anthropic.com)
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
    effort: str = "high"  # reasoning effort sent as output_config.effort (EFFORT_LEVELS)

    def resolve_key(self) -> str:
        if self.key_env and os.environ.get(self.key_env, "").strip():
            return os.environ[self.key_env].strip()
        if self.key_file:
            p = expand_path(self.key_file)
            if p.is_file():
                return p.read_text().strip()
        # last resort: the same credential Claude Code injects for this endpoint
        alt = "ANTHROPIC_AUTH_TOKEN" if self.auth == "bearer" else "ANTHROPIC_API_KEY"
        if os.environ.get(alt, "").strip():
            return os.environ[alt].strip()
        settings = claude_dir() / "settings.json"
        try:
            token = str(json.loads(settings.read_text()).get("env", {}).get(alt, "")).strip()
        except (OSError, ValueError, AttributeError):
            token = ""
        if token:
            return token
        hint = f"set {self.key_env}" + (f" or create {self.key_file}" if self.key_file else "")
        raise ConfigError(f"no API key for provider '{self.name}': {hint}")


EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")  # the API's own set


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
        # accepted by the endpoint but cache_read_input_tokens stays 0 (doctor, 2026-11-29)
        cache_control=False,
        # without it GLM writes its reasoning into the text channel (doctor: accepted, signed)
        thinking={"type": "adaptive", "display": "summarized"},
    ),
    "anthropic": ProviderConfig(
        name="anthropic",
        auth="api_key",
        key_env="ANTHROPIC_API_KEY",
        model="claude-opus-5-5",
        fast_model="claude-haiku-5-5",
        context_limit=1_000_000,
    ),
}

SCRATCH = Path("/tmp")  # the system's scratch dir: a write root, allowed without asking

DEFAULT_PERMISSIONS: dict[str, list[str]] = {
    "allow_tools": ["Read", "list_dir", "glob", "grep", "Skill"],
    "ask_tools": ["write_file", "Update", "Bash", "mcp__*"],
    "deny_tools": [],
    # the memory dir and /tmp never ask: notes and scratch files (both write roots, `app.project_roots`)
    "allow_paths": ["~/.claude/projects/*/memory/*", f"{SCRATCH}/*"],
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
        "uv run pytest",
        "uv run ruff",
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
}

DEFAULT_TELEGRAM: dict[str, Any] = {
    "token_env": "METRO_BOT_TOKEN",
    "fallback_token_env": "TELEGRAM_BOT_TOKEN",
    "chat_id_file": "~/.claude/telegram_chat_id",
    "chat_id": None,
    "allowed_chats": [],
    "allowed_dirs": [],
    "status_interval": 2.0,
    "permission_timeout": 300.0,
}


@dataclass
class Config:
    provider: str = "zai"
    providers: dict[str, ProviderConfig] = field(default_factory=lambda: {k: replace(v) for k, v in DEFAULT_PROVIDERS.items()})
    model: str | None = None  # overrides the provider's model
    auto_mode_model: str = ""  # the auto-mode classifier's model; empty = the provider's auto_mode_model, else its fast_model
    base_url: str | None = None  # overrides the provider's base_url
    max_tokens: int | None = None
    effort: str | None = None  # overrides the provider's effort
    permission_mode: str = "auto"  # auto | ask | yolo
    max_turns: int | None = None  # None = no cap on API turns per user turn (Ctrl-C is the brake)
    max_agents: int = 4  # sub-agents (the Agent tool) running at a time; more wait their turn
    no_mcp: bool = False
    no_hooks: bool = False  # do not load Claude Code's lifecycle hooks from the settings files
    no_status: bool = False
    prices: dict[str, Prices] = field(default_factory=dict)
    compact_at: float = 0.8
    keep_turns: int = 2
    permissions: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_PERMISSIONS.items()})
    read_roots: list[Path] = field(default_factory=list)  # empty = reads unrestricted
    write_roots: list[Path] = field(default_factory=list)  # extra roots beyond cwd + memory dir
    shell: str = "/bin/zsh"
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    mcp_disabled: list[str] = field(default_factory=list)
    mcp_import_claude: bool = True
    telegram: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_TELEGRAM))
    status: StatusTheme = field(default_factory=StatusTheme)  # REPL toolbar colours
    theme: Theme = field(default_factory=default_theme)  # the colours ([ui] theme, [themes.*])
    themes: dict[str, Theme] = field(default_factory=dict)  # user themes, for `/theme`
    themes_dir: Path = field(default_factory=lambda: default_config_path().parent / "themes")  # <name>.toml files, next to the config file
    theme_files: dict[str, Path] = field(default_factory=dict)  # the themes that came from a file: `/theme` reads one again
    code_theme: str = "monokai"  # markdown code blocks: the theme's unless [markdown] sets one
    editing_mode: str = "vi"  # REPL keys: vi (Esc → normal mode, j/k history) or emacs
    clear_screen: bool = True  # REPL: the shell's page into the scrollback at start, the screen metro's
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
    if kwargs.get("effort") is not None and kwargs["effort"] not in EFFORT_LEVELS:
        raise ConfigError(f"[providers.{pc.name}] effort must be one of {', '.join(EFFORT_LEVELS)}")
    return replace(pc, **kwargs)


def apply_toml(cfg: Config, data: dict[str, Any]) -> Config:
    data = expand_vars(data)
    scalars: dict[str, Any] = {}
    for key in (
        "provider",
        "model",
        "auto_mode_model",
        "base_url",
        "max_tokens",
        "effort",
        "permission_mode",
        "max_turns",
        "max_agents",
        "no_mcp",
        "no_hooks",
        "no_status",
        "compact_at",
        "keep_turns",
        "shell",
    ):
        if key in data:
            scalars[key] = data[key]
    if scalars:
        if scalars.get("effort") is not None and scalars["effort"] not in EFFORT_LEVELS:
            raise ConfigError(f"effort must be one of {', '.join(EFFORT_LEVELS)}")
        cfg = replace(cfg, **scalars)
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
        else:
            raise ConfigError(f"[permissions] unknown key: {key}")
    cfg = replace(cfg, permissions=perms)
    tools = data.get("tools") or {}
    if tools:
        cfg = replace(
            cfg,
            read_roots=[expand_path(p) for p in tools.get("read_roots", cfg.read_roots)],
            write_roots=[expand_path(p) for p in tools.get("write_roots", cfg.write_roots)],
            shell=tools.get("shell", cfg.shell),
        )
    mcp = data.get("mcp") or {}
    if mcp:
        cfg = replace(
            cfg,
            mcp_servers={**cfg.mcp_servers, **(mcp.get("servers") or {})},
            mcp_disabled=[str(x) for x in mcp.get("disabled", cfg.mcp_disabled)],
            mcp_import_claude=bool(mcp.get("import_claude", cfg.mcp_import_claude)),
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
        if unknown := set(repl) - {"editing_mode", "clear_screen"}:
            raise ConfigError(f"[repl] unknown keys: {', '.join(sorted(unknown))}")
        mode = repl.get("editing_mode", cfg.editing_mode)
        if mode not in ("vi", "emacs"):
            raise ConfigError("[repl] editing_mode must be vi or emacs")
        clear = repl.get("clear_screen", cfg.clear_screen)
        if not isinstance(clear, bool):
            raise ConfigError("[repl] clear_screen must be true or false")
        cfg = replace(cfg, editing_mode=str(mode), clear_screen=clear)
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
            ),
        )
    return cfg


def load_config(paths: Sequence[str | Path] = ()) -> Config:
    cfg = Config()
    files = [expand_path(p) for p in paths] if paths else [default_config_path()]
    for f in files:
        if not f.is_file() and paths:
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
