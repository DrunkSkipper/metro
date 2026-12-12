"""The suite's own guards: the world every test runs in (`conftest.py`'s autouse fixtures) and the bound on a test's time."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from metro.config import Config
from metro.telegram_ui import telegram_daemon_url

pytest_plugins = ["pytester"]

CONFTEST = Path(__file__).with_name("conftest.py")


def test_the_world_strips_the_daemon_url_before_a_test_sees_it(tmp_path: Path) -> None:
    """`isolated_dirs` closes the world at its third edge too. `TELEGRAM_MCP_URL` names the daemon from the
    environment (`telegram_daemon_url`), and a REPL over a real `MCPManager` starts its inbox on it: with the
    variable exported by a shell, a test's REPL registered a session on the real daemon (2026-12-11, shown
    against a loopback listener). The fixture runs here a second time, by hand, over a variable this test sets
    itself — so it says something on a machine where none is exported."""
    import conftest

    world = getattr(conftest.isolated_dirs, "__wrapped__", None) or conftest.isolated_dirs._get_wrapped_function()
    with pytest.MonkeyPatch.context() as m:
        m.setenv("TELEGRAM_MCP_URL", "http://127.0.0.1:1/mcp")
        assert telegram_daemon_url(Config(), tmp_path)  # what a profile's export does to an in-process REPL
        world(tmp_path, m)
        assert "TELEGRAM_MCP_URL" not in os.environ and telegram_daemon_url(Config(), tmp_path) == ""


@pytest.mark.slow
def test_a_hanging_phase_is_failed_with_every_thread_s_stack(pytester: pytest.Pytester) -> None:
    """A test may not hang (`conftest.TEST_TIMEOUT_S`, a phase apiece), in a nested pytest over the suite's own
    conftest with the bound at a second: a test awaiting for good fails at it, the run returns, and the report
    carries the stacks — the first hang this guards was an MCP owner task under pytest-asyncio's teardown,
    where a red test showed as a run that never ended."""
    pytester.makeconftest(CONFTEST.read_text() + "\nTEST_TIMEOUT_S = 1\n")
    pytester.makepyfile(test_hangs="import asyncio\n\n\nasync def test_hangs() -> None:\n    await asyncio.Event().wait()\n")
    result = pytester.runpytest_subprocess("-o", "asyncio_mode=auto", "-p", "no:cacheprovider")
    # the stack is the main thread's, where it stood — the handler's frame, then the loop's `select`; a suspended
    # coroutine's own frame is not on it
    result.stdout.fnmatch_lines(["*the test did not finish in 1s*", "*in _timed_out*", "*in select*", "*1 failed*"])
    assert result.ret == 1
