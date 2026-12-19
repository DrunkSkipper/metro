"""Command-line entry point: `metro [prompt]` one-shot, `metro` REPL, plus verbs
(doctor, sessions, telegram, mcp)."""

from __future__ import annotations

import argparse
import asyncio
import os
import select
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from metro import __version__
from metro.app import Runtime, build_runtime, expand_slash, resume_runtime
from metro.config import EFFORT_LEVELS, PERMISSION_MODES, Config, ConfigError, load_config, repo_home
from metro.render import Printer, make_terminal_ask, make_terminal_question
from metro.session import SessionError, find_session
from metro.types import TurnFacts
from metro.worktree import Worktree, WorktreeError
from metro.worktree import create as create_worktree
from metro.worktree import linked as worktree_linked
from metro.worktree import status as worktree_status

if TYPE_CHECKING:
    from rich.console import Console

VERBS = ("doctor", "sessions", "stats", "telegram", "mcp", "sandbox", "schedule")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="metro",
        description="A from-scratch LLM agent harness: a Claude-Code-style terminal coding agent.",
        allow_abbrev=False,  # `--session` must stay gone: with --sessions here, argparse would take it for that
    )
    p.add_argument(
        "prompt",
        nargs="*",
        help="one-shot prompt (omit for the REPL; stdin is appended when piped)",
    )
    p.add_argument("--provider", help="provider name from config (default: zai)")
    p.add_argument("--model", help="model id (default: the provider's)")
    p.add_argument(
        "--auto-mode-model",
        help="the auto-mode permission classifier's model (default: the provider's auto_mode_model, else its fast model)",
    )
    p.add_argument(
        "--auto-mode-shadow",
        help="a provider's name: the classifier's every call is also sent there, never deciding — its verdicts are learning data",
    )
    p.add_argument(
        "--auto-mode-shadow-json",
        action="store_true",
        help="the shadow's answer forced to the verdict's JSON, no thinking before it (a local qwen3: seconds, not minutes)",
    )
    p.add_argument("--base-url", help="override the provider's base URL")
    p.add_argument("--max-tokens", type=int, help="max output tokens per response")
    p.add_argument(
        "--effort",
        choices=EFFORT_LEVELS,
        help="reasoning effort (output_config.effort; Ctrl-T opens its slider in the REPL)",
    )
    p.add_argument("--cwd", type=Path, default=Path.cwd(), help="working directory (default: current)")
    p.add_argument(
        "--worktree",
        nargs="?",
        const="",
        default=None,
        metavar="NAME",
        help="the rest of the session in a git worktree of its own (metro/NAME, from HEAD); /exit asks what to do with it",
    )
    p.add_argument("--max-turns", type=int, help="stop after N API turns per user turn (default: no cap)")
    p.add_argument(
        "--keep-thinking-turns",
        type=int,
        help="send the thinking of the last N turns only; older turns' is left out (default: 1; 0 sends all)",
    )
    p.add_argument(
        "--keep-results-turns",
        type=int,
        help="send the tool results of the last N turns in full; older ones keep their first lines (default: 2; 0 sends all)",
    )
    p.add_argument(
        "--keep-input-turns",
        type=int,
        help="send the call inputs of the last N turns in full; an older big one keeps its head (default: 2; 0 sends all)",
    )
    p.add_argument("--max-agents", type=int, help="sub-agents running at a time (default: 4); more wait")
    p.add_argument("--max-agent-turns", type=int, help="steps a sub-agent may take at most (default: 60)")
    p.add_argument("--max-tool-calls", type=int, help="stop the turn on a response with more tool calls (default 32; 0 = off)")
    p.add_argument(
        "-p",
        "--permission-mode",
        choices=PERMISSION_MODES,
        help=(
            "auto: a classifier model approves safe calls (default); ask: always prompt; yolo: never ask; "
            "read-only: only read-only tools run; plan: nothing changes until the model's plan is approved"
        ),
    )
    p.add_argument(
        "--resume",
        metavar="ID",
        nargs="?",
        const="latest",
        help="resume a session: id, id prefix, its random half (ea475601) or 'latest'; with no id, the latest for this directory",
    )
    p.add_argument("--no-mcp", action="store_true", help="do not start MCP servers")
    p.add_argument("--no-hooks", action="store_true", help="do not run the lifecycle hooks")
    p.add_argument("--no-telegram", action="store_true", help="REPL: do not receive Telegram messages (the daemon configured)")
    p.add_argument("--no-sandbox", action="store_true", help="Bash runs on the host, in no container")
    p.add_argument(
        "--debug",
        action="store_true",
        help="log every provider request to ~/.metro/logs/wire.log: its shape, its time and its usage, never a body",
    )
    p.add_argument(
        "--output-format",
        choices=("text", "json"),
        default="text",
        help="json: the turn as JSON lines on stdout, in Claude Code's stream-json shapes (a result line ends each turn)",
    )
    p.add_argument(
        "--input-format",
        choices=("text", "json"),
        default="text",
        help="json: stdin's JSON lines answer the asks and start further turns until EOF (needs --output-format json)",
    )
    p.add_argument("--no-status", action="store_true", help="hide the status line")
    p.add_argument("--no-clear", action="store_true", help="REPL: do not clear the screen at start")
    p.add_argument(
        "--scroll",
        choices=("metro", "terminal"),
        default=None,
        help=(
            "REPL: who scrolls the conversation — metro (a window over the message list: the wheel and the keys are metro's; default) "
            "or the terminal's scrollback"
        ),
    )
    p.add_argument(
        "--no-auto-restart", action="store_true", help="REPL: no automatic restart after a turn that changed metro's own sources"
    )
    p.add_argument(
        "--sessions",
        nargs="?",
        const="here",
        default=None,
        metavar="all",
        help="list the sessions of this directory (`--sessions all`: every one) and exit — no REPL, no config, no provider",
    )
    p.add_argument("--config", type=Path, help="extra config file (default: ~/.metro/config.toml)")
    p.add_argument("--version", action="version", version=f"metro {__version__}")
    return p


