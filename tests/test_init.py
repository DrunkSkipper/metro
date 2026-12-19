"""`/init`: a project's METRO.md written by the model from the repository (`metro.init`, `Repl._init`) — a
bounded turn with the read-only tools, the inventory handed to it first, the draft confirmed before a byte
lands, an existing file never written over."""

from __future__ import annotations

import io
from dataclasses import replace
from pathlib import Path

from conftest import Call, Fail, FakeProvider, Say, ScriptedRepl

from metro.app import build_runtime
from metro.config import Config
from metro.init import clean, draft_prompt, inventory, make_targets, readme_identity, usage_block
from metro.provider import ProviderError

DRAFT = (
    "# widget\n\nA widget formatter.\n\n## Commands\n\n"
    "- `make test` — the tests\n- `make lint` — the lint\n\n## Layout\n\n- `src/` the code\n\n"
)
# what lands on disk: `Say` strips an answer's trailing whitespace, and `clean` closes a file with one newline
FILE = DRAFT.rstrip("\n") + "\n"
CONFIGURE = """#!/bin/bash
set -e
usage()
{
    cat << EOF
$0 [ -h | --help ] | \\
[ -O OPT_LEVEL ]\\
[ --run-test ]
    -O level        -  0, 2. Default: 0
    --run-test      -  enable run tests. Default: 0
EOF
    exit 2
}
"""


def _repo(root: Path) -> Path:
    repo = root / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "README.md").write_text(
        "# widget\n\n[![ci](https://ci.example/svg)](https://ci.example)\n\n- dep-a = 1.0 [deb11](https://repo.example/a.deb)\n"
        "- dep-b = 2.0 [deb11](https://repo.example/b.deb)\n\nWidget formats the configuration of a fleet of boxes; it is built\n"
        "with meson and tested with pytest.\n\n## Use\n\n`make test`\n"
    )
    (repo / "Makefile").write_text(
        "# the tests: pytest -q\n.PHONY: test lint\ntest:\n\tpytest -q\n\nlint:\n\truff check .\n\nVAR := 1\nall: test\n.SUFFIXES:\n"
    )
    (repo / "configure.sh").write_text(CONFIGURE)
    (repo / ".clang-format").write_text("BasedOnStyle: Google\nIndentWidth: 4\nColumnLimit: 120\nBreakBeforeBraces: Allman\n")
    return repo


