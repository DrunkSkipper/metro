"""Config loading: defaults, TOML merge, ${VAR} expansion, key resolution, overrides."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from metro.config import (
    DEFAULT_PERMISSIONS,
    SCRATCH,
    Config,
    ConfigError,
    ProviderConfig,
    apply_toml,
    default_config_path,
    load_config,
    metro_config_paths,
    metro_dir,
)
from metro.prompts import own_checkout
from metro.status import StatusTheme
from metro.theme import MONOKAI, TERMINAL
from metro.types import Prices


def test_defaults() -> None:
    cfg = Config()
    pc = cfg.active_provider()
    assert pc.name == "zai" and pc.auth == "bearer" and pc.model == "glm-5.4"
    assert pc.cache_control is False and pc.fast_model == "glm-5.3-flash"
    assert pc.base_url == "https://api.z.ai/api/anthropic" and pc.context_limit == 1_000_000
    assert cfg.permissions["allow_tools"][0] == "Read" and "sudo " in cfg.permissions["deny_bash"]
    assert cfg.permission_mode == "auto" and cfg.max_turns is None  # no cap by default
    assert cfg.providers["zai"].auto_mode_model == "" and pc.auto_mode_model == "glm-5.3-flash"  # resolved: the fast model classifies


def test_toml_merge_and_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_TOKEN", "s3cret")
    f = tmp_path / "c.toml"
    f.write_text(
        """