def apply_overrides(cfg: Config, args: argparse.Namespace) -> Config:
    return replace(
        cfg,
        provider=args.provider or cfg.provider,
        model=args.model or cfg.model,
        auto_mode_model=args.auto_mode_model or cfg.auto_mode_model,
        auto_mode_shadow=args.auto_mode_shadow or cfg.auto_mode_shadow,
        auto_mode_shadow_json=args.auto_mode_shadow_json or cfg.auto_mode_shadow_json,
        base_url=args.base_url or cfg.base_url,
        max_tokens=args.max_tokens or cfg.max_tokens,
        effort=args.effort or cfg.effort,
        max_turns=args.max_turns or cfg.max_turns,
        max_tool_calls=args.max_tool_calls if args.max_tool_calls is not None else cfg.max_tool_calls,
        keep_thinking_turns=args.keep_thinking_turns if args.keep_thinking_turns is not None else cfg.keep_thinking_turns,
        keep_results_turns=args.keep_results_turns if args.keep_results_turns is not None else cfg.keep_results_turns,
        keep_input_turns=args.keep_input_turns if args.keep_input_turns is not None else cfg.keep_input_turns,
        max_agents=args.max_agents if args.max_agents is not None else cfg.max_agents,
        max_agent_turns=args.max_agent_turns if args.max_agent_turns is not None else cfg.max_agent_turns,
        permission_mode=args.permission_mode or cfg.permission_mode,
        no_mcp=cfg.no_mcp or args.no_mcp,
        no_hooks=cfg.no_hooks or args.no_hooks,
        no_telegram=cfg.no_telegram or args.no_telegram,
        no_status=cfg.no_status or args.no_status,
        debug=cfg.debug or args.debug,
        clear_screen=cfg.clear_screen and not args.no_clear,
        auto_restart=cfg.auto_restart and not args.no_auto_restart,
        scroll=args.scroll or cfg.scroll,
    )


def load_cfg(args: argparse.Namespace) -> Config:
    cfg = load_config([args.config] if args.config else ())
    return apply_overrides(cfg, args)


