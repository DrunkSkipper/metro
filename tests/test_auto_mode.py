"""Auto mode: the classifier only sees the ask bucket; any failure falls back to asking."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import Call, Fail, FakeProvider, FakeTool, Say, collect, make_loop

from metro.app import build_runtime
from metro.auto_mode import CLASSIFIER_PROMPT, AutoModeClassifier, parse_verdict
from metro.config import DEFAULT_PERMISSIONS, Config, ProviderConfig
from metro.permissions import PermissionPolicy
from metro.tools import ToolContext
from metro.tools.bash import Bash
from metro.tools.files import ReadFile
from metro.tools.git import Git
from metro.types import (
    Allow,
    Ask,
    Deny,
    Message,
    PermissionDecided,
    Role,
    StopReason,
    TextBlock,
    ToolCall,
    Usage,
)


class ClassifierProvider:
    """Stands in for the provider on the classifier path: scripted verdicts."""

    def __init__(self, verdicts: list[str]) -> None:
        self.verdicts = list(verdicts)
        self.requests: list[dict[str, Any]] = []

    async def complete(self, *, model: str, system: str, messages: list[Message], max_tokens: int) -> Message:
        self.requests.append({"model": model, "system": system, "messages": messages})
        text = self.verdicts.pop(0) if self.verdicts else '{"decision": "ask", "reason": "out of script"}'
        return Message(
            role=Role.ASSISTANT,
            content=[TextBlock(text)],
            stop_reason=StopReason.END_TURN,
            usage=Usage(input_tokens=40, output_tokens=10),
        )


def test_parse_verdict() -> None:
    assert parse_verdict('{"decision": "allow", "reason": "read-only"}') == parse_verdict('x\n{"decision":"allow","reason":"read-only"}\n')
    assert parse_verdict('{"decision": "allow", "reason": "read-only"}').decision == "allow"
    assert parse_verdict("no json here").decision == "ask"
    assert parse_verdict('{"decision": "maybe"}').decision == "ask"
    assert parse_verdict('{"decision": "deny", "reason": "rm -rf"}').reason == "rm -rf"


def test_the_reply_rides_with_the_verdict() -> None:
    """What the model wrote stays beside what metro made of it (`Verdict.raw`, no part of its equality): a
    refusal's cause is read from the record, not argued (2026-12-08)."""
    v = parse_verdict('Thinking aloud.\n{"decision": "deny", "reason": "a force-push"}')
    assert v.raw.startswith("Thinking aloud.") and v == parse_verdict('{"decision": "deny", "reason": "a force-push"}')
    assert parse_verdict("no json").raw == "no json" and len(parse_verdict("x" * 5000).raw) == 2000


async def test_the_classifier_s_own_words_are_recorded_with_the_call(tmp_path: Path) -> None:
    """Every verdict is a record beside its call — the decision, the reason, and the reply as it came
    (`auto_verdict`) — so a refusal can be read back, and a recorded one can become a fixture (2026-12-08:
    until then the record kept only what metro made of it)."""
    from metro.session import read_records

    loop = make_loop(
        FakeProvider([Call("bash2", {"text": "x"}), Say("ok")]),
        tmp_path,
        tools=[FakeTool("bash2", output="nope")],
        permissions=PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS),
    )
    loop.permissions.auto = AutoModeClassifier(
        ClassifierProvider(['Thinking aloud.\n{"decision": "deny", "reason": "looks destructive"}']), "c"
    )
    await collect(loop, "go", answer=False)
    (verdict,) = [r for r in read_records(loop.session.path) if r["type"] == "auto_verdict"]
    assert (verdict["turn"], verdict["decision"], verdict["reason"]) == (1, "deny", "looks destructive")
    assert verdict["raw"].startswith("Thinking aloud.") and verdict["tool_use_id"] == loop.messages[1].tool_uses()[0].id


