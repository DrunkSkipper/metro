"""MCP resources and prompts beyond the real server (`test_mcp.py`'s): the listing and its failures, a read
and a get with theirs, the two resource tools, a prompt command's arguments and the one resolver
(`app.expand_slash`)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from conftest import FakeProvider, PromptMCP

from metro.app import Expanded, build_runtime, expand_slash
from metro.commands import fill_arguments
from metro.config import Config
from metro.mcp_client import MCPManager, McpPrompt, McpResource, PromptReply, ServerStatus, _prompt_text, _resource_text
from metro.tools import ToolOutput
from metro.tools.mcp_resources import ListMcpResources, ReadMcpResource
from metro.types import ImageBlock

RESOURCES = ("ListMcpResources", "ReadMcpResource")


async def test_a_server_s_resources_and_prompts_are_walked_and_converted(tmp_path: Path) -> None:
    """Every page of each list, the templates marked, a prompt's arguments as declared (a `required` left
    unset is not one); nothing kept when the server answers."""

    class Paged:
        async def list_resources(self, *, cursor: str | None = None) -> Any:
            if cursor is None:
                one = SimpleNamespace(uri="a://1", name="one", description="first", mime_type=None)
                return SimpleNamespace(resources=[one], next_cursor="c2")
            two = SimpleNamespace(uri="a://2", name="two", description=None, mime_type="text/plain")
            return SimpleNamespace(resources=[two], next_cursor=None)

        async def list_resource_templates(self, *, cursor: str | None = None) -> Any:
            tpl = SimpleNamespace(uri_template="a://x/{iid}", name="x", description=None, mime_type=None)
            return SimpleNamespace(resource_templates=[tpl], next_cursor=None)

        async def list_prompts(self, *, cursor: str | None = None) -> Any:
            args = [SimpleNamespace(name="iid", required=True), SimpleNamespace(name="full", required=None)]
            return SimpleNamespace(prompts=[SimpleNamespace(name="review", description="Review it.", arguments=args)], next_cursor=None)

    manager = MCPManager([], log_dir=tmp_path / "logs")
    manager.status["a"] = ServerStatus("a", "ok")
    await manager._list_rest("a", Paged())
    assert [(r.uri, r.template, r.description, r.mime_type) for r in manager.all_resources()] == [
        ("a://1", False, "first", None),
        ("a://2", False, "", "text/plain"),
        ("a://x/{iid}", True, "", None),
    ]
    (prompt,) = manager.all_prompts()
    assert (prompt.command, prompt.signature, prompt.description) == ("a:review", "iid [full]", "Review it.")
    assert manager.status["a"].resources == 3 and manager.status["a"].prompts == 1 and manager.has_resources
    assert manager.unavailable == {}


async def test_a_list_a_server_cannot_answer_is_an_absent_capability(tmp_path: Path) -> None:
    """The plain `Method not found` is a server without the capability, said nowhere; another failure
    (youtrack answers `resources/list` with a shape the SDK rejects, 2026-12-09) is kept and `/mcp` says
    it — a server's resources must not vanish without a word. Either way the server stays ok."""

    class Picky:
        async def list_resources(self, *, cursor: str | None = None) -> Any:
            raise ValueError("2 validation errors for ListResourcesResult\ncacheScope\n  Field required")

        async def list_resource_templates(self, *, cursor: str | None = None) -> Any:
            raise RuntimeError("Method not found: resources/templates/list")

        async def list_prompts(self, *, cursor: str | None = None) -> Any:
            return SimpleNamespace(prompts=[], next_cursor=None)

    manager = MCPManager([], log_dir=tmp_path / "logs")
    manager.status["a"] = ServerStatus("a", "ok")
    await manager._list_rest("a", Picky())
    st = manager.status["a"]
    assert (st.state, st.resources, st.prompts) == ("ok", 0, 0) and not manager.has_resources
    assert manager.resources["a"] == [] and list(manager.unavailable) == [("a", "resources")]
    assert manager.offerings("a") == [
        "  resources: not available — ValueError: 2 validation errors for ListResourcesResult cacheScope Field required"
    ]


