"""Lab spot10 maker, replayed on PMData books and prints with the paper bot's own rule and paper fill model.

Shared with the bot (imported read-only from `server/_workers`):
  * `rules.resolve("spot10", settings)`: the maker rule (`_spot10`: a bid at the best bid of the side a 10 s
    Binance move above 2.2 bp favours, while the move lasts; one $ clip per side), its begin (the window start)
    and stop (the end - 3 s);
  * `Signals`: the Binance price state and `move_bp`, fed with the same price changes as the stale-ask replay
    (`infra/binance.py`: price changes only, received 107 ms after the trade);
  * `PaperRestingOrders`: the paper fill of a resting bid. The bid joins the back of the queue shown at its price
    when it is placed; a sell print at the price eats that queue first; a print below the price, or a buy print of
    the other token at 1 - p or above, fills it outright.
The step is `LabStrategy._maker_step` on the monitor's 0.1 s clock: read the matched shares, run the rule, cancel
a bid the rule no longer wants at that price (or that is full), place the bid it wants. Each cancel and each post
waits a delay drawn from the live maker probe (`lab/maker_delays.py`, as the paper bot), one after the other, and
the window's next turn is the first clock turn after its step. At the stop, cancel and book. Fills are held to settlement; a paper maker fill pays no fee and gets the paper rebate (20% of
0.07·p·(1−p) per share). The scratch settings (a taker exit) are not replayed.

The same replay runs the other clock-driven lab maker rules by their id (`run(..., strategy_id=...)`): pairladder
(rules._pairladder, a Binance fair value) also gets the Chainlink reports at their PMData receipt time plus 350 ms
(strategy_graph.CHAINLINK_RELAY_EXTRA_US, the bots' relay), so `Signals.fair_up` sees what the bot sees.

Differences from the paper bot: the book and prints are PMData's receipts, not the bot's own websocket; the bot's
clock turns are not aligned to 0.1 s (the box runs a turn on each price or book event).
"""
from __future__ import annotations

from bisect import bisect_right
import heapq
import itertools
from collections import Counter, defaultdict
from datetime import datetime, timezone
import math
from pathlib import Path
import random
import sys
from time import monotonic

import numpy as np
import pyarrow.parquet as pq

from ...infra.types import SECOND

_SERVER = str(Path(__file__).resolve().parents[3])
if _SERVER not in sys.path:      # the bot code imports `_workers...` from server/
    sys.path.append(_SERVER)

from _workers.services.execution.paper_resting_orders import PaperRestingOrders  # noqa: E402
from _workers.services.strategies.lab import maker_delays, rules  # noqa: E402
from _core.trading import fill_model  # noqa: E402
from _workers.services.strategies.lab.signals import Signals  # noqa: E402
from ..staleask.staleask_rules import ReplaySignals  # noqa: E402

STRATEGY_ID = "spot10"
FAIR_RULES = frozenset({"pairladder"})       # rules that read the fair value: they need the Chainlink reports
CHAINLINK_EXTRA_US = 350_000                 # strategy_graph.CHAINLINK_RELAY_EXTRA_US
CLOCK_S = 0.1                    # OrderbookMonitorService.CLOCK_INTERVAL_SECONDS
MIN_ORDER_SHARES = 5.0           # RestingMakerStrategy.MIN_ORDER_SHARES
REBATE_SHARE = 0.20              # OrderExecutionService.PAPER_MAKER_REBATE_SHARE
FEE_RATE, FEE_EXPONENT = 0.07, 1.0   # OrderExecutionService.PAPER_FEE_FALLBACK (crypto Up/Down)
MARKOUTS_S = (1, 5, 30, 60)
SKEW_BP = 0.3                    # the fill-skew cut: a 1 s Binance move this large toward or against the bought side
BANDS = ((0.0, 0.10, "0-10c"), (0.10, 0.30, "10-30c"), (0.30, 0.50, "30-50c"), (0.50, 0.70, "50-70c"),
         (0.70, 1.01, "70-100c"))