async def run_oneshot(
    cfg: Config,
    prompt: str,
    cwd: Path,
    *,
    runtime: Runtime | None = None,
    output_format: str = "text",
    input_format: str = "text",
    stdin: TextIO | None = None,
) -> int:
    """One prompt, one turn (`--output-format json`: the turn as JSON lines, `json_ui`; with `--input-format
    json` the driver's stdin starts the turns and answers the asks — an empty prompt then waits for its
    first line)."""
    rt = runtime or build_runtime(cfg, cwd)
    try:
        for note in await rt.connect_mcp():
            print(f"metro: {note}", file=sys.stderr)
        expanded = None
        if prompt:  # with `--input-format json` the first turn may be the driver's first line
            # a `/skill` or an MCP `/server:prompt` as the prompt: resolved once the servers are up (it may ask one)
            expanded = await expand_slash(rt, prompt)
            if expanded is None:
                print(f"metro: unknown command or skill: {prompt.split()[0]} — a skill, or /server:prompt", file=sys.stderr)
                return 1
            if expanded.error is not None:
                print(f"metro: {expanded.error}", file=sys.stderr)
                return 1
        for note in await rt.session_start():
            print(f"metro: {note}", file=sys.stderr)
        if output_format == "json":
            from metro.json_ui import JsonFrontend  # the REPL and a text one-shot never need it

            return await JsonFrontend(rt, input_json=input_format == "json", stdin=stdin).run(
                None if expanded is None else (expanded.text, expanded.images)
            )
        if expanded is None:
            print("metro: empty prompt", file=sys.stderr)
            return 2
        printer = Printer(  # one-shot has no prompt line: thinking prints as grey markdown paragraphs
            context_limit=rt.cfg.active_provider().context_limit,
            ask=make_terminal_ask(rt.loop.permissions),
            question=make_terminal_question(),
            thinking="expanded",
            code_theme=cfg.code_theme,
            theme=cfg.theme,
            ground=True,  # the theme's text colour and ground under every printed row
        )
        printer.tool_names = frozenset(rt.loop.tools.names())  # metro's and the servers' names: a tool named in prose wears the tool colour
        facts = TurnFacts()
        async for ev in rt.loop.run_turn(expanded.text, images=expanded.images):
            facts.see(ev)
            await printer.handle(ev)
    finally:
        await rt.aclose("exit")  # the session_end record and hooks, then the closes
    return facts.exit_code


def _piped_stdin(idle: float = 0.2) -> str:
    """Stdin content when piped; never blocks on an idle open pipe (background runs)."""
    if sys.stdin.isatty():
        return ""
    fd = sys.stdin.fileno()
    chunks: list[bytes] = []
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], idle)
            if not ready:
                break
            data = os.read(fd, 65536)
            if not data:
                break
            chunks.append(data)
    except (OSError, ValueError):
        return ""
    return b"".join(chunks).decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in VERBS:
        return _verb(argv)
    args = build_parser().parse_args(argv)
    if args.sessions is not None:  # a listing before anything starts: no config read, no provider, no REPL
        return _sessions_table(None if args.sessions == "all" else args.cwd)
    try:
        cfg = load_cfg(args)
    except ConfigError as e:
        print(f"metro: {e}", file=sys.stderr)
        return 2
    prompt = " ".join(args.prompt).strip()
    if args.input_format == "json":
        if args.output_format != "json":
            print("metro: --input-format json needs --output-format json", file=sys.stderr)
            return 2
        # stdin is the driver's, read as the turn runs — never swallowed here as the prompt; empty: its first line is
    elif not prompt and sys.stdin.isatty():
        prompt = None  # nothing typed at a terminal: the REPL
    elif not sys.stdin.isatty():  # piped stdin is the prompt, or appended to it
        extra = _piped_stdin().strip()
        prompt = f"{prompt}\n\n{extra}".strip() if prompt else extra
        if not prompt:
            print("metro: empty prompt", file=sys.stderr)
            return 2
    try:
        return asyncio.run(_run(cfg, args, prompt))
    except KeyboardInterrupt:
        return 130
    except (ConfigError, SessionError) as e:
        print(f"metro: {e}", file=sys.stderr)
        return 2