provider = "anthropic"
model = "claude-sonnet-5-5"
max_turns = 7
[providers.zai]
model = "glm-5.3-flash[1m]"
cache_control = false
[prices."glm-5.4[1m]"]
input = 2.0
output = 8.0
cache_read = 0.4
[permissions]
allow_bash = ["ls"]
deny_tools = ["mcp__gitlab__*"]
deny_paths = ["~/.ssh"]
[tools]
write_roots = ["/tmp/w"]
[mcp.servers.echo]
command = "echo"
args = ["${SECRET_TOKEN}"]
[telegram]
allowed_chats = ["123"]
"""
    )
    cfg = load_config([f])
    assert cfg.provider == "anthropic" and cfg.model == "claude-sonnet-5-5" and cfg.max_turns == 7
    assert cfg.providers["zai"].model == "glm-5.3-flash[1m]" and cfg.providers["zai"].cache_control is False
    assert cfg.providers["zai"].base_url  # untouched by the partial section
    assert cfg.prices["glm-5.4[1m]"] == Prices(2.0, 8.0, 0.4)
    assert cfg.permissions["allow_bash"] == ["ls"] and cfg.permissions["deny_tools"] == ["mcp__gitlab__*"]
    assert cfg.permissions["deny_paths"] == ["~/.ssh"] and DEFAULT_PERMISSIONS["deny_paths"] == []  # the rule ships off
    assert cfg.permissions["allow_tools"]  # defaults survive partial sections
    assert cfg.write_roots == [Path("/tmp/w")]
    assert cfg.mcp_servers["echo"]["args"] == ["s3cret"]
    assert cfg.telegram["allowed_chats"] == ["123"] and cfg.telegram["status_interval"] == 2.0
    assert cfg.config_paths == [f]
    pc = cfg.active_provider()
    assert pc.name == "anthropic" and pc.model == "claude-sonnet-5-5"


def test_unknown_provider_and_keys(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown provider"):
        apply_toml(Config(), {"provider": "nope"}).active_provider()
    with pytest.raises(ConfigError, match="unknown keys"):
        apply_toml(Config(), {"providers": {"zai": {"bogus": 1}}})
    with pytest.raises(ConfigError, match="unknown key"):
        apply_toml(Config(), {"permissions": {"bogus": []}})
    with pytest.raises(ConfigError, match="not found"):
        load_config([tmp_path / "missing.toml"])
    with pytest.raises(ConfigError, match=r"\[tools\] unknown keys: read_roots"):  # accepted since phase 1, never enforced
        apply_toml(Config(), {"tools": {"read_roots": ["/x"]}})
    with pytest.raises(ConfigError, match="shell — `shell` is a top-level key"):  # one key for one setting
        apply_toml(Config(), {"tools": {"shell": "/bin/sh"}})
    assert apply_toml(Config(), {"shell": "/bin/sh"}).shell == "/bin/sh"


def test_an_unknown_top_level_key_is_refused_naming_its_table() -> None:
    """The top level had no check (2026-12-19, the review's A5): a provider's key written there — `fast_model`,
    `context_limit` — was dropped without a word. The scalar keys are `Config`'s own fields, derived: a field
    added to the dataclass is a key at once."""
    from dataclasses import fields

    from metro.config import SCALARS, TABLE_FIELDS, TOP_LEVEL_TABLES

    with pytest.raises(ConfigError, match=r"unknown top-level key\(s\): fast_model — `fast_model` is \[providers.<name>\]"):
        apply_toml(Config(), {"fast_model": "glm-flash"})
    with pytest.raises(ConfigError, match=r"unknown top-level key\(s\): compac_at"):
        apply_toml(Config(), {"compac_at": 0.5})
    with pytest.raises(ConfigError, match=r"`theme` is \[ui\] theme"):
        apply_toml(Config(), {"theme": "terminal"})
    assert SCALARS == frozenset(f.name for f in fields(Config)) - TABLE_FIELDS - TOP_LEVEL_TABLES
    assert not SCALARS & {"providers", "prices", "artifactory"} and "compact_at" in SCALARS  # `[artifactory]` stays a table


def test_config_files_layer_over_the_users_own(tmp_path: Path) -> None:
    """`--config FILE` adds a layer; it never replaces the user's file (`~/.metro/config.toml`, with
    metro's home), and only the explicit one must exist."""
    home = Path(os.environ["METRO_DIR"])
    home.mkdir(parents=True)
    (home / "config.toml").write_text('effort = "low"\nkeep_turns = 3\n')
    extra = tmp_path / "extra.toml"
    extra.write_text('effort = "max"\n')
    cfg = load_config([extra])
    assert (cfg.effort, cfg.keep_turns) == ("max", 3)  # the later file wins a key, keeps the rest
    assert [p.name for p in cfg.config_paths] == ["config.toml", "extra.toml"]
    assert load_config().effort == "low"  # the user's file alone, as before


def test_missing_explicit_config_but_default_optional(tmp_path: Path) -> None:
    assert default_config_path() == Path(os.environ["METRO_DIR"]) / "config.toml"  # metro's home, not the XDG dir
    assert load_config().config_paths == []  # no user file: nothing to read, nothing said


def test_trust_marker_lives_under_the_home_by_slug(tmp_path: Path) -> None:
    """`/trust` writes `projects/<slug>/trusted` under metro's home — never in the directory, never under
    the memory dir's `allow_paths`: the model cannot grant it, a repo cannot ship it."""
    from metro.config import cwd_trusted, project_slug, trust_file

    home, proj = tmp_path / "home", tmp_path / "proj"
    marker = trust_file(proj, home)
    assert marker == home / "projects" / project_slug(proj) / "trusted" and not cwd_trusted(proj, home)
    marker.parent.mkdir(parents=True)
    marker.touch()
    assert cwd_trusted(proj, home) and not cwd_trusted(tmp_path / "other", home)


def test_key_resolution_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key_file = tmp_path / "k"
    cfg = apply_toml(Config(), {"providers": {"zai": {"key_file": str(key_file)}}})
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="no API key"):
        cfg.active_provider().resolve_key()  # METRO_DIR (conftest) holds no settings.json
    key_file.write_text("from-file\n")
    assert cfg.active_provider().resolve_key() == "from-file"
    monkeypatch.setenv("ZAI_API_KEY", "from-env")
    assert cfg.active_provider().resolve_key() == "from-env"
    # last resort: the token settings.json carries in its `env` (Claude Code's shape), under METRO_DIR
    monkeypatch.delenv("ZAI_API_KEY")
    key_file.unlink()
    home = Path(os.environ["METRO_DIR"])
    home.mkdir(parents=True)
    (home / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": "from-settings"}}))
    assert cfg.active_provider().resolve_key() == "from-settings"


def test_default_allow_paths_follow_metro_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`allow_paths` names the memory dir, metro's own config entries and its own sources under the
    running checkout, and `/tmp`, all under `METRO_DIR` where they live there; a configured
    `allow_paths` replaces the list, as any list does. `CLAUDE.md` is not among them: another tool's
    file, which metro neither reads nor writes (2026-12-05, the user)."""
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("METRO_DIR", str(other))
    cfg = Config()
    own = own_checkout()
    assert own is not None  # the suite runs from a checkout
    assert cfg.permissions["allow_paths"] == [
        f"{other}/memory/*",  # the global memory; a project's joins per session (`build_permissions`)
        f"{other}/METRO.md",
        f"{other}/settings.json",
        f"{other}/mcp.json",
        f"{other}/skills/*",
        f"{other}/hooks/*",
        f"{other}/plugins/*",
        f"{other}/certs/*",
        f"{own}/src/*",
        f"{own}/tests/*",
        f"{own}/notes/*",
        f"{own}/METRO.md",
        f"{own}/METRO.brief.md",
        f"{own}/README.md",
        f"{own}/CHANGELOG.md",
        f"{own}/Makefile",
        f"{own}/pyproject.toml",
        f"{own}/metro.spec",
        f"{own}/docker/*",  # the Telegram daemon's source: metro's own (the user, 2026-12-04)
        f"{SCRATCH}/*",
    ]
    assert f"{own}/CLAUDE.md" not in cfg.permissions["allow_paths"] and f"{other}/CLAUDE.md" not in cfg.permissions["allow_paths"]
    assert [p.name for p in metro_config_paths()] == [
        "METRO.md",
        "settings.json",
        "mcp.json",
        "skills",
        "hooks",
        "plugins",
        "certs",
    ]
    assert all(p.parent == other for p in metro_config_paths())  # the roots follow METRO_DIR too
    cfg = apply_toml(cfg, {"permissions": {"allow_paths": ["/x/*"]}})
    assert cfg.permissions["allow_paths"] == ["/x/*"]
    assert cfg.permissions["scratch_paths"] == [f"{own}/notes/scratch", "/tmp"]  # an `rm`/`mv` whole inside never asks
    cfg = apply_toml(cfg, {"permissions": {"scratch_paths": ["/var/tmp/mine"]}})
    assert cfg.permissions["scratch_paths"] == ["/var/tmp/mine"]


def test_metro_dir_expands_and_the_telegram_default_follows_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`METRO_DIR` with a `~` is expanded (the patterns built from it match resolved targets); the
    `[telegram]` chat-id file defaults to `<METRO_DIR>/telegram_chat_id`, the path `metro mcp
    telegram` falls back to — one default, two entry points."""
    monkeypatch.setenv("METRO_DIR", "~/.metro-elsewhere")
    home = Path.home() / ".metro-elsewhere"
    paths = Config().permissions["allow_paths"]
    assert (
        metro_dir() == home and f"{home}/METRO.md" in paths and f"{home}/CLAUDE.md" not in paths
    )  # metro's own file, and no other tool's beside it
    assert Config().telegram["chat_id_file"] == f"{home}/telegram_chat_id"
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "m"))
    assert Config().telegram["chat_id_file"] == str(tmp_path / "m" / "telegram_chat_id")
    cfg = apply_toml(Config(), {"telegram": {"chat_id_file": "/etc/ids"}})
    assert cfg.telegram["chat_id_file"] == "/etc/ids"  # a configured one wins, as any table entry does


