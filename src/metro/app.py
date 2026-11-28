"""Wiring: config -> provider, instructions/memory/skills -> frozen system prompt, session, loop.

Everything a frontend (one-shot, REPL, Telegram) needs to get a running AgentLoop.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from metro.config import Config, ProviderConfig
from metro.instructions import (
    load_instructions,
    load_memory_index,
    memory_dir,
    render_instructions,
)
from metro.loop import AgentLoop
from metro.prompts import compose_system_prompt
from metro.provider import AnthropicProvider
from metro.session import SessionStore
from metro.tools import ToolContext, ToolRegistry


@dataclass
class Runtime:
    cfg: Config
    cwd: Path
    provider: AnthropicProvider
    session: SessionStore
    loop: AgentLoop
    system_prompt: str
    skills: list[tuple[str, str]]

    async def aclose(self) -> None:
        await self.provider.close()
        self.session.close()


def build_provider(cfg: Config, pc: ProviderConfig | None = None) -> AnthropicProvider:
    pc = pc or cfg.active_provider()
    key = pc.resolve_key()
    auth = {"auth_token": key} if pc.auth == "bearer" else {"api_key": key}
    return AnthropicProvider(
        base_url=pc.base_url, cache_control=pc.cache_control, thinking=pc.thinking, **auth
    )


def project_roots(cfg: Config, cwd: Path) -> list[Path]:
    return [cwd.resolve(), memory_dir(cwd).resolve(), *[p.resolve() for p in cfg.write_roots]]


def build_context(cfg: Config, cwd: Path) -> ToolContext:
    return ToolContext(root=cwd.resolve(), write_roots=project_roots(cfg, cwd))


def build_skills(cfg: Config, cwd: Path) -> list[tuple[str, str]]:
    return []  # phase 2: SkillRegistry.discover()


def build_tools(cfg: Config, cwd: Path, ctx: ToolContext) -> ToolRegistry:
    return ToolRegistry()  # phase 2: files/search/bash/Skill; phase 6: MCP tools


def build_permissions(cfg: Config):
    return None


def compose_prompt(
    cfg: Config,
    cwd: Path,
    *,
    frontend: str = "terminal",
    now: dt.datetime | None = None,
) -> str:
    docs = load_instructions(cwd)
    return compose_system_prompt(
        cwd=cwd,
        instructions=render_instructions(docs),
        memory_dir=memory_dir(cwd),
        memory_index=load_memory_index(cwd),
        skills=build_skills(cfg, cwd),
        frontend=frontend,
        now=now,
    )


def build_runtime(
    cfg: Config,
    cwd: Path,
    *,
    frontend: str = "terminal",
    chat_id: str | None = None,
    messages: list | None = None,
    session: SessionStore | None = None,
    system_prompt: str | None = None,
    provider: AnthropicProvider | None = None,
    on_activity: Callable[[str | None], None] | None = None,
) -> Runtime:
    cwd = cwd.resolve()
    pc = cfg.active_provider()
    provider = provider or build_provider(cfg, pc)
    system_prompt = system_prompt or compose_prompt(cfg, cwd, frontend=frontend)
    session = session or SessionStore.create(
        cwd=cwd,
        model=pc.model,
        provider=pc.name,
        system_prompt=system_prompt,
        frontend=frontend,
        chat_id=chat_id,
    )
    ctx = build_context(cfg, cwd)
    skills = build_skills(cfg, cwd)
    loop = AgentLoop(
        provider=provider,
        model=pc.model,
        fast_model=pc.fast_model,
        system=system_prompt,
        session=session,
        tools=build_tools(cfg, cwd, ctx),
        permissions=build_permissions(cfg),
        compactor=None,  # phase 5
        context=ctx,
        max_turns=cfg.max_turns,
        max_tokens=pc.max_tokens,
        prices=cfg.prices,
        messages=messages,
        on_activity=on_activity,
    )
    return Runtime(
        cfg=cfg,
        cwd=cwd,
        provider=provider,
        session=session,
        loop=loop,
        system_prompt=system_prompt,
        skills=skills,
    )
