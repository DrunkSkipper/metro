"""Permission policy: precedence, the bash segment rule, session grants, path allows, MCP trust."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, FakeProvider, Say, collect, make_loop

from metro.app import build_permissions
from metro.auto_mode import AutoModeClassifier
from metro.config import DEFAULT_PERMISSIONS, Config
from metro.permissions import PermissionPolicy, always_prefix, complexities, segments
from metro.render import always_choice
from metro.tools import ToolContext
from metro.tools.bash import Bash
from metro.tools.files import ListDir, ReadFile, WriteFile
from metro.tools.git import Git
from metro.tools.search import Glob, Grep
from metro.types import Allow, Ask, Deny, Message, Role, StopReason, TextBlock, ToolCall, ToolResultBlock, Usage


class _DenyingClassifier:
    """Stands in for the provider on the classifier path: a deny, worded as the question (2026-12-08's)."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def complete(self, *, model: str, system: str, messages: list[Message], max_tokens: int) -> Message:
        self.requests.append({"model": model})
        return Message(
            role=Role.ASSISTANT,
            content=[TextBlock('{"decision": "deny", "reason": "publishing is the user\'s call every time"}')],
            stop_reason=StopReason.END_TURN,
            usage=Usage(),
        )


bash = Bash()
read = ReadFile()
write = WriteFile()


def call(name: str, **inp) -> ToolCall:
    return ToolCall("t1", name, inp)


def policy(**kw) -> PermissionPolicy:
    return PermissionPolicy(**{**DEFAULT_PERMISSIONS, **kw})


async def test_a_kept_path_is_refused_before_the_mode_and_a_sweep_leaves_it_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`deny_paths`: a pattern names a file or a directory — a directory its whole tree, a symlink followed —
    and a call naming one is refused in every mode, yolo and read-only included (before the mode, as
    `always_asks` is): the file tools' `path`, or a word of a shell command, `~` and `$VAR` expanded, a `cd`
    followed, a glob by its literal head. A sweep over a parent — Grep, glob, list_dir — leaves what a kept
    path holds out of its answer; an MCP server's `path` is its own to judge. The list ships empty (2026-12-10:
    of 4,650 recorded reads none named a key file) — this is the rule switched on."""
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "id_rsa").write_text("KEY MATERIAL\n")
    (tmp_path / "notes.txt").write_text("KEY MATERIAL too\n")
    (tmp_path / "link").symlink_to(keys / "id_rsa")
    ctx = ToolContext(root=tmp_path)
    for mode in ("ask", "auto", "yolo", "read-only", "plan"):
        kept = policy(mode=mode, deny_paths=[str(keys), "~/*.pem"])
        for named in (str(keys / "id_rsa"), "keys/id_rsa", "link", str(keys)):
            denied = kept.decide(call("Read", path=named), read, ctx)
            assert isinstance(denied, Deny) and "denied by rule (path)" in denied.reason, (mode, named)
        assert isinstance(kept.decide(call("Write", path="keys/new", content="x"), write, ctx), Deny)
        assert isinstance(kept.decide(call("Read", path=str(Path.home() / "cert.pem")), read, ctx), Deny)  # a pattern of the list
        assert not isinstance(kept.decide(call("Read", path="notes.txt"), read, ctx), Deny)
        other = kept.decide(call("mcp__fs__read_file", path=str(keys / "id_rsa")), read, ctx)
        assert "(path)" not in getattr(other, "reason", "")

    monkeypatch.setenv("KEYS", str(keys))
    kept = policy(mode="yolo", deny_paths=[str(keys)])
    for command in (
        f"cat {keys / 'id_rsa'}",
        "cd keys && cat id_rsa",
        "cat keys/*",
        f"cat {tmp_path}/key*",  # a glob's head is a prefix of the kept path's own
        f"echo $(cat {keys / 'id_rsa'})",
        "cat $KEYS/id_rsa",
    ):
        denied = kept.decide(call("Bash", command=command), bash, ctx)
        assert isinstance(denied, Deny) and "(path)" in denied.reason, command
    for command in ("cat notes.txt", f"ls {tmp_path}", "cat keys-not/id_rsa"):
        assert not isinstance(kept.decide(call("Bash", command=command), bash, ctx), Deny), command

    ctx.deny_paths = tuple(kept.deny_paths)
    found = await Grep().run({"pattern": "KEY MATERIAL"}, ctx)
    assert "notes.txt:1:" in found.content and "keys/" not in found.content
    names = await Grep().run({"pattern": "KEY", "output_mode": "files_with_matches"}, ctx)
    assert names.content == "notes.txt"
    assert (await Glob().run({"pattern": "**/*"}, ctx)).content == "notes.txt"  # the symlink to the key too
    assert (await ListDir().run({}, ctx)).content == "notes.txt"


async def test_through_the_loop_a_kept_read_never_reaches_the_tool_and_the_transcript_says_why(tmp_path: Path) -> None:
    """The loop asks the policy first, as for any call: a kept path never reaches the tool, and the transcript
    carries the refusal as the call's result (a call the rules deny writes no `tool_result` record of its own)."""
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "id_rsa").write_text("KEY\n")
    loop = make_loop(
        FakeProvider([Call("Read", {"path": "keys/id_rsa"}), Say("done")]),
        tmp_path,
        tools=[read],
        permissions=policy(mode="yolo", deny_paths=[str(tmp_path / "keys")]),
    )
    await collect(loop, "go")
    results = [b for m in loop.messages for b in m.content if isinstance(b, ToolResultBlock)]
    assert results[0].is_error and "denied by rule (path)" in results[0].content
    assert "Permission denied: denied by rule (path)" in loop.session.path.read_text()