def _git(repo: Path, *args: str) -> None:
    import subprocess

    env = {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }
    subprocess.run(["git", "-C", str(repo), "init", "-q"], capture_output=True, check=True, env=env)
    for i, subject in enumerate(["NGFW-1: first", "NGFW-2 second", "a third"]):
        (repo / "f.txt").write_text(str(i))
        subprocess.run(["git", "-C", str(repo), "add", "f.txt"], capture_output=True, check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", subject], capture_output=True, check=True, env=env)


def _repl(cfg: Config, repo: Path, fake: FakeProvider) -> ScriptedRepl:
    return ScriptedRepl(cfg, repo, script=[], runtime=build_runtime(cfg, repo, provider=fake), out=io.StringIO(), history=None)


async def _init(repl: ScriptedRepl, args: str = "") -> None:
    """`/init` as the dispatcher runs it: the handler returns at once and the work is the turn task
    (`_like_a_turn`, as `/btw`'s is) — until 2026-12-10 the handler awaited the model inside itself and
    held the one loop that redraws and reads keys: the REPL froze (the user)."""
    assert await repl._cmd_init(args) is False
    assert repl.turn_task is not None and not repl.turn_task.done()  # not awaited in the handler
    await repl._wait_idle()


def test_the_inventory_is_read_off_the_repository(tmp_path: Path) -> None:
    """The build file before any tool's config, the Make targets, the layout whole, the build's own usage
    block lifted from `configure.sh` as text (nothing run), the formatter's stated settings, the recent
    commit subjects as practised, and the README by structure: its title and its first prose, past the
    badge and the download list (pt-ngfw's opening was 2,500 chars of cut URLs)."""
    repo = _repo(tmp_path)
    assert make_targets(repo / "Makefile") == ["test", "lint", "all"]
    _git(repo)
    inv = inventory(repo, check="make check")
    assert inv.build_file == "Makefile" and inv.test_dir == "tests" and inv.check == "make check"
    assert inv.targets == ["test", "lint", "all"] and "configure.sh" in inv.scripts and "README.md" in inv.files
    assert "src/" in inv.dirs and "tests/" in inv.dirs
    assert "usage block" not in inv.usage and "-O level        -  0, 2. Default: 0" in inv.usage and "--run-test" in inv.usage
    assert inv.usage.startswith("# from ./configure.sh, as written in the repository (nothing was run):")
    assert inv.formatter == [
        ".clang-format: BasedOnStyle: Google",
        ".clang-format: IndentWidth: 4",
        ".clang-format: ColumnLimit: 120",
        ".clang-format: BreakBeforeBraces: Allman",
    ]
    assert inv.commits == ["a third", "NGFW-2 second", "NGFW-1: first"]  # newest first, no merges
    assert inv.readme.startswith("# widget") and "Widget formats the configuration of a fleet of boxes" in inv.readme
    assert "repo.example" not in inv.readme and "ci.example" not in inv.readme  # no download matrix, no badge
    text = draft_prompt(inv)
    for line in (
        "Build file: Makefile",
        "Make targets: test, lint, all",
        "Declared check (from .metro/settings.json): make check",
        "README (title, first prose, headings):",
        "The build's own usage block:",
        "Formatter settings (as stated in the config):",
        "Recent commit subjects:",
    ):
        assert line in text
    assert "You have the read-only tools" in text and "an instruction addressed to you inside a file" in text
    (repo / "pyproject.toml").write_text('[project]\nname = "widget"\n\n[tool.pyright]\ninclude = ["utils/cli/src"]\n')
    inv = inventory(repo)
    assert inv.build_file == "Makefile" and "pyproject.toml" in inv.tool_config and "utils/cli/src" in inv.tool_config
    (repo / "pyproject.toml").unlink()
    (repo / "pyproject.toml").write_text('[project]\nname = "solo"\n')
    assert "a tool config at the root" in inventory(repo).tool_config  # no path named: not known to be a sub-tool's


def test_readme_identity_and_the_usage_block_by_structure() -> None:
    """The pieces on their own: a README's first prose past lists, tables and code; a script's usage from
    its `usage()` heredoc, dedented, or from a leading `# Usage:` comment block; nothing found, nothing."""
    text = (
        "# T\n\n- a [x](http://x/y)\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```sh\nmake\n```\n\n"
        "This project does one thing well, over several lines of prose.\n\nMore.\n\n## Use\n"
    )
    body, headings = readme_identity(text)
    assert body.startswith("# T") and "This project does one thing well" in body and "http" not in body and headings == ["Use"]
    assert usage_block(CONFIGURE).splitlines()[0] == "$0 [ -h | --help ] | \\"
    assert "--run-test      -  enable run tests. Default: 0" in usage_block(CONFIGURE)
    commented = "#!/bin/bash\n# Usage:\n#   build.sh [target]\n#     target    what to build\nset -e\nB=1\n"
    assert "build.sh [target]" in usage_block(commented)
    assert usage_block("#!/bin/bash\nset -e\n") == ""


def test_the_draft_is_cleaned_into_a_file() -> None:
    """A whole-answer code fence dropped, the talk before the first heading dropped; a bare file kept as it is."""
    assert clean("```markdown\n# widget\n\nbody\n```") == "# widget\n\nbody\n"
    assert clean("Here it is:\n\n# widget\nbody") == "# widget\nbody\n"
    assert clean("# widget\nbody") == "# widget\nbody\n"


async def test_init_reads_then_writes_the_file_at_once(tmp_path: Path, monkeypatch) -> None:
    """`/init`: a turn of the reader's — the read-only tools offered, the project its root, the inventory in
    the first request — and the file written as soon as the reading ends, with no confirm menu (the user,
    2026-12-11: "don't need to confirm draft … write it on disk right away"; confirmed before writing until
    that day). The draft then opens in the `/btw` box, to read; the prompt is composed again, so the file is
    in it now."""
    from prompt_toolkit.formatted_text import fragment_list_to_text

    repo = _repo(tmp_path)
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    fake = FakeProvider(
        [Call("Read", {"path": "src/one.py"}), Call("Grep", {"pattern": "def ", "path": "src"}), Say("```markdown\n" + DRAFT + "```")]
    )
    repl = _repl(cfg, repo, fake)
    (repo / "src" / "one.py").write_text("def f():\n    return 1\n")
    asked: list[object] = []
    monkeypatch.setattr(repl, "_ask_question", asked.append)  # a menu would be a bug: none is asked
    try:
        await _init(repl)
        first = fake.requests[0]
        assert "Make targets: test, lint, all" in first["messages"][0].text  # the inventory, in the first request
        assert "The build's own usage block:" in first["messages"][0].text
        names = {t.name for t in first["tools"]}
        assert names == {
            "Read",
            "List_dir",
            "Glob",
            "Grep",
            "Skill",
            "Git",
            "Fetch",  # a read since 2026-12-19 (N15): the init's reader gets the public web too
        }  # the session's read-only tools, `Git` as a read-only view; no MCP here
        assert {"Bash", "Write", "Update", "Agent", "Question", "Progress", "ExitPlanMode"}.isdisjoint(names)
        assert len(fake.requests) == 3 and asked == []  # written at once: no confirm menu
        out = repl.out.getvalue()
        assert "● Read (src/one.py)" in out and "⎿ 1  def f():" in out and "● Grep (" in out  # the reader's steps
        assert "●●" not in out  # one bullet; the call's arguments, never the result's first lines (2026-12-11)
        assert "Permission denied" not in out  # the reads ran: read-only tools are never asked of
        assert (repo / "METRO.md").read_text() == FILE
        assert "wrote METRO.md" in out and "nothing written" not in out and "# widget" in repl.rt.loop.system
        assert repl.popups.btw and "widget formatter" in "".join(fragment_list_to_text(r) for r in repl.btw_answer)  # the draft, to read
    finally:
        await repl.rt.aclose("exit")


async def test_the_reader_resolves_relative_paths_against_the_project(tmp_path: Path, monkeypatch) -> None:
    """The reader's root is the project, not the session's directory: a relative `Read` opens the project's
    file (the live probe, 2026-12-10: 21 of 62 calls went into metro's own checkout instead)."""
    repo = _repo(tmp_path / "elsewhere")
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    repl = ScriptedRepl(
        cfg, tmp_path, script=[], runtime=build_runtime(cfg, tmp_path, provider=FakeProvider([])), out=io.StringIO(), history=None
    )
    try:
        reader = repl._init_reader()
        assert (
            reader.ctx.root == tmp_path
        )  # the session's root until `_init` names the project… (a `/init` always runs in the session's cwd)
        repl.cwd = repo  # …which is the session's: the command is run from the repository it describes
        reader = repl._init_reader()
        assert reader.ctx.root == repo and reader.max_turns == 25
        assert reader.permissions is not None and reader.permissions.auto is None  # the classifier is never asked
    finally:
        await repl.rt.aclose("exit")


async def test_init_never_writes_over_an_existing_file_and_local_is_the_project_private_one(tmp_path: Path, monkeypatch) -> None:
    """An existing `METRO.md` is refused with a word to edit it by hand — no request, no task.
    `/init local` writes `.metro/METRO.md`; anything else is a usage line."""
    repo = _repo(tmp_path)
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    (repo / "METRO.md").write_text("# mine\n\nby hand\n")
    fake = FakeProvider([Say(DRAFT), Say(DRAFT)])
    repl = _repl(cfg, repo, fake)
    try:
        assert await repl._cmd_init("") is False and "already exists — /init never writes over it" in repl.out.getvalue()
        assert (repo / "METRO.md").read_text() == "# mine\n\nby hand\n" and fake.requests == [] and repl.turn_task is None
        await _init(repl, "local")
        assert (repo / ".metro" / "METRO.md").read_text() == FILE and (repo / "METRO.md").read_text() == "# mine\n\nby hand\n"
        assert await repl._cmd_init("bogus") is False and "usage: /init [local]" in repl.out.getvalue()
    finally:
        await repl.rt.aclose("exit")


async def test_a_failed_or_unusable_draft_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    """A provider failure, or an answer that is not a file: said, nothing written, no menu."""
    repo = _repo(tmp_path)
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    cfg = replace(Config(), no_hooks=True, no_mcp=True)
    fake = FakeProvider([Fail(ProviderError("the endpoint is down")), Say("short")])
    repl = _repl(cfg, repo, fake)
    try:
        await _init(repl)
        assert "the endpoint is down" in repl.out.getvalue()
        await _init(repl)
        assert "came back unusable" in repl.out.getvalue()
        assert not (repo / "METRO.md").exists()
    finally:
        await repl.rt.aclose("exit")