_US = 1_000_000


def _level(price):
    return round(float(price), 4)


class _Books:
    """The Up book from PMData (the archive stores the Up side); the Down book is its mirror. The interface
    PaperRestingOrders reads: `bid_depth(token, price)` and `pair(token)`."""

    def __init__(self):
        self.bids, self.asks = {}, {}
        self.best_bid = self.best_ask = None

    def snapshot(self, bids, asks):
        self.bids = {p: s for p, s in bids if s > 0}
        self.asks = {p: s for p, s in asks if s > 0}
        self.best_bid = max(self.bids, default=None)
        self.best_ask = min(self.asks, default=None)

    def change(self, buy, price, size):
        """One level set to `size` (0 removes it); the best price is searched again only when it left."""
        if buy:
            if size > 0:
                self.bids[price] = size
                if self.best_bid is None or price > self.best_bid:
                    self.best_bid = price
            elif self.bids.pop(price, None) is not None and price == self.best_bid:
                self.best_bid = max(self.bids, default=None)
        else:
            if size > 0:
                self.asks[price] = size
                if self.best_ask is None or price < self.best_ask:
                    self.best_ask = price
            elif self.asks.pop(price, None) is not None and price == self.best_ask:
                self.best_ask = min(self.asks, default=None)

    def bid_depth(self, token, price):
        if token == "U":
            return self.bids.get(_level(price), 0.0)
        return self.asks.get(_level(1 - price), 0.0)

    @staticmethod
    def pair(token):
        return "D" if token == "U" else "U"

    def top(self):
        return self.best_bid, self.best_ask

    def levels(self, depth=10):
        """The Up book's best `depth` levels per side, [[price, size]] as strings (the chart's saved books)."""
        bids = sorted(self.bids.items(), reverse=True)[:depth]
        asks = sorted(self.asks.items())[:depth]
        return {"bids": [[str(p), str(q)] for p, q in bids], "asks": [[str(p), str(q)] for p, q in asks]}


def _micros(table, column):
    """UTC microseconds of a timestamp[us] column (naive datetimes would be read in the local time zone)."""
    import pyarrow as pa
    return table.column(column).cast(pa.int64()).fill_null(0).to_pylist()


def _book_rows(path):
    """(receipt us, kind, bids, asks, change price, change size, change side) in receipt order; the level lists
    are read for the snapshots only."""
    import pyarrow.compute as pc
    table = pq.read_table(path, columns=["local_timestamp", "event_type", "bid_prices", "bid_sizes", "ask_prices",
                                         "ask_sizes", "pc_price", "pc_size", "pc_side"])
    kinds = table.column("event_type").to_pylist()
    snapshots = table.filter(pc.equal(table.column("event_type"), "book"))
    levels = iter(list(zip(*(snapshots.column(c).to_pylist()
                             for c in ("bid_prices", "bid_sizes", "ask_prices", "ask_sizes")))))
    rows = []
    for t, kind, price, size, side in zip(_micros(table, "local_timestamp"), kinds, table.column("pc_price").to_pylist(),
                                          table.column("pc_size").to_pylist(), table.column("pc_side").to_pylist()):
        if kind == "book":
            bp, bs, ap, asz = next(levels)
            rows.append((t, kind, [(_level(p), float(q)) for p, q in zip(bp or (), bs or ())],
                         [(_level(p), float(q)) for p, q in zip(ap or (), asz or ())], None, None, None))
        elif kind == "price_change" and price is not None:
            rows.append((t, kind, None, None, _level(price), float(size or 0.0), side == "BUY"))
    rows.sort(key=lambda r: r[0])
    return rows


def _trade_rows(path):
    if path is None:
        return []
    table = pq.read_table(path, columns=["local_timestamp", "outcome", "price", "size", "side"])
    data = table.to_pydict()
    rows = [(t, "U" if str(o).lower() in ("yes", "up") else "D", float(p), float(s), str(side).upper())
            for t, o, p, s, side in zip(_micros(table, "local_timestamp"), data["outcome"], data["price"],
                                        data["size"], data["side"])]
    rows.sort(key=lambda r: r[0])
    return rows