def test_base_url_empty_means_default(tmp_path: Path) -> None:
    cfg = apply_toml(Config(), {"providers": {"anthropic": {"base_url": ""}}})
    assert cfg.providers["anthropic"].base_url is None
    cfg = apply_toml(cfg, {"base_url": "http://x", "max_tokens": 1000})
    pc = cfg.active_provider()
    assert pc.base_url == "http://x" and pc.max_tokens == 1000


def test_status_theme(tmp_path: Path) -> None:
    f = tmp_path / "c.toml"
    f.write_text('[status]\nbg = "#111111"\ngreen = "#0f0 bold"\n')
    cfg = load_config([f])
    assert cfg.status.bg == "#111111" and cfg.status.styles == {"green": "#0f0 bold"}
    assert Config().status == StatusTheme(bg="")  # plain coloured text: no bar bg, no reverse
    assert apply_toml(Config(), {"status": {"bg": "default"}}).status.bg == ""
    with pytest.raises(ConfigError, match=r"\[status\] unknown keys: bogus"):
        apply_toml(Config(), {"status": {"bogus": "x"}})
    with pytest.raises(ConfigError, match=r"\[status\] bg: Wrong color format"):
        apply_toml(Config(), {"status": {"bg": "nope"}})
    with pytest.raises(ConfigError, match=r"\[status\] must be a table"):
        apply_toml(Config(), {"status": 5})


def test_status_layers_merge_like_the_other_tables() -> None:
    """A later config layer that sets one style keeps the earlier layer's bg and other styles."""
    cfg = apply_toml(Config(), {"status": {"bg": "#111111", "green": "ansigreen"}})
    cfg = apply_toml(cfg, {"status": {"dim": "ansibrightblack"}})
    assert cfg.status.bg == "#111111"
    assert cfg.status.styles == {"green": "ansigreen", "dim": "ansibrightblack"}


