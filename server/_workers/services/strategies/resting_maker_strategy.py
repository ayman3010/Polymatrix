"""Shared plumbing for strategies that trade with resting post-only BUY orders on Up/Down markets.

Orders are generated like UpDown (one Up and one Down row per window, `order_type='limit'`). Instead of
triggering a market order, a subclass drives resting orders through the execution service on the monitor's
clock and books the matched shares on each row once it is done with the window.

A subclass supplies `_make_window` (its own `MakerWindow` with a `due(now)` method) and `_step`, which runs
one due action for a window. Each placement it makes goes into `window.placements` so `_book_fills` can
record the matched shares on the rows.
"""

from __future__ import annotations

import asyncio
import logging
import math
import operator
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from _workers.services.common.order_utils import OrderUtils
from _workers.services.strategies.crypto_updown_strategy import CryptoUpDownStrategy

logger = logging.getLogger(__name__)


_NAME_SEGMENTS: Dict[Tuple[Any, Tuple[str, ...]], Tuple[str, ...]] = {}


def _start_now(coro) -> asyncio.Task:
    """A task for `coro` that runs at once up to its first wait (Python 3.12+), not on the next loop pass:
    the step sees the books the clock turn just read, and a step that never waits costs no extra pass."""
    if sys.version_info >= (3, 12):
        return asyncio.Task(coro, loop=asyncio.get_running_loop(), eager_start=True)
    return asyncio.create_task(coro)


def started_windows_by_segment(
    active_orders: Dict[str, Dict[str, List[Dict[str, Any]]]], segments: Tuple[str, ...]
) -> Dict[str, Dict[Tuple[str, str], Dict[str, Dict[str, Any]]]]:
    """For each strat_name segment: started rows by (strat_id, condition_id), then "U" / "D", in one pass."""
    out: Dict[str, Dict[Tuple[str, str], Dict[str, Dict[str, Any]]]] = {seg: {} for seg in segments}
    for condition_id, by_token in active_orders.items():
        for orders in by_token.values():
            for order in orders:
                if order.get("status") != "started":
                    continue
                raw = order.get("strat_name")
                matched = _NAME_SEGMENTS.get((raw, segments))
                if matched is None:
                    name = str(raw or "").lower()
                    matched = tuple(seg for seg in segments if seg in name)
                    if len(_NAME_SEGMENTS) > 4096:
                        _NAME_SEGMENTS.clear()
                    _NAME_SEGMENTS[(raw, segments)] = matched
                if not matched:
                    continue
                tok = "U" if str(order.get("outcome")).lower() == "up" else "D"
                key = (str(order.get("strat_id")), str(condition_id))
                for seg in matched:
                    out[seg].setdefault(key, {})[tok] = order
    return out


class StartedIndex:
    """`started_windows_by_segment`, rebuilt only on a turn when the monitor's index may give another result.

    The result depends on the rows in index order, the condition each one sits under, and each row's status,
    strat_name, outcome and strat_id. Rows are added, replaced and removed as whole dicts, and of these fields
    only the status is ever written on an indexed row. So the same rows (by identity), the same condition keys
    with the same row counts and the same statuses give the same result. The dicts it returns are shared
    between turns: read them, never change them."""

    def __init__(self) -> None:
        self._orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None
        self._segments: Optional[Tuple[str, ...]] = None
        self._rows: List[Dict[str, Any]] = []      # strong refs, so no id is reused while compared
        self._conditions: List[str] = []
        self._counts: List[int] = []
        self._statuses: List[Any] = []
        self._result: Dict[str, Dict[Tuple[str, str], Dict[str, Dict[str, Any]]]] = {}

    def get(
        self, active_orders: Dict[str, Dict[str, List[Dict[str, Any]]]], segments: Tuple[str, ...]
    ) -> Dict[str, Dict[Tuple[str, str], Dict[str, Dict[str, Any]]]]:
        # The key is read before the scan: a status written in between can only force one more rebuild.
        rows = [order for by_token in active_orders.values() for orders in by_token.values() for order in orders]
        conditions = list(active_orders)
        counts = [sum(map(len, by_token.values())) for by_token in active_orders.values()]
        statuses = [order.get("status") for order in rows]
        if (
            active_orders is self._orders
            and segments == self._segments
            and len(rows) == len(self._rows)
            and all(map(operator.is_, rows, self._rows))
            and len(conditions) == len(self._conditions)
            and all(map(operator.is_, conditions, self._conditions))
            and counts == self._counts
            and statuses == self._statuses
        ):
            return self._result
        result = started_windows_by_segment(active_orders, segments)
        self._orders, self._segments, self._rows = active_orders, segments, rows
        self._conditions, self._counts, self._statuses, self._result = conditions, counts, statuses, result
        return result