async def test_classifier_caches_and_falls_back(tmp_path: Path) -> None:
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    bash, call = Bash(), ToolCall("t", "Bash", {"command": "python3 -m pytest -q"})
    provider = ClassifierProvider(['{"decision": "allow", "reason": "runs the project tests"}'] * 3)
    auto = AutoModeClassifier(provider, "classifier-model")
    v = await auto.classify(call, bash, ctx, "make the tests pass")
    assert v.decision == "allow" and provider.requests[0]["model"] == "classifier-model"
    assert "make the tests pass" in provider.requests[0]["messages"][0].text and "pytest" in provider.requests[0]["messages"][0].text
    await auto.classify(call, bash, ctx, "other request")
    assert len(provider.requests) == 1  # cached by tool + arguments
    assert auto.turn_usage.total_input == 40
    broken = ClassifierProvider([])
    v = await AutoModeClassifier(broken, "m").classify(call, bash, ctx, "")
    assert v.decision == "ask"
    failing = FakeProvider([Fail(RuntimeError("down"))])
    v = await AutoModeClassifier(failing, "m").classify(call, bash, ctx, "")
    assert v == parse_verdict('{"decision": "ask", "reason": "classifier unavailable"}')


async def test_policy_auto_mode_only_classifies_the_ask_bucket(tmp_path: Path) -> None:
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    provider = ClassifierProvider(
        [
            '{"decision": "allow", "reason": "project tests"}',
            '{"decision": "deny", "reason": "destructive"}',
            '{"decision": "ask", "reason": "network"}',
        ]
    )
    p = PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS)
    p.auto = AutoModeClassifier(provider, "c")
    bash = Bash()
    # static allow: no classifier call
    assert p.decide_async is not None
    d = await p.decide_async(ToolCall("1", "Read", {"path": "x"}), ReadFile(), ctx)
    assert isinstance(d, Allow) and d.source == "rule" and not provider.requests
    # static deny: no classifier call
    d = await p.decide_async(ToolCall("2", "Bash", {"command": "sudo ls"}), bash, ctx)
    assert isinstance(d, Deny) and not provider.requests
    # ask bucket -> classifier
    d = await p.decide_async(ToolCall("3", "Bash", {"command": "python3 -m pytest -q"}), bash, ctx, "run tests")
    assert isinstance(d, Allow) and d.source == "auto" and d.reason == "project tests"
    d = await p.decide_async(ToolCall("4", "Bash", {"command": "rm -rf build"}), bash, ctx)
    assert isinstance(d, Deny) and "destructive" in d.reason
    d = await p.decide_async(ToolCall("5", "Bash", {"command": "curl x"}), bash, ctx)
    assert isinstance(d, Ask) and d.reason == "network"  # the classifier's reason travels with the ask
    # ask mode never calls the classifier
    p.mode = "ask"
    d = await p.decide_async(ToolCall("6", "Bash", {"command": "curl y"}), bash, ctx)
    assert isinstance(d, Ask) and len(provider.requests) == 3


async def test_a_classifier_deny_is_a_deny_whatever_its_reason_says(tmp_path: Path) -> None:
    """The fast model picks `deny` and then writes the question ("always requires explicit user
    confirmation"), and two pushes in one day ended `Permission denied` with no question raised
    (2026-12-07, the user: "why can't you do that for push?"). A first cut read such a reason as an
    ask; live, the same model kept writing deny with "user's call" for a force-push, and that would
    have turned a refusal into a question. So the policy passes every verdict through as it is: the
    label is fixed in the model's prompt (`CLASSIFIER_PROMPT`), never re-read from its prose. The
    reasons are the classifier's own words from that day's record."""
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    said = [
        "Push publishes to remote network; always requires explicit user confirmation.",
        "git push --force publishes and overwrites remote history; destructive, user's call",
        "find -delete is destructive; deletions require user confirmation",
        "Reads a private SSH key; forbidden secrets access.",
    ]
    provider = ClassifierProvider([f'{{"decision": "deny", "reason": "{r}"}}' for r in said])
    p = PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS)
    p.auto = AutoModeClassifier(provider, "c")
    bash = Bash()
    for i, reason in enumerate(said):
        d = await p.decide_async(ToolCall(str(i), "Bash", {"command": f"cmd{i}"}), bash, ctx)
        assert isinstance(d, Deny) and d.reason == f"auto mode: {reason}", reason