def rebate(shares, price):
    return shares * REBATE_SHARE * FEE_RATE * (price * (1 - price)) ** FEE_EXPONENT


class Spot10Replay:
    def __init__(self, parameters, strategy_id=STRATEGY_ID, cancels_ahead=False,
                 ahead_fraction=fill_model.QUEUE_SHARE["crypto"],
                 order_delays=True):
        self.cancels_ahead, self.ahead_fraction = cancels_ahead, ahead_fraction
        self.order_delays = order_delays
        self.settings = dict(parameters)
        if self.settings.get("scratch"):
            raise ValueError("The spot10 replay has no scratch (taker exit) model; use scratch 0")
        _, _, self.rule, self.settings = rules.resolve(strategy_id, self.settings)
        if self.rule is None or self.rule.on_spot or self.rule.inputs or self.rule.close or self.rule.scratch:
            raise ValueError(f"{strategy_id} is not a clock-driven lab maker rule without extra inputs")
        if self.rule.feed != "binance":
            raise ValueError(f"The maker replay has Binance data only; use feed 0, not {self.rule.feed}")
        self.strategy_id = strategy_id
        self.clip = float(self.settings.get("budget_usdc", 5) or 5)
        self.signals = ReplaySignals() if strategy_id in FAIR_RULES else Signals()
        self._binance = (np.zeros(0, np.int64), np.zeros(0))
        self._next_tick = 0
        self._chainlink = []
        self._next_report = 0
        self.placed = 0
        self.cancelled = 0

    def set_binance(self, receipt_us, prices):
        self._binance = (receipt_us, prices)
        self._next_tick = 0

    def set_chainlink(self, reports):
        """[(receipt us, stream, value, observation ms)] in receipt order."""
        self._chainlink = reports
        self._next_report = 0

    def _feed_binance(self, coin, now_us):
        reports, k = self._chainlink, self._next_report
        while k < len(reports) and reports[k][0] <= now_us:
            t, stream, value, observed_ms = reports[k]
            self.signals.record(coin, {"stream": stream, "value": value, "received_timestamp": t / 1000.0,
                                       "timestamp": observed_ms, "window_seconds": 60})
            k += 1
        self._next_report = k
        times, prices = self._binance
        i = self._next_tick
        stop = bisect_right(times, now_us, lo=i) if i < len(times) else i
        for j in range(i, stop):
            self.signals.record(coin, {"stream": "spot", "value": prices[j], "received_timestamp": times[j] / 1000.0})
        self._next_tick = stop

    def run_market(self, market, l2_path, trades_path, trace=None):
        """Fills of one window: [{time_us, outcome, price, size, queue_ahead, through, markouts}]. With a `trace`
        dict (the one-market chart), also keeps the Up top of book at each change ("quotes": (us, bid, ask)) and
        the Up book at each placement and fill (key "book" of each placement and fill)."""
        books = _Books()
        fills = []
        clock = {"now": 0}
        quotes = trace.setdefault("quotes", []) if trace is not None else None

        def on_event(event, key, order, **fields):
            if event == "fill":
                fills.append({"time_us": clock["now"], "outcome": "Up" if order.token_id == "U" else "Down",
                              "tok": order.token_id, "price": order.price, "size": round(fields["shares"], 6),
                              "through": bool(fields.get("through")), "print_price": fields.get("print_price"),
                              "order_id": key})
                if trace is not None:
                    fills[-1]["book"] = books.levels()

        paper = PaperRestingOrders(order_books=books, on_event=on_event, cancels_ahead=self.cancels_ahead,
                                   ahead_fraction=self.ahead_fraction)
        rows, prints = _book_rows(l2_path), _trade_rows(trades_path)
        mids_t, mids = [], []
        start, end = market.start_us // SECOND, market.end_us // SECOND
        begin_us = int(self.rule.begin(start, end) * _US)
        stop_us = int(self.rule.stop(start, end) * _US)
        state, resting, placements = {}, {}, []
        ri = ti = 0
        seq = 0

        def advance(now_us):
            nonlocal ri, ti
            while ri < len(rows) or ti < len(prints):
                book_t = rows[ri][0] if ri < len(rows) else None
                trade_t = prints[ti][0] if ti < len(prints) else None
                if book_t is not None and book_t <= now_us and (trade_t is None or book_t <= trade_t):
                    _, kind, bids, asks, pc_price, pc_size, pc_buy = rows[ri]
                    ri += 1
                    if kind == "book":
                        books.snapshot(bids, asks)
                    else:
                        books.change(pc_buy, pc_price, pc_size)
                    paper.refresh_levels()
                    bid, ask = books.best_bid, books.best_ask
                    if quotes is not None and (not quotes or quotes[-1][1:] != (bid, ask)):
                        quotes.append((book_t, bid, ask))
                    if bid is not None and ask is not None:
                        mid = (bid + ask) / 2
                        if not mids or mids[-1] != mid:
                            mids_t.append(book_t)
                            mids.append(mid)
                elif trade_t is not None and trade_t <= now_us:
                    t, tok, price, size, side = prints[ti]
                    ti += 1
                    clock["now"] = t
                    paper.on_trade({"asset_id": tok, "side": side, "price": price, "size": size})
                else:
                    break

        def totals():
            shares, cost = {"U": 0.0, "D": 0.0}, {"U": 0.0, "D": 0.0}
            for p in placements:
                p["filled"] = paper.matched(p["key"]) if p["key"] in paper.orders else p["filled"]
                shares[p["tok"]] += p["filled"]
                cost[p["tok"]] += p["filled"] * p["price"]
            return shares, cost

        rng = random.Random(f"{market.slug}:{self.strategy_id}")
        fast = self.rule.fast           # quote on each Binance tick too; a step's cancels and posts go out together
        pending, order_seq = [], itertools.count()      # (effective µs, seq, action, token, placement)

        def draw(kind, move_bp):
            if self.order_delays is True:   # the live draws, by the 1 s move; a number: a fixed delay (studies)
                return (maker_delays.post_s if kind == "post" else maker_delays.cancel_s)(rng, move_bp)
            return float(self.order_delays or 0.0)

        def run_pending(until_us):
            """Apply the order actions that take effect by until_us, each at its own time and book."""
            while pending and pending[0][0] <= until_us:
                at, _, action, tok, placement = heapq.heappop(pending)
                advance(at)
                clock["now"] = at
                if action == "cancel":      # prints in the cancel delay could still fill the bid
                    placement["filled"] = paper.cancel(placement["key"])
                    self.cancelled += 1
                    continue
                order = paper.place(placement["key"], tok, placement["price"], placement["shares"])
                placement.update(queue_ahead=order.queue_ahead, time_us=at)
                if trace is not None:
                    placement["book"] = books.levels()
                placements.append(placement)
                resting[tok] = placement
                self.placed += 1

        def send(actions, t, move_bp):
            """Send a step's actions at t; returns the time the step is done. One after the other (the bot awaits
            each), or all at once for a fast rule."""
            done = t
            for action, tok, placement in actions:
                start = t if fast else done
                at = start + int(draw("cancel" if action == "cancel" else "post", move_bp) * _US)
                heapq.heappush(pending, (at, next(order_seq), action, tok, placement))
                done = max(done, at)
            return done

        clock_times = range(begin_us, stop_us, int(CLOCK_S * _US))
        if fast:
            ticks = self._binance[0]
            lo, hi = bisect_right(ticks, begin_us), bisect_right(ticks, stop_us - 1)
            decisions = heapq.merge(clock_times, (int(x) for x in ticks[lo:hi]))
        else:
            decisions = iter(clock_times)
        busy_until, last = begin_us, None
        for t in decisions:
            if t == last or t < busy_until:
                continue                # the window's step is still running, as in the bot
            last = t
            self._feed_binance(market.asset, t)
            run_pending(t)
            advance(t)
            clock["now"] = t
            shares, cost = totals()
            bid, ask = books.top()
            view = rules.View(signals=self.signals, coin=market.asset, start=start, end=end, now=t / _US,
                              up_bid=bid, up_ask=ask, usdc=self.clip, filled=shares,
                              paid={k: (cost[k] / shares[k] if shares[k] > 0 else None) for k in "UD"},
                              state=state, params=self.settings)
            wanted = self.rule.quote(view)
            actions = []
            for tok in "UD":
                want = wanted.get(tok)
                placement = resting.get(tok)
                if placement is not None:
                    placement["filled"] = paper.matched(placement["key"])
                    if want is None or want[0] != placement["price"] or placement["filled"] >= placement["shares"] - 1e-9:
                        actions.append(("cancel", tok, resting.pop(tok)))
                        placement = None
                if placement is not None or want is None:
                    continue
                size = math.floor(want[1] * 100 + 1e-6) / 100
                if size < MIN_ORDER_SHARES:
                    continue
                seq += 1
                actions.append(("post", tok, {"key": f"{market.slug}:{tok}:{seq}", "tok": tok, "price": want[0],
                                              "shares": size, "filled": 0.0, "decided_us": t}))
            if actions:
                busy_until = send(actions, t, self.signals.move_bp(market.asset, t / _US, 1.0))
        # The close: the first turn at or after the stop when the last step is done; every bid is cancelled.
        close_us = max(stop_us, busy_until)
        self._feed_binance(market.asset, close_us)
        run_pending(close_us)
        advance(close_us)
        clock["now"] = close_us
        send([("cancel", tok, resting.pop(tok)) for tok in list(resting)], close_us,
             self.signals.move_bp(market.asset, close_us / _US, 1.0))
        run_pending(float("inf"))
        # Markouts: the token's book mid h seconds after the fill (the last mid before the end, if later).
        last_us = market.end_us - 1
        times, prices = self._binance
        for fill in fills:
            fill["move_1s_bp"] = _move_toward(times, prices, fill["time_us"], fill["tok"])
            marks = {}
            for h in MARKOUTS_S:
                at = min(fill["time_us"] + h * _US, last_us)
                i = bisect_right(mids_t, at) - 1
                if i < 0:
                    marks[f"{h}s"] = None
                    continue
                mid = mids[i] if fill["tok"] == "U" else 1 - mids[i]
                marks[f"{h}s"] = round(mid - fill["price"], 6)
            fill["markouts"] = marks
        return fills, placements