def test_markdown_code_theme_is_validated() -> None:
    assert Config().code_theme == "monokai"  # the default theme's; [markdown] code_theme overrides
    cfg = apply_toml(Config(), {"markdown": {"code_theme": "dracula"}})
    assert cfg.code_theme == "dracula"
    assert apply_toml(cfg, {"markdown": {"code_theme": "ansi_light"}}).code_theme == "ansi_light"
    with pytest.raises(ConfigError, match="code_theme 'no-such-theme'"):
        apply_toml(Config(), {"markdown": {"code_theme": "no-such-theme"}})


def test_theme_selection_and_user_themes() -> None:
    """`[ui] theme` picks a built-in or a `[themes.<name>]` one, which may extend another; the
    theme's code-block style comes along unless the same layer sets `[markdown] code_theme`."""
    assert Config().theme.name == "monokai" and Config().themes == {}
    cfg = apply_toml(Config(), {"ui": {"theme": "terminal"}})
    assert cfg.theme.name == "terminal" and cfg.code_theme == "ansi_dark"
    cfg = apply_toml(cfg, {"markdown": {"code_theme": "dracula"}, "ui": {"theme": "monokai"}})
    assert cfg.theme.name == "monokai" and cfg.code_theme == "dracula"  # the layer's own setting
    mine = {"extends": "terminal", "prompt_bg": "#112233", "accent": "", "tool": "#123456", "bg": "#010203"}
    cfg = apply_toml(Config(), {"themes": {"mine": mine}, "ui": {"theme": "mine"}})
    assert cfg.theme.name == "mine" and cfg.theme.prompt_bg == "#112233" and cfg.theme.accent == ""
    assert cfg.theme.tool == "#123456" and cfg.theme.bg == "#010203" and cfg.theme.fg == ""  # fg, bg, tool are roles
    assert cfg.theme.ok == "#00ff00" and cfg.theme.code_theme == "ansi_dark"  # inherited
    assert list(cfg.themes) == ["mine"]  # the built-ins are not repeated
    for bad, msg in (
        ({"ui": {"theme": "nope"}}, "unknown theme 'nope'"),
        ({"ui": {"colour": "x"}}, r"\[ui\] unknown keys: colour"),
        ({"themes": {"x": {"accent": "red"}}}, r"\[themes.x\] accent: expected #rrggbb"),
        ({"themes": {"x": {"bg": "dark"}}}, r"\[themes.x\] bg: expected #rrggbb"),
        ({"themes": {"x": {"extends": "zzz"}}}, "extends unknown theme 'zzz'"),
    ):
        with pytest.raises(ConfigError, match=msg):
            apply_toml(Config(), bad)


def test_theme_codes_are_24_bit_when_the_terminal_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """`COLORTERM` promises 24-bit (read once, at import): the SGR codes carry the theme's own hex;
    otherwise the nearest xterm-256 entry. `fg`/`bg`/`tool` are roles — `tool` empty means accent,
    no text colour and no ground mean no base at all (`terminal`, the look before themes)."""
    from metro import theme

    monkeypatch.setattr(theme, "_TRUECOLOR", True)
    assert theme.fg("#a6e22e") == "\x1b[38;2;166;226;46m" and theme.bg("#272822") == "\x1b[48;2;39;40;34m"
    assert MONOKAI.base_code == "\x1b[38;2;248;248;242m\x1b[48;2;39;40;34m"
    assert MONOKAI.base_style == f"{MONOKAI.fg} bg:{MONOKAI.bg}" and MONOKAI.tool_code == "\x1b[1m" + theme.fg(
        MONOKAI.tool
    )  # the role's hex, whatever the theme says it is
    monkeypatch.setattr(theme, "_TRUECOLOR", False)
    assert theme.fg("#a6e22e") == "\x1b[38;5;148m" and theme.bg("#272822") == "\x1b[48;5;235m"
    assert theme.fg("") == "" and TERMINAL.base_code == "" and TERMINAL.base_style == ""
    assert TERMINAL.tool_code == TERMINAL.accent_code  # no tool colour: the accent


def test_themes_and_code_theme_across_config_layers() -> None:
    """A later layer keeps the earlier layers' themes (and may extend them); a changed theme
    brings its code-block style along, the same theme keeps the one set; a built-in may be
    overridden and stays overridable in `themes` for `/theme`."""
    cfg = apply_toml(Config(), {"themes": {"mine": {"accent": "#112233"}}, "ui": {"theme": "mine"}})
    cfg = apply_toml(cfg, {"themes": {"other": {"extends": "mine"}}, "markdown": {"code_theme": "dracula"}})
    assert cfg.theme.name == "mine" and cfg.theme.accent == "#112233"
    assert cfg.themes["other"].accent == "#112233" and cfg.code_theme == "dracula"
    same = apply_toml(cfg, {"ui": {"theme": "mine"}})
    assert same.theme == cfg.theme and same.code_theme == "dracula"  # unchanged theme, style kept
    moved = apply_toml(same, {"ui": {"theme": "other"}})
    assert moved.code_theme == "monokai"  # a changed theme brings its own
    over = apply_toml(moved, {"themes": {"terminal": {"prompt_bg": "#000000"}}})
    assert over.themes["terminal"].prompt_bg == "#000000" and over.theme.name == "other"