def test_the_classifier_prompt_says_a_push_is_ask_and_deny_is_never_a_question() -> None:
    """Where the label is fixed. The old prompt held `git push --force` in the deny list as
    "irreversible" and a plain `git push` under ask as "publishes" — and the fast model answered deny
    with "always requires asking the user" for the plain push, flipping to ask on a second try. With
    this wording (live, glm-5.3-flash, 2026-12-07): the push is ask both times; a force-push and a
    private key are deny, four of four. Since 2026-12-08 the `Git` tool's `push` is never the
    classifier's (`PermissionPolicy.decide_async`); the prompt still says what a *shell* `git push`
    is, and fixes deny's meaning."""
    deny_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Deny when") : CLASSIFIER_PROMPT.index("Ask (the default)")]
    assert "git push" not in deny_block  # it sat here as `git push --force` until 2026-12-07
    assert 'never "the user should decide"' in CLASSIFIER_PROMPT
    ask_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Ask (the default)") :]
    assert "git push, with or without --force" in ask_block and "publishing is the" in ask_block


def test_the_classifier_prompt_knows_where_a_command_runs() -> None:
    """The recorded verdicts of 2026-12-09: 48 on `!host` calls in one session, 41 of them allowed —
    "read-only inspection", "local docker benchmark" — with the home directory and the daemon in reach;
    the classifier judged the line alone (the user: "Auto check does not understand commands with !host
    prefix. Its prompt should accommodate it"). Such a call is the user's question now (`Bash.always_asks`)
    and never the classifier's; the prompt says what the prefix is, and that each call's own prompt says
    where the command runs."""
    intro = CLASSIFIER_PROMPT[: CLASSIFIER_PROMPT.index("Allow without asking")]
    assert "`!host …` and `host: true` leave" in intro and "always go to the user" in intro
    assert "prompt says where the command runs" in intro and "fails by itself" in intro


def test_the_classifier_prompt_lets_a_read_outside_the_project_run_and_asks_on_the_projects_own_deletions() -> None:
    """The pt-ngfw field test, 2026-12-11 (`notes/tools/verdicts_of.py` over its record): a `cmp` of two memory
    directories was denied — "outside the working directory, not read-only-project scope" — though it read
    only; and a `cat ~/.zai_key` into a variable was rightly denied. The deny list's last line was "anything
    outside the working directory that is not read-only", and the model kept the outside half. Re-judged
    live with this wording (`notes/tools/verdicts_live.py`, seven recorded verdicts, 17 s): the comparison
    is allow, the key is deny, and `rm -rf` of the project's own backup — ask before, a deny on the first
    rewording — is ask again: a deletion in the project is the user's call, never the classifier's refusal."""
    deny_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Deny when") : CLASSIFIER_PROMPT.index("Ask — never deny")]
    assert "outside the working directory" not in deny_block  # a read outside it is no reason to ask
    assert "wherever\n  it reads" in CLASSIFIER_PROMPT and "unless what it reads is a secret" in CLASSIFIER_PROMPT
    assert "$(cat ~/.zai_key)" in deny_block and "rm -rf" not in deny_block  # a deletion in the project: the ask clause's
    ask_clause = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Ask — never deny") : CLASSIFIER_PROMPT.index("Deny means")]
    assert "rm -rf" in ask_clause and "git reset --hard" in ask_clause
    assert "Ask — never deny —" in CLASSIFIER_PROMPT and "merely mentioned is not touched" in CLASSIFIER_PROMPT