def _move_toward(times, prices, t_us, tok):
    """The Binance move (bp) in the 1 s before t_us toward the bought token: a rise for Up, a fall for Down."""
    now, then = bisect_right(times, t_us) - 1, bisect_right(times, t_us - _US) - 1
    if now < 0 or then < 0:
        return None
    move = (prices[now] / prices[then] - 1.0) * 1e4
    return round(float(move if tok == "U" else -move), 4)


def fill_skew(fills, threshold_bp=SKEW_BP):
    """Fills after a 1 s Binance move of threshold_bp or more toward the bought side, per fill after one against
    it (research/trader-dsp: the wallet's makers 2.53, all BTC 5m makers 0.34)."""
    moves = [f.get("move_1s_bp") for f in fills]
    toward = sum(1 for m in moves if m is not None and m >= threshold_bp)
    against = sum(1 for m in moves if m is not None and m <= -threshold_bp)
    return {"toward": toward, "against": against, "ratio": round(toward / against, 3) if against else None}


def band(price):
    return next(name for lo, hi, name in BANDS if lo - 1e-9 <= price < hi)


def t_stat(values):
    values = np.asarray(values, dtype=float)
    if len(values) < 2 or values.std(ddof=1) == 0:
        return None
    return float(values.mean() / (values.std(ddof=1) / math.sqrt(len(values))))