async def _run(cfg: Config, args: argparse.Namespace, prompt: str | None) -> int:
    """One-shot with a prompt, REPL without one (TTY); --resume [ID] continues a transcript; --worktree[=NAME]
    runs the session in a git worktree of its own (`metro.worktree`)."""
    runtime = None
    worktree = None
    if args.resume:
        # no id, or `latest` by name: the newest session of this directory, resumed where it ran;
        # an id resumes it here (`--cwd`), whatever directory it was started in
        latest = args.resume == "latest"
        meta = find_session(args.resume, cwd=args.cwd if latest else None)
        home = Path(meta.cwd)
        if worktree_linked(home):  # it ran in a worktree of its own: back into it, whatever --cwd and --worktree say
            worktree = Worktree(home, repo_home(home))
        elif args.worktree is not None:
            print("metro: a resumed session keeps its directory; /worktree starts a worktree here", file=sys.stderr)
            return 2
        runtime = resume_runtime(cfg, meta, cwd=None if latest or worktree else args.cwd)
    elif args.worktree is not None:
        try:
            worktree = create_worktree(args.cwd, args.worktree or None)
        except WorktreeError as e:
            print(f"metro: --worktree: {e}", file=sys.stderr)
            return 2
        print(f"worktree {worktree.branch} at {worktree.path} · from HEAD: the main tree's uncommitted work stays there")
    cwd = runtime.cwd if runtime else (worktree.path if worktree else args.cwd)
    if prompt is None:
        from metro.repl import Repl

        return await Repl(cfg, cwd, runtime=runtime, worktree=worktree).run()
    assert prompt is not None
    code = await run_oneshot(cfg, prompt, cwd, runtime=runtime, output_format=args.output_format, input_format=args.input_format)
    if worktree is not None:
        print(f"worktree kept: {worktree.branch} at {worktree.path} · {worktree_status(worktree)}")
    return code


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
    if verb == "sessions":
        return _sessions(rest)
    if verb == "stats":
        from metro.stats import summary

        since = rest[rest.index("--since") + 1] if "--since" in rest and rest.index("--since") + 1 < len(rest) else ""
        print(summary(since, verbose="--verbose" in rest), end="")
        return 0
    if verb == "mcp":
        if rest and rest[0] == "telegram":
            from metro.telegram_mcp import main as telegram_main

            return telegram_main(rest[1:])
        if rest and rest[0] == "artifactory":
            from metro.artifactory_mcp import main as artifactory_main

            return artifactory_main(rest[1:])
        print("usage: metro mcp telegram [--poll] | artifactory [--check]", file=sys.stderr)
        return 2
    if verb == "schedule":
        from metro import schedules
        from metro.config import cwd_trusted, load_config, metro_dir

        load_config()  # the home is the config's: read before anything under it is
        home, cwd = metro_dir(), Path.cwd().resolve()
        try:
            if [a for a in rest if not a.startswith("-")][:1] == ["run"]:  # a crontab or launchd line: what is due, now
                rows = asyncio.run(schedules.tick(home, cwd, trusted=cwd_trusted(cwd)))
                for row, _answer, _sid in rows:
                    print(row)
                print("nothing due" if not rows else f"{len(rows)} fired", file=sys.stderr)
                return 0
            for line in schedules.listing(schedules.load(home, cwd, trusted=cwd_trusted(cwd))):
                print(line)
            return 0
        except ValueError as e:
            print(f"metro: {e}", file=sys.stderr)
            return 2
    if verb == "sandbox":
        from metro.sandbox import build, status, warm

        usage = "usage: metro sandbox build|warm|status [--cwd DIR]"
        rest = [a for a in rest if not a.startswith("-")]
        if not rest or rest[0] not in ("build", "warm", "status"):
            print(usage, file=sys.stderr)
            return 2
        cfg = load_config()
        cwd = Path.cwd().resolve()
        from metro.app import sandbox_settings

        settings = sandbox_settings(cfg, cwd, trusted=cwd_trusted(cwd))
        if settings is None:
            print("the sandbox is off (--no-sandbox, or [sandbox] enabled = false)")
            return 0
        if rest[0] == "build":
            return build(settings)
        if rest[0] == "warm":
            return warm(settings, cwd)
        for name, state, detail in status(settings, cwd):
            print(f"{name:9} {state:4} {detail}")
        return 0
    if verb == "telegram":
        from metro.telegram_ui import run_telegram

        p = build_parser()
        p.add_argument(
            "--allow",
            action="append",
            default=[],
            metavar="CHAT_ID",
            help="allowed chat id (repeatable)",
        )
        ns, _ = p.parse_known_args(rest)
        try:
            cfg = load_cfg(ns)
        except ConfigError as e:
            print(f"metro: {e}", file=sys.stderr)
            return 2
        try:
            return asyncio.run(run_telegram(cfg, ns.cwd, allow=ns.allow))
        except KeyboardInterrupt:
            return 130
    print(f"metro: unknown verb {verb!r}", file=sys.stderr)
    return 1


