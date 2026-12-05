"""A module for test_archmap: an import at the top (the standard library and a third-party one), a
name imported from a package, one inside a function (a lazy edge), one under TYPE_CHECKING (no
edge). Every import is used, so a lint run does not remove one and change what the fixture shows;
no test imports this file — archmap reads and parses it."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx2

from metro import loop
from metro.types import Message

if TYPE_CHECKING:
    from metro.repl import Repl  # noqa: F401


def f() -> object:
    from metro.config import Config

    return Config


assert [loop, Message, json, httpx2, f]