async def test_a_read_and_a_get_fail_as_a_call_does_never_a_raise(tmp_path: Path) -> None:
    """Not connected, a timeout, any other exception: the error output (`get_prompt`'s is the reply's
    `error`) and the turn goes on. A read and a prompt are bounded by the manager's call timeout — the
    SDK's own bound for them is the connect's."""

    class Client:
        def __init__(self) -> None:
            self.reads: list[str] = []

        async def read_resource(self, uri: str, **_: Any) -> Any:
            self.reads.append(uri)
            if uri == "slow://":
                await asyncio.sleep(10)
            raise RuntimeError("no such resource")

        async def get_prompt(self, name: str, arguments: Any = None, **_: Any) -> Any:
            raise ValueError("Unknown prompt: nope")

    manager = MCPManager([], log_dir=tmp_path / "logs", call_timeout=0.05)
    client = manager._clients["a"] = Client()
    out = await manager.read_resource("nowhere", "a://1")
    assert out.is_error and "not connected" in out.content
    out = await manager.read_resource("a", "a://1")
    assert out.is_error and out.content == "RuntimeError calling a/a://1: no such resource"
    out = await manager.read_resource("a", "slow://")
    assert out.is_error and out.content == "MCP call timed out after 0s: a/slow://"
    assert client.reads == ["a://1", "slow://"]
    reply = await manager.get_prompt("a", "nope", {})
    assert (reply.error, reply.text, reply.images) == ("ValueError calling a/nope: Unknown prompt: nope", "", [])


async def test_a_read_under_a_dead_transport_marks_the_server_as_a_call_does(tmp_path: Path) -> None:
    """The daemon restarts under a prompt fetch (`/server:prompt` in flight): the request answers `Connection
    closed`, the server is marked dead and the next `connect_all` reopens the stack — the recovery a tool
    call has had since 2026-12-05, through the one `_request`."""
    from mcp import MCPError
    from mcp_types import CONNECTION_CLOSED

    class Dead:
        async def read_resource(self, uri: str, **_: Any) -> Any:
            raise MCPError(CONNECTION_CLOSED, "Connection closed")

        async def get_prompt(self, name: str, arguments: Any = None, **_: Any) -> Any:
            raise MCPError(CONNECTION_CLOSED, "Connection closed")

    manager = MCPManager([], log_dir=tmp_path / "logs")
    manager._clients["a"] = Dead()
    out = await manager.read_resource("a", "a://1")
    assert out.is_error and "Connection closed" in out.content
    assert manager.dead == ["a"] and not manager.connected and manager.status["a"].state == "failed"
    reply = await manager.get_prompt("a", "p", {})
    assert reply.error is not None and "Connection closed" in reply.error


def test_a_prompt_s_messages_become_one_text_and_its_pictures() -> None:
    """The messages in order, one that is not the user's tagged with its role; a picture goes to the turn's
    images, an embedded resource is its text, the rest is named."""
    images: list[ImageBlock] = []
    messages = [
        SimpleNamespace(role="user", content=SimpleNamespace(type="text", text="Review {iid}.")),
        SimpleNamespace(role="assistant", content=SimpleNamespace(type="text", text="Ready.")),
        SimpleNamespace(role="user", content=SimpleNamespace(type="image", data="QUJD", mime_type="image/png")),
        SimpleNamespace(role="user", content=SimpleNamespace(type="resource", resource=SimpleNamespace(text="the diff"))),
        SimpleNamespace(
            role="user", content=SimpleNamespace(type="resource", resource=SimpleNamespace(text=None, blob="_png", mime_type="image/png"))
        ),
        SimpleNamespace(role="user", content=SimpleNamespace(type="resource_link", uri="a://1", description="one")),
        SimpleNamespace(role="user", content=SimpleNamespace(type="audio", mime_type="audio/wav")),
        SimpleNamespace(role="user", content=SimpleNamespace(type="weird")),
    ]
    text = _prompt_text(messages, images)  # type: ignore[arg-type]
    assert text == (
        'Review {iid}.\n\n<message role="assistant">\nReady.\n</message>\n\n[image image/png]\n\nthe diff\n\n[image image/png]\n\n'
        "[resource a://1: one]\n\n[audio audio/wav]\n\nnamespace(type='weird')"
    )
    assert [i.media_type for i in images] == ["image/png", "image/png"]
    assert _resource_text(SimpleNamespace(text=None, blob="AAAA", mime_type="application/pdf"), images) == [
        "[binary resource application/pdf, 3 bytes]"
    ]