def test_a_trusted_project_may_keep_more_paths_and_never_fewer(tmp_path: Path) -> None:
    """A project's settings files add to the user's `deny_paths` — only in a trusted directory, and only ever to
    deny more; a relative pattern, the user's own included, is taken from the directory the runtime is built in."""
    (tmp_path / ".metro").mkdir()
    (tmp_path / ".metro" / "settings.json").write_text(json.dumps({"permissions": {"deny_paths": ["secrets/*", "~/keys"]}}))
    cfg = Config()
    assert build_permissions(cfg, tmp_path, trusted=False).deny_paths == []
    assert build_permissions(cfg, tmp_path, trusted=True).deny_paths == [
        f"{tmp_path.resolve()}/secrets/*",
        os.path.realpath(os.path.expanduser("~/keys")),
    ]
    cfg.permissions = {**cfg.permissions, "deny_paths": ["private"]}
    assert build_permissions(cfg, tmp_path, trusted=False).deny_paths == [f"{tmp_path.resolve()}/private"]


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


def test_a_plain_rm_or_mv_of_a_read_file_inside_the_allowed_paths_runs_unasked(tmp_path: Path) -> None:
    """Bash had no path rule, so every deletion of a scratch file went to the classifier — and was denied
    (2026-12-08). A plain `rm` / `mv` is a write like a `Write`: inside the allowed paths, an existing file
    one read this session, never a directory, a glob, a recursion or a compound with anything else — then
    it runs unasked; one step outside and the whole command asks; a deny rule still wins."""
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    (tmp_path / "notes").mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "notes" / "sub").mkdir()
    for name in ("notes/scratch.py", "notes/other.py", "outside/keep.py"):
        (tmp_path / name).write_text("x = 1\n")
    p = policy(allow_paths=[str(tmp_path / "notes") + "/*"])

    def decide(command: str, rules: PermissionPolicy = p) -> object:
        return rules.decide(call("Bash", command=command), bash, ctx)

    assert isinstance(decide("rm notes/scratch.py"), Ask)  # not read yet: the classifier's bucket, as before
    ctx.read_texts[(tmp_path / "notes" / "scratch.py").resolve()] = "x = 1\n"
    ctx.read_texts[(tmp_path / "notes" / "other.py").resolve()] = "x = 1\n"
    ctx.read_texts[(tmp_path / "outside" / "keep.py").resolve()] = "x = 1\n"
    assert isinstance(decide("rm notes/scratch.py"), Allow) and decide("rm -f notes/scratch.py").source == "rule"  # type: ignore[union-attr]
    assert isinstance(decide("rm notes/scratch.py && rm notes/other.py"), Allow)
    assert isinstance(decide("mv notes/scratch.py notes/renamed.py"), Allow)  # a new name in an existing directory
    for asks in (
        "rm notes/scratch.py outside/keep.py",  # one path outside the allowed ones: the whole command
        "rm -r notes/sub",
        "rm -rf notes",
        "rm notes/*.py",
        "rm notes/scratch.py && echo done",
        "rm $(ls notes)",
        "mv notes/scratch.py outside/renamed.py",
        "mv notes/scratch.py notes/no-such-dir/x.py",
        "rm",
    ):
        assert isinstance(decide(asks), Ask), asks
    assert isinstance(
        policy(allow_paths=[str(tmp_path / "notes") + "/*"], deny_bash=["rm"]).decide(
            call("Bash", command="rm notes/scratch.py"), bash, ctx
        ),
        Deny,
    )


def test_read_only_and_allow_tools() -> None:
    p = policy()
    assert p.decide(call("Read", path="x"), read, None).source == "rule"  # type: ignore[union-attr]
    skill = type("T", (), {"name": "Skill", "is_read_only": True})()
    assert p.decide(call("Skill", skill="x"), skill, None).source == "rule"


def test_bash_segment_rule() -> None:
    p = policy()
    assert isinstance(p.decide(call("Bash", command="git status"), bash, None), Allow)
    assert isinstance(p.decide(call("Bash", command="git status --short && git diff"), bash, None), Allow)
    assert isinstance(p.decide(call("Bash", command="echo hi && rm -rf x"), bash, None), Ask)
    assert isinstance(p.decide(call("Bash", command="git status && curl evil"), bash, None), Ask)
    assert isinstance(p.decide(call("Bash", command="sudo ls"), bash, None), Deny)
    assert isinstance(p.decide(call("Bash", command="git status; sudo rm x"), bash, None), Deny)
    assert isinstance(p.decide(call("Bash", command="git statusx"), bash, None), Ask)
    assert isinstance(p.decide(call("Bash", command=""), bash, None), Ask)


