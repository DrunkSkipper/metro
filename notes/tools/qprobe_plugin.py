"""Run beside the failing phone-driven test (`pytest -s -p qprobe_plugin …`, PYTHONPATH=notes/tools):
once a second, find the live `Repl` and print what its inbox is — built, polling, what the run saw when
it decided to build it. A probe from another thread: racy by nature, and only for reading."""

import gc
import sys
import threading


def _look() -> None:
    import asyncio

    import metro.repl as repl_mod
    from metro.repl import Repl

    for obj in gc.get_objects():
        if isinstance(obj, Repl):
            tg = obj.telegram
            task = obj.turn_task
            fate = None if task is None else ("pending" if not task.done() else "cancelled" if task.cancelled() else repr(task.exception())[:70] if task.exception() else "ok")
            print(
                f"[probe] prompts={getattr(obj, 'prompts', None)} taken={obj._telegram_taken} turn_task={fate}"
                f" msgs={len(obj.rt.loop.messages)} polls={getattr(tg, 'polls', None)} queue={list(obj.queue)}",
                file=sys.stderr,
                flush=True,
            )
            loop = tg._task.get_loop() if tg is not None and getattr(tg, "_task", None) else None
            if loop is not None:
                for t in asyncio.all_tasks(loop):
                    chain, c = [], t.get_coro()
                    while c is not None and len(chain) < 12:  # the coroutines the task awaits, each where it waits
                        if getattr(c, "cr_frame", None) is not None:
                            chain.append(f"{c.cr_code.co_name}:{c.cr_frame.f_lineno}")
                        c = getattr(c, "cr_await", None)
                    print(f"[probe]     {t.get_name()!r}: {' > '.join(chain)}", file=sys.stderr, flush=True)


def pytest_configure(config):  # noqa: ANN001
    for i in range(2):
        threading.Timer(1.0 + i, _look).start()
