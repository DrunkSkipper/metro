"""`metro mcp artifactory`: a read-only MCP server over one JFrog Artifactory (stdio).

    metro mcp artifactory [--check]

Where it connects — the first that is set: its environment (`ARTIFACTORY_URL` / `ARTIFACTORY_TOKEN`, or the
names the public JFrog servers take, `JFROG_URL` / `JFROG_ACCESS_TOKEN`, as an `env` of the server's entry in
`mcp.json`), then `[artifactory]` in `~/.metro/config.toml` (`url`, `token`, optional `ca_cert`). The token
goes to that one host as a Bearer and to nothing else: an error names the method, the path and the status.

The tools: `ping`, `list_repositories`, `list_folder`, `item_info`, `search` (AQL) and `download_artifact` —
the last streams into `<cwd>/.metro/artifacts/<repo>/<name>` and reports the size and the sha1 it read, so a
large artifact is fetched where the analysis runs instead of through a one-shot script (the user, 2026-12-18:
"we should go with artifactory mcp, not a one-shot script"; the npm servers were a dead end: JFrog's own is
abandoned, needs a git spec npm refuses, and cannot download). Nothing here writes to Artifactory.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from metro import __version__
from metro.config import metro_dir

API_TIMEOUT_S = 30.0
DOWNLOAD_TIMEOUT_S = 3600.0
MAX_RESULTS = 1000

# a stdio server's stderr is the client's log: httpx2 would put every request's URL there
for _name in ("httpx2", "httpx", "mcp"):
    logging.getLogger(_name).setLevel(logging.WARNING)
ENV_PAIRS = (("ARTIFACTORY_URL", "ARTIFACTORY_TOKEN"), ("JFROG_URL", "JFROG_ACCESS_TOKEN"))


class ArtifactoryError(Exception):
    """A failed call: the method's path and the status, with the body's first line — never the token."""


def settings() -> tuple[str, str, str | None]:
    """`(url, token, ca_cert)`: the environment first, then `[artifactory]` of metro's config."""
    for url_key, token_key in ENV_PAIRS:
        url, token = os.environ.get(url_key, "").strip(), os.environ.get(token_key, "").strip()
        if url and token:
            return url, token, os.environ.get("ARTIFACTORY_CA_CERT", "").strip() or None
    try:
        data = tomllib.loads((metro_dir() / "config.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    table = data.get("artifactory") if isinstance(data.get("artifactory"), dict) else {}
    url, token = str(table.get("url") or "").strip(), str(table.get("token") or "").strip()
    if url and token:
        return url, token, str(table.get("ca_cert") or "").strip() or None
    raise ArtifactoryError(
        "no Artifactory configured: set ARTIFACTORY_URL and ARTIFACTORY_TOKEN (the server's env), "
        "or [artifactory] url/token in ~/.metro/config.toml"
    )


class Artifactory:
    """The REST API of one instance over httpx2: every request carries the Bearer."""

    def __init__(self, url: str, token: str, *, ca_cert: str | None = None, transport: Any = None) -> None:
        self.url = url.rstrip("/")
        self._transport = transport
        self._client: httpx2.AsyncClient | None = None
        self._headers = {"Authorization": f"Bearer {token}", "User-Agent": f"metro/{__version__}"}
        self._verify: Any = ca_cert or True

    def client(self) -> httpx2.AsyncClient:
        if self._client is None:
            self._client = httpx2.AsyncClient(timeout=API_TIMEOUT_S, transport=self._transport, verify=self._verify)
        return self._client

    def _api(self, path: str) -> str:
        return f"{self.url}/artifactory/api/{path}"

    async def _text(self, method: str, path: str, *, content: bytes | None = None, params: dict[str, Any] | None = None) -> str:
        try:
            r = await self.client().request(method, path, content=content, params=params, headers=self._headers)
        except httpx2.HTTPError as e:
            raise ArtifactoryError(f"{method} {path}: {type(e).__name__}") from e
        if r.status_code >= 400:
            raise ArtifactoryError(f"{method} {path}: HTTP {r.status_code} — {' '.join(r.text.split())[:200]}")
        return r.text

    async def _json(self, method: str, path: str, **kw: Any) -> Any:
        text = await self._text(method, path, **kw)
        try:
            return json.loads(text) if text.strip() else None
        except ValueError as e:
            raise ArtifactoryError(f"{method} {path}: not json — {' '.join(text.split())[:200]}") from e

    async def version(self) -> str:
        await self._text("GET", self._api("system/ping"))
        info = await self._json("GET", self._api("system/version"))
        return str((info or {}).get("version") or "?")

    async def repositories(self) -> list[dict[str, Any]]:
        repos = await self._json("GET", self._api("repositories"))
        return [r for r in repos or [] if isinstance(r, dict)]

    async def storage(self, repo: str, path: str, *, depth: int = 1, properties: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {"depth": depth}
        if properties:
            params["properties"] = ""
        data = await self._json("GET", self._api(f"storage/{repo}/{path}"), params=params)
        return data or {}

    async def aql(self, query: str, limit: int) -> list[dict[str, Any]]:
        data = await self._json("POST", self._api("search/aql"), content=query.encode())
        return [r for r in (data or {}).get("results", []) if isinstance(r, dict)][:limit]

    async def download(self, repo: str, path: str, dest: Path, expected_sha1: str = "") -> dict[str, Any]:
        url = f"{self.url}/artifactory/{repo}/{path}"
        digest, size, t0 = hashlib.sha1(), 0, time.monotonic()
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        try:
            async with self.client().stream("GET", url, headers=self._headers, timeout=DOWNLOAD_TIMEOUT_S) as r:
                if r.status_code >= 400:
                    await r.aread()
                    raise ArtifactoryError(f"GET {repo}/{path}: HTTP {r.status_code} — {' '.join(r.text.split())[:200]}")
                with part.open("wb") as f:
                    async for chunk in r.aiter_bytes(1 << 20):
                        f.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
        except httpx2.HTTPError as e:
            raise ArtifactoryError(f"GET {repo}/{path}: {type(e).__name__}") from e
        sha1 = digest.hexdigest()
        if expected_sha1 and sha1.lower() != expected_sha1.lower():
            part.unlink(missing_ok=True)
            raise ArtifactoryError(f"GET {repo}/{path}: sha1 {sha1} is not the expected {expected_sha1} — not kept")
        part.replace(dest)
        return {"path": str(dest), "bytes": size, "sha1": sha1, "seconds": round(time.monotonic() - t0, 1)}


def _dump(value: Any) -> str:
    return json.dumps(value, indent=1, ensure_ascii=False)


def _clean(path: str) -> str:
    return "/" + "/".join(p for p in path.split("/") if p and p not in (".", ".."))


class ArtifactoryState:
    """The tool bodies over one `Artifactory`; a server is the state plus a transport."""

    def __init__(self, api: Artifactory, artifacts_dir: Path | None = None) -> None:
        self.api = api
        self.artifacts_dir = artifacts_dir or Path(os.environ.get("ARTIFACTORY_ARTIFACTS_DIR") or ".metro/artifacts")

    async def ping(self) -> str:
        return f"ok {self.api.url} ({await self.api.version()})"

    async def list_repositories(self, rtype: str = "", package_type: str = "") -> str:
        """`rtype`: local, remote, virtual, federated, distribution."""
        rows = [
            {"key": r.get("key"), "type": r.get("type"), "packageType": r.get("packageType"), "url": r.get("url")}
            for r in await self.api.repositories()
            if (not rtype or r.get("type") == rtype) and (not package_type or r.get("packageType") == package_type)
        ]
        return _dump(rows)

    async def list_folder(self, repo: str, path: str = "/", depth: int = 1) -> str:
        """A folder's children: folders first, files with size and modified time."""
        path = _clean(path)
        data = await self.api.storage(repo, path, depth=1)
        children = [c for c in data.get("children", []) if isinstance(c, dict)]
        # the files' size and time from one AQL over the folder — a path-only query: JFrog 7.146's parser
        # rejects a `"name": [a, b]` with more than one value, and an AQL path has no leading slash
        sizes: dict[str, dict[str, Any]] = {}
        if any(not c.get("folder") for c in children):
            query = (
                f'items.find({{ "repo": {json.dumps(repo)}, "path": {json.dumps(path.strip("/") or ".")} }})'
                '.include("name", "size", "modified")'
            )
            sizes = {r.get("name"): r for r in await self.api.aql(query, MAX_RESULTS)}
        rows = []
        for c in children:
            name = c.get("uri", "").lstrip("/")
            if c.get("folder"):
                rows.append({"name": name, "folder": True})
            else:
                meta = sizes.get(name, {})
                rows.append({"name": name, "bytes": meta.get("size"), "modified": meta.get("modified")})
        return _dump({"repo": repo, "path": path, "children": rows})

    async def item_info(self, repo: str, path: str) -> str:
        """Metadata of one item: size, checksums, who created and modified it, its properties, the download uri."""
        data = await self.api.storage(repo, _clean(path), depth=0, properties=True)
        keep = (
            "repo",
            "path",
            "created",
            "created_by",
            "last_modified",
            "modified_by",
            "last_updated",
            "size",
            "mime_type",
            "checksums",
            "downloadUri",
            "properties",
        )
        return _dump({k: data.get(k) for k in keep if k in data})

    async def search(self, query: str, limit: int = 100) -> str:
        """An AQL `items.find(...)`; each result's repo, path, name, size, modified."""
        rows = [
            {k: r.get(k) for k in ("repo", "path", "name", "size", "modified", "sha1") if k in r}
            for r in await self.api.aql(query, max(1, min(limit, MAX_RESULTS)))
        ]
        return _dump(rows)

    async def download_artifact(self, repo: str, path: str, dest_dir: str = "", expected_sha1: str = "") -> str:
        """Stream an artifact into `<cwd>/.metro/artifacts/<repo>/<name>` (or `dest_dir`), atomically; where it
        landed, its size, its sha1 — and when `expected_sha1` is given, kept only on a match."""
        path = _clean(path)
        root = Path(dest_dir) if dest_dir else self.artifacts_dir
        dest = root / repo / path.rsplit("/", 1)[-1]
        return _dump(await self.api.download(repo, path.lstrip("/"), dest, expected_sha1))


async def _run(body: Any) -> str:
    try:
        return await body
    except ArtifactoryError as e:
        raise ToolError(f"error: {e}") from e


def build_server(api: Artifactory | None = None, artifacts_dir: Path | None = None) -> tuple[MCPServer, ArtifactoryState]:
    url, token, ca_cert = settings()
    state = ArtifactoryState(api or Artifactory(url, token, ca_cert=ca_cert), artifacts_dir)
    mcp = MCPServer("artifactory", version=__version__)

    @mcp.tool(name="ping", description="Is this Artifactory reachable with the configured token; its version.")
    async def ping() -> str:
        return await _run(state.ping())

    @mcp.tool(
        name="list_repositories",
        description=(
            "List the repositories the token can read: key, type (local/remote/virtual), package type, url. "
            "Optional filters: `rtype`, `package_type`."
        ),
    )
    async def list_repositories(rtype: str = "", package_type: str = "") -> str:
        return await _run(state.list_repositories(rtype, package_type))

    @mcp.tool(
        name="list_folder",
        description="A folder's children in a repository (`repo`, `path`): folders first, then files with size and modified time.",
    )
    async def list_folder(repo: str, path: str = "/", depth: int = 1) -> str:
        return await _run(state.list_folder(repo, path, depth))

    @mcp.tool(
        name="item_info",
        description="One artifact's metadata (`repo`, `path`): size, sha1/sha256 checksums, created/modified, properties, download uri.",
    )
    async def item_info(repo: str, path: str) -> str:
        return await _run(state.item_info(repo, path))

    @mcp.tool(
        name="search",
        description=(
            'Run an AQL items.find(...) query, e.g. items.find({"repo":"ngfw.release","path":{"$match":"**28575*"}}). '
            "Results carry repo, path, name, size, modified. `limit` caps them (default 100)."
        ),
    )
    async def search(query: str, limit: int = 100) -> str:
        return await _run(state.search(query, limit))

    @mcp.tool(
        name="download_artifact",
        description=(
            "Download an artifact (`repo`, `path`) into this project's .metro/artifacts/<repo>/ (or `dest_dir`), "
            "streamed and verified; returns where it landed, its size and sha1. Optional `expected_sha1`."
        ),
    )
    async def download_artifact(repo: str, path: str, dest_dir: str = "", expected_sha1: str = "") -> str:
        return await _run(state.download_artifact(repo, path, dest_dir, expected_sha1))

    return mcp, state


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="metro mcp artifactory")
    p.add_argument("--check", action="store_true", help="connect once, say the version, and exit (no stdio loop)")
    args = p.parse_args(argv)
    if args.check:
        try:
            url, token, ca_cert = settings()
            line = asyncio.run(ArtifactoryState(Artifactory(url, token, ca_cert=ca_cert)).ping())
        except (ArtifactoryError, httpx2.HTTPError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(line)
        return 0
    mcp, _ = build_server()
    mcp.run(transport="stdio")
    return 0
