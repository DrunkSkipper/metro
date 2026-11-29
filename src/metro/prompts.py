"""System prompt pieces. Composed once per session and frozen: no per-request timestamps, so the
cached prefix (instructions, skills list, memory index) stays stable."""

from __future__ import annotations

import datetime as dt
import platform
import shutil
import subprocess
from pathlib import Path

BASE_SYSTEM_PROMPT = """\
You are metro, an interactive coding agent running in the user's terminal. You work on real
repositories with real tools: read files before changing them, prefer small targeted edits, run
tests and commands to verify instead of guessing, and report outcomes faithfully — if something
fails or was skipped, say so plainly.

Working rules:
- Be concise and direct. Lead with the answer or the result; explain only what is not obvious.
- Use tools for anything you cannot know from the conversation (file contents, command output,
  current state). Never invent file contents or command results.
- Make independent read-only calls in parallel; wait for results before dependent steps.
- Do not commit, push, publish, send messages or change anything outside the working directory
  unless the user asked for it in this conversation.
- The instructions files below (CLAUDE.md) are the user's standing instructions: follow them.
- Ask a short clarifying question only when the next step genuinely depends on the answer.
"""

MEMORY_CONTRACT = """\
# Memory

You have a persistent file-based memory directory (one file per fact, with frontmatter):

    {memory_dir}

Each memory file looks like:

    ---
    name: <short-kebab-case-slug>
    description: <one-line summary, used to decide relevance during recall>
    metadata:
      type: user | feedback | project | reference
    ---

    <the fact; for feedback/project, follow with **Why:** and **How to apply:** lines>

- `user`: who the user is (role, expertise, preferences). `feedback`: guidance on how to work,
  corrections and confirmed approaches, with the why. `project`: ongoing work, goals, constraints
  not derivable from the code. `reference`: pointers to external resources (URLs, dashboards,
  tickets).
- The index `MEMORY.md` in that directory is loaded below at the start of every session: one
  pointer line per memory (`- [Title](file.md) — hook`). Add a pointer whenever you write a file.
- Before saving, check for an existing file that covers it; update rather than duplicate; delete
  memories that turn out to be wrong. Do not save what the repo already records or what only
  matters to this conversation.
- Read individual memory files with `read_file` when they look relevant; write them with
  `write_file`/`edit_file` — the memory directory never triggers permission prompts.
"""

SUMMARY_PROMPT = """\
You are summarizing the earlier part of a coding-agent session so the agent can continue with a
smaller context. Keep every fact the agent still needs; drop chatter. Write plain markdown with
exactly these sections, each a bullet list (omit nothing, write "none" where empty):

## Goal
## Decisions & constraints
## Files touched
- <path>: <what changed>
## Commands run & results
## Open tasks
## Exact identifiers to remember
(file paths, branch names, ticket ids, error strings — verbatim)
"""


def git_branch(cwd: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    branch = out.stdout.strip()
    return branch if out.returncode == 0 and branch else None


def environment_block(
    cwd: Path, *, frontend: str = "terminal", now: dt.datetime | None = None
) -> str:
    now = now or dt.datetime.now()
    branch = git_branch(cwd)
    lines = [
        "# Environment",
        f"- Working directory: {cwd}",
        f"- Platform: {platform.system()} {platform.release()} ({platform.machine()})",
        f"- Date: {now:%Y-%m-%d}",
        f"- Frontend: {frontend} (terminal)"
        if frontend == "terminal"
        else f"- Frontend: {frontend}",
    ]
    if branch:
        lines.append(f"- Git branch: {branch}")
    if shutil.which("rg"):
        lines.append(
            "- Search: ripgrep (`rg`) is installed — use `rg`, not `grep`, in shell commands; "
            "the `grep` tool is rg-backed"
        )
    else:
        lines.append("- Search: no ripgrep installed; the `grep` tool uses its Python fallback")
    return "\n".join(lines) + "\n"


def skills_block(skills: list[tuple[str, str]]) -> str:
    if not skills:
        return ""
    lines = [
        "# Skills",
        "Available skills, loaded on demand with the `Skill` tool (also `/name args`):",
    ]
    lines.extend(f"- {name}: {desc}" for name, desc in skills)
    return "\n".join(lines) + "\n"


def compose_system_prompt(
    *,
    cwd: Path,
    instructions: str,
    memory_dir: Path,
    memory_index: str | None,
    skills: list[tuple[str, str]],
    frontend: str = "terminal",
    now: dt.datetime | None = None,
) -> str:
    parts = [BASE_SYSTEM_PROMPT, environment_block(cwd, frontend=frontend, now=now)]
    if instructions.strip():
        parts.append(instructions.strip() + "\n")
    parts.append(MEMORY_CONTRACT.format(memory_dir=memory_dir))
    if memory_index:
        parts.append("# Memory index (MEMORY.md)\n\n" + memory_index.strip() + "\n")
    block = skills_block(skills)
    if block:
        parts.append(block)
    return "\n".join(parts)