async def test_the_resource_tools_list_and_read_through_the_manager() -> None:
    calls: list[tuple[str, str]] = []

    async def read(server: str, uri: str) -> ToolOutput:
        calls.append((server, uri))
        return ToolOutput("body")

    resources = {
        "gitlab": [
            McpResource("gitlab", "gitlab-mcp://docs/auth", "auth", "Local token auth.", "text/markdown"),
            McpResource("gitlab", "gitlab-mcp://mr/{iid}", "mr", "A merge request.", None, True),
        ],
        "empty": [],
    }
    manager = SimpleNamespace(
        resources=resources,
        all_resources=lambda: [r for rs in resources.values() for r in rs],
        read_resource=read,
    )
    listing, reading = ListMcpResources(manager), ReadMcpResource(manager)  # type: ignore[arg-type]
    assert listing.is_read_only and reading.is_read_only and (listing.name, reading.name) == RESOURCES
    out = await listing.run({}, None)  # type: ignore[arg-type]
    assert out.content == (
        "gitlab · gitlab-mcp://docs/auth — Local token auth. [text/markdown]\n"
        "gitlab · gitlab-mcp://mr/{iid} (template: fill the {placeholders}) — A merge request."
    )
    assert out.summary == "2 resource(s)" and not out.is_error
    out = await listing.run({"server": "empty"}, None)  # type: ignore[arg-type]
    assert out.content == "no MCP resources on empty"
    out = await listing.run({"server": "nope"}, None)  # type: ignore[arg-type]
    assert out.is_error and "those that have some: gitlab" in out.content
    out = await reading.run({"server": "gitlab", "uri": "gitlab-mcp://docs/auth"}, None)  # type: ignore[arg-type]
    assert out.content == "body" and calls == [("gitlab", "gitlab-mcp://docs/auth")]


def test_a_prompt_s_arguments_come_from_the_rest_of_its_line() -> None:
    declared = [("project_id", True), ("merge_request_iid", True), ("note", False)]
    assert fill_arguments("8495 123", declared) == ({"project_id": "8495", "merge_request_iid": "123"}, None)
    assert fill_arguments("merge_request_iid=123 note='a b' 8495", declared) == (
        {"merge_request_iid": "123", "note": "a b", "project_id": "8495"},
        None,
    )
    assert fill_arguments("url=https://x/a?b=c", [("url", True)]) == ({"url": "https://x/a?b=c"}, None)
    assert fill_arguments("8495 123 n1 n2", declared) == ({}, "one argument too many: 'n2'")
    assert fill_arguments("8495", declared) == ({}, "missing: merge_request_iid=…")
    assert fill_arguments("project_id=", declared) == ({}, "missing: project_id=…, merge_request_iid=…")
    arguments, why = fill_arguments('"unterminated', declared)
    assert arguments == {} and why is not None and why.startswith("cannot read the arguments")
    assert fill_arguments("x", []) == ({}, "takes no arguments") and fill_arguments("", []) == ({}, None)


def test_a_command_name_finds_its_prompts_in_either_spelling(tmp_path: Path) -> None:
    """`by_command`: `server:prompt` is one prompt exactly; `server_prompt` (Telegram's spelling, `flat`) is
    every prompt whose server and name compose it — two where a server's name ends inside another's, for
    the resolver to refuse by name; a server not connected, or a prompt it does not have, is none."""
    manager = MCPManager([], log_dir=tmp_path)
    manager.prompts = {
        "gitlab": [McpPrompt("gitlab", "review_merge_request", "", [("project_id", True), ("merge_request_iid", True)])],
        "gitlab_review": [McpPrompt("gitlab_review", "merge_request")],
    }
    (one,) = manager.by_command("gitlab:review_merge_request")
    assert one.command == "gitlab:review_merge_request" and one.flat == "gitlab_review_merge_request"
    assert [p.command for p in manager.by_command("gitlab_review_merge_request")] == [
        "gitlab:review_merge_request",
        "gitlab_review:merge_request",
    ]
    assert manager.by_command("gitlab:merge_request") == [] and manager.by_command("nowhere:x") == []
    assert manager.by_command("gitlab_review_merge_reques") == [] and manager.by_command("usage") == []


