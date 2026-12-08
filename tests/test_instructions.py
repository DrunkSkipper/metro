"""The METRO.md hierarchy, @imports, memory slug/directory — from metro's home and the project's dir.
Claude Code's files are not read (2026-12-05, the user): `CLAUDE.md` is no fallback, `.claude/` no
project dir."""

from __future__ import annotations

from pathlib import Path

import pytest

from metro.instructions import (
    expand_imports,
    load_instructions,
    load_memory_index,
    memory_dir,
    render_instructions,
    slug,
)


def make_tree(root: Path) -> tuple[Path, Path]:
    metro = root / "metro"
    metro.mkdir()
    (metro / "METRO.md").write_text("global instructions\n")
    proj = root / "work" / "proj"
    (proj / ".metro" / "rules").mkdir(parents=True)
    (root / "work" / "METRO.md").write_text("parent dir instructions\n")
    (proj / "METRO.md").write_text("project root\n@./docs/style.md\n@missing/file.md\ncontact me@example.com\n")
    (proj / ".metro" / "METRO.md").write_text("project .metro\n")
    (proj / "METRO.local.md").write_text("local private\n")
    (proj / ".metro" / "rules" / "b.md").write_text("rule b\n")
    (proj / ".metro" / "rules" / "a.md").write_text("rule a\n")
    (proj / "docs").mkdir()
    (proj / "docs" / "style.md").write_text("style guide\n@./more.md\n")
    (proj / "docs" / "more.md").write_text("nested import content\n")
    return metro, proj


def test_hierarchy_order_and_dedup(tmp_path: Path) -> None:
    metro, proj = make_tree(tmp_path)
    docs = load_instructions(proj, metro)
    kinds = [d.kind for d in docs]
    assert kinds == ["global", "project", "project", "project", "local", "rule", "rule"]
    texts = [d.text for d in docs]
    assert texts[0] == "global instructions\n"
    assert texts[1] == "parent dir instructions\n"
    assert "project root" in texts[2] and texts[3] == "project .metro\n"  # the root's plain file, then its config dir's
    assert texts[4] == "local private\n" and texts[5] == "rule a\n" and texts[6] == "rule b\n"  # the local file, then the rules
    assert render_instructions(docs).count("# Instructions from") == 7


def test_the_metro_dir_file_comes_right_after_the_plain_one_in_every_ancestor(tmp_path: Path) -> None:
    """The config dir's file follows the plain one in every ancestor; its rules follow the files."""
    metro, proj = make_tree(tmp_path)
    (proj.parent / ".metro").mkdir()
    (proj.parent / ".metro" / "METRO.md").write_text("parent .metro\n")
    docs = load_instructions(proj, metro)
    assert [d.path for d in docs] == [
        metro / "METRO.md",
        proj.parent / "METRO.md",
        proj.parent / ".metro" / "METRO.md",
        proj / "METRO.md",
        proj / ".metro" / "METRO.md",
        proj / "METRO.local.md",
        proj / ".metro" / "rules" / "a.md",
        proj / ".metro" / "rules" / "b.md",
    ]