def _sessions(rest: list[str]) -> int:
    p = argparse.ArgumentParser(prog="metro sessions")
    p.add_argument("id", nargs="?", help="session id (prefix) to show")
    p.add_argument("--cwd", type=Path, help="only sessions for this directory")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--dump", action="store_true", help="print the transcript")
    p.add_argument("--usage", action="store_true", help="print usage totals only")
    p.add_argument(
        "--timeline", nargs="?", const=3, type=int, default=None, metavar="N", help="the last N turns' time: model, tools, wait (default 3)"
    )
    ns = p.parse_args(rest)
    from rich.console import Console

    from metro.session import dump, format_usage, read_records

    console = Console()
    if ns.id:
        try:
            meta = find_session(ns.id, cwd=ns.cwd)
        except SessionError as e:
            print(f"metro: {e}", file=sys.stderr)
            return 2
        records = read_records(meta.path)
        if ns.dump:
            console.print(dump(records), markup=False, highlight=False)
            return 0
        if ns.timeline is not None:
            return _timeline(records, ns.timeline, console)
        if not ns.usage:
            console.print(f"[bold]{meta.id}[/] · {meta.frontend} · {meta.model} · {meta.cwd}  (started {meta.started[:19]})")
        console.print(f"turns {meta.turns} · " + format_usage(meta.tokens_in, meta.tokens_out, meta.cache_read, meta.cost_usd))
        return 0
    return _sessions_table(ns.cwd, ns.limit)


def _timeline(records: list[dict[str, Any]], last: int, console: Console) -> int:
    """`metro sessions <id> --timeline [N]` (N7): where each of the last N turns' time went — the model's, the tools',
    the rest — as a bar of the three, and under each turn its slowest calls with where they sat in it. A call over
    `SLEEP_SUSPECT_S` carries `asleep?`: the machine slept under it. Printed with no markup: a command's `[` is text."""
    from rich.text import Text

    from metro.records import SLEEP_SUSPECT_S, SLEEP_UNDER, timeline, turns, writer_zone

    todo = turns(records, writer_zone(records))[-max(1, last) :]
    for t in todo:
        head = f"turn {t.number} · {(t.prompt or '(no prompt)')[:60].strip()}"
        if not t.stop and not t.seconds:
            console.print(head + " · never ended", markup=False, highlight=False)
            continue
        console.print(head, style="bold", markup=False, highlight=False)
        if t.seconds < 30:
            console.print(f"  {t.seconds:4.0f} s", markup=False, highlight=False)  # too short for a bar: its buckets are rounding
            continue
        sp = timeline(t)
        shares = [("model", sp.model, "cyan"), ("tools", sp.tools, "green"), ("wait", sp.wait, "yellow")]
        legend = " · ".join(f"{n} {w / 60:.1f}" for n, w, _ in shares if w)
        room = max(8, console.width - 22 - len(legend))  # 15 of prefix, ` · ` twice: the bar fits, never a wrap
        bar = Text()
        for _, w, color in shares:  # styles on Text, never markup: the prompt's and a command's `[` are text
            if w:
                bar.append("█" * max(1, round(w / t.seconds * room)), style=color)
        console.print(f"  {t.seconds / 60:6.1f} min · ", bar, f" · {legend}", markup=False, soft_wrap=True)
        for c in sorted(t.calls, key=lambda c: -c.duration_ms)[:4]:
            what = " ".join(
                str(c.input.get("command") or c.input.get("path") or c.input.get("description") or c.input.get("prompt") or "").split()
            )[:72]
            asleep = (
                f" [{SLEEP_SUSPECT_S / 60:.0f}+ min: asleep?]" if c.tool in SLEEP_UNDER and c.duration_ms >= SLEEP_SUSPECT_S * 1000 else ""
            )
            console.print(
                f"      {c.duration_ms / 1000:6.0f}s @{c.at / 60:5.1f}min  {c.tool}  {what!r}{asleep}", markup=False, highlight=False
            )
    return 0


def _sessions_table(cwd: Path | None, limit: int = 20) -> int:
    """The sessions table — `metro sessions`, and `metro --sessions` (this directory's; `all`: every
    one) without anything else starting."""
    from rich.console import Console
    from rich.table import Table

    from metro.session import list_sessions

    metas = list_sessions(cwd=cwd, limit=limit)
    if not metas:
        print("no sessions")
        return 0
    console = Console()
    table = Table(show_lines=False, pad_edge=False)
    for col in ("id", "started", "frontend", "turns", "in", "out", "cost", "prompt"):
        table.add_column(col, no_wrap=col != "prompt")
    for m in metas:
        table.add_row(
            m.id,
            m.started[:16],
            m.frontend,
            str(m.turns),
            f"{m.tokens_in / 1000:.1f}k",
            f"{m.tokens_out / 1000:.1f}k",
            f"${m.cost_usd:.4f}" if m.cost_usd else "-",
            m.first_prompt,
        )
    console.print(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