_MISSING = object()
# Moves whenever a Placement field gets another value (or type), so the fill totals windows keep are summed again.
_placement_epoch = 0


@dataclass
class Placement:
    key: str
    tok: str            # "U" or "D"
    price: float
    shares: float
    filled: float = 0.0

    def __setattr__(self, name: str, value: Any) -> None:
        # The fill poll writes the same value on most turns: that keeps the totals.
        old = self.__dict__.get(name, _MISSING)
        if old is _MISSING or old.__class__ is not value.__class__ or not (old == value):
            global _placement_epoch
            _placement_epoch += 1
        object.__setattr__(self, name, value)


@dataclass
class MakerWindow:
    """State for one strategy instance on one market.

    `placements` only grows by append, and Placement fields are only set by assignment: the fill totals
    below are kept until either happens."""

    start: int
    end: int
    coin: str
    rows: Dict[str, Dict[str, Any]]          # "U" / "D" -> future order row
    placements: List[Placement] = field(default_factory=list)
    clock: float = 0.0                       # time of the latest clock turn
    busy: bool = False
    done: bool = False
    # (epoch, placements, length) the totals were summed at, and the totals (see _totals).
    _fills_at: Optional[Tuple[int, List[Placement], int]] = field(default=None, repr=False, compare=False)
    _fills: Optional[Tuple[Dict[Optional[str], float], Dict[str, float]]] = field(
        default=None, repr=False, compare=False)

    def filled(self, tok: Optional[str] = None) -> float:
        if tok is None or tok == "U" or tok == "D":
            return self._totals()[0][tok]
        return sum(p.filled for p in self.placements if tok is None or p.tok == tok)

    def cost(self, tok: str) -> float:
        """Matched shares times price over the placements on `tok`."""
        if tok == "U" or tok == "D":
            return self._totals()[1][tok]
        return sum(p.filled * p.price for p in self.placements if p.tok == tok)

    def _totals(self) -> Tuple[Dict[Optional[str], float], Dict[str, float]]:
        """Matched shares by side (None: all sides) and their cost by side.

        Each total is the builtin sum over the same values in placement order as the per-call scans it
        replaces (Python 3.12+ sums with compensation, so the order matters); summed again only when a
        placement was added or one of its fields changed."""
        placements = self.placements
        at = self._fills_at
        if at is None or at[0] != _placement_epoch or at[1] is not placements or at[2] != len(placements):
            every: List[float] = []
            up: List[float] = []
            down: List[float] = []
            up_cost: List[float] = []
            down_cost: List[float] = []
            for p in placements:
                filled = p.filled
                every.append(filled)
                if p.tok == "U":
                    up.append(filled)
                    up_cost.append(filled * p.price)
                elif p.tok == "D":
                    down.append(filled)
                    down_cost.append(filled * p.price)
            self._fills = (
                {None: sum(every), "U": sum(up), "D": sum(down)}, {"U": sum(up_cost), "D": sum(down_cost)})
            self._fills_at = (_placement_epoch, placements, len(placements))
        return self._fills

    def due(self, now: float):
        """The action to run now, or None (subclasses decide)."""
        return None


class WindowMap(dict):
    """A strategy's windows by key, with a `version` that changes on every insert, replace and removal, so
    an index of the windows is rebuilt only when the map changed."""

    version = 0

    def __setitem__(self, key, value):
        self.version += 1
        dict.__setitem__(self, key, value)

    def __delitem__(self, key):
        self.version += 1
        dict.__delitem__(self, key)

    def __ior__(self, other):
        self.version += 1
        return dict.__ior__(self, other)

    def pop(self, *args):
        self.version += 1
        return dict.pop(self, *args)

    def popitem(self):
        self.version += 1
        return dict.popitem(self)

    def setdefault(self, key, default=None):
        self.version += 1
        return dict.setdefault(self, key, default)

    def update(self, *args, **kwargs):
        self.version += 1
        dict.update(self, *args, **kwargs)

    def clear(self):
        self.version += 1
        dict.clear(self)


