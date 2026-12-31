"""Up/Down maker: rest post-only bids on both tokens of a crypto Up/Down market and earn the spread on pairs.

The quote rules are in `updown_maker/quote.py`. On every clock turn from OPEN_DELAY_S after the open until
STOP_BEFORE_S before the end, the strategy reads each resting order's fills, works out the Up and Down bid
prices it wants, and cancels and re-places an order when its price changes or it has filled. At the stop
time it cancels both sides and books each row's matched shares; fills are held to resolution, where a pair
pays $1.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Optional, Tuple

from _workers.services.strategies.resting_maker_strategy import MakerWindow, Placement, RestingMakerStrategy
from _workers.services.strategies.updown_maker import quote

logger = logging.getLogger(__name__)

_SPOT_KEEP_S = 30.0


@dataclass
class _Window(MakerWindow):
    stop: int = 0
    clip: Optional[float] = None
    resting: Dict[str, Placement] = field(default_factory=dict)   # "U" / "D" -> live order
    pulled_until: Dict[str, float] = field(default_factory=dict)

    def due(self, now: float):
        if now >= self.stop:
            return "close"
        if now >= self.start + quote.OPEN_DELAY_S:
            return "quote"
        return None


class UpDownMakerStrategy(RestingMakerStrategy):
    STRAT_NAME = "updown_maker"
    STRAT_NAME_SEGMENT = "_updown_maker_"
    LOG_NAME = "Up/Down maker"

    def __init__(self, monitor_service):
        super().__init__(monitor_service)
        # Binance spot (RTDS) per coin: (receipt time s, price), newest last.
        self._spot: Dict[str, Deque[Tuple[float, float]]] = {}

    def _make_window(self, start, end, coin, rows) -> _Window:
        stop = end - quote.stop_before((end - start) // 60)
        return _Window(start=start, end=end, coin=coin, rows=rows, stop=stop)

    def record_crypto_price(self, update: Dict[str, Any]) -> None:
        """Keep the last few seconds of Binance spot per coin for the pull gate."""
        if update.get("stream") != "spot":
            return
        try:
            value = float(update["value"])
            rcv_s = float(update["received_timestamp"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            return
        ticks = self._spot.setdefault(self._slug_coin(str(update.get("symbol", ""))), deque())
        ticks.append((rcv_s, value))
        while ticks and ticks[0][0] < rcv_s - _SPOT_KEEP_S:
            ticks.popleft()

    def _move_bp(self, coin: str, now: float, lookback: float) -> Optional[float]:
        """Binance move in bp over the last `lookback` seconds, or None without fresh data."""
        ticks = self._spot.get(coin)
        if not ticks or ticks[-1][0] < now - min(lookback, 2.0):
            return None
        then = next((p for t, p in reversed(ticks) if t <= now - lookback), ticks[0][1])
        return (ticks[-1][1] / then - 1) * 1e4

    def _book(self, window: _Window) -> quote.Book:
        up_token, down_token = str(window.rows["U"]["token_id"]), str(window.rows["D"]["token_id"])
        bid, ask = self._top(up_token, down_token)
        books = self._order_books()
        bid_size = books.bid_depth(up_token, bid) if bid is not None else None
        # Up asks are Down bids at 1 - p.
        ask_size = books.bid_depth(down_token, round(1 - ask, 4)) if ask is not None else None
        return quote.Book(bid, ask, bid_size, ask_size)

    # --- steps ---------------------------------------------------------

    async def _step(self, window: _Window, action, executor) -> None:
        if window.rows["U"].get("live_trading") is not False:
            # Paper only until live use is approved: live fills would need the user stream, not a poll per turn.
            logger.warning("Up/Down maker skips live window %s", window.rows["U"].get("market_slug"))
            window.done = True
            return
        for tok, placement in window.resting.items():
            placement.filled = await executor.resting_order_matched(window.rows[tok], placement.key)
        if action == "close":
            for tok in list(window.resting):
                await self._cancel(window, tok, executor)
            await self._book_fills(window, executor)
            logger.info(
                "Up/Down maker %s closed: up %.2f down %.2f shares",
                window.rows["U"].get("market_slug"), window.filled("U"), window.filled("D"),
            )
            return

        now = window.clock
        book = self._book(window)
        if window.clip is None and book.bid is not None and book.ask is not None:
            size = float(window.rows["U"].get("order_size_usdc") or 0.0) / ((book.bid + book.ask) / 2)
            window.clip = max(self.MIN_ORDER_SHARES, self._shares(size))
        if window.clip is None:
            return
        pull_up, pull_down = quote.binance_pull(
            *(self._move_bp(window.coin, now, lookback) for lookback, _ in quote.PULL_RULES)
        )
        if pull_up:
            window.pulled_until["U"] = now + quote.PULL_COOLDOWN_S
        if pull_down:
            window.pulled_until["D"] = now + quote.PULL_COOLDOWN_S
        wanted = dict(zip("UD", quote.targets(
            book,
            window.filled("U"),
            window.filled("D"),
            window.clip,
            pull_up=window.pulled_until.get("U", 0) > now,
            pull_down=window.pulled_until.get("D", 0) > now,
            cost_up=window.cost("U"),
            cost_down=window.cost("D"),
        )))
        for tok, price in wanted.items():
            resting = window.resting.get(tok)
            if resting is not None and (price != resting.price or resting.filled >= resting.shares - 1e-9):
                await self._cancel(window, tok, executor)
                resting = None
            if resting is None and price is not None:
                # The side that adds inventory buys only up to the cap; the completing side buys a clip.
                other = "D" if tok == "U" else "U"
                open_shares = max(0.0, window.filled(tok) - window.filled(other))
                shares = max(self.MIN_ORDER_SHARES, self._shares(window.clip - open_shares))
                placement = await self._place(window, executor, tok, price, shares)
                if placement is not None:
                    window.resting[tok] = placement
                    logger.debug(
                        "Up/Down maker %s %s bid %.2f x %.2f (book %s/%s, up %.2f down %.2f)",
                        window.rows[tok].get("market_slug"), tok, price, shares, book.bid, book.ask,
                        window.filled("U"), window.filled("D"),
                    )

    async def _cancel(self, window: _Window, tok: str, executor) -> None:
        placement = window.resting.pop(tok)
        placement.filled = await executor.cancel_resting_order(window.rows[tok], placement.key)
