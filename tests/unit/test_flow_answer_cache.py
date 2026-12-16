"""AnswerCache: one computation per key while fresh, concurrent misses share it."""

from __future__ import annotations

import asyncio

from virtual_dev.presentation.web.flow_metrics import AnswerCache


def test_same_key_computed_once_and_expires() -> None:
    calls: list[int] = []

    async def compute() -> int:
        calls.append(1)
        await asyncio.sleep(0.01)
        return len(calls)

    async def run() -> None:
        cache = AnswerCache(60)
        got = await asyncio.gather(*(cache.get(("m", 1), compute) for _ in range(20)))
        assert got == [1] * 20 and len(calls) == 1
        assert await cache.get(("m", 2), compute) == 2
        cache.ttl = 0.0001
        await asyncio.sleep(0.01)
        assert await cache.get(("m", 1), compute) == 3

    asyncio.run(run())


def test_zero_ttl_never_caches_and_wrap_keys_by_params() -> None:
    seen: list[str] = []

    async def endpoint(sprint: str = "current") -> str:
        seen.append(sprint)
        return sprint

    async def run() -> None:
        off = AnswerCache(0).wrap(endpoint)
        await off(sprint="a")
        await off(sprint="a")
        on = AnswerCache(60).wrap(endpoint)
        assert await on(sprint="b") == "b" and await on(sprint="b") == "b" and await on(sprint="c") == "c"

    asyncio.run(run())
    assert seen == ["a", "a", "b", "c"]