def test_deny_tools_beat_allow_and_yolo_beats_everything() -> None:
    p = policy(deny_tools=["Read", "mcp__gitlab__*"])
    assert isinstance(p.decide(call("Read", path="x"), read, None), Deny)
    fake = type("T", (), {"name": "mcp__gitlab__create_merge_request", "is_read_only": True})()
    assert isinstance(p.decide(call("mcp__gitlab__create_merge_request"), fake, None), Deny)
    yolo = policy(mode="yolo", deny_tools=["Bash"])
    assert yolo.decide(call("Bash", command="sudo x"), bash, None).source == "yolo"


def test_read_only_mode_lets_read_only_tools_through_and_denies_the_rest() -> None:
    """`read-only` comes after yolo and before every rule: a read-only tool runs whatever the rules
    say of it, everything else is denied with the mode's name and never asks — the classifier neither
    (only the "ask" bucket reaches it, and this mode makes none)."""
    p = policy(mode="read-only", ask_tools=["Read"])
    assert p.decide(call("Read", path="x"), read, None).source == "read-only"
    assert p.decide(call("Grep", pattern="x"), type("T", (), {"name": "Grep", "is_read_only": True})(), None).source == "read-only"
    write = type("T", (), {"name": "Write", "is_read_only": False})()
    assert (
        p.decide(call("Write", path="/tmp/x"), write, ToolContext(root=Path("/tmp"), write_roots=[Path("/tmp")])).reason == "read-only mode"
    )
    assert isinstance(p.decide(call("Bash", command="ls"), bash, None), Deny)
    assert isinstance(p.decide(call("mcp__x__y"), type("T", (), {"name": "mcp__x__y", "is_read_only": False})(), None), Deny)


def test_session_grants(tmp_path: Path) -> None:
    """`a` on a bash command grants it exactly and its first plain word as a session prefix: a
    later simple command whose every segment is covered — the prefix, the configured prefixes —
    runs unasked; a compound with anything else, or a construct a prefix cannot reason about,
    still asks. Any other tool is granted by name."""
    p = policy()
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    c = call("Bash", command="python3 -m pytest -q")
    assert isinstance(p.decide(c, bash, ctx), Ask)
    assert p.always_hint(c) == "python3"  # what the question says `a` grants
    p.grant(c)
    assert p.decide(call("Bash", command="python3 -m pytest -q"), bash, ctx).source == "session"
    assert p.decide(call("Bash", command="python3 -m pytest -q -x"), bash, ctx).source == "session"  # the prefix
    assert p.decide(call("Bash", command="python3 a.py && ls"), bash, ctx).source == "session"  # `ls` is a configured prefix
    assert isinstance(p.decide(call("Bash", command="python3 -m pytest -q -x && curl x"), bash, ctx), Ask)  # `curl` uncovered
    assert isinstance(p.decide(call("Bash", command="python3 script.py > out"), bash, ctx), Ask)  # redirection: never by a prefix
    assert p.decide(c, bash, ctx).source == "session"  # the exact one still is, constructs or not
    w = call("Write", path="x.txt", content="1")
    assert isinstance(p.decide(w, write, ctx), Ask)
    assert p.always_hint(w) == ""  # a tool is granted by name: nothing to spell out
    p.grant(w)
    assert p.decide(call("Write", path="y.txt", content="1"), write, ctx).source == "session"


def test_always_prefix_and_the_question_s_wording() -> None:
    """The prefix is the first word of the first segment that is a plain command — two for a
    wrapper whose subcommand is the decision; a directory change, a shell keyword or a
    `VAR=$(…)` line has nothing to grant. The `a` key spells it out when there is one."""
    assert always_prefix("rm tests/x.py && git status") == "rm"
    assert always_prefix("cd ~/.metro/sessions && rm -v old.jsonl") == "rm"
    assert always_prefix("git push --force-with-lease") == "git push"
    assert always_prefix("uv add requests") == "uv add"
    assert always_prefix("uv run pytest -q") == "uv run"
    assert always_prefix("FOO=1 ls -la") == "ls"
    assert always_prefix("cd /tmp && for f in *.jsonl; do echo $f; done") == ""  # keywords all the way
    assert always_prefix("cd /tmp") == ""
    p = policy()
    rm = call("Bash", command="rm tests/x.py && git status")
    assert always_choice(p, rm) == "[a]lways rm… this session"
    assert always_choice(p, call("Write", path="x", content="1")) == "[a]lways this session"
    assert always_choice(None, rm) == "[a]lways this session"


def test_allow_paths_for_memory_dir(tmp_path: Path) -> None:
    p = policy()
    mem = tmp_path / "home" / "memory"
    mem.mkdir(parents=True)
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path, mem])
    p.allow_paths = [str(mem) + "/*"]
    w = call("Write", path=str(mem / "note.md"), content="x")
    assert p.decide(w, write, ctx).source == "rule"
    assert isinstance(p.decide(call("Write", path="local.md", content="x"), write, ctx), Ask)


