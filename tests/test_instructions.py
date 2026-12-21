"""The METRO.md hierarchy, @imports, memory — the project's under its `.metro/`, the global under the home.
Claude Code's files are not read (2026-12-05, the user): `CLAUDE.md` is no fallback, `.claude/` no
project dir."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from metro.instructions import (
    brief_of,
    expand_imports,
    global_memory_dir,
    load_instructions,
    load_memory_index,
    memory_dir,
    migrate_memory,
    render_instructions,
    slug,
)

_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@x",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@x",
    "PATH": "/usr/bin:/bin:/usr/local/bin",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, env=_GIT_ENV)


def _repo(root: Path) -> Path:
    """A small repository with one commit."""
    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "f.txt").write_text("1")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", "first")
    return repo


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


def test_a_brief_beside_a_file_is_what_the_context_carries(tmp_path: Path) -> None:
    """`METRO.brief.md` beside a `METRO.md` (2026-12-19, the user: "instead of using metro.md as context,
    create a separate file, use metro as at is standing, but the context will go from a distilled file").
    The brief's text is loaded under the file's own path (a quote names the reference), imports expanded;
    the file itself stays on disk untouched; a file with no brief loads as before, and `rules/` never has one."""
    metro, proj = make_tree(tmp_path)
    (metro / "METRO.brief.md").write_text("the global brief\n")
    (proj / "METRO.brief.md").write_text("the project brief\n@./docs/style.md\n")
    docs = load_instructions(proj, metro)
    texts = {d.path: d.text for d in docs}
    assert texts[metro / "METRO.md"] == "the global brief\n"
    assert texts[proj / "METRO.md"].startswith("the project brief") and "style guide" in texts[proj / "METRO.md"]
    assert texts[proj.parent / "METRO.md"] == "parent dir instructions\n"  # no brief there: the file as before
    assert texts[proj / ".metro" / "METRO.md"] == "project .metro\n" and texts[proj / ".metro" / "rules" / "a.md"] == "rule a\n"
    assert (proj / "METRO.md").read_text().startswith("project root")  # the reference is untouched
    header = render_instructions(docs).split("\n\n")[0]
    assert header == f"# Instructions from {proj.parent / 'METRO.md'}" or "# Instructions from" in header


def test_a_file_with_no_brief_loads_whole(tmp_path: Path) -> None:
    metro, proj = make_tree(tmp_path)
    docs = load_instructions(proj, metro)
    assert brief_of(proj / "METRO.md") is None and "project root" in next(d for d in docs if d.path == proj / "METRO.md").text


def test_expand_imports_relative_and_depth(tmp_path: Path) -> None:
    base = tmp_path / "a.md"
    base.write_text("x\n@./home.md\n@b.md\n")
    (tmp_path / "home.md").write_text("from home\n")
    assert expand_imports(base.read_text(), base) == ("x\n<!-- from " + str(tmp_path / "home.md") + " -->\nfrom home\n\n@b.md\n")
    assert expand_imports("top\n@./home.md", base, depth=0) == "top\n<!-- from " + str(tmp_path / "home.md") + " -->\nfrom home\n"


def test_a_projects_memory_is_its_own_under_dot_metro(tmp_path: Path) -> None:
    """The user, 2026-12-11: ".metro dir inside project should be used for all notes, scratch scripts & memos
    regarding particular project". A project's memory is `<project>/.metro/memory` — not under metro's home
    (`projects/<slug>/memory` until that day), so it stays with the code. A plain directory is its own
    project; the `home` argument is accepted and unused (the memory is the project's whatever the home is)."""
    proj = tmp_path / "work" / "proj"
    proj.mkdir(parents=True)
    assert memory_dir(proj) == proj / ".metro" / "memory"
    assert memory_dir(proj, tmp_path / "metro") == proj / ".metro" / "memory"
    assert load_memory_index(proj) is None
    d = memory_dir(proj)
    d.mkdir(parents=True)
    (d / "MEMORY.md").write_text("- [x](x.md)\n")
    assert load_memory_index(proj) is not None and "- [x](x.md)" in load_memory_index(proj)


def test_the_global_memory_is_under_metros_home_and_read_in_every_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ "global memory & stuff still goes to ~/.metro" (the user, 2026-12-11): the global memory is
    `~/.metro/memory` — the one knob, `METRO_DIR`, isolates it as it does the sessions — and its index is
    loaded in every project, under the project's own."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "home"))
    assert global_memory_dir() == tmp_path / "home" / "memory"
    proj = tmp_path / "work" / "proj"
    proj.mkdir(parents=True)
    (global_memory_dir()).mkdir(parents=True)
    (global_memory_dir() / "MEMORY.md").write_text("- [Terse](terse.md) — the user wants short answers\n")
    (memory_dir(proj)).mkdir(parents=True)
    (memory_dir(proj) / "MEMORY.md").write_text("- [Layout](layout.md) — src/ is generated\n")
    index = load_memory_index(proj)
    assert index is not None
    assert "## Project memory (" in index and "- [Layout](layout.md)" in index and "## Global memory (" in index
    assert index.index("- [Layout]") < index.index("- [Terse]")  # the project's first: nearer the work
    other = tmp_path / "work" / "other"
    other.mkdir()
    assert "- [Terse]" in (load_memory_index(other) or "")  # the global one is read in every project


def test_the_memory_of_a_subdirectory_is_the_repositorys(tmp_path: Path) -> None:
    """A session in `utils/cli` finds the repository's memory and grows no `.metro/` of its own: the
    project's `.metro/` is the repository's top directory's (`config.repo_root`)."""
    repo = _repo(tmp_path)
    sub = repo / "utils" / "cli"
    sub.mkdir(parents=True)
    assert memory_dir(sub) == repo / ".metro" / "memory" and memory_dir(repo) == repo / ".metro" / "memory"
    assert slug(sub)  # the old place's name is still computable (the move reads it)


def test_the_memory_that_lived_under_the_home_is_moved_into_the_project_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`migrate_memory`: what was at `~/.metro/projects/<slug>/memory` is moved into `<repo>/.metro/memory`
    once — a file the new place lacks, the two indexes merged by unique lines, a newer file there never
    overwritten. The old directory goes when it is empty; outside a repository nothing moves (a stray
    `.metro/` on disk is worse than a memory left behind)."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "home"))
    repo = _repo(tmp_path)
    old = tmp_path / "home" / "projects" / slug(repo) / "memory"
    old.mkdir(parents=True)
    (old / "MEMORY.md").write_text("- [A](a.md) — one\n- [B](b.md) — two\n")
    (old / "a.md").write_text("---\nname: a\n---\nold text\n")
    (old / "b.md").write_text("---\nname: b\n---\nold b\n")
    new = memory_dir(repo)
    new.mkdir(parents=True)
    (new / "MEMORY.md").write_text("- [B](b.md) — two\n- [C](c.md) — three\n")
    (new / "b.md").write_text("---\nname: b\n---\nnewer, kept\n")
    notes: list[str] = []
    moved = migrate_memory(repo, notes=notes)
    assert sorted(p.name for p in moved) == ["MEMORY.md", "a.md", "b.md"] and notes == []  # handled: moved, merged, or kept
    assert (new / "a.md").exists() and not (old / "a.md").exists()  # moved
    assert "newer, kept" in (new / "b.md").read_text() and (old / "b.md").exists()  # never overwritten: the old one stays put
    assert not (old / "MEMORY.md").exists()  # the merged index: every pointer is in the new one, the old copy is a duplicate
    assert (old / ".migrated").is_file()  # b.md was left behind: marked, never swept again
    assert (new / "MEMORY.md").read_text() == "- [B](b.md) — two\n- [C](c.md) — three\n- [A](a.md) — one\n"
    assert migrate_memory(repo) == [] and (old / "b.md").exists()  # once: the second run sweeps nothing
    # nothing left behind: the old directory goes whole — until 2026-12-11 the merged index stayed in it
    repo2 = _repo(tmp_path / "second")
    old2 = tmp_path / "home" / "projects" / slug(repo2) / "memory"
    old2.mkdir(parents=True)
    (old2 / "MEMORY.md").write_text("# Memory index\n\n- [X](x.md) — the one\n")
    (old2 / "x.md").write_text("---\nname: x\n---\ntext\n")
    migrate_memory(repo2)
    assert not old2.exists() and (memory_dir(repo2) / "x.md").exists() and (memory_dir(repo2) / "MEMORY.md").is_file()
    # a subdirectory's own old memory is found too (each directory had a slug of its own until 2026-12-11)
    (repo / "utils").mkdir()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "utils")
    sub_old = tmp_path / "home" / "projects" / slug(repo / "utils") / "memory"
    sub_old.mkdir(parents=True)
    (sub_old / "s.md").write_text("---\nname: s\n---\nfrom a subdirectory's session\n")
    assert any(p.name == "s.md" for p in migrate_memory(repo)) and not sub_old.exists()
    # a sibling whose name merely begins the same is another project's: its memory is never claimed
    sibling = tmp_path / "home" / "projects" / (slug(repo) + "-probe")
    (sibling / "memory").mkdir(parents=True)
    (sibling / "memory" / "p.md").write_text("---\nname: p\n---\nnot this project's\n")
    assert migrate_memory(repo) == [] and (sibling / "memory" / "p.md").exists()
    assert not (memory_dir(repo) / "p.md").exists()
    plain = tmp_path / "plain"
    plain.mkdir()
    stray = tmp_path / "home" / "projects" / slug(plain) / "memory"
    stray.mkdir(parents=True)
    (stray / "x.md").write_text("x\n")
    assert migrate_memory(plain) == [] and (stray / "x.md").exists() and not (plain / ".metro").exists()


def test_the_start_says_a_memory_move_as_one_whole_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runtime's start notes are whole lines. Until 2026-12-21 the moved note was a starred string among them
    (`*(f"memory: …" if moved else [])`, since 12-12): a string spreads into its characters, one note each, and
    the first run in a project with a memory to move printed every one as its own `metro: ` row (frr, the first
    project new since). The move itself was whole; only the note was not."""
    from conftest import FakeProvider

    from metro.app import build_runtime
    from metro.config import Config

    monkeypatch.setenv("METRO_DIR", str(tmp_path / "home"))
    repo = _repo(tmp_path)
    old = tmp_path / "home" / "projects" / slug(repo) / "memory"
    old.mkdir(parents=True)
    (old / "x.md").write_text("---\nname: x\n---\ntext\n")
    rt = build_runtime(Config(), repo, provider=FakeProvider([]))
    assert rt.hook_notes[0] == f"memory: 1 file(s) moved into {memory_dir(repo)}"  # the memory's, before the start's other notes
    assert all(len(note) > 1 for note in rt.hook_notes)  # whole lines, never a character each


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
