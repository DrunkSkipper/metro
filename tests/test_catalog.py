"""`ModelCatalog`: one fetch at a time, kept for its TTL, the last good list kept through a failure."""

import asyncio

from metro.catalog import ModelCatalog
from metro.types import ModelInfo


async def test_one_fetch_for_every_caller_while_one_is_under_way() -> None:
    asked = 0

    async def fetch() -> list[ModelInfo]:
        nonlocal asked
        asked += 1
        await asyncio.sleep(0.01)
        return [ModelInfo("only")]

    catalog = ModelCatalog(fetch, ttl=60.0)
    first, second, third = await asyncio.gather(catalog.get(), catalog.get(), catalog.get())
    assert asked == 1 and first is second is third and [m.id for m in first.models] == ["only"]
    assert not catalog.stale() and await catalog.get() is first  # within the TTL: not asked again
    assert asked == 1 and catalog._task is None


async def test_time_and_refresh_ask_again() -> None:
    asked = 0

    async def fetch() -> list[ModelInfo]:
        nonlocal asked
        asked += 1
        return [ModelInfo(f"m{asked}")]

    catalog = ModelCatalog(fetch, ttl=0.02)
    assert [m.id for m in (await catalog.get()).models] == ["m1"]
    await asyncio.sleep(0.03)
    assert catalog.stale() and [m.id for m in (await catalog.get()).models] == ["m2"]
    assert not catalog.stale() and [m.id for m in (await catalog.get(refresh=True)).models] == ["m3"]


async def test_a_failed_fetch_keeps_the_last_good_list_and_says_why() -> None:
    state = {"fail": False}
    asked = 0

    async def fetch() -> list[ModelInfo]:
        nonlocal asked
        asked += 1
        if state["fail"]:
            raise RuntimeError("endpoint down")
        return [ModelInfo("good")]

    catalog = ModelCatalog(fetch, ttl=60.0)
    await catalog.get()
    state["fail"] = True
    got = await catalog.get(refresh=True)
    assert [m.id for m in got.models] == ["good"] and got.error == "RuntimeError: endpoint down"
    state["fail"] = False
    got = await catalog.get(refresh=True)
    assert got.error == "" and asked == 3


async def test_a_caller_that_gives_up_leaves_the_shared_fetch_running() -> None:
    async def fetch() -> list[ModelInfo]:
        await asyncio.sleep(0.02)
        return [ModelInfo("late")]

    catalog = ModelCatalog(fetch, ttl=60.0)
    caller = asyncio.create_task(catalog.get())
    await asyncio.sleep(0)
    caller.cancel()
    await asyncio.gather(caller, return_exceptions=True)
    assert catalog.peek().models == []  # nothing yet — and the fetch was not taken with the caller
    await asyncio.sleep(0.05)
    assert [m.id for m in catalog.peek().models] == ["late"] and catalog._task is None


async def test_warm_fetches_behind_the_ui_and_says_so() -> None:
    async def fetch() -> list[ModelInfo]:
        await asyncio.sleep(0.01)
        return [ModelInfo("fetched")]

    catalog = ModelCatalog(fetch, ttl=60.0)
    told: list[int] = []
    catalog.on_update = lambda: told.append(1)
    assert catalog.peek().models == []  # a peek never waits
    catalog.warm()
    assert catalog._task is not None
    catalog.warm()  # already under way: nothing starts
    await asyncio.sleep(0.05)
    assert [m.id for m in catalog.peek().models] == ["fetched"] and told == [1]
    catalog.warm()  # fresh: nothing starts
    assert catalog._task is None
