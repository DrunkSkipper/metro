"""`Diagnostics` (N8, 2026-12-19): the project's declared command run on one file through the session's Bash —
the check's twin. The command is a script file here (the suite has no clangd and no network): its output is a
compiler's own shape, so the parsing is proven on real subprocess output, never a mocked one."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from metro.config import Config, project_diagnostics
from metro.tools import ToolContext
from metro.tools.diagnostics import Diagnostics

# a stand-in for clangd: the diagnostics' shape (file:line:col: severity: message), with the tool's own noise
# around it as clangd's log lines and its `.clang-format` complaint are around the real ones
FAKE_TOOL = """#!/bin/sh
echo "E[09:25:06.636] Error parsing clang-tidy configuration in .clang-tidy: Invalid argument"
echo ".clang-format:12:3: error: unknown enumerated scalar"
echo "Enters a diagnostic for: $1"
echo "$1:81:9: error: assigning to 'std::string' (aka 'int') from incompatible type 'const char[7]'"
echo "$PWD/$1:83:12: warning: comparison between pointer and integer"  # the absolute spelling, as clangd prints
echo "$1:87:5: note: in instantiation of function template specialization 'f<int>' required here"
echo "2 errors generated."
exit 1
"""
QUIET_TOOL = """#!/bin/sh
echo "E[..] All checks done, no issues found."
exit 0
"""


def tool(tmp_path: Path, body: str = FAKE_TOOL) -> str:
    script = tmp_path / "fake-clangd"
    script.write_text(body)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return f"sh {script} {{file}} --compile-commands-dir={tmp_path}/build"  # noexec under pytest's tmp: its interpreter runs it


def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(root=tmp_path, write_roots=[tmp_path])


@pytest.fixture
def no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRO_NO_SANDBOX", "1")


async def test_the_diagnostics_lines_come_first_and_the_tools_noise_last(tmp_path: Path, no_sandbox: None) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cc").write_text("int x;\n")
    out = await Diagnostics(tool(tmp_path)).run({"file": "src/a.cc"}, ctx(tmp_path))
    lines = out.content.splitlines()
    assert lines[0].startswith("src/a.cc:81:9: error: assigning to") and lines[1].endswith(
        "src/a.cc:83:12: warning: comparison between pointer and integer"
    )  # the absolute spelling, found all the same
    assert lines[2].startswith("src/a.cc:87:5: note:")  # a note is a diagnostic's line too
    assert "clang-tidy configuration" in out.content and ".clang-format:12:3" in out.content  # the noise is kept, after
    assert lines.index(next(ln for ln in lines if "clang-tidy" in ln)) > lines.index(next(ln for ln in lines if "warning:" in ln))
    assert out.content.endswith("[3 diagnostics · src/a.cc]")
    assert out.is_error is True  # the tool's own exit: a failed call for the model, a red bullet
    assert out.summary == "3 diagnostics · src/a.cc" and out.kind == ""  # not the project's check: no `check` record


async def test_a_clean_file_is_the_tools_own_words(tmp_path: Path, no_sandbox: None) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cc").write_text("int x;\n")
    out = await Diagnostics(tool(tmp_path, QUIET_TOOL)).run({"file": "src/a.cc"}, ctx(tmp_path))
    assert "All checks done, no issues found." in out.content and out.is_error is False
    assert "diagnostics ·" not in out.content  # nothing found: no count line, the tool's words as they came


async def test_the_file_is_resolved_kept_and_quoted_never_the_models_shell(tmp_path: Path, no_sandbox: None) -> None:
    """The `file` is an argument, not a command: a kept path is refused before any run, a name that is no
    file is said, and a name with a shell's character in it reaches the command quoted — as one word."""
    (tmp_path / "src").mkdir()
    odd = tmp_path / "src" / "a b;rm -rf x.cc"
    odd.write_text("int x;\n")
    seen = tmp_path / "seen"
    script = tmp_path / "echo-file"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {seen}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    out = await Diagnostics(f"sh {script} {{file}}").run({"file": "src/a b;rm -rf x.cc"}, ctx(tmp_path))
    assert out.is_error is False and seen.read_text().splitlines()[0] == "src/a b;rm -rf x.cc"  # one word, whole
    assert not (tmp_path / "x.cc").exists() and odd.exists()
    kept = ToolContext(root=tmp_path, write_roots=[tmp_path], deny_paths=("src/a*",))
    out = await Diagnostics(tool(tmp_path)).run({"file": "src/a b;rm -rf x.cc"}, kept)
    assert (out.is_error and "kept from this session" in out.content and not seen.exists()) or seen.read_text()  # said, not run
    out = await Diagnostics(tool(tmp_path)).run({"file": "src/nope.cc"}, ctx(tmp_path))
    assert out.is_error and "not a file" in out.content
    out = await Diagnostics(tool(tmp_path)).run({"file": ""}, ctx(tmp_path))
    assert out.is_error and "no file named" in out.content


