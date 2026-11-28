"""Command-line entry point: `metro [prompt]` one-shot, `metro` REPL, plus verbs
(doctor, sessions, telegram, mcp)."""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import replace
from pathlib import Path

from metro import __version__
from metro.app import Runtime, build_runtime, expand_slash_skill
from metro.config import Config, ConfigError, load_config
from metro.render import Printer, make_terminal_ask
from metro.types import LoopError, TurnFinished

VERBS = ("doctor", "sessions", "telegram", "mcp")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="metro",
        description="A from-scratch LLM agent harness: a Claude-Code-style terminal coding agent.",
    )
    p.add_argument(
        "prompt",
        nargs="*",
        help="one-shot prompt (omit for the REPL; stdin is appended when piped)",
    )
    p.add_argument("--provider", help="provider name from config (default: zai)")
    p.add_argument("--model", help="model id (default: the provider's)")
    p.add_argument("--base-url", help="override the provider's base URL")
    p.add_argument("--max-tokens", type=int, help="max output tokens per response")
    p.add_argument(
        "--cwd", type=Path, default=Path.cwd(), help="working directory (default: current)"
    )
    p.add_argument(
        "--max-turns", type=int, help="stop after N API turns per user turn (default: 50)"
    )
    p.add_argument(
        "--permission-mode",
        choices=("ask", "yolo"),
        help="ask before risky tools (default) or allow all",
    )
    p.add_argument("--no-mcp", action="store_true", help="do not start MCP servers")
    p.add_argument("--no-status", action="store_true", help="hide the status line")
    p.add_argument(
        "--config", type=Path, help="extra config file (default: ~/.config/metro/config.toml)"
    )
    p.add_argument("--version", action="version", version=f"metro {__version__}")
    return p


def apply_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    return replace(
        cfg,
        provider=args.provider or cfg.provider,
        model=args.model or cfg.model,
        base_url=args.base_url or cfg.base_url,
        max_tokens=args.max_tokens or cfg.max_tokens,
        max_turns=args.max_turns or cfg.max_turns,
        permission_mode=args.permission_mode or cfg.permission_mode,
        no_mcp=cfg.no_mcp or args.no_mcp,
        no_status=cfg.no_status or args.no_status,
    )


def load_cfg(args: argparse.Namespace) -> Config:
    cfg = load_config([args.config] if args.config else ())
    return apply_overrides(cfg, args)


async def run_oneshot(
    cfg: Config, prompt: str, cwd: Path, *, runtime: Runtime | None = None
) -> int:
    rt = runtime or build_runtime(cfg, cwd)
    printer = Printer(
        context_limit=rt.cfg.active_provider().context_limit,
        ask=make_terminal_ask(rt.loop.permissions),
    )
    prompt = expand_slash_skill(rt, prompt)
    code = 0
    try:
        async for ev in rt.loop.run_turn(prompt):
            if isinstance(ev, LoopError):
                code = 1
            elif isinstance(ev, TurnFinished) and ev.cancelled:
                code = 130
            await printer.handle(ev)
    finally:
        await rt.aclose()
    return code


def _piped_stdin() -> str:
    if sys.stdin.isatty():
        return ""
    try:
        return sys.stdin.read()
    except (OSError, ValueError):
        return ""


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in VERBS:
        return _verb(argv)
    args = build_parser().parse_args(argv)
    try:
        cfg = load_cfg(args)
    except ConfigError as e:
        print(f"metro: {e}", file=sys.stderr)
        return 2
    prompt = " ".join(args.prompt).strip()
    if not prompt:
        if sys.stdin.isatty():
            from metro.repl import Repl

            try:
                return asyncio.run(Repl(cfg, args.cwd).run())
            except KeyboardInterrupt:
                return 130
            except ConfigError as e:
                print(f"metro: {e}", file=sys.stderr)
                return 2
        prompt = _piped_stdin().strip()
        if not prompt:
            print("metro: empty prompt", file=sys.stderr)
            return 2
    else:
        extra = _piped_stdin().strip()
        if extra:
            prompt = f"{prompt}\n\n{extra}"
    try:
        return asyncio.run(run_oneshot(cfg, prompt, args.cwd))
    except KeyboardInterrupt:
        return 130
    except ConfigError as e:
        print(f"metro: {e}", file=sys.stderr)
        return 2


def _verb(argv: list[str]) -> int:
    verb, rest = argv[0], argv[1:]
    if verb == "doctor":
        from metro import doctor

        p = build_parser()
        p.add_argument("--verbose", action="store_true", help="print full event dumps")
        ns, _ = p.parse_known_args(rest)
        try:
            cfg = load_cfg(ns)
        except ConfigError as e:
            print(f"metro: {e}", file=sys.stderr)
            return 2
        return asyncio.run(doctor.run(cfg, verbose=getattr(ns, "verbose", False), cwd=ns.cwd))
    phase = {"sessions": 4, "telegram": 7, "mcp": 6}[verb]
    print(f"metro: '{verb}' arrives in phase {phase}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