class RestingMakerStrategy(CryptoUpDownStrategy):
    ORDER_TYPE = "limit"
    TRIGGERS_ON_PRICE = False
    RECORDS_QUOTE_ONLY = True
    MIN_ORDER_SHARES = 5.0
    LOG_NAME = "Resting maker"

    def __init__(self, monitor_service):
        super().__init__(monitor_service)
        self._windows: Dict[Tuple[str, str], MakerWindow] = WindowMap()
        # Latest best bid/ask per token from the monitor's best_bid_ask feed (the top-of-book
        # source every other strategy trusts); the level-2 book is the fallback and the queue.
        self._quotes: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
        self._tasks: Set[asyncio.Task] = set()
        # Windows already dropped whose rows are still in the monitor's index (an after-the-end rule's rows
        # outlive its window): never rebuilt, since a rebuilt window could only close with nothing to book.
        self._finished: Set[Tuple[str, str]] = set()

    # --- subclass hooks ------------------------------------------------

    def _make_window(self, start: int, end: int, coin: str, rows: Dict[str, Dict[str, Any]]) -> MakerWindow:
        return MakerWindow(start=start, end=end, coin=coin, rows=rows)

    async def _step(self, window: MakerWindow, action, executor) -> None:
        raise NotImplementedError

    # --- monitor hooks -------------------------------------------------

    def check_trigger_condition(self, order, current_price, price_data_for_order) -> bool:
        return False

    async def promote_loaded_order(self, order: Dict[str, Any], price_data: Dict[str, Any]) -> None:
        """Start the row once its monitoring window opens; the clock does the rest."""
        expires_at = order.get("expires_at")
        if not OrderUtils.monitor_window_started(
            expires_at_utc=self.monitor_service._as_utc(expires_at) if expires_at is not None else None,
            monitor_interval=order.get("monitor_interval"),
            now_utc=datetime.now(timezone.utc),
        ):
            return
        try:
            price = OrderUtils.get_price_by_side(
                OrderUtils.get_price_by_token(price_data, order.get("token_id")), order
            )
        except (TypeError, ValueError):
            return
        # The maker runs on the clock, so start even when the side has no valid price
        # (a 0.99 favourite usually has no ask); the snapshot is then left empty.
        snapshot = float(price) if price is not None else None
        self.monitor_service.queue_order_start(order, snapshot)

    def post_order_execution_strategy_specifics(self, order_id, order, active_orders=None) -> None:
        pass

    def prepare_initial_order_dispatch(self, order, active_orders) -> bool:
        return True

    def record_price_update(self, order, price_data, receipt_time, now_utc=None) -> None:
        asset_id = price_data.get("asset_id")
        if asset_id:
            self._quotes[str(asset_id)] = (price_data.get("best_bid"), price_data.get("best_ask"))

    def forget_order(self, order_id: str) -> None:
        pass

    def retain_order_ids(self, order_ids) -> None:
        active = {
            str(order.get("token_id"))
            for by_token in (self.monitor_service.active_orders if self.monitor_service else {}).values()
            for orders in by_token.values()
            for order in orders
        }
        self._quotes = {k: v for k, v in self._quotes.items() if k in active}

    def _top(self, up_token: str, down_token: str) -> Tuple[Optional[float], Optional[float]]:
        """Up best bid/ask: the quote feed for either token (mirrored for Down), else the book."""
        if up_token in self._quotes:
            return self._quotes[up_token]
        if down_token in self._quotes:
            bid, ask = self._quotes[down_token]
            return (
                None if ask is None else round(1 - float(ask), 4),
                None if bid is None else round(1 - float(bid), 4),
            )
        return self._order_books().top(up_token)

    async def on_clock(self, now: float, started: Optional[Dict[Tuple[str, str], Dict[str, Dict[str, Any]]]] = None) -> None:
        """Run any step that is due for each window this strategy is trading.

        `started` is this strategy's `_started_windows()`, when the caller already built it for this turn."""
        if started is None:
            started = self._started_windows()
        window_of = self._windows.get
        for key, rows in started.items():
            window = window_of(key)
            if window is None:
                if key in self._finished:
                    continue
                window = self._new_window(rows)
                if window is None:
                    continue
                self._windows[key] = window
            if window.busy or window.done:
                continue
            window.clock = now
            action = window.due(now)
            if action is None:
                continue
            window.busy = True
            task = _start_now(self._run(window, action))
            if not task.done():     # a step that finished in its eager start needs no reference kept
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        for key in [k for k, w in self._windows.items() if w.end < now - 60 and not w.busy]:
            del self._windows[key]
            self._finished.add(key)
        if self._finished:
            self._finished.intersection_update(started)

    # --- window state --------------------------------------------------

    def _started_windows(self) -> Dict[Tuple[str, str], Dict[str, Dict[str, Any]]]:
        if self.monitor_service is None:
            return {}
        return started_windows_by_segment(self.monitor_service.active_orders, (self.STRAT_NAME_SEGMENT,))[
            self.STRAT_NAME_SEGMENT]

    def _new_window(self, rows: Dict[str, Dict[str, Any]]) -> Optional[MakerWindow]:
        if "U" not in rows or "D" not in rows or not rows["U"].get("expires_at"):
            return None
        up = rows["U"]
        name = str(up.get("strat_name"))
        end = int(self.monitor_service._as_utc(up["expires_at"]).timestamp())
        start = end - 60 * self._market_type_to_minutes(self._extract_market_type(name))
        self._order_books().link_pair(up["token_id"], rows["D"]["token_id"])
        return self._make_window(start, end, self.extract_coin_type(name), dict(rows))

    @staticmethod
    def _shares(size: float) -> float:
        """Round a share count down to the exchange's 0.01 lot."""
        return math.floor(size * 100 + 1e-6) / 100

    def _order_books(self):
        return self.monitor_service.websocket_service.order_books

    def _executor(self):
        return getattr(self.monitor_service, "resting_order_executor", None)

    # --- steps ---------------------------------------------------------

    async def _run(self, window: MakerWindow, action) -> None:
        try:
            executor = self._executor()
            if executor is None:
                logger.warning("%s has no resting-order executor; skipping window", self.LOG_NAME)
                window.done = True
            else:
                await self._step(window, action, executor)
        except Exception as e:
            logger.error("%s step %s failed: %s", self.LOG_NAME, action, e, exc_info=True)
        finally:
            window.busy = False

    async def _place(self, window: MakerWindow, executor, tok: str, price: float, shares: float,
                     exact_price: bool = False, paper_cancels_ahead: bool = False,
                     expires_s: Optional[float] = None, stake_in_flight: bool = False, fast_gate: bool = False,
                     timing: Optional[Dict[str, Any]] = None) -> Optional[Placement]:
        """Rest a BUY on the token's row and track it on the window."""
        kw: Dict[str, Any] = {}
        if fast_gate:
            kw["fast_gate"] = True
        if timing is not None:
            kw["timing"] = timing
        if exact_price:
            kw["exact_price"] = True
        if paper_cancels_ahead:
            kw["paper_cancels_ahead"] = True
        if expires_s is not None:
            kw["expires_s"] = expires_s
        if stake_in_flight:
            kw["stake_in_flight"] = True
        key = await executor.place_resting_order(window.rows[tok], price, shares, **kw)
        if key is None:
            return None
        placement = Placement(key=key, tok=tok, price=price, shares=shares)
        window.placements.append(placement)
        return placement

    async def _book_fills(self, window: MakerWindow, executor) -> None:
        """Mark the window done and record each row's matched shares as one fill."""
        window.done = True
        for tok, row in window.rows.items():
            fills = [(p.key, p.filled, p.price) for p in window.placements if p.tok == tok]
            if await executor.record_resting_fills(row["id"], row, fills, self.monitor_service.active_orders):
                logger.info("%s %s filled %s: %s", self.LOG_NAME, row.get("market_slug"), tok, fills)