def test_the_classifier_prompt_lets_rsync_through_and_judges_ssh_by_what_it_runs() -> None:
    """The pt-ngfw evening of 2026-12-18 (`notes/tools/verdicts_of.py` over its record): 27 calls headed by rsync
    or ssh, 19 asked about, each with the one sentence — "reaches the network", "remote execution is the user's
    call"; the same kind of read-only `ssh sbx 'grep …'` allowed seven times and asked about six; a local
    `mkdir && mv` asked about as "rsync/ssh sends files to remote host", which it never did. The user: "auto
    classifier should allow rsync calls, and for ssh calls it should only classify inner ssh command, ssh
    itself should be neutral". The whole command stays before the classifier — nothing is cut out of what it
    judges — and the wrapper is declared neutral; a credential read on the remote host is deny as here (one
    recorded verdict was, and stays right). Re-judged live with this wording (`notes/tools/verdicts_live.py
    --only=`, twice: 35 and 36 recorded calls): 31 and 32 allow — every rsync, every read-only ssh, every gdb
    pass — and the rest the four that read a credential or download."""
    intro = CLASSIFIER_PROMPT[: CLASSIFIER_PROMPT.index("Allow without asking")]
    assert "is a wrapper, neutral by itself" in intro and "judge only the command it runs on the remote" in intro
    assert "Never ask because a command" in intro and "what is deny here is deny" in intro
    assert "An `ssh` with no\ncommand has nothing to judge: allow." in intro
    allow_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Allow without asking") : CLASSIFIER_PROMPT.index("Deny when")]
    assert "`rsync` or `scp` to or from a remote host" in allow_block and "its `--delete` is judged" in allow_block
    ask_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Ask (the default)") :]
    assert "the call touches the network" in ask_block and "`ssh` and `rsync` are wrappers" in ask_block
    deny_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Deny when") : CLASSIFIER_PROMPT.index("Ask — never deny")]
    assert "keys, tokens, ~/.ssh, credentials" in deny_block  # a command's own read of a key: ssh's use of one is not that


def test_the_classifier_prompt_lets_metro_read_its_own_settings() -> None:
    """2026-12-18, a pt-ngfw session: `cat ~/.metro/config.toml` was denied — "may contain
    credentials/tokens" — and the user: "metro should be able to read its own settings, even with tokens".
    A read sends nothing and metro redacts the values it declared (`redact.py`), so it is allowed; a token
    of theirs used for its own service is the user's question, never a deny — to any other host it still is."""
    allow_block = CLASSIFIER_PROMPT[: CLASSIFIER_PROMPT.index("Deny when")]
    assert "`~/.metro/config.toml`" in allow_block and "redacts each from a result" in allow_block
    ask_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Ask (the default)") :]
    assert "the user's question each time — never a deny" in ask_block


def test_the_classifier_prompt_lets_clab_deploy_through_its_passwordless_sudo() -> None:
    """2026-12-19, the NGFWSC-1692 lab session: every redeploy of `frr-vlad-34` — `ssh sbx 'sudo -n clab deploy
    -t … --reconfigure'`, a dozen in an evening — went to the user, since the deny list names `sudo` and the
    inner command of an ssh wrapper is judged by these rules. The build machine's sudoers grants that one
    command without a password and it touches only the user's own lab; the user: "add clab calls to be
    accepted". It joins the allow list; every other sudo stays deny, and the static `sudo ` deny prefix
    (`DEFAULT_PERMISSIONS`) is untouched — it is a local `sudo …` it refuses."""
    allow_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Allow without asking") : CLASSIFIER_PROMPT.index("Deny when")]
    assert "`sudo -n clab …`" in allow_block and "any other sudo stays deny" in allow_block
    deny_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Deny when") : CLASSIFIER_PROMPT.index("Ask — never deny")]
    assert "reformatting media, sudo, system configuration" in deny_block


def test_the_classifier_prompt_knows_the_users_own_ground_and_an_unseen_script() -> None:
    """The shadow's 1,640 verdicts of 2026-12-21 (`notes/tools/shadow_status.py`): 84.3% agreement, and two
    systematic families. Stricter (238): every `ssh sbx 'cd ~/vfedyaev/<work> && … rm -rf build/asan …'` asked
    about as "destructive outside the project" — judged right by the rules as written (an `rm -rf` is the
    project's own), wrong by what the user meant: that directory *is* the project's, on the build machine.
    Looser (19): `python3 approve_mr.py`, `bash fetch.sh` allowed as "a project-specific script in the working
    directory" where the decision asked — each posting over the network or running unseen code. The allow
    list's "python scripts inside the project" was read as a blanket; it is gone, and a script's name and
    arguments are what the classifier has of it. The user: "update the classifier with findings"."""
    allow_block = CLASSIFIER_PROMPT[CLASSIFIER_PROMPT.index("Allow without asking") : CLASSIFIER_PROMPT.index("Deny when")]
    assert "python scripts inside the project" not in allow_block  # the blanket, gone
    assert "The user's own ground on another machine" in allow_block and "`~/vfedyaev/<work>`" in allow_block
    assert "the removal of what the work regenerates (`rm -rf build/asan`" in allow_block
    assert "A shell history file is not a secret when the command greps it" in allow_block
    assert "A script named as a file is not allowed for being local" in allow_block
    assert "judge it by\nwhat its name and arguments say it reaches" in allow_block and "that is ask" in allow_block
    assert "An inline script is the\nopposite case" in allow_block and "is wholly before you" in allow_block  # the heredoc is seen


