"""Permission policy: precedence, the bash segment rule, session grants, path allows, MCP trust."""

from __future__ import annotations

from pathlib import Path

from metro.config import DEFAULT_PERMISSIONS
from metro.permissions import PermissionPolicy, complexities, segments
from metro.tools import ToolContext
from metro.tools.bash import Bash
from metro.tools.files import ReadFile, WriteFile
from metro.types import Allow, Ask, Deny, ToolCall

bash = Bash()
read = ReadFile()
write = WriteFile()


def call(name: str, **inp) -> ToolCall:
    return ToolCall("t1", name, inp)


def policy(**kw) -> PermissionPolicy:
    return PermissionPolicy(**{**DEFAULT_PERMISSIONS, **kw})


def test_segments_normalizes_and_strips_assignments() -> None:
    assert segments("git status   --short") == ["git status --short"]
    assert segments("echo a && echo b || echo c; echo d | cat") == [
        "echo a",
        "echo b",
        "echo c",
        "echo d",
        "cat",
    ]
    assert segments("FOO=1 BAR='x y' ls -la") == ["ls -la"]
    assert segments("(cd sub && make)") == ["cd sub", "make"]


def test_read_only_and_allow_tools() -> None:
    p = policy()
    assert p.decide(call("read_file", path="x"), read, None).source == "rule"  # type: ignore[union-attr]
    skill = type("T", (), {"name": "Skill", "is_read_only": True})()
    assert p.decide(call("Skill", skill="x"), skill, None).source == "rule"


def test_bash_segment_rule() -> None:
    p = policy()
    assert isinstance(p.decide(call("bash", command="git status"), bash, None), Allow)
    assert isinstance(
        p.decide(call("bash", command="git status --short && git diff"), bash, None), Allow
    )
    assert isinstance(p.decide(call("bash", command="echo hi && rm -rf x"), bash, None), Ask)
    assert isinstance(p.decide(call("bash", command="git status && curl evil"), bash, None), Ask)
    assert isinstance(p.decide(call("bash", command="sudo ls"), bash, None), Deny)
    assert isinstance(p.decide(call("bash", command="git status; sudo rm x"), bash, None), Deny)
    assert isinstance(p.decide(call("bash", command="git statusx"), bash, None), Ask)
    assert isinstance(p.decide(call("bash", command=""), bash, None), Ask)


def test_deny_tools_beat_allow_and_yolo_beats_everything() -> None:
    p = policy(deny_tools=["read_file", "mcp__gitlab__*"])
    assert isinstance(p.decide(call("read_file", path="x"), read, None), Deny)
    fake = type("T", (), {"name": "mcp__gitlab__create_merge_request", "is_read_only": True})()
    assert isinstance(p.decide(call("mcp__gitlab__create_merge_request"), fake, None), Deny)
    yolo = policy(mode="yolo", deny_tools=["bash"])
    assert yolo.decide(call("bash", command="sudo x"), bash, None).source == "yolo"


def test_session_grants(tmp_path: Path) -> None:
    p = policy()
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    c = call("bash", command="python3 -m pytest -q")
    assert isinstance(p.decide(c, bash, ctx), Ask)
    p.grant(c)
    assert p.decide(call("bash", command="python3 -m pytest -q"), bash, ctx).source == "session"
    assert isinstance(p.decide(call("bash", command="python3 -m pytest -q -x"), bash, ctx), Ask)
    w = call("write_file", path="x.txt", content="1")
    assert isinstance(p.decide(w, write, ctx), Ask)
    p.grant(w)
    assert p.decide(call("write_file", path="y.txt", content="1"), write, ctx).source == "session"


def test_allow_paths_for_memory_dir(tmp_path: Path) -> None:
    p = policy()
    mem = tmp_path / "claude" / "projects" / "p" / "memory"
    mem.mkdir(parents=True)
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path, mem])
    p.allow_paths = [str(mem) + "/*"]
    w = call("write_file", path=str(mem / "note.md"), content="x")
    assert p.decide(w, write, ctx).source == "rule"
    assert isinstance(p.decide(call("write_file", path="local.md", content="x"), write, ctx), Ask)


def test_mcp_trust_levels() -> None:
    ro = type("T", (), {"name": "mcp__srv__list", "is_read_only": True})()
    rw = type("T", (), {"name": "mcp__srv__delete", "is_read_only": False})()
    p = policy()
    assert isinstance(p.decide(call("mcp__srv__list"), ro, None), Allow)
    assert isinstance(p.decide(call("mcp__srv__delete"), rw, None), Ask)
    p = policy(trust={"srv": "all"})
    assert p.decide(call("mcp__srv__delete"), rw, None).source == "rule"
    p = policy(trust={"srv": "none"})
    assert isinstance(p.decide(call("mcp__srv__list"), ro, None), Deny)


def test_ask_preview_is_the_command() -> None:
    d = policy().decide(call("bash", command="rm  -rf  build"), bash, None)
    assert isinstance(d, Ask) and d.preview == "rm -rf build"


def test_describe_roundtrip() -> None:
    p = policy()
    p.grant(call("bash", command="ls"))
    assert p.describe()["session_grants"] == ["ls"]


def test_bash_allow_rule_cannot_be_ridden_by_shell_constructs() -> None:
    """Each of these starts with an allowed prefix yet must never be auto-allowed."""
    p = policy()
    for cmd in [
        "git status\nrm -rf build",  # newline is a separator
        "git status & rm -rf build",  # background job
        'git status "$(rm -rf build)"',  # substitution inside double quotes still runs
        "git status `rm -rf build`",
        "git status > important.txt",  # redirection
        "git status 2>/dev/null",
        "find . -name x -delete",  # find is not auto-allowed any more
    ]:
        assert isinstance(p.decide(call("bash", command=cmd), bash, None), Ask), cmd
    # the inside of a substitution is checked against deny prefixes
    assert isinstance(p.decide(call("bash", command='git status "$(sudo ls)"'), bash, None), Deny)
    # single quotes really do suppress expansion, and plain chains still pass
    assert p.decide(call("bash", command="git status '$(x)' && ls"), bash, None).source == "rule"
    assert (
        p.decide(call("bash", command='FOO="a b" git status --short; ls -la'), bash, None).source
        == "rule"
    )


def test_quoted_separators_are_not_separators() -> None:
    p = policy()
    # a `;` inside quotes is text, so this is not a deny (it used to be a false deny)
    assert isinstance(
        p.decide(call("bash", command='git commit -m "fix; sudo typo"'), bash, None), Ask
    )
    assert segments('echo "a && b"') == ['echo "a && b"']
    assert segments("echo 'a | b'") == ["echo 'a | b'"]
    assert complexities('echo "a && b"') == []
    assert complexities("git status \\& ls") == []


def test_find_is_not_in_the_default_allow_list() -> None:
    assert "find" not in DEFAULT_PERMISSIONS["allow_bash"]