def test_theme_files_next_to_the_config(tmp_path: Path) -> None:
    """Every `<name>.toml` in `themes/` next to a config file is a theme — its stem the name, the
    file the `[themes.<name>]` table — and `extends` reaches the built-ins and the other files
    whatever their order; the config's own `[themes.*]` extend them, a same-named one builds on
    the file's theme; a later layer's files win, its earlier themes stay as resolved."""
    d = tmp_path / "themes"
    d.mkdir()
    (d / "nord.toml").write_text('extends = "terminal"\naccent = "#88C0D0"\ncode_theme = "dracula"\n')
    (d / "aard.toml").write_text('extends = "zulu"\nbg = "#000000"\n')  # alphabetically first, extends a later file
    (d / "zulu.toml").write_text('extends = "monokai"\nfg = "#eeeeee"\n')
    (d / "monokai.toml").write_text('bg = "#111111"\n')  # overrides the built-in: the rest of it kept
    (d / "adir.toml").mkdir()  # a directory is not a theme file
    cfg = tmp_path / "config.toml"
    cfg.write_text('[themes.tweak]\nextends = "nord"\nwarn = "#ff0000"\n\n[ui]\ntheme = "aard"\n')
    c = load_config([cfg])
    assert c.themes_dir == d and c.theme.name == "aard" and c.code_theme == "monokai"
    assert set(c.themes) == {"nord", "aard", "zulu", "monokai", "tweak"}
    assert c.theme_files == {n: d / f"{n}.toml" for n in ("nord", "aard", "zulu", "monokai")}
    nord = c.themes["nord"]  # the hex is lowercased like a table's
    assert nord.accent == "#88c0d0" and nord.code_theme == "dracula" and nord.prompt_bg == TERMINAL.prompt_bg
    aard = c.themes["aard"]  # zulu's fg on top of monokai, the ground its own
    assert aard.bg == "#000000" and aard.fg == "#eeeeee" and aard.accent == MONOKAI.accent
    assert c.themes["monokai"].bg == "#111111" and c.themes["monokai"].fg == MONOKAI.fg
    tweak = c.themes["tweak"]  # the table extends the file's theme
    assert tweak.warn == "#ff0000" and tweak.accent == "#88c0d0" and tweak.prompt_bg == TERMINAL.prompt_bg
    later = apply_toml(c, {"themes": {"nord": {"warn": "#00ff00"}}})  # same name: on top of the file's, no file to read again
    assert later.themes["nord"].warn == "#00ff00" and later.themes["nord"].accent == "#88c0d0"
    assert set(later.theme_files) == {"aard", "zulu", "monokai"}
    other = tmp_path / "other"
    (other / "themes").mkdir(parents=True)
    (other / "themes" / "zulu.toml").write_text('fg = "#ffffff"\n')
    (other / "c.toml").write_text("")
    both = load_config([cfg, other / "c.toml"])
    assert both.themes_dir == other / "themes" and both.theme_files["zulu"] == other / "themes" / "zulu.toml"
    assert both.themes["zulu"].fg == "#ffffff" and both.themes["aard"].fg == "#eeeeee"  # aard was resolved on the first layer's zulu


