"""Command-line entry point (argparse; grows one verb per phase)."""

from __future__ import annotations

import argparse
import sys

from metro import __version__


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="metro",
        description="A from-scratch LLM agent harness: a Claude-Code-style terminal coding agent.",
    )
    p.add_argument("--version", action="version", version=f"metro {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    print("metro: nothing to do yet — phases 1+ add the prompt, REPL, telegram and sessions verbs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
