"""Long work in small steps, with whatever else waits run in between."""

import asyncio
import time

import pytest

from src.utils import pacing
from src.utils.pacing import finish, in_slices


def add_up(numbers, seen=None):
    total = 0
    for n in numbers:
        total += n
        if seen is not None:
            seen.append(n)
        yield
    return total


def nested(numbers):
    return (yield from add_up(numbers)) * 2


def broken():
    yield
    raise ValueError("broke")


@pytest.mark.parametrize("numbers", [[], [1, 2, 3]])
def test_the_result_is_the_same_either_way(numbers):
    assert finish(nested(numbers)) == asyncio.run(in_slices(nested(numbers))) == 2 * sum(numbers)


def test_an_error_comes_through():
    with pytest.raises(ValueError, match="broke"):
        finish(broken())
    with pytest.raises(ValueError, match="broke"):
        asyncio.run(in_slices(broken()))


@pytest.mark.asyncio
async def test_others_run_every_slice():
    def busy():
        for _ in range(200):
            until = time.perf_counter() + 0.001
            while time.perf_counter() < until:
                pass
            yield

    longest = 0.0
    work = asyncio.create_task(in_slices(busy()))
    turns, last = 0, time.perf_counter()
    while not work.done():
        await asyncio.sleep(0)
        now = time.perf_counter()
        turns, longest, last = turns + 1, max(longest, now - last), now
    assert turns >= 10 and longest < 0.15  # 200 ms of work, never in one go


@pytest.mark.asyncio
async def test_cancelled_it_stops_between_two_steps_and_cleans_up(monkeypatch):
    monkeypatch.setattr(pacing, "SLICE_SECONDS", 0.0)
    seen, closed = [], []

    def work():
        try:
            yield from add_up(range(1000), seen)
        finally:
            closed.append(True)

    task = asyncio.create_task(in_slices(work()))
    while len(seen) < 5:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True] and len(seen) < 10