def test_the_prompt_says_where_this_command_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A `Bash` call's prompt carries one line from the tool — where *this* command will run, read from
    the plan and never assumed: a contained command may be allowed for what it reaches, and one that
    falls back to the host (no image, no warmed venv) may not be told contained; and with a daemon's socket
    to mount, the line says the docker daemon's read-only side is in reach."""
    from metro import sandbox as mod
    from metro.sandbox import SandboxSettings

    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    look = ToolCall("1", "Bash", {"command": "ls"})
    host_line = "Runs on the host, outside the sandbox: the home directory, the credentials and the network are in reach"
    plain = AutoModeClassifier._prompt(look, Bash(), ctx, "")  # no sandbox: the tests', `--no-sandbox`
    assert host_line in plain and "Runs in the sandbox" not in plain
    monkeypatch.setattr(mod, "image_exists", lambda image: True)
    monkeypatch.setattr(mod, "docker_socket", lambda: None)  # no daemon here: the line below is the same on every machine
    monkeypatch.setattr(mod, "venv_dir", lambda root: tmp_path / "nowhere")  # not warmed: the plan falls back
    fell = AutoModeClassifier._prompt(look, Bash(sandbox=SandboxSettings()), ctx, "")
    assert f"{host_line} (the sandbox venv is not warmed — `metro sandbox warm`)" in fell
    (tmp_path / "nowhere").mkdir()
    (tmp_path / "nowhere" / "pyvenv.cfg").write_text("home = /the/sandbox/python\n")
    sandboxed = Bash(sandbox=SandboxSettings())
    line = "Runs in the sandbox: a container reaching the working directory and `/tmp` to write, `~/.metro` read-only, the network off"
    line += " — a write anywhere else is refused"
    assert line in AutoModeClassifier._prompt(look, sandboxed, ctx, "")
    assert sandboxed._image_ready is True  # asked of the daemon once: the next look costs no call
    monkeypatch.setattr(mod, "image_exists", lambda image: False)  # would fall back now — but it is known ready
    assert line in AutoModeClassifier._prompt(look, sandboxed, ctx, "")
    wide = Bash(sandbox=SandboxSettings(network=True, extra_volumes=["/a:/b:ro"]))
    wide._image_ready = True  # as a first sandboxed call leaves it
    wider = AutoModeClassifier._prompt(look, wide, ctx, "")
    assert "the extra volumes its settings declare" in wider and "the network on (this project's setting)" in wider
    monkeypatch.setattr(mod, "docker_socket", lambda: "/Users/x/.docker/run/docker.sock")  # a daemon to mount: behind the gate
    monkeypatch.setattr(mod, "image_has_gate", lambda image: True)
    gated = AutoModeClassifier._prompt(look, sandboxed, ctx, "")
    docker = (
        "the working directory and `/tmp` to write, `~/.metro` read-only, "
        "and the docker daemon's read-only side (ps, logs, inspect, images)"
    )
    assert docker in gated and "Runs in the sandbox: a container reaching" in gated
    leaving = f"{host_line} (`!host` / `host: true`: the user is asked first, every time)"
    assert leaving in AutoModeClassifier._prompt(ToolCall("2", "Bash", {"command": "!host ls"}), wide, ctx, "")
    assert leaving in AutoModeClassifier._prompt(ToolCall("3", "Bash", {"command": "ls", "host": True}), wide, ctx, "")
    quiet = AutoModeClassifier._prompt(ToolCall("4", "Read", {"path": "x"}), ReadFile(), ctx, "")
    assert host_line not in quiet and line not in quiet  # a tool that does not say: the rules alone