def test_theme_files_without_a_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default `themes/` directory is read even with no config.toml, and a missing one is no
    themes; a bad theme file is a ConfigError naming the file — like a bad `[themes.*]` table —
    and so is a cycle of `extends`. The directory is `themes/` next to the config — under metro's home."""
    d = Path(os.environ["METRO_DIR"]) / "themes"
    assert Config().themes_dir == d and load_config().themes == {}
    d.mkdir(parents=True)
    (d / "mine.toml").write_text('extends = "terminal"\naccent = "#abcdef"\n')
    (d / ".hidden.toml").write_text('accent = "red"\n')  # not read
    c = load_config()
    assert list(c.themes) == ["mine"] and c.themes["mine"].accent == "#abcdef"
    assert c.theme.name == "monokai" and c.code_theme == "monokai"  # a file adds a theme, it does not pick one
    assert c.theme_files == {"mine": d / "mine.toml"} and c.config_paths == []
    # a file named like the active theme overrides it — as a [themes.monokai] table would — and may
    # say so with an `extends` of its own name (the built-in's rest kept); the config's [markdown] wins
    (d / "monokai.toml").write_text('extends = "monokai"\nbg = "#111111"\ncode_theme = "dracula"\n')
    c = load_config()
    assert c.theme.name == "monokai" and c.theme.bg == "#111111" and c.theme.fg == MONOKAI.fg
    assert c.code_theme == "dracula" and c.theme_files["monokai"] == d / "monokai.toml"
    (tmp_path / "metro" / "config.toml").write_text('[markdown]\ncode_theme = "ansi_light"\n')
    c = load_config()
    assert c.theme.bg == "#111111" and c.code_theme == "ansi_light" and c.config_paths == [tmp_path / "metro" / "config.toml"]
    (tmp_path / "metro" / "config.toml").unlink()
    (d / "monokai.toml").unlink()
    for text, msg in (
        ('accent = "red"\n', r"mine\.toml: accent: expected #rrggbb"),
        ('name = "x"\n', "mine.toml: unknown keys: 'name'"),  # repr: a key is file text
        ("accent = [\n", "mine.toml: "),  # not TOML
        (b'accent = "\xff\xfe"\n', "mine.toml: "),  # not UTF-8
    ):
        (d / "mine.toml").write_bytes(text if isinstance(text, bytes) else text.encode())
        with pytest.raises(ConfigError, match=msg):
            load_config()
    (d / "mine.toml").write_text('extends = "loop"\n')
    (d / "loop.toml").write_text('extends = "mine"\n')
    with pytest.raises(ConfigError, match="extends cycle loop -> mine -> loop"):  # the sorted order starts at loop
        load_config()


def test_effort_per_provider_with_flag_override_and_validation() -> None:
    from metro.config import EFFORT_LEVELS

    assert (
        Config().active_provider().effort == "medium"
    )  # thinking was 64 % of all output tokens at `high` (the 44 sessions of 2026-11-28..12-03)
    assert EFFORT_LEVELS == ("low", "medium", "high", "xhigh", "max")
    cfg = apply_toml(Config(), {"providers": {"zai": {"effort": "xhigh"}}})
    assert cfg.active_provider().effort == "xhigh"
    assert replace(cfg, effort="low").active_provider().effort == "low"  # --effort
    with pytest.raises(ConfigError, match="effort must be one of"):
        apply_toml(Config(), {"providers": {"zai": {"effort": "ultra"}}})
    with pytest.raises(ConfigError, match="effort must be one of"):
        apply_toml(Config(), {"effort": "ultra"})


def test_wire_pruning_turns_parse_and_validate() -> None:
    """`keep_thinking_turns` / `keep_results_turns` / `keep_input_turns`: what the wire keeps of earlier
    turns (`prune.py`), 0 = everything; a negative or non-integer value is a config error, not a silent default."""
    assert (Config().keep_thinking_turns, Config().keep_results_turns, Config().keep_input_turns) == (1, 2, 2)
    cfg = apply_toml(Config(), {"keep_thinking_turns": 0, "keep_results_turns": 3, "keep_input_turns": 4})
    assert (cfg.keep_thinking_turns, cfg.keep_results_turns, cfg.keep_input_turns) == (0, 3, 4)
    for bad in (-1, 1.5, True, "two"):
        with pytest.raises(ConfigError, match="must be an integer >= 0"):
            apply_toml(Config(), {"keep_thinking_turns": bad})
    with pytest.raises(ConfigError, match="keep_results_turns must be an integer"):
        apply_toml(Config(), {"keep_results_turns": -2})
    with pytest.raises(ConfigError, match="keep_input_turns must be an integer"):
        apply_toml(Config(), {"keep_input_turns": -1})
    assert Config().thinking_last_step is False  # off by default: a token saving that costs the cache (the user, 2026-12-12)
    assert apply_toml(Config(), {"thinking_last_step": True}).thinking_last_step is True
    with pytest.raises(ConfigError, match="thinking_last_step must be a boolean"):
        apply_toml(Config(), {"thinking_last_step": "yes"})


def test_debug_is_off_unless_the_flag_or_the_config_says_so() -> None:
    """`--debug`: off by default — a line a request under metro's home is not for every session — on from the
    flag or from the config, a boolean only."""
    assert Config().debug is False
    assert apply_toml(Config(), {"debug": True}).debug is True
    with pytest.raises(ConfigError, match="debug must be a boolean"):
        apply_toml(Config(), {"debug": "yes"})


