"""Late-favourite maker: rest a post-only bid on the near-certain side in the last seconds of a window.

Edge hunt F1 rule R_G (see `late_favourite/rule.py`): at 15, 14, ..., 4 seconds before the window ends,
bid at the favourite's best bid when it is in [0.970, 0.996) and the TWAP lock z_s (from the Chainlink
streams, `late_favourite/twap_lock.py`) is at least 3.5 for that side; re-peg when the bid moves up, cancel
when the rule stops passing, and cancel everything 3 seconds before the end. Fills are held to resolution.

Window plumbing, resting orders and fill booking come from `RestingMakerStrategy`.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from _workers.services.strategies.late_favourite import rule
from _workers.services.strategies.late_favourite.twap_lock import ChainBuffer, z_at
from _workers.services.strategies.resting_maker_strategy import MakerWindow, Placement, RestingMakerStrategy

logger = logging.getLogger(__name__)


@dataclass
class _Window(MakerWindow):
    """Rule state for one strategy instance on one market."""

    clip: Optional[float] = None
    last_k: Optional[int] = None
    resting: Optional[Tuple[rule.Resting, Placement]] = None

    def due(self, now: float):
        """'close' at k = 3, else the latest rule tick not yet run, else None."""
        if now >= self.end - rule.CANCEL_K:
            return "close"
        ks = [k for k in rule.TICKS if now >= self.end - k and (self.last_k is None or k < self.last_k)]
        return min(ks) if ks else None


class LateFavouriteMakerStrategy(RestingMakerStrategy):
    STRAT_NAME = "late_favourite_maker"
    STRAT_NAME_SEGMENT = "_late_favourite_maker_"
    LOG_NAME = "Late-favourite maker"

    def __init__(self, monitor_service):
        super().__init__(monitor_service)
        self._chains: Dict[str, ChainBuffer] = {}

    def _make_window(self, start, end, coin, rows) -> _Window:
        return _Window(start=start, end=end, coin=coin, rows=rows)

    def record_crypto_price(self, update: Dict[str, Any]) -> None:
        """Keep Chainlink spot and official TWAP60 reports per coin for the lock statistic."""
        stream = update.get("stream")
        if stream not in ("chainlink_spot", "chainlink_twap"):
            return
        if stream == "chainlink_twap" and int(update.get("window_seconds") or 0) != 60:
            return
        try:
            obs_s = int(update["timestamp"]) // 1000
            value = float(update["value"])
            rcv_s = float(update["received_timestamp"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            return
        chain = self._chains.setdefault(self._slug_coin(str(update.get("symbol", ""))), ChainBuffer())
        if stream == "chainlink_spot":
            chain.add_spot(obs_s, value, rcv_s)
        else:
            chain.add_twap(obs_s, value, rcv_s)

    def _z_up(self, window: _Window, k: int) -> float:
        chain = self._chains.get(window.coin)
        snap = chain.snapshot() if chain else None
        if snap is None:
            return math.nan
        try:
            z, _, _ = z_at(snap, window.start, window.end, k)
        except (IndexError, ValueError):
            return math.nan
        return z

    # --- rule steps ----------------------------------------------------

    async def _step(self, window: _Window, action, executor) -> None:
        if action == "close":
            await self._close(window, executor)
        else:
            await self._tick(window, action, executor)

    async def _tick(self, window: _Window, k: int, executor) -> None:
        window.last_k = k
        up = window.rows["U"]
        up_bid, up_ask = self._top(str(up["token_id"]), str(window.rows["D"]["token_id"]))
        book_bid, book_ask = self._order_books().top(up["token_id"])
        z_up = self._z_up(window, k)
        cand = rule.candidate(k, up_bid, up_ask, z_up)
        if window.resting is not None:
            resting, placement = window.resting
            placement.filled = await executor.resting_order_matched(window.rows[placement.tok], placement.key)
        if window.clip is None and cand is not None:
            size = float(up.get("order_size_usdc") or 0.0) / (cand.price / 1000.0)
            window.clip = max(self.MIN_ORDER_SHARES, self._shares(size))
        clip = window.clip or self.MIN_ORDER_SHARES
        cancel, new = rule.step(window.resting[0] if window.resting else None, cand, window.filled(), clip)
        logger.info(
            "Late-favourite %s k=%d up=%s/%s book=%s/%s z=%.2f cand=%s filled=%.2f cancel=%s new=%s",
            up.get("market_slug"), k, up_bid, up_ask, book_bid, book_ask, z_up, cand, window.filled(),
            cancel, new,
        )
        if cancel and window.resting is not None:
            _, placement = window.resting
            placement.filled = await executor.cancel_resting_order(window.rows[placement.tok], placement.key)
            window.resting = None
        remaining = self._shares(clip - window.filled())
        if new is None or remaining < self.MIN_ORDER_SHARES:
            return
        price = new.price / 1000.0
        placement = await self._place(window, executor, new.tok, price, remaining)
        if placement is not None:
            window.resting = (new, placement)

    async def _close(self, window: _Window, executor) -> None:
        if window.resting is not None:
            _, placement = window.resting
            placement.filled = await executor.cancel_resting_order(window.rows[placement.tok], placement.key)
            window.resting = None
        await self._book_fills(window, executor)