def test_a_projects_memory_and_scratch_under_dot_metro_never_ask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The user, 2026-12-11: ".metro dir inside project should be used for all notes, scratch scripts & memos
    regarding particular project". Per session (`build_permissions`) the project's `.metro/memory` and
    `.metro/scratch` join `allow_paths` — a write there never asks, as the old memory under the home never
    did — and `.metro/scratch` joins `scratch_paths`: an `rm`/`mv` whole inside it never asks. The rest of
    `.metro/` (a project's settings, its trust-shaped files) is not opened. The global memory's pattern is
    the config's own."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    (work / ".metro").mkdir()
    p = build_permissions(Config(), work)
    rules = list(p.allow_paths)
    assert f"{work / '.metro' / 'memory'}/*" in rules and f"{work / '.metro' / 'scratch'}/*" in rules
    assert f"{tmp_path / 'home' / 'memory'}/*" in rules  # the global memory: `default_permissions`'s
    assert f"{work / '.metro'}/*" not in rules and p.scratch_paths[-1] == str(work / ".metro" / "scratch")
    ctx = ToolContext(root=work, write_roots=[work])
    for name, tool in (("memory", "Write"), ("scratch", "Write")):
        target = work / ".metro" / name / "x.md"
        assert p.decide(call(tool, path=str(target), content="x"), write, ctx).source == "rule"
    assert isinstance(p.decide(call("Write", path=str(work / ".metro" / "settings.json"), content="{}"), write, ctx), Ask)
    rm = call("Bash", command=f"rm -rf {work / '.metro' / 'scratch'}/*")
    assert p.decide(rm, bash, ctx).source == "rule"  # scratch is unasked ground


def test_allow_paths_patterns_resolve_their_prefix(tmp_path: Path) -> None:
    """A pattern is matched against resolved targets, so its literal prefix is resolved too: a
    symlinked directory's pattern matches the files under the real path (macOS's /tmp is
    /private/tmp). A relative pattern is left as it is."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    p = PermissionPolicy(allow_paths=[f"{link}/*/x", "rel/*", "/tmp/no-glob"])
    assert p.allow_paths == [f"{real.resolve()}/*/x", "rel/*", str(Path("/tmp").resolve() / "no-glob")]


def test_an_rm_or_mv_whole_inside_a_scratch_tree_runs_unasked(tmp_path: Path) -> None:
    """A scratch tree (`scratch_paths`; metro's own `notes/scratch` by default) is thrown-away ground: an
    `rm -rf` of a directory in it, a glob, a `mv` — unasked, in auto mode too, a static allow the classifier
    never sees (2026-12-08: auto mode had refused the `rm` of a scratch script as destructive, session after
    session; the user: "add explicit permission to modify notes/scratch w/o user permission"). Every path is
    resolved first: `..`, a symlink leading out, one path outside, an option that is not rm's own, a `$VAR`,
    a brace or a quote asks; plan mode and a deny rule still win."""
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    scratch = tmp_path / "notes" / "scratch"
    (scratch / "out").mkdir(parents=True)
    (scratch / "out" / "a.txt").write_text("x")
    (scratch / "probe.py").write_text("x = 1\n")
    (tmp_path / "notes" / "keep.py").write_text("x = 1\n")
    (scratch / "elsewhere").symlink_to(tmp_path / "notes", target_is_directory=True)
    p = policy(scratch_paths=[str(scratch)])

    def decide(command: str, rules: PermissionPolicy = p) -> object:
        return rules.decide(call("Bash", command=command), bash, ctx)

    for runs in (
        "rm notes/scratch/probe.py",  # not read this session: the plain-write rule would ask
        "rm -rf notes/scratch/out",
        "rm -r notes/scratch/out/",
        "rm -Rf notes/scratch",
        "rm -f notes/scratch/*.py",
        "rm -rf notes/scratch/out && rm notes/scratch/probe.py",
        "rm -rf -- notes/scratch/out",
        f"rm -rf {scratch / 'out'}",
        "mv notes/scratch/probe.py notes/scratch/renamed.py",
    ):
        verdict = decide(runs)
        assert isinstance(verdict, Allow) and verdict.source == "rule", runs
    for asks in (
        "rm -rf notes/scratch/../keep.py",
        "rm -rf notes/scratch/out/../../keep.py",
        "rm -rf notes/scratch/elsewhere",  # a symlink: read as the tree it leads to, outside
        "rm -rf notes/scratch/elsewhere/keep.py",
        "rm -rf notes/keep.py",
        "rm -rf notes/scratch/probe.py notes/keep.py",
        "rm -rf notes/scratch/$X",
        "rm -rf notes/scratch/{out,probe.py}",
        'rm -rf "notes/scratch/out"',
        "rm -d notes/scratch/out",  # an option that is neither rm's recursion nor mv's own
        "rm -rf notes/scratch/out; echo gone",
        "rm -rf notes/scratch/out | cat",
        "rm -rf notes/scratch/out > /dev/null",
        "mv notes/keep.py notes/scratch/",
        "rm -rf /tmp",
    ):
        assert isinstance(decide(asks), Ask), asks
    strict = PermissionPolicy(mode="plan", scratch_paths=[str(scratch)])
    assert isinstance(strict.decide(call("Bash", command="rm -rf notes/scratch/out"), bash, ctx), Deny)
    denied = PermissionPolicy(deny_bash=["rm -rf"], scratch_paths=[str(scratch)])
    assert isinstance(denied.decide(call("Bash", command="rm -rf notes/scratch/out"), bash, ctx), Deny)

    class NeverAsked:
        model = "a spy"

        async def classify(self, *args: object, **kwargs: object) -> object:
            raise AssertionError("the classifier was asked about a command whole inside a scratch tree")

    auto = PermissionPolicy(mode="auto", scratch_paths=[str(scratch)])
    auto.auto = NeverAsked()  # type: ignore[assignment]
    inside = asyncio.run(auto.decide_async(call("Bash", command="rm -rf notes/scratch"), bash, ctx))
    assert isinstance(inside, Allow) and inside.source == "rule"


def test_tmp_is_a_write_root_and_never_asks(tmp_path: Path) -> None:
    """`/tmp` is scratch space: a write root by default and in `allow_paths`, so a scratch file
    never asks — given as /tmp/… or as the resolved path (macOS: /private/tmp). Everything
    outside the roots is still refused, a write inside the cwd still asks."""
    from metro.app import build_context
    from metro.config import SCRATCH, Config

    ctx = build_context(Config(), tmp_path)
    scratch = SCRATCH / "metro-scratch.py"
    target, err = ctx.resolve_write(str(scratch))
    assert target is not None and err is None and target == scratch.resolve()
    assert ctx.resolve_write("/etc/passwd")[0] is None
    p = policy()
    assert p.decide(call("Write", path=str(scratch), content="x"), write, ctx).source == "rule"
    assert p.decide(call("Write", path=str(target), content="x"), write, ctx).source == "rule"
    assert isinstance(p.decide(call("Write", path="local.md", content="x"), write, ctx), Ask)


def test_metro_config_and_sources_never_ask(tmp_path: Path) -> None:
    """metro's own config under its home and its own sources under the checkout are write roots and
    in `allow_paths`: a session changes them from any directory without the ask — a static allow
    the auto-mode classifier never sees. The sessions, the history and the logs under the same home
    are not roots at all (the transcript is the audit log); `.git/` in the checkout is a root (the
    whole checkout is) but asks. `CLAUDE.md` is another tool's file: under metro's home or in the
    checkout, a write to it asks (2026-12-05, the user: metro does not concern itself with it)."""
    from metro.app import build_context, build_permissions
    from metro.config import Config
    from metro.prompts import own_checkout

    ctx = build_context(Config(), tmp_path / "work")  # a cwd outside the home (METRO_DIR sits under tmp_path here)
    p = build_permissions(Config(), tmp_path / "work")
    home = Path(os.environ["METRO_DIR"])
    for rel in ("settings.json", "mcp.json", "METRO.md", "skills/review/SKILL.md", "hooks/x.sh", "plugins/cache/a/b.md"):
        assert p.decide(call("Write", path=str(home / rel), content="x"), write, ctx).source == "rule"
        assert ctx.resolve_write(str(home / rel))[0] == (home / rel).resolve()
    assert isinstance(p.decide(call("Write", path=str(home / "CLAUDE.md"), content="x"), write, ctx), Ask)
    for rel in ("sessions/abc.jsonl", "history", "logs/mcp-x.log", "settings.json.bak"):
        target, err = ctx.resolve_write(str(home / rel))
        assert target is None and "escapes" in err  # not a root: the tool refuses it outright
        assert isinstance(p.decide(call("Write", path=str(home / rel), content="x"), write, ctx), Ask)
    own = own_checkout()
    assert own is not None
    assert p.decide(call("Write", path=str(own / "src/metro/config.py"), content="x"), write, ctx).source == "rule"
    from_own = build_context(Config(), own)  # metro run from its own checkout: relative paths land there
    assert p.decide(call("Write", path="src/metro/config.py", content="x"), write, from_own).source == "rule"
    for rel in (".git/config", ".venv/bin/python", "uv.lock", "dist/metro", "CLAUDE.md"):
        assert isinstance(p.decide(call("Write", path=str(own / rel), content="x"), write, ctx), Ask)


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
    d = policy().decide(call("Bash", command="rm  -rf  build"), bash, None)
    assert isinstance(d, Ask) and d.preview == "rm -rf build"


def test_describe_roundtrip() -> None:
    p = policy()
    p.grant(call("Bash", command="ls"))
    assert p.describe()["session_grants"] == ["ls"] and p.describe()["session_allow_bash"] == ["ls"]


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
        assert isinstance(p.decide(call("Bash", command=cmd), bash, None), Ask), cmd
    # the inside of a substitution is checked against deny prefixes
    assert isinstance(p.decide(call("Bash", command='git status "$(sudo ls)"'), bash, None), Deny)
    # single quotes really do suppress expansion, and plain chains still pass
    assert p.decide(call("Bash", command="git status '$(x)' && ls"), bash, None).source == "rule"
    assert p.decide(call("Bash", command='FOO="a b" git status --short; ls -la'), bash, None).source == "rule"


def test_quoted_separators_are_not_separators() -> None:
    p = policy()
    # a `;` inside quotes is text, so this is not a deny (it used to be a false deny)
    assert isinstance(p.decide(call("Bash", command='git commit -m "fix; sudo typo"'), bash, None), Ask)
    assert segments('echo "a && b"') == ['echo "a && b"']
    assert segments("echo 'a | b'") == ["echo 'a | b'"]
    assert complexities('echo "a && b"') == []
    assert complexities("git status \\& ls") == []


def test_find_is_not_in_the_default_allow_list() -> None:
    assert "find" not in DEFAULT_PERMISSIONS["allow_bash"]


def test_docker_s_read_only_queries_are_allowed_and_the_rest_of_docker_asks(tmp_path: Path) -> None:
    """The user, 2026-12-05: "add docker compose calls to allowed". `docker compose` was allowed since
    12-04 — what asked was the `> log` redirection on the call (by design: a prefix never covers one) and
    the read-only queries beside it (`docker ps`, `logs`, `images`, `inspect`), which a rebuild session
    runs several times. Those four are allowed now; everything else docker does — a container run,
    removed, `exec`'d into, a query that writes a file — still asks. The one `docker compose` prefix
    covers all of compose's subcommands, `down` included (the user's grant for the daemon's rebuild;
    narrowing it is theirs to ask for)."""
    p = policy()
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    for cmd in (
        "docker ps --filter name=metro-telegram --format '{{.Names}}\t{{.Status}}'",
        "docker logs --tail 3 metro-telegram",
        "docker images metro-telegram --format '{{.Repository}}:{{.Tag}}'",
        "docker inspect competent_galois --format '{{.Config.Image}}'",
        "docker compose -f docker/telegram/compose.yaml up -d --build",
        "docker compose -f docker/telegram/compose.yaml down",  # the prefix's whole breadth
    ):
        assert isinstance(p.decide(call("Bash", command=cmd), bash, ctx), Allow), cmd
    for cmd in (
        "docker compose -f docker/telegram/compose.yaml up -d --build > notes/scratch/build.log 2>&1",  # a redirection
        "docker run --rm -v /:/host alpine sh",
        "docker rm -f metro-telegram",
        "docker exec metro-telegram sh -c 'cat /run/secrets'",
        "docker inspect; rm -rf /",
    ):
        decision = p.decide(call("Bash", command=cmd), bash, ctx)
        assert not isinstance(decision, Allow), cmd


def test_the_upstream_asks_in_every_mode_but_read_only_and_under_any_grant() -> None:
    """`Git`'s `fetch`, `pull` and `push` are the user's call every time (their rules, METRO.md 2026-12-06
    and 2026-12-09): an `a` (always, this session) on a `fetch` grants the tool by name and still leaves
    the three asking — in yolo too. `read-only` denies without prompting, as it does everything; an
    explicit `allow_tools` entry is the user's own writing and stands ("tools.always_asks")."""
    git = Git()
    grant = PermissionPolicy()
    grant.grant(call("Git", operation="fetch"))  # an `a` on a `fetch`: the tool by name, as live
    for op in ("fetch", "pull", "push"):
        asked = call("Git", operation=op)
        assert isinstance(grant.decide(asked, git, None), Ask), op
        assert isinstance(PermissionPolicy(mode="yolo").decide(asked, git, None), Ask), op
        assert isinstance(PermissionPolicy(mode="read-only").decide(asked, git, None), Deny), op
        assert isinstance(PermissionPolicy(allow_tools=["Git"]).decide(asked, git, None), Allow), op
    assert isinstance(
        PermissionPolicy(mode="yolo").decide(call("Git", operation="status"), git, None), Allow
    )  # yolo still yolo for the rest


def test_leaving_the_sandbox_asks_in_every_mode_but_read_only_and_under_any_grant() -> None:
    """`!host command` and `host: true` run on the host — the home directory, the credentials, the daemon
    in reach — and asked nobody: the classifier saw the line alone, under any `a` grant (2026-12-09, the
    user: "Why is !host necessary?" — then "go with 1"). As `Git`'s `push`: the user's call every time."""
    bash = Bash()
    on_host = call("Bash", command="!host docker logs metro-telegram")
    grant = PermissionPolicy()
    grant.grant(call("Bash", command="ls"))  # an `a` on a Bash command grants its prefix (`always_prefix`), as live
    assert isinstance(grant.decide(call("Bash", command="ls"), bash, None), Allow)  # the grant covers the rest
    assert isinstance(grant.decide(on_host, bash, None), Ask)
    assert isinstance(grant.decide(call("Bash", command="ls", host=True), bash, None), Ask)
    assert isinstance(PermissionPolicy(mode="yolo").decide(on_host, bash, None), Ask)
    assert isinstance(PermissionPolicy(mode="read-only").decide(on_host, bash, None), Deny)
    # no grant covers leaving the sandbox: not an `a` (its prefix is the host command's, and a `!host`
    # line is no plain command for the prefix rules), not `allow_bash`, not even `allow_tools` — `Bash`'s
    # decisions are its command's, and a grant that named the tool would name every command in it
    assert isinstance(PermissionPolicy(allow_bash=["docker"]).decide(on_host, bash, None), Ask)
    assert isinstance(PermissionPolicy(allow_tools=["Bash"]).decide(on_host, bash, None), Ask)
    assert isinstance(
        PermissionPolicy(mode="yolo").decide(call("Bash", command="echo !host is a word here"), bash, None), Allow
    )  # a leading prefix only


async def test_the_upstream_is_never_the_classifier_s_but_asks(tmp_path: Path) -> None:
    """`Git`'s `fetch`, `pull` and `push` are the user's call, every time: in auto mode the static rule's
    question goes to the user as it is — the classifier is never asked, so it can neither allow nor deny
    it (2026-12-08: it denied a push the user had just requested, with a reason worded as the question;
    the user: "git push never denied, but asks"). A force-push is the same question. The local changes
    are not classified either: they run unasked (`Allow("local")`, the user, 2026-12-09)."""
    git = Git()
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])  # the classifier's prompt names the root
    upstream = (
        call("Git", operation="push"),
        call("Git", operation="push", force_with_lease=True),
        call("Git", operation="fetch"),
        call("Git", operation="pull"),
    )
    provider = _DenyingClassifier()
    p = PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS)
    p.auto = AutoModeClassifier(provider, "c")
    for asked in upstream:
        verdict = await p.decide_async(asked, git, ctx, "commit, push, tag v0.1.0, push it")
        assert isinstance(verdict, Ask) and verdict.reason == "" and verdict.raw == "", asked.input
    for local in ("add", "checkout", "stash", "commit"):
        d = await p.decide_async(call("Git", operation=local, **({"message": "m"} if local == "commit" else {})), git, ctx, "commit")
        assert isinstance(d, Allow) and d.source == "local", local
    assert provider.requests == []  # nothing of `Git` is the classifier's any more


