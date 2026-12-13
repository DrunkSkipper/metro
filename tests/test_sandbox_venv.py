"""The sandbox venv's scripts: `sandbox.rehome` points them where the venv is mounted, `sandbox.entry_points`
writes the project's console scripts — a directory's work, no daemon (the warm step itself is `test_sandbox.py`'s).
What runs here runs the scripts the way a shell would, on this machine's interpreter."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from metro.sandbox import SHEBANG_MAX, WARM_PREFIX, entry_points, interpreter, rehome


def _venv(path: Path, root: Path) -> Path:
    """A venv as the warm container leaves it, and `<root>/.venv` as `plan` mounts it: a link to the directory."""
    (path / "bin").mkdir(parents=True)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".venv").symlink_to(path, target_is_directory=True)
    (path / "bin" / "python").symlink_to(sys.executable)
    return path


def _as_the_kernel_would(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """What exec'ing the script does, read off its shebang and run without exec'ing the file: pytest's tmp is a
    noexec mount inside the sandbox. The kernel's own reading is this — the interpreter line one names, then the
    script's path and the arguments (`sh` for the trampoline, which runs its `exec` line as any shell would)."""
    first = script.read_bytes().split(b"\n", 1)[0]
    assert first.startswith(b"#!")
    return subprocess.run([first[2:].decode(), str(script), *args], capture_output=True, text=True, timeout=60, check=False)


def test_the_venv_s_scripts_name_the_interpreter_where_the_venv_is_mounted(tmp_path: Path) -> None:
    """uv writes a script's shebang as the interpreter where the venv was built (`/out`, the warm container's
    path): `rehome` names `<root>/.venv/bin/python` instead, leaves a native binary, the interpreter's own links
    and another's shebang alone, and a second run finds nothing to do (2026-12-12: `pytest` "Failed to spawn"
    inside the sandbox while `ruff` ran)."""
    root = tmp_path / "proj"
    root.mkdir()
    venv = _venv(tmp_path / "venv", root)
    for name, head in (("pytest", f"#!{WARM_PREFIX}/bin/python\n"), ("uvicorn", f"#!{WARM_PREFIX}/bin/python3\n")):
        (venv / "bin" / name).write_text(head + "import sys\n")
    (venv / "bin" / "mcp").write_text("#!/somewhere/else/bin/python\nimport sys\n")
    (venv / "bin" / "ruff").write_bytes(b"\x7fELF" + bytes(64))
    assert rehome(venv, root) == 2
    shebang = interpreter(root)  # the plain path — or the shell's trampoline where tmp_path outgrows a shebang (a Mac's: 152 characters)
    assert (venv / "bin" / "pytest").read_text() == shebang + "import sys\n"
    assert (venv / "bin" / "uvicorn").read_text() == shebang + "import sys\n"
    assert (venv / "bin" / "mcp").read_text().startswith("#!/somewhere/else/bin/python\n")  # not the warm's: another's to judge
    assert (venv / "bin" / "ruff").read_bytes() == b"\x7fELF" + bytes(64) and (venv / "bin" / "python").is_symlink()
    assert rehome(venv, root) == 0


def test_the_shebang_is_the_plain_path_or_the_shell_trampoline_by_its_length() -> None:
    """Past what a shebang holds, the interpreter's name moves onto line two: an `exec` to the shell, a string
    to Python."""
    assert interpreter(Path("/a")) == "#!/a/.venv/bin/python\n"
    long = interpreter(Path("/" + "l" * 200))
    assert long.startswith("#!/bin/sh\n'''exec' \"/" + "l" * 200 + '/.venv/bin/python" "$0" "$@"\n\' \'\'\'\n')
    longest = SHEBANG_MAX - 2 - 1  # the interpreter's path at most: `#!`, and one byte the kernel keeps
    room = longest - 1 - len("/.venv/bin/python")
    assert interpreter(Path("/" + "m" * room)) == f"#!/{'m' * room}/.venv/bin/python\n"
    assert interpreter(Path("/" + "m" * (room + 1))).startswith("#!/bin/sh\n")


def test_a_rehomed_script_runs_whatever_its_path_s_length(tmp_path: Path) -> None:
    """Both shebangs are the shell's to run: the script gets its own path for `argv[0]` and its arguments. The
    short root is a directory of the system's own tmp, its length known: `tmp_path` is too long for a plain shebang
    on a Mac (152 characters), where this test ran the trampoline twice and the plain form never."""
    code = "import sys\nprint(sys.argv[1:])\n"
    with tempfile.TemporaryDirectory() as short:
        roots = [tmp_path / ("x" * 90 + "/y" * 60), Path(short)]
        for where, root in zip(("venv-deep", "venv"), roots, strict=True):
            venv = _venv(tmp_path / where, root)
            script = venv / "bin" / "tool"
            script.write_text(interpreter(root) + code)
            script.chmod(0o755)
            trampolined = len(str(root / ".venv" / "bin" / "python")) >= SHEBANG_MAX - 2
            assert (b"exec'" in script.read_bytes()) is trampolined
            done = _as_the_kernel_would(script, "a b", "--x")
            assert (done.returncode, done.stdout, done.stderr) == (0, "['a b', '--x']\n", "")
        assert [len(str(root / ".venv" / "bin" / "python")) >= SHEBANG_MAX - 2 for root in roots] == [True, False]  # both forms ran


def test_the_project_s_console_scripts_are_written_and_run_off_the_project_s_sources(tmp_path: Path) -> None:
    """`entry_points`: each `[project.scripts]` entry becomes a script that imports through the project's
    sources (as `PYTHONPATH` does: the project is not installed in the sandbox venv), with its own name and its
    arguments, the function's value for an exit code. A malformed table writes nothing."""
    root = tmp_path / "proj"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "__init__.py").write_text("class Thing:\n    @staticmethod\n    def run():\n        return 0\n")
    (root / "src" / "pkg" / "cli.py").write_text(
        "import sys\n\n\ndef main():\n    print(sys.argv[0].rsplit('/', 1)[-1], sys.argv[1:])\n    return 3\n"
    )
    (root / "pyproject.toml").write_text(
        '[project.scripts]\nmetro-x = "pkg.cli:main"\nnested = "pkg:Thing.run"\nbad = "no colon"\n'
        '[project]\nname = "x"\n[project.gui-scripts]\nwindowed = "pkg.cli:main"\n'
    )
    venv = _venv(tmp_path / "venv", root)
    assert entry_points(venv, root) == ["metro-x", "nested"]
    done = _as_the_kernel_would(venv / "bin" / "metro-x", "--help")
    assert (done.returncode, done.stdout, done.stderr) == (3, "metro-x ['--help']\n", "")
    assert _as_the_kernel_would(venv / "bin" / "nested").returncode == 0
    assert not (venv / "bin" / "bad").exists() and not (venv / "bin" / "windowed").exists()
    (root / "pyproject.toml").write_text("not toml [")
    assert entry_points(venv, root) == []