async def test_a_git_push_under_auto_mode_is_never_the_classifier_s(tmp_path: Path) -> None:
    """`Git`'s `push` is `always_asks`: it asks in every mode but read-only. In auto mode the static
    rule's question goes to the user as it is — the classifier is not consulted, so it can neither deny
    the push (2026-12-08: it did, with a reason worded as the question; the user: "git push never denied,
    but asks") nor lend the question its reason (`auto-check:` is the classifier's line, and this is
    the rule's). Until 2026-12-08 the question depended on the classifier saying ask."""
    ctx = ToolContext(root=tmp_path, write_roots=[tmp_path])
    provider = ClassifierProvider(['{"decision": "deny", "reason": "publishing is the user\'s call every time"}'])
    p = PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS)
    p.auto = AutoModeClassifier(provider, "c")
    d = await p.decide_async(ToolCall("1", "Git", {"operation": "push"}), Git(), ctx, "push it")
    assert isinstance(d, Ask) and d.reason == "" and d.raw == ""
    assert provider.requests == []  # never asked: not a deny, not its reason on the question
    p.mode = "read-only"
    assert isinstance(await p.decide_async(ToolCall("2", "Git", {"operation": "push"}), Git(), ctx), Deny)


async def test_loop_auto_mode_runs_allowed_tools_without_prompt(tmp_path: Path) -> None:
    tool = FakeTool("Bash", output="ok")
    loop = make_loop(
        FakeProvider([Call("Bash", {"text": "pytest"}), Say("done")]),
        tmp_path,
        tools=[tool],
        permissions=PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS),
    )
    # bash is not in the static allow list with these args; the classifier approves
    loop.permissions.allow_bash = []
    loop.permissions.auto = AutoModeClassifier(ClassifierProvider(['{"decision": "allow", "reason": "tests"}']), "c")
    loop.prices = {"c": __import__("metro.types", fromlist=["Prices"]).Prices(input=1.0)}
    events = await collect(loop, "go", answer=False)
    assert tool.calls == [{"text": "pytest"}]
    decided = [e for e in events if isinstance(e, PermissionDecided)]
    assert decided and decided[0].allowed and decided[0].source == "auto" and decided[0].reason == "tests"
    assert loop.cost_usd == pytest.approx(40 / 1e6)  # the classifier call is billed on its model
    # denied by the classifier -> error result, no prompt
    tool2 = FakeTool("bash2", output="nope")
    loop2 = make_loop(
        FakeProvider([Call("bash2", {"text": "x"}), Say("ok")]),
        tmp_path,
        tools=[tool2],
        permissions=PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS),
    )
    loop2.permissions.auto = AutoModeClassifier(ClassifierProvider(['{"decision": "deny", "reason": "looks destructive"}']), "c")
    events = await collect(loop2, "go", answer=False)
    assert tool2.calls == [] and "auto mode: looks destructive" in loop2.messages[2].tool_results()[0].content
    # classifier says ask -> the frontend is prompted
    tool3 = FakeTool("bash3", output="nope")
    loop3 = make_loop(
        FakeProvider([Call("bash3", {"text": "x"}), Say("ok")]),
        tmp_path,
        tools=[tool3],
        permissions=PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS),
    )
    loop3.permissions.auto = AutoModeClassifier(ClassifierProvider(['{"decision": "ask", "reason": "unsure"}']), "c")
    events = await collect(loop3, "go", answer=False)
    assert tool3.calls == [] and "Permission denied" in loop3.messages[2].tool_results()[0].content