def test_a_heavy_mcp_tool_s_schema_waits_for_loadarguments_unless_the_config_says_otherwise() -> None:
    """`[mcp] defer_tools` is on by default (the user's choice, 2026-12-12: the list was ≈45k tokens of a fresh
    request, and 97 of ≈24,000 recorded calls reach an MCP tool); `defer_floor` and `full` are the config's, and
    an absent key keeps what the config had."""
    assert (Config().mcp_defer, Config().mcp_defer_floor, Config().mcp_full) == (True, 300, [])
    cfg = apply_toml(Config(), {"mcp": {"defer_tools": False, "defer_floor": 1000, "full": ["gitlab"]}})
    assert (cfg.mcp_defer, cfg.mcp_defer_floor, cfg.mcp_full) == (False, 1000, ["gitlab"])
    had = replace(Config(), mcp_defer=False, mcp_defer_floor=50, mcp_full=["x"])
    kept = apply_toml(had, {"mcp": {"servers": {}}})
    assert (kept.mcp_defer, kept.mcp_defer_floor, kept.mcp_full) == (False, 50, ["x"])


def test_the_degenerate_guard_is_a_level_and_the_burst_cap_a_number() -> None:
    """`degenerate_guard`: "off" | "text" | "both", on by default (the user's choice, 2026-12-08), a bool
    read as its nearest — until 2026-12-08 it was a field no config file could set (missing from the
    table's keys). `max_tool_calls`: 0 is off, a negative or non-integer value an error."""
    assert Config().degenerate_guard == "both" and Config().max_tool_calls == 32
    assert apply_toml(Config(), {"degenerate_guard": "text"}).degenerate_guard == "text"
    assert apply_toml(Config(), {"degenerate_guard": False}).degenerate_guard == "off"
    assert apply_toml(Config(), {"max_tool_calls": 0}).max_tool_calls == 0
    with pytest.raises(ConfigError, match="degenerate_guard must be one of off, text, both"):
        apply_toml(Config(), {"degenerate_guard": "maybe"})
    with pytest.raises(ConfigError, match="max_tool_calls must be an integer"):
        apply_toml(Config(), {"max_tool_calls": -1})


async def test_the_project_s_check_is_declared_in_its_settings_and_only_where_trusted(tmp_path: Path) -> None:
    """`check` — what "a check" is in a project: its own `.metro/settings.json` (then the local one — the hooks'
    files), else the config's. Read only in a trusted directory, as the hooks are (the user's choice,
    2026-12-08): a cloned repo can carry the file, and the name goes into the system prompt."""
    from conftest import FakeProvider

    from metro.app import build_runtime
    from metro.config import project_check

    (tmp_path / ".metro").mkdir()
    (tmp_path / ".metro" / "settings.json").write_text('{"check": "make   fast"}')
    assert project_check(Config(), tmp_path, trusted=False) is None  # not trusted: skipped, as a project's hooks are
    assert project_check(Config(), tmp_path, trusted=True) == "make fast"
    (tmp_path / ".metro" / "settings.local.json").write_text('{"check": "make check"}')
    assert project_check(Config(), tmp_path, trusted=True) == "make check"  # the local one wins
    cfg = apply_toml(Config(), {"check": "ninja test"})
    assert (
        project_check(cfg, tmp_path, trusted=True) == "make check"
        and project_check(cfg, tmp_path / "elsewhere", trusted=True) == "ninja test"
    )
    rt = build_runtime(cfg, tmp_path, provider=FakeProvider([]), trusted=True)
    try:
        assert rt.loop.tools.get("Bash").check == "make check"  # type: ignore[union-attr]
        assert "- Check: this project's check is `make check`" in rt.loop.system
    finally:
        await rt.aclose("exit")
    untrusted = build_runtime(cfg, tmp_path, provider=FakeProvider([]), trusted=False)
    try:
        assert untrusted.loop.tools.get("Bash").check == "ninja test"  # type: ignore[union-attr]
        assert "- Check: this project's check is `ninja test`" in untrusted.loop.system
    finally:
        await untrusted.aclose("exit")


def test_classifier_model_top_level_per_provider_and_the_fast_fallback() -> None:
    """The auto-mode classifier's model: a top-level `auto_mode_model` beats the provider's
    `[providers.<name>] auto_mode_model`, which beats the provider's fast model (the default for
    zai and anthropic alike), which beats the main model. `--auto-mode-model` is the top-level one."""
    assert Config().active_provider().auto_mode_model == "glm-5.3-flash"
    assert replace(Config(), provider="anthropic").active_provider().auto_mode_model == "claude-haiku-5-5"
    cfg = apply_toml(Config(), {"auto_mode_model": "top", "providers": {"zai": {"auto_mode_model": "per-provider"}}})
    assert cfg.active_provider().auto_mode_model == "top"
    assert replace(cfg, auto_mode_model="").active_provider().auto_mode_model == "per-provider"
    bare = replace(Config(), provider="p", providers={"p": ProviderConfig(name="p", model="only")})
    assert bare.active_provider().auto_mode_model == "only"