async def test_the_one_resolver_prefers_a_skill_then_an_mcp_prompt(tmp_path: Path) -> None:
    """`expand_slash`: a skill of the name wins, then the MCP prompt (`/server:prompt`, or Telegram's
    `/server_prompt`), then nothing. The
    lines after the first are added after what the server returns, as a skill's are."""
    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))

    class Skills:
        def __init__(self, hit: bool) -> None:
            self.hit = hit

        def for_user(self, name: str) -> object:
            return "skill" if self.hit and name == "echo:greet" else None

        def load(self, skill: object, args: str) -> str:
            return f"SKILL {args}"

    mcp = rt.mcp = PromptMCP()
    rt.skills = Skills(hit=True)  # type: ignore[assignment]
    assert await expand_slash(rt, "just words") == Expanded("just words")
    assert await expand_slash(rt, "/echo:greet world") == Expanded("SKILL world")
    rt.skills = Skills(hit=False)  # type: ignore[assignment]
    assert await expand_slash(rt, "/echo:greet world\nand more") == Expanded("Say hello to world!\n\nand more")
    assert mcp.asked == [("echo", "greet", {"name": "world"})]
    assert await expand_slash(rt, "/echo_greet world") == Expanded("Say hello to world!")  # Telegram's spelling
    assert len(mcp.asked) == 2 and mcp.asked[-1] == ("echo", "greet", {"name": "world"})
    assert (await expand_slash(rt, "/echo_greet")).error == "/echo_greet name [punctuation]: missing: name=…"
    assert await expand_slash(rt, "/echo_nope x") is None  # nothing composes it: unknown, as any other name
    assert (await expand_slash(rt, "/echo:greet")).error == "/echo:greet name [punctuation]: missing: name=…"
    other = await expand_slash(rt, "/echo:other x")
    assert other is not None and other.error == "MCP server 'echo' has no prompt 'other' — /mcp lists them"
    assert await expand_slash(rt, "/nowhere:greet x") is None and await expand_slash(rt, "/skill") is None
    rt.mcp = PromptMCP(reply=PromptReply(error="MCP error from echo/greet: boom"))
    failed = await expand_slash(rt, "/echo:greet world")
    assert failed is not None and failed.error == "/echo:greet: MCP error from echo/greet: boom"
    rt.mcp = PromptMCP(down=True)
    down = await expand_slash(rt, "/echo:greet world")
    assert down is not None and down.error == "MCP server 'echo' is not connected — /mcp"
    rt.mcp = mcp = PromptMCP()  # `echo` + `x_greet` and `echo_x` + `greet` compose the same Telegram command
    mcp.prompts = {"echo": [mcp.greet, McpPrompt("echo", "x_greet", "", [("name", True)])], "echo_x": [McpPrompt("echo_x", "greet")]}
    both = await expand_slash(rt, "/echo_x_greet w")
    assert both is not None and both.error == "/echo_x_greet names more than one prompt: /echo:x_greet, /echo_x:greet"
    assert mcp.asked == []  # refused by name: no server was asked
    rt.mcp = None
    assert await expand_slash(rt, "/echo:greet world") is None


async def test_the_resource_tools_are_registered_while_a_server_has_resources(tmp_path: Path) -> None:
    """`Runtime._register_mcp`: no server with resources, no resource tools — a session whose servers offer
    none says nothing about them to the model; with one there they are, and a reload that takes the last
    resource away drops them."""

    def registered() -> list[str]:
        return [n for n in rt.loop.tools.names() if n in RESOURCES]

    rt = build_runtime(Config(), tmp_path, provider=FakeProvider([]))
    await rt.connect_mcp()
    assert registered() == []
    mcp = rt.mcp
    assert mcp is not None
    mcp.resources["a"] = [McpResource("a", "a://1", "one", "", None)]
    rt._register_mcp([])
    assert registered() == list(RESOURCES) and rt.loop.tools.get("ReadMcpResource") is not None
    mcp.resources["a"] = []
    rt._register_mcp([])
    assert registered() == [] and rt.loop.tools.get("ReadMcpResource") is None