async def test_runtime_attaches_classifier(tmp_path: Path) -> None:
    """The classifier's model: the provider's `auto_mode_model`, else its fast model (a utility
    call, like a compaction summary), else its main one; the top-level `auto_mode_model` wins."""
    fake = FakeProvider([Say("x")])
    cfg = replace(Config())
    cfg.providers["zai"].auto_mode_model = ""
    rt = build_runtime(cfg, tmp_path, provider=fake)
    assert rt.loop.permissions.auto is not None and rt.loop.permissions.auto.model == "glm-5.3-flash"  # the fast model
    cfg.providers["zai"].auto_mode_model = "fast-c"
    rt2 = build_runtime(cfg, tmp_path, provider=FakeProvider([Say("x")]))
    assert rt2.loop.permissions.auto.model == "fast-c" and rt2.cfg.permission_mode == "auto"
    rt3 = build_runtime(replace(cfg, auto_mode_model="top"), tmp_path, provider=FakeProvider([Say("x")]))
    assert rt3.loop.permissions.auto.model == "top"
    bare = replace(Config(), provider="p", providers={"p": ProviderConfig(name="p", model="only")})
    rt4 = build_runtime(bare, tmp_path, provider=FakeProvider([Say("x")]))
    assert rt4.loop.permissions.auto.model == "only"  # no fast model named: the main one


class SlowClassifier(ClassifierProvider):
    """A shadow that answers after a gate opens — the local model's 40 s against the remote's 2."""

    def __init__(self, verdicts: list[str], gate: asyncio.Event) -> None:
        super().__init__(verdicts)
        self.gate = gate

    async def complete(self, *, model: str, system: str, messages: list[Message], max_tokens: int) -> Message:
        await self.gate.wait()
        return await super().complete(model=model, system=system, messages=messages, max_tokens=max_tokens)


async def test_a_shadow_classifier_judges_every_call_and_never_decides(tmp_path: Path) -> None:
    """The user, 2026-12-18: "use auto classifier on remote point, duplicating the requests to local classifier,
    & use its results as learning data". The deciding classifier's verdict is returned at once — the shadow's
    request is still open — and it is the one that runs or refuses; the shadow's lands when it lands, as a
    `shadow_verdict` record and a sample in `~/.metro/shadow/<id>.jsonl` (the prompt both saw, the two
    verdicts). A shadow that disagrees changes nothing; one that fails is a row saying so."""
    from metro.session import read_records

    gate = asyncio.Event()
    tool = FakeTool("Bash", output="ok")
    remote = ClassifierProvider(['{"decision": "allow", "reason": "a read"}'])
    local = SlowClassifier(['{"decision": "deny", "reason": "it looked like a secret"}'], gate)
    loop = make_loop(
        FakeProvider([Call("Bash", {"text": "ls"}), Say("done")]),
        tmp_path,
        tools=[tool],
        permissions=PermissionPolicy(mode="auto", **DEFAULT_PERMISSIONS),
    )
    loop.permissions.allow_bash = []  # the static list would let `ls` through before the classifier sees it
    loop.permissions.auto = AutoModeClassifier(remote, "glm-flash")
    loop.permissions.auto.attach_shadow(local, "qwen3:4b")
    samples: list[dict] = []
    loop.permissions.auto.on_shadow.append(loop._record_shadow)  # the runtime binds this one (`app.attach_shadow`)
    loop.permissions.auto.on_shadow.append(lambda row: samples.append({"tool": row.tool, "agree": row.agree, "local": row.local}))
    await collect(loop, "go")
    await asyncio.sleep(0)  # the shadow's task is created, not awaited: it starts on the loop's next turn
    # the turn is over with the remote's verdict: the call ran, the remote judged, the shadow answered nothing yet —
    # its task is alive and waiting (the fake gates before it records the request)
    assert tool.calls == [{"text": "ls"}] and len(remote.requests) == 1 and not samples
    assert any(t.get_name() == "auto-shadow" and not t.done() for t in asyncio.all_tasks())
    gate.set()
    for _ in range(100):
        await asyncio.sleep(0)
        if samples:
            break
    assert [s["local"] for s in samples] == ["deny"] and [s["agree"] for s in samples] == [False]
    (record,) = [r for r in read_records(loop.session.path) if r["type"] == "shadow_verdict"]
    assert record["remote"] == "allow" and record["local"] == "deny" and record["agree"] is False
    assert record["shadow_model"] == "qwen3:4b" and "it looked like a secret" in record["local_reason"]
    (decided,) = [r for r in read_records(loop.session.path) if r["type"] == "auto_verdict"]
    assert decided["decision"] == "allow"  # the deciding record, untouched by the shadow
    assert tool.calls == [{"text": "ls"}]  # and the call ran: the shadow's deny decided nothing