async def test_a_shell_git_push_is_still_the_classifier_s(tmp_path: Path) -> None:
    """The rule is the tool's: a `git push` typed as a shell command still reaches the classifier — the
    model should use the tool, whose question is the designed one."""
    provider = _DenyingClassifier()
    p = PermissionPolicy(mode="auto", allow_bash=[])
    p.auto = AutoModeClassifier(provider, "c")
    d = await p.decide_async(call("Bash", command="git push origin main"), bash, ToolContext(root=tmp_path))
    assert isinstance(d, Deny) and len(provider.requests) == 1


async def test_an_always_asks_question_offers_no_always(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`a` on a question whose call asks whatever the grants say granted nothing that covered the next one
    (`!host`, a push: the next one asks again, whatever was granted). The request says so
    (`PermissionRequest.always`, read off the tool by the loop), and a one-shot's prompt offers the key only
    where a grant holds (2026-12-10)."""
    from conftest import Call, FakeProvider, FakeTool, Policy, Say, collect, make_loop

    from metro.render import make_terminal_ask
    from metro.types import PermissionRequest

    # the loop: a call that always asks carries `always=False`; any other ask carries True
    yolo = make_loop(
        FakeProvider([Call("Bash", {"command": "!host ls"}), Say("done")]),
        tmp_path,
        tools=[Bash()],
        permissions=PermissionPolicy(mode="yolo"),
    )
    events = await collect(yolo, "go", answer=False)

    class _Asks(Policy):
        def decide(self, call, tool, ctx):
            return Ask("preview")

    plain = make_loop(
        FakeProvider([Call("t", {"text": "x"}), Say("ok")]),
        tmp_path,
        tools=[FakeTool("t")],
        permissions=_Asks(),
    )
    events += await collect(plain, "go", answer=False)
    assert [e.always for e in events if isinstance(e, PermissionRequest)] == [False, True]

    # a one-shot's prompt
    p = policy()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    said: list[str] = []

    def typed(choices: str) -> str:
        said.append(choices)
        return "a"

    ask = make_terminal_ask(p, input_fn=typed)
    running = asyncio.get_running_loop()
    host = PermissionRequest(call("Bash", command="!host ls"), "!host ls", running.create_future(), always=False)
    assert await ask(host) is False  # an `a` typed anyway: no grant, and not an allow
    rm = PermissionRequest(call("Bash", command="rm x.py"), "rm x.py", running.create_future())
    assert await ask(rm) is True and p.session_allow_bash == ["rm"]
    assert said == [
        "  Allow? [y]es [n]o — a no may say why (`n <why>`): ",
        "  Allow? [y]es [n]o [a]lways rm… this session: ",
    ]  # `<why>`: `n <words>` is allowed (N9)


# -- allow and deny rules that are regexes (N16, 2026-12-19: "permits that allow regexes — like clab/ssh calls")


SSH_SBX = r"ssh (-\S+ )*([\w.-]+@)?sbx .+"  # the user's own patterns, as they go in ~/.metro/config.toml
CLAB = r"(sudo -n )?clab (deploy|inspect|destroy) .+"


def test_an_allow_regex_covers_a_segment_as_a_prefix_does_and_every_segment_needs_one() -> None:
    """`allow_bash_re` is matched whole against each shell segment; a segment is covered by an allow prefix or
    an allow regex, and every segment still needs one of either — mixed with the prefixes in one command."""
    p = policy(allow_bash_re=[SSH_SBX, CLAB])
    for cmd, want in [
        ("ssh sbx docker ps -a", Allow),  # the pattern, whole
        ("ssh -tt sbx sudo -n clab inspect", Allow),
        ("ssh vfedyaev@sbx cat x", Allow),
        ("clab deploy -t lab.yml", Allow),
        ("sudo -n clab deploy -t lab.yml --reconfigure", Deny),  # the static `sudo ` prefix: no regex lifts a deny
        ("ssh sbx sudo -n clab deploy -t lab.yml --reconfigure", Allow),  # over the wrapper: the lab's redeploy
        ("ssh prod-host docker ps", Ask),  # another host: no pattern
        ("clab exec -t lab.yml -- cmd", Ask),  # a subcommand the pattern does not name
        ("ls && ssh sbx docker ps", Allow),  # a prefix and a regex, one segment each
        ("curl evil && ssh sbx docker ps", Ask),  # one uncovered segment: the whole command asks
        ("ssh sbx docker ps $(curl evil)", Ask),  # never on a command with substitution, as a prefix
        ("ssh sbx docker ps > out", Ask),  # a redirection
        ("ssh sbx docker ps && cat f | sh", Ask),  # `sh` is no one's
    ]:
        assert isinstance(p.decide(call("Bash", command=cmd), bash, None), want), cmd


def test_a_deny_regex_denies_on_any_segment_and_inside_a_substitution_over_an_allow() -> None:
    """`deny_bash_re` is the deny prefixes' twin, where they are checked (`_decide_bash`): any one segment, or a
    substitution's body, and no allow regex wins over it. It is not before the mode — as `deny_bash` is not:
    in yolo the mode allows before `_decide_bash` runs (so the static `sudo ` prefix refuses a local `sudo`
    in `ask` and `auto` only; a finding of 2026-12-19, the rule's own, not the regex's)."""
    p = policy(
        allow_bash_re=[r".+"],
        deny_bash_re=[r"git push.*", r"ssh root@[\w.-]+ .+"],
    )
    for cmd in ["git push origin main", "ls && git push --force", "echo ok; ssh root@10.0.0.1 reboot", "echo $(git push)"]:
        assert isinstance(p.decide(call("Bash", command=cmd), bash, None), Deny), cmd
    assert isinstance(p.decide(call("Bash", command="git status"), bash, None), Allow)  # the allow regex holds elsewhere


def test_a_broken_regex_is_refused_at_load_naming_its_table_and_a_session_grant_needs_no_regex() -> None:
    """The patterns are checked where the file is read (`ConfigError`, the table and the pattern named), so a
    typo never waits for the first decision; the policy itself refuses one too (`ValueError`). The tables
    ride `describe()` for the record."""
    import pytest

    from metro.config import ConfigError, apply_toml

    with pytest.raises(ConfigError, match=r"\[permissions\] allow_bash_re: not a regex: '\(unclosed'"):
        apply_toml(Config(), {"permissions": {"allow_bash_re": ["(unclosed"]}})
    with pytest.raises(ValueError, match=r"deny_bash_re.*not a regex"):
        policy(deny_bash_re=["[a-"])
    p = policy(allow_bash_re=[SSH_SBX], deny_bash_re=[r"halt"])
    assert p.describe()["allow_bash_re"] == [SSH_SBX] and p.describe()["deny_bash_re"] == ["halt"]
    assert "allow_bash_re" in DEFAULT_PERMISSIONS and DEFAULT_PERMISSIONS["allow_bash_re"] == []  # ships empty


async def test_the_one_shot_s_n_takes_the_reason_after_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """N9 (2026-12-19): `n <words>` on a terminal denies with the words on the request; `n` alone is the bare no;
    `y` and `a` are as ever (the match is case-insensitive, the words keep their case)."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    from metro.render import make_terminal_ask
    from metro.types import PermissionRequest

    running = asyncio.get_running_loop()
    said: list[str] = []

    def typed(choices: str) -> str:
        said.append(choices)
        return "n Not this file — the fix belongs in src/"

    ask = make_terminal_ask(None, input_fn=typed)
    req = PermissionRequest(call("Bash", command="rm x.py"), "rm x.py", running.create_future())
    assert await ask(req) is False and req.denied_why == "Not this file — the fix belongs in src/"
    assert said == ["  Allow? [y]es [n]o — a no may say why (`n <why>`): "]
    bare = PermissionRequest(call("Bash", command="rm x.py"), "rm x.py", running.create_future())
    assert await make_terminal_ask(None, input_fn=lambda c: "N")(bare) is False and bare.denied_why == ""