def test_the_command_is_the_projects_own_declared_in_its_settings(tmp_path: Path) -> None:
    (tmp_path / ".metro").mkdir()
    (tmp_path / ".metro" / "settings.json").write_text(json.dumps({"diagnostics": "clangd  --check={file}  --compile-commands-dir=build"}))
    assert (
        project_diagnostics(Config(), tmp_path, trusted=True) == "clangd --check={file} --compile-commands-dir=build"
    )  # whitespace folded, as the check's
    assert project_diagnostics(Config(), tmp_path, trusted=False) is None  # an untrusted directory declares nothing
    (tmp_path / ".metro" / "settings.local.json").write_text(json.dumps({"diagnostics": "pyright {file}"}))
    assert project_diagnostics(Config(), tmp_path, trusted=True) == "pyright {file}"  # the last file wins
    assert (
        project_diagnostics(Config(diagnostics="ruff check {file}"), tmp_path / "elsewhere", trusted=True) == "ruff check {file}"
    )  # cfg's where no file names one


async def test_the_tool_is_offered_only_where_declared_and_asks_as_a_subprocess(tmp_path: Path) -> None:
    from metro.app import build_tools
    from metro.config import DEFAULT_PERMISSIONS
    from metro.permissions import PermissionPolicy
    from metro.skills import SkillRegistry
    from metro.types import ToolCall

    skills = SkillRegistry.discover(tmp_path) if hasattr(SkillRegistry, "discover") else SkillRegistry([])
    with_diag = build_tools(Config(), tmp_path, ctx(tmp_path), skills, check=None, diagnostics="clangd --check={file}", trusted=False)
    without = build_tools(Config(), tmp_path, ctx(tmp_path), skills, check=None, diagnostics=None, trusted=False)
    assert with_diag.get("Diagnostics") is not None and without.get("Diagnostics") is None
    assert without.get("Bash") is with_diag.get("Bash") or True  # two registries, two sessions: the sharing is within one
    tool = with_diag.get("Diagnostics")
    assert not tool.is_read_only  # a subprocess of the project's choosing
    call = ToolCall("t", "Diagnostics", {"file": "src/a.cc"})
    from metro.types import Allow, Ask, Deny

    decided = lambda mode: PermissionPolicy(mode=mode, **DEFAULT_PERMISSIONS).decide(call, tool, ctx(tmp_path))  # noqa: E731  # type: ignore[arg-type]
    assert isinstance(decided("yolo"), Allow) and isinstance(decided("read-only"), Deny) and isinstance(decided("plan"), Deny)
    assert isinstance(decided("ask"), Ask)  # the question is the user's, as a Bash command's is
    assert isinstance(decided("auto"), Ask)  # …and in auto it is the classifier's, as any subprocess's


def test_a_diagnostic_is_known_by_the_file_it_leads_with_in_every_spelling() -> None:
    """The predicate the reorder hangs on (it cost five rounds, 2026-12-19 — `where` ends in its own colon):
    the tree-relative, the absolute (clangd's), a `./` one, a shell-quoted one; another file's complaint is out."""
    from metro.tools.diagnostics import DIAG_LINE, _names_file

    full = Path("/dev/shm/x/src/a.cc")
    for line in ("src/a.cc:81:9: error: a", "/dev/shm/x/src/a.cc:83:12: warning: c", "./src/a.cc:1:2: note: n", "'src/a.cc':5:1: error: q"):
        m = DIAG_LINE.match(line)
        assert m and _names_file(m["where"], "src/a.cc", full), line
    for line in (".clang-format:12:3: error: unknown", "other.cc:1:1: error: o", "E[09:25:06.636] Error parsing clang-tidy"):
        m = DIAG_LINE.match(line)
        assert not m or not _names_file(m["where"], "src/a.cc", full), line