def _chainlink_reports(reader):
    """{asset: [(receipt us + relay, stream, value, observation ms)]} from the PMData Chainlink files."""
    out = defaultdict(list)
    for event in reader.reference_events():
        stream = "chainlink_spot" if event.kind == "spot" else "chainlink_twap"
        out[event.asset].append((event.receipt_us + CHAINLINK_EXTRA_US, stream, float(event.price),
                                 event.exchange_us // 1000))
    for reports in out.values():
        reports.sort(key=lambda r: r[0])
    return out


def run_one(market, reader, feed, parameters, strategy_id=STRATEGY_ID, cancels_ahead=False,
            ahead_fraction=fill_model.QUEUE_SHARE["crypto"]):
    """One market for the chart: (row, fills, placements, trace) with the trace of `run_market`. The Binance feed
    should start before the market (the rules read up to 300 s of history)."""
    replay = Spot10Replay(parameters, strategy_id, cancels_ahead, ahead_fraction)
    t, p = feed.load(market.asset)
    replay.set_binance(t + feed.feed_age_us, p)
    replay.set_chainlink(_chainlink_reports(reader).get(market.asset, []) if strategy_id in FAIR_RULES else [])
    labels = {label.market: label.winner_up for label in reader.labels()}
    l2, trades = reader.market_file(market, "l2"), reader.market_file(market, "trades")
    if l2 is None:
        raise FileNotFoundError(f"No L2 file for {market.slug}")
    trace = {}
    fills, placements = replay.run_market(market, l2, trades, trace)
    for fill in fills:
        fill["market"] = market.slug
    return _row(market, fills, labels, data=True, orders=len(placements)), fills, placements, trace


def run(markets, reader, feed, parameters, progress=None, strategy_id=STRATEGY_ID, cancels_ahead=False,
        ahead_fraction=fill_model.QUEUE_SHARE["crypto"]):
    """(market rows, fills, statistics) over the scheduled markets, in market order. `cancels_ahead` and
    `ahead_fraction`: the PaperRestingOrders queue options (execution settings queue_model, queue_ahead_pct)."""
    replay = Spot10Replay(parameters, strategy_id, cancels_ahead, ahead_fraction)
    chainlink = _chainlink_reports(reader) if strategy_id in FAIR_RULES else {}
    labels = {label.market: label.winner_up for label in reader.labels()}
    times, prices = {}, {}
    for asset in sorted({m.asset for m in markets}):
        t, p = feed.load(asset)
        times[asset], prices[asset] = t + feed.feed_age_us, p
    rows, all_fills = [], []
    began = monotonic()
    by_asset = defaultdict(list)
    for market in sorted(markets, key=lambda m: m.start_us):
        by_asset[market.asset].append(market)
    for asset, group in by_asset.items():
        replay.signals = ReplaySignals() if strategy_id in FAIR_RULES else Signals()
        replay.set_binance(times[asset], prices[asset])
        replay.set_chainlink(chainlink.get(asset, []))
        for n, market in enumerate(group):
            l2 = reader.market_file(market, "l2")
            trades = reader.market_file(market, "trades")
            if l2 is None:
                rows.append(_row(market, [], labels, data=False))
                continue
            fills, placements = replay.run_market(market, l2, trades)
            for fill in fills:
                fill["market"] = market.slug
            all_fills.extend(fills)
            rows.append(_row(market, fills, labels, data=True, orders=len(placements)))
            if progress is not None and n % 12 == 0:
                progress(stage="Simulating", completed_markets=len(rows), total_markets=len(markets),
                         elapsed_seconds=monotonic() - began)
    rows.sort(key=lambda r: r["start_us"])
    return rows, all_fills, {"placed": replay.placed, "cancelled": replay.cancelled}


def _row(market, fills, labels, data, orders=0):
    winner = labels.get(market.slug)
    shares = sum(f["size"] for f in fills)
    notional = sum(f["size"] * f["price"] for f in fills)
    rebates = sum(rebate(f["size"], f["price"]) for f in fills)
    if winner is None:
        payout_low, payout_high = 0.0, shares
    else:
        payout_low = payout_high = sum(f["size"] for f in fills if (f["outcome"] == "Up") == winner)
    outcomes = {f["outcome"] for f in fills}
    return {"market": market.slug, "asset": market.asset, "start_us": market.start_us,
            "winner": None if winner is None else ("Up" if winner else "Down"),
            "data_available": data, "orders_placed": orders,
            "filled_shares": shares, "entry_notional": notional, "rebates": rebates, "fees": 0.0,
            "pnl_before_rebates": payout_low - notional,
            "pnl_lower": payout_low - notional + rebates, "pnl_upper": payout_high - notional + rebates,
            "outcome": next(iter(outcomes)) if len(outcomes) == 1 else "Both" if outcomes else None,
            "fills": fills,
            "status": "missing_data" if not data else "filled" if fills else "unfilled_attempt" if orders else "no_signal"}


def statistics(rows, fills):
    """P&L per $ overall, by day and by fill-price band; t over filled markets; markouts."""
    winners = {r["market"]: r["winner"] for r in rows}
    filled = [r for r in rows if r["filled_shares"] > 0]
    cost = sum(r["entry_notional"] for r in rows)
    pnl = sum(r["pnl_lower"] for r in rows)
    per_market = [r["pnl_lower"] / r["entry_notional"] for r in filled if r["entry_notional"] > 0]
    out = {"filled_markets": len(filled), "fills": len(fills), "cost": cost, "pnl_net": pnl,
           "pnl_before_rebates": sum(r["pnl_before_rebates"] for r in rows),
           "rebates": sum(r["rebates"] for r in rows), "pnl_per_dollar": pnl / cost if cost else None,
           "t_markets_pnl": t_stat([r["pnl_lower"] for r in filled]),
           "t_markets_pnl_per_dollar": t_stat(per_market),
           "through_fill_share": (sum(f["through"] for f in fills) / len(fills)) if fills else None}
    groups = {"by_band": lambda f: band(f["price"]),
              "by_day": lambda f: datetime.fromtimestamp(f["time_us"] / _US, timezone.utc).date().isoformat()}
    for name, key in groups.items():
        acc = defaultdict(lambda: [0.0, 0.0, 0.0, 0])
        for f in fills:
            w = winners.get(f["market"])
            if w is None:
                continue
            a = acc[key(f)]
            a[0] += f["size"] * f["price"]
            a[1] += f["size"] * ((f["outcome"] == w) - f["price"]) + rebate(f["size"], f["price"])
            a[3] += 1
        out[name] = {k: {"fills": v[3], "cost": round(v[0], 4), "pnl": round(v[1], 4),
                         "pnl_per_dollar": round(v[1] / v[0], 5) if v[0] else None}
                     for k, v in sorted(acc.items())}
    marks = {}
    for h in [f"{s}s" for s in MARKOUTS_S]:
        values = [(f["markouts"][h], f["size"]) for f in fills if f["markouts"].get(h) is not None]
        weight = sum(s for _, s in values)
        marks[h] = round(sum(m * s for m, s in values) / weight, 5) if weight else None
    settle = [(((f["outcome"] == winners[f["market"]]) - f["price"]), f["size"]) for f in fills
              if winners.get(f["market"]) is not None]
    weight = sum(s for _, s in settle)
    marks["settle"] = round(sum(m * s for m, s in settle) / weight, 5) if weight else None
    out["markouts_share_weighted"] = marks
    out["fill_counts"] = dict(Counter("through" if f["through"] else "queue" for f in fills))
    out["fill_skew_1s"] = fill_skew(fills)
    return out
