"""`metro mcp artifactory` — the read-only server over one JFrog Artifactory (`artifactory_mcp.py`): the tool
bodies against a fake instance (httpx2's mock transport), where the token may be configured, what a download
leaves behind, and what an error says (the path and the status — never the token)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import metro.artifactory_mcp as mod
from metro.artifactory_mcp import Artifactory, ArtifactoryError, ArtifactoryState, build_server, main, settings

TOKEN = "cmVmdG9rZW4tZm9yLXRlc3Rz"
TARBALL = b"PK\x03\x04 not really a tarball, but bytes all the way down"
SHA1 = hashlib.sha1(TARBALL).hexdigest()


def fake(calls: list[tuple[str, str, str | None]]) -> httpx2.MockTransport:
    """An Artifactory answering the calls the tools make; every request lands in `calls` first."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append((request.method, request.url.path, request.headers.get("authorization")))
        path = request.url.path
        if path == "/artifactory/api/system/ping":
            return httpx2.Response(200, text="OK")
        if path == "/artifactory/api/system/version":
            return httpx2.Response(200, json={"version": "7.98.1"})
        if path == "/artifactory/api/repositories":
            return httpx2.Response(
                200,
                json=[
                    {"key": "ngfw.release", "type": "local", "packageType": "generic", "url": "http://a/ngfw.release"},
                    {"key": "libs-remote", "type": "remote", "packageType": "npm", "url": "https://registry.npmjs.org"},
                ],
            )
        if path.startswith("/artifactory/api/storage/"):
            repo, _, rest = path[len("/artifactory/api/storage/") :].partition("/")
            if "nope" in rest:  # the test's missing item: the instance's own 404 shape
                return httpx2.Response(404, json={"errors": [{"status": 404, "message": "Unable to find item"}]})
            if "properties" in request.url.params:
                return httpx2.Response(
                    200,
                    json={
                        "repo": repo,
                        "path": "/" + rest,
                        "size": len(TARBALL),
                        "children": [{"uri": "/ignored", "folder": False}],
                        "checksums": {"sha1": SHA1},
                        "created": "2026-12-16T15:21:39.000Z",
                        "created_by": "ci",
                        "properties": {"build": ["28575"]},
                        "downloadUri": f"http://a/artifactory/{repo}/{rest}",
                    },
                )
            return httpx2.Response(
                200,
                json={
                    "repo": repo,
                    "path": "/" + rest,
                    "children": [{"uri": "/pt-ngfw", "folder": True}, {"uri": "/pt-ngfw.3.4.3.28575-deb12.tar.gz", "folder": False}],
                },
            )
        if path == "/artifactory/api/search/aql":
            body = request.content.decode()
            if "missing-name" in body:
                return httpx2.Response(200, json={"results": []})
            return httpx2.Response(
                200,
                json={
                    "results": [
                        {
                            "repo": "ngfw.release",
                            "path": "pt-ngfw/fix-nat-policy-recheck/3.4.3.28575",
                            "name": "pt-ngfw.3.4.3.28575-deb12.tar.gz",
                            "size": len(TARBALL),
                            "modified": "2026-12-16T15:21:40.000Z",
                            "sha1": SHA1,
                        }
                    ]
                },
            )
        if path == "/artifactory/ngfw.release/pt-ngfw/fix-nat-policy-recheck/3.4.3.28575/pt-ngfw.3.4.3.28575-deb12.tar.gz":
            return httpx2.Response(200, content=TARBALL)
        return httpx2.Response(404, json={"errors": [{"status": 404, "message": "Unable to find item"}]})

    return httpx2.MockTransport(handler)


def state(tmp_path: Path, calls: list[tuple[str, str, str | None]]) -> ArtifactoryState:
    return ArtifactoryState(Artifactory("https://art.test/", TOKEN, transport=fake(calls)), tmp_path / "artifacts")


