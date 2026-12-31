"""The stored ads and their market prices, kept between two answers on the
"Help me choose" page: reading them takes over a second, using them a third."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from src.services.profile_preview import Market, market_steps
from src.services.scheduler import PRICES_KEPT_FOR, HardwareScores
from src.utils.pacing import in_slices

__all__ = ["KeptMarket"]

#: They take about 110 MB (5,763 ads, December 2026), so not for longer than
#: someone is likely to go on answering.
KEPT_SECONDS = 600.0


class KeptMarket:
    def __init__(self) -> None:
        self._market: Market | None = None
        self._as_of: Any = None
        self._drop: asyncio.TimerHandle | None = None
        self._loading = asyncio.Lock()

    async def get(self, storage: Any) -> Market:
        """The ads as the last check left them."""
        async with self._loading:
            runs = storage.recent_runs(1)
            as_of = tuple(runs[0].values()) if runs else None
            if self._market is None or as_of != self._as_of:
                self._market = await in_slices(
                    market_steps(storage, HardwareScores(), gone_since=datetime.now(timezone.utc) - PRICES_KEPT_FOR)
                )
                self._as_of = as_of
            if self._drop is not None:
                self._drop.cancel()
            self._drop = asyncio.get_running_loop().call_later(KEPT_SECONDS, self._forget)
            return self._market

    def _forget(self) -> None:
        self._market = None