def test_editing_mode_is_vim_by_default_and_configurable() -> None:
    assert Config().editing_mode == "vi"
    assert apply_toml(Config(), {"repl": {"editing_mode": "emacs"}}).editing_mode == "emacs"
    with pytest.raises(ConfigError, match="editing_mode must be vi or emacs"):
        apply_toml(Config(), {"repl": {"editing_mode": "wordstar"}})


def test_clear_screen_by_default_and_configurable() -> None:
    assert Config().clear_screen
    assert apply_toml(Config(), {"repl": {"clear_screen": False}}).clear_screen is False
    with pytest.raises(ConfigError, match="clear_screen must be true or false"):
        apply_toml(Config(), {"repl": {"clear_screen": "no"}})
    with pytest.raises(ConfigError, match=r"\[repl\] must be a table"):
        apply_toml(Config(), {"repl": "vi"})
    with pytest.raises(ConfigError, match=r"\[repl\] unknown keys: no_clear"):
        apply_toml(Config(), {"repl": {"no_clear": True}})  # a typo'd key is an error, not a silent no-op


def test_mouse_reporting_is_no_longer_a_knob() -> None:
    """The prompt never asks for mouse reporting (the wheel is the terminal's): a `[repl] mouse` left
    in a config file is an unknown key, said so."""
    with pytest.raises(ConfigError, match="unknown keys: mouse"):
        apply_toml(Config(), {"repl": {"mouse": False}})


def test_auto_restart_by_default_and_configurable() -> None:
    """A turn that changed metro's own sources restarts the REPL into them unless `[repl] auto_restart`
    says not to (`/restart` still does)."""
    assert Config().auto_restart
    assert apply_toml(Config(), {"repl": {"auto_restart": False}}).auto_restart is False
    with pytest.raises(ConfigError, match="auto_restart must be true or false"):
        apply_toml(Config(), {"repl": {"auto_restart": "never"}})


def test_who_scrolls_by_default_and_configurable() -> None:
    """metro's window scrolls by default; `[repl] scroll = "terminal"` gives the conversation back to the
    terminal's scrollback (the wheel the terminal's); anything else is said so."""
    assert Config().scroll == "metro"
    assert apply_toml(Config(), {"repl": {"scroll": "terminal"}}).scroll == "terminal"
    with pytest.raises(ConfigError, match="scroll must be metro or terminal"):
        apply_toml(Config(), {"repl": {"scroll": "mouse"}})


def test_status_segments_merge_like_the_other_tables(tmp_path: Path) -> None:
    """H27 (2026-12-20): `[status] segments` through the loader — a layer that sets only a colour keeps an
    earlier layer's list, a later list wins, and a name not in the table is a ConfigError that names them."""
    a, b = tmp_path / "a.toml", tmp_path / "b.toml"
    a.write_text('[status]\nsegments = ["context", "cwd", "cost", "git"]\n')
    b.write_text('[status]\ncyan = "#0ff"\n')
    cfg = load_config([a, b])
    assert cfg.status.segments == ("context", "cwd", "cost", "git") and cfg.status.styles == {"cyan": "#0ff"}
    b.write_text('[status]\nsegments = ["cwd"]\n')
    assert load_config([a, b]).status.segments == ("cwd",)
    a.write_text('[status]\nsegments = ["cwd", "branh"]\n')
    with pytest.raises(ConfigError, match="unknown 'branh' — the names: cwd, git, model"):
        load_config([a])


def test_the_price_table_ships_z_ai_s_and_a_user_s_entry_wins() -> None:
    """Until 2026-12-20 the table was empty and every cost read $0.0000 — the toolbar's, every record's. The
    built-in one is Z.ai's list (docs.z.ai/guides/overview/pricing, that day), the user's entry over it, and
    one Config's table is never another's."""
    from metro.config import DEFAULT_PRICES
    from metro.types import Usage

    cfg = Config()
    assert cfg.prices["glm-5.4"] == DEFAULT_PRICES["glm-5.4"] == Prices(1.40, 4.40, 0.26)
    million = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_input_tokens=1_000_000)
    assert million.cost_usd(cfg.prices["glm-5.4"]) == 6.06  # 1.40 + 4.40 + 0.26
    cfg.prices["mine"] = Prices(9.0, 9.0, 9.0)
    assert "mine" not in Config().prices and "mine" not in DEFAULT_PRICES