def test_settings_come_from_the_env_then_from_metro_s_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's env first (`ARTIFACTORY_*`, or the names the public JFrog servers take), then `[artifactory]`
    of `~/.metro/config.toml`; nothing configured is said so — a server that starts and fails per call is worse."""
    monkeypatch.setenv("METRO_DIR", str(tmp_path / "metro"))
    for key in ("ARTIFACTORY_URL", "ARTIFACTORY_TOKEN", "JFROG_URL", "JFROG_ACCESS_TOKEN", "ARTIFACTORY_CA_CERT"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ArtifactoryError, match="no Artifactory configured"):
        settings()
    (tmp_path / "metro").mkdir()
    (tmp_path / "metro" / "config.toml").write_text('[artifactory]\nurl = "https://cfg.test/"\ntoken = "from-config"\nca_cert = ""\n')
    assert settings() == ("https://cfg.test/", "from-config", None)
    monkeypatch.setenv("JFROG_URL", "https://env.test")
    monkeypatch.setenv("JFROG_ACCESS_TOKEN", "from-env")
    assert settings() == ("https://env.test", "from-env", None)


@pytest.mark.asyncio
async def test_the_tools_over_a_fake_instance_and_the_bearer_on_every_call(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str | None]] = []
    st = state(tmp_path, calls)
    assert await st.ping() == "ok https://art.test (7.98.1)"
    repos = json.loads(await st.list_repositories("local"))
    assert [r["key"] for r in repos] == ["ngfw.release"]
    listing = json.loads(await st.list_folder("ngfw.release", "pt-ngfw/fix-nat-policy-recheck/3.4.3.28575"))
    assert [c["name"] for c in listing["children"]] == ["pt-ngfw", "pt-ngfw.3.4.3.28575-deb12.tar.gz"]
    assert listing["children"][0] == {"name": "pt-ngfw", "folder": True} and listing["children"][1]["bytes"] == len(TARBALL)
    info = json.loads(await st.item_info("ngfw.release", "/pt-ngfw/x/pt-ngfw.3.4.3.28575-deb12.tar.gz"))
    assert info["checksums"] == {"sha1": SHA1} and info["properties"] == {"build": ["28575"]} and "children" not in info
    found = json.loads(await st.search('items.find({"repo":"ngfw.release"})'))
    assert found[0]["name"].endswith("-deb12.tar.gz") and found[0]["sha1"] == SHA1
    assert calls[:1] == [("GET", "/artifactory/api/system/ping", f"Bearer {TOKEN}")]
    assert all(sent == f"Bearer {TOKEN}" for _, _, sent in calls), calls  # the header rides every request, the one host


@pytest.mark.asyncio
async def test_a_download_streams_into_the_artifacts_dir_and_is_kept_only_on_a_matching_sha1(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str | None]] = []
    st = state(tmp_path, calls)
    path = "pt-ngfw/fix-nat-policy-recheck/3.4.3.28575/pt-ngfw.3.4.3.28575-deb12.tar.gz"
    got = json.loads(await st.download_artifact("ngfw.release", "/" + path, expected_sha1=SHA1.upper()))
    dest = tmp_path / "artifacts" / "ngfw.release" / "pt-ngfw.3.4.3.28575-deb12.tar.gz"
    assert got["path"] == str(dest) and got["bytes"] == len(TARBALL) and got["sha1"] == SHA1 and dest.read_bytes() == TARBALL
    assert not list(dest.parent.glob("*.part"))  # landed by a rename: no half file next to it
    with pytest.raises(ArtifactoryError, match="is not the expected"):
        await st.download_artifact("ngfw.release", path, expected_sha1="0" * 40)
    assert not list(dest.parent.glob("*.part")) and dest.read_bytes() == TARBALL  # the mismatched one went, the old stayed


@pytest.mark.asyncio
async def test_an_error_names_the_path_and_the_status_never_the_token(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str | None]] = []
    st = state(tmp_path, calls)
    with pytest.raises(ArtifactoryError) as missed:
        await st.download_artifact("ngfw.release", "nope/missing.tar.gz")
    assert "HTTP 404" in str(missed) and "nope/missing.tar.gz" in str(missed) and TOKEN not in str(missed)
    assert not (tmp_path / "artifacts").joinpath("ngfw.release", "missing.tar.gz").exists()


def _over_the_fake(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, str, str | None]]) -> None:
    """The configured instance is the fake one, whatever the settings hand `build_server`/`main`."""
    monkeypatch.setenv("JFROG_URL", "https://art.test")
    monkeypatch.setenv("JFROG_ACCESS_TOKEN", TOKEN)
    real = Artifactory

    def with_transport(url: str, token: str, *, ca_cert: str | None = None, transport: Any = None) -> Artifactory:
        return real(url, token, transport=fake(calls))

    monkeypatch.setattr(mod, "Artifactory", with_transport)


@pytest.mark.asyncio
async def test_the_server_registers_the_tools_and_its_errors_are_tool_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str | None]] = []
    _over_the_fake(monkeypatch, calls)
    mcp, _ = build_server(artifacts_dir=tmp_path / "artifacts")
    names = {t.name for t in await mcp.list_tools()}
    assert names == {"ping", "list_repositories", "list_folder", "item_info", "search", "download_artifact"}
    assert (await mcp.call_tool("ping", {})).content[0].text == "ok https://art.test (7.98.1)"  # type: ignore[attr-defined, union-attr]
    with pytest.raises(ToolError, match="HTTP 404"):
        await mcp.call_tool("item_info", {"repo": "ngfw.release", "path": "/nope"})


def test_check_connects_once_and_says_the_version(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """`metro mcp artifactory --check`: one call, one line for a terminal — before a server is trusted with it."""
    calls: list[tuple[str, str, str | None]] = []
    _over_the_fake(monkeypatch, calls)
    assert main(["--check"]) == 0
    assert capsys.readouterr().out.strip() == "ok https://art.test (7.98.1)"
    monkeypatch.setattr(mod, "Artifactory", lambda *a, **k: Artifactory("https://art.test", TOKEN, transport=fake([])))
    monkeypatch.setenv("JFROG_ACCESS_TOKEN", "")  # nothing left to authenticate with
    assert main(["--check"]) == 1 and "no Artifactory configured" in capsys.readouterr().err
