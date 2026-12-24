"""Long work done in small steps, so the dashboard's pages open while a check runs.

The check and the dashboard share one thread. Work that takes seconds is
written as a generator that yields between its steps (one ad, usually) and
returns its result; its name ends in ``_steps``. :func:`in_slices` runs it
where pages may be waiting, :func:`finish` anywhere else.

A second thread would not do: Python threads take turns, and a page gives its
turn up at every database row it reads. Beside a busy thread the dashboard took
34 seconds instead of 0.3 (December 2026, 5,550 ads).

A generator must not yield inside a database transaction or while it holds the
storage's lock: a page may read, and a save may write, before it goes on.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Generator
from typing import TypeVar

__all__ = ["Steps", "finish", "in_slices"]

T = TypeVar("T")
#: Work in steps that returns a T.
Steps = Generator[None, None, T]

#: How long the work goes on before it lets waiting pages in. A page needs some
#: ten turns, so this is about a tenth of what it waits.
SLICE_SECONDS = 0.01


def finish(steps: Steps[T]) -> T:
    """The result of ``steps``, worked out in one go."""
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


async def in_slices(steps: Steps[T]) -> T:
    """The result of ``steps``, letting whatever else waits run every
    :data:`SLICE_SECONDS`. Cancelled, it stops between two steps."""
    with contextlib.closing(steps):
        pause_at = time.perf_counter() + SLICE_SECONDS
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return done.value
            if time.perf_counter() >= pause_at:
                await asyncio.sleep(0)
                pause_at = time.perf_counter() + SLICE_SECONDS