def test_claude_code_s_files_are_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user, 2026-12-05: "is claude.md used by metro? it should not, and metro should not concern
    it". Claude Code's files are planted everywhere they used to be candidates — the user-level one,
    a plain `CLAUDE.md` in every ancestor, `.claude/CLAUDE.md`, `.claude/rules/`, `CLAUDE.local.md`
    (each alone, with no `METRO.md` beside it: the old fallback's case) — and not one of them loads.
    metro's own global file is read when there is one, and nothing stands in when there is not."""
    home = tmp_path / "home"
    claude = home / ".claude"
    claude.mkdir(parents=True)
    (claude / "CLAUDE.md").write_text("claude global\n")
    proj = home / "work" / "proj"
    (proj / ".claude" / "rules").mkdir(parents=True)
    (home / "work" / "CLAUDE.md").write_text("parent dir instructions\n")
    (proj / "CLAUDE.md").write_text("project root\n")
    (proj / ".claude" / "CLAUDE.md").write_text("project .claude\n")
    (proj / "CLAUDE.local.md").write_text("claude local\n")
    (proj / ".claude" / "rules" / "a.md").write_text("rule a\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))  # set where it used to matter: it does not now
    metro = tmp_path / "metro"
    metro.mkdir()
    (metro / "CLAUDE.md").write_text("a CLAUDE.md beside metro's home\n")  # never the global file
    assert load_instructions(proj, metro) == []  # no METRO.md anywhere: nothing loads, Claude's least of all
    (metro / "METRO.md").write_text("metro global\n")
    (proj / ".metro").mkdir()
    (proj / ".metro" / "METRO.md").write_text("project .metro\n")
    assert [(d.kind, d.text) for d in load_instructions(proj, metro)] == [("global", "metro global\n"), ("project", "project .metro\n")]


def test_imports_inlined_one_level_deep_and_missing_left_alone(tmp_path: Path) -> None:
    metro, proj = make_tree(tmp_path)
    root = next(d for d in load_instructions(proj, metro) if d.path == proj / "METRO.md")
    assert "<!-- from " in root.text and "style guide" in root.text
    assert "nested import content" in root.text  # one nesting level is expanded
    assert "@missing/file.md" in root.text  # missing targets stay as written
    assert "me@example.com" in root.text  # emails are not imports
    assert root.text.index("style guide") < root.text.index("nested import content")


def test_expand_imports_relative_and_depth(tmp_path: Path) -> None:
    base = tmp_path / "a.md"
    base.write_text("x\n@./home.md\n@b.md\n")
    (tmp_path / "home.md").write_text("from home\n")
    assert expand_imports(base.read_text(), base) == ("x\n<!-- from " + str(tmp_path / "home.md") + " -->\nfrom home\n\n@b.md\n")
    assert expand_imports("top\n@./home.md", base, depth=0) == "top\n<!-- from " + str(tmp_path / "home.md") + " -->\nfrom home\n"


def test_memory_slug_and_dir(tmp_path: Path) -> None:
    metro = tmp_path / "metro"
    metro.mkdir()
    proj = tmp_path / "work" / "my.project"
    proj.mkdir(parents=True)
    assert slug(proj) == str(proj.resolve()).replace("/", "-").replace(".", "-")
    assert slug(proj).startswith("-")
    d = memory_dir(proj, metro)
    assert d == metro / "projects" / slug(proj) / "memory"
    assert load_memory_index(proj, metro) is None
    d.mkdir(parents=True)
    (d / "MEMORY.md").write_text("- [x](x.md)\n")
    assert load_memory_index(proj, metro) == "- [x](x.md)\n"


def test_memory_dir_follows_metro_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a home the memory lives under `METRO_DIR` — the one knob, so the tests' tmp dir
    isolates it as it does the sessions."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "home"))
    assert memory_dir(tmp_path) == tmp_path / "home" / "projects" / slug(tmp_path) / "memory"


def test_empty_when_nothing_exists(tmp_path: Path) -> None:
    metro = tmp_path / "metro"
    metro.mkdir()
    assert load_instructions(tmp_path, metro) == []


def test_environment_block_names_ripgrep_when_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime

    from metro.prompts import environment_block

    monkeypatch.setattr("shutil.which", lambda name: "/opt/homebrew/bin/rg" if name == "rg" else None)
    block = environment_block(Path("/tmp/proj"), now=datetime(2026, 11, 29))
    # the fact only: which search the shell has. The rule — Grep first, `rg` over `grep` — is
    # stated once, where it acts (the Harness bullet, the Bash tool's description)
    assert "ripgrep (`rg`) is installed" in block and "rg-backed" in block and "not `grep`" not in block
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert "no ripgrep installed" in environment_block(Path("/tmp/proj"), now=datetime(2026, 11, 29))


def test_environment_block_names_the_project_s_check_when_one_is_declared() -> None:
    """The environment says what "a check" is here (2026-12-08: until then the Working rule stayed generic and the
    count of checks was read off command patterns): one line, only when a project declares one."""
    from datetime import datetime

    from metro.prompts import environment_block

    block = environment_block(Path("/tmp/proj"), now=datetime(2026, 11, 29), check="make fast")
    assert "- Check: this project's check is `make fast`" in block
    assert "Check:" not in environment_block(Path("/tmp/proj"), now=datetime(2026, 11, 29))


def test_own_source_block_names_the_running_checkout() -> None:
    import metro
    from metro.prompts import own_source_block

    block = own_source_block()
    running = Path(metro.__file__).resolve().parent
    assert f"Package: `{running}`" in block  # the tree the process was started from
    assert "make check" in block and "live in the next turn" in block
    assert "Nothing is changed silently" in block  # every self-change is reported
    assert "propose first" in block  # …and a large one is proposed, not done, unasked
    assert "quote its new wording" in block  # the prompt is a self-change, but a quoted one


def test_own_source_block_without_a_checkout_asks_for_the_tree() -> None:
    from metro.prompts import own_source_block

    plain = own_source_block(Path("/site-packages/metro/__init__.py"))
    assert "make check" not in plain and "ask for it" in plain


def test_own_checkout_is_a_write_root() -> None:
    """metro may change itself from any directory: the checkout it runs from is a write root
    (`app.project_roots`), the permission ask unchanged; a plain install adds nothing."""
    from metro.app import build_context
    from metro.config import Config
    from metro.prompts import own_checkout

    root = own_checkout()
    assert root is not None and (root / "pyproject.toml").is_file()  # the suite runs from one
    ctx = build_context(Config(), Path("/tmp/elsewhere"))
    target, err = ctx.resolve_write(str(root / "src" / "metro" / "x.py"))
    assert target is not None and err is None
    assert ctx.resolve_write("/etc/passwd")[0] is None  # everything else is still refused
    assert own_checkout(Path("/site-packages/metro/__init__.py")) is None


def test_composed_prompt_has_the_self_modification_section() -> None:
    from metro.prompts import compose_system_prompt

    prompt = compose_system_prompt(
        cwd=Path("/tmp/proj"),
        instructions="# Instructions from CLAUDE.md\n\nbe terse",
        memory_dir=Path("/tmp/memory"),
        memory_index=None,
        skills=[],
    )
    assert "# Harness" in prompt and "# Changing metro itself" in prompt
    # after the environment (the facts), before the user's instructions
    assert prompt.index("# Environment") < prompt.index("# Changing metro itself") < prompt.index("# Instructions from")
