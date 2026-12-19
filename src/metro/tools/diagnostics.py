"""`Diagnostics` — a file's diagnostics from the project's own tool, a cheaper look than its check (N8,
2026-12-19).

The lever is a tree whose check is long: on pt-ngfw no check had run through metro, and `clangd --check`
of the file a crash path runs through found a real type error in 8.7 s, no build — 0.13 s on a small
header. A live LSP session was measured first and was the slower shape (12.8 s a `didChange`; its
background index hung the first answer for minutes), so this is a one-shot command, declared by the
project (`config.project_diagnostics`: `diagnostics` in its settings files, `{file}` and `{root}` in
it, read only where trusted, as the check is).

The contract:

- **A declared command, run as the check is.** The command is the project's, never the model's: the
  call names a file, the tool substitutes it — a path resolved inside the tree (`ctx.resolve_read`),
  a kept path refused as a `Read`'s is, shell-quoted — and hands the line to `Bash.run`: the same
  sandbox question, the same cut, the same cancel, the same `kind="check"` (a `check` record).
- **Not read-only.** It is a subprocess of the project's choosing: the policy judges it as the check's
  own run — unasked in the worktree's modes, refused in read-only and plan.
- **The result** is the tool's output as it came, its diagnostics' lines first (`file:line:col:
  severity: message` — the shape every compiler and clangd speak) and the tool's own noise last; the
  model reads the file at the line with `Read`.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

from metro.tools import ToolContext, ToolOutput, schema
from metro.tools.bash import Bash

DIAG_LINE = re.compile(r"^(?P<where>\S+?:\d+:\d+:) (?P<sev>fatal error|error|warning|note): ")  # a compiler's line:
# `path:line:col: severity: message` — the shape clangd, gcc, clang and rustc speak. A config file's own complaint
# (`.clang-format:12:3: error:`) has the numbers too: it is kept out by the file — a diagnostic leads with the file asked for


class Diagnostics:
    name = "Diagnostics"
    is_read_only = False  # a subprocess of the project's choosing: the check's own standing, not a read's
    description = (
        "Run the project's diagnostics command on one file — a compiler's or a language server's look, "
        "without a build: a typo, an unused include, a type error at a line. Far cheaper than the check "
        "where the check is long (a C++ tree: seconds against minutes), so run it after an edit and "
        "before the check. Offered only where the project declares the command; its result is the "
        "diagnostics' lines (file:line:col: severity: message) — then read the file at the line."
    )
    input_schema = schema(
        {
            "file": {"type": "string", "description": "the file, relative to the tree's root"},
        },
        ["file"],
    )

    def __init__(self, command: str, bash: Bash | None = None) -> None:
        self.command = " ".join(command.split())
        self.bash = bash  # the runner: the session's own Bash (its sandbox, its cut), or a bare one in a test

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        name = str(args.get("file") or "").strip()
        if not name:
            return ToolOutput("Diagnostics: no file named", is_error=True)
        if (kept := ctx.denied(name)) is not None:
            return ToolOutput(f"Diagnostics: {name} is kept from this session ({kept})", is_error=True)
        try:
            path = ctx.resolve_read(name)
        except Exception as e:
            return ToolOutput(f"Diagnostics: cannot resolve {name} — {e}", is_error=True)
        if not path.is_file():
            return ToolOutput(f"Diagnostics: not a file — {path}", is_error=True)
        try:
            relative = path.relative_to(ctx.root).as_posix()
        except ValueError:
            relative = path.as_posix()  # outside the tree (a write root): the command takes the whole path
        line = self.command.format(file=shlex.quote(relative), root=shlex.quote(ctx.root.as_posix()))
        out = await (self.bash or Bash()).run({"command": line}, ctx)
        if out.is_error and not out.content:
            return out
        lines = out.content.splitlines()
        found = [ln for ln in lines if (m := DIAG_LINE.match(ln)) and _names_file(m["where"], relative, path)]
        if not found:
            return out  # the tool's own words (its version, a usage, a failure) are the whole answer
        head, tail = found, [ln for ln in lines if ln not in found]
        content = "\n".join([*head, "", *(ln for ln in tail if ln.strip())]).rstrip("\n")
        content += f"\n[{len(found)} diagnostic{'s' if len(found) != 1 else ''} · {relative}]"
        return ToolOutput(
            content, is_error=out.is_error, truncated=out.truncated, summary=f"{len(found)} diagnostics · {relative}", kind=out.kind
        )


def _names_file(where: str, relative: str, path: Path) -> bool:
    """A diagnostic's `path:line:col:` leads with the file asked for, in any spelling a tool prints it — the
    tree-relative one the command was given, the absolute one (clangd prints the whole path), a `./` one; a
    config file's own complaint (`.clang-format:12:3:`) names another file and stays out."""
    lead = where.rstrip(":").rsplit(":", 2)[0]  # `path:line:col:` — its trailing colon off, the path is all before `line`'s
    lead = shlex.split(lead)[0] if lead else lead  # as the shell was given it, quotes and all (a tool may echo its argument back)
    for spelling in (relative, path.as_posix(), "./" + relative):
        if lead == spelling or lead.endswith("/" + spelling.lstrip("./")):
            return True
    return False
