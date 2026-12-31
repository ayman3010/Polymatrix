"""Gold 15m maker probe `goldmk` (strategy-lab/mechanism_gold_maker.md, rule v1 frozen 2026-11-13).

A probe, not an edge test (owner rule 8.6): it measures our queue place, fill rate, fill time and markouts on the gold
(XAU) 15m Up/Down markets with 5-share post-only bids, live beside a linked paper twin that runs this same code.

Rule v1.1 (section 5 of the note; v1 frozen 2026-11-13, v1.1 the review fixes of PR #208 before any order):
  * quote from start + START_S to end - STOP_BEFORE_END_S (minutes 0 to 5); the stop cancels every bid;
  * only in the gold session (Sunday 18:15 ET to Friday 17:00 ET, not 17:00 to 18:15 ET), and not on the trading
    days of HOLIDAYS_ET (US holidays and early closes: the Chainlink XAU/USD stream can be frozen);
  * fair value from the Binance USDT-M XAUUSDT futures trades (`Tape`): K = the market's priceToBeat, P0 = the last
    trade before the start, premium b0 = ln(P0 / K) (no quotes when |b0 - 19.1 bp| > 10 bp), x = ln(P / K) - b0,
    F_up = Phi(x / sqrt(sigma^2 tau + sb^2)), sigma = SD of the 10 s log returns of 1 s bars over 30 min per sqrt(s);
  * a 5-share bid on each token at min(best bid of the other makers, floor_tick(F_tok - 1c)), in 20c to 80c, never
    at or over the ask. "The other makers": the level-2 bids less our own open bids (live: this bot's; the paper
    twin: its live sibling's, which the public book also shows), so a level that only we hold is never the target;
  * a bid keeps its price while it is under its cap, within 1c of its target and its token's fair value moved 2c or
    less since the placement; else it is re-quoted;
  * no new bid when the last futures trade is older than 1 s; resting bids are pulled when it is older than 3 s. The
    age is the larger of (now - the trade time) and (now - our receive time), so a box clock behind Binance can not
    make a stale feed look fresh;
  * one fill per token and market, at most 5 shares per token and 10 per market;
  * no bids while `state["settle_hold"]` is set (the strategy: the live bot holds a fill of an ended window that is
    not settled yet, which the stop check would mark at 0).
The loss stop is the bot's stop loss (checked by the execution service before each bid, with the worst loss of the
open and unbooked bids counted as stake in flight).

`quote` is the MakerRule quote function. It writes this turn's inputs to `state["gold"]`, which the strategy puts on
its `quote` and `unquote` lines of the order event log. The module imports nothing from rules.py (rules.py imports it).
"""

from __future__ import annotations

import bisect
import math
from collections import deque
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

COIN = "xau"                        # the coin of the bot name (xau_lab_goldmk_15m); the futures symbol is xauusdt
WINDOW_S = 900                      # 15m markets only
START_S = 2.0                       # quotes from start + 2 s ...
STOP_BEFORE_END_S = 600             # ... to end - 600 s (minutes 0 to 5); the stop cancels every bid
TICK = 0.01
SHARES = 5.0                        # the exchange minimum order size
HALF_SPREAD = 0.01                  # bid cap: floor_tick(F_tok - 1c)   (setting half_spread_cents)
KEEP = 0.01                         # a bid keeps its price within 1c of its target ...   (setting keep_cents)
REQUOTE_FAIR = 0.02                 # ... while its token's fair moved 2c or less        (setting requote_cents)
BAND = (0.20, 0.80)                 # bid prices quoted
FEED_MAX_AGE_S = 1.0                # no new bid when the last futures trade is older     (setting feed_age_ms)
FEED_PULL_AGE_S = 3.0               # resting bids are pulled when it is older            (setting feed_pull_ms)
PREMIUM_BP = 19.1                   # futures premium over the Chainlink open (metals-endgame, gold-maker power.py)
PREMIUM_BAND_BP = 10.0
OPEN_MAX_AGE_S = 5.0                # P0: the last trade before the start, at most 5 s before it
SB = 0.93e-4                        # proxy error over a 15m window (log units)
SIGMA_WINDOW_S = 1800
SIGMA_MIN_S = 600
SIGMA_STEP_S = 10
TAPE_KEEP_S = SIGMA_WINDOW_S + 600
MAX_SIDE_SHARES = 5.0               # hard inventory caps
MAX_WINDOW_SHARES = 10.0
STRIKE_RETRY_S = 3.0                # the priceToBeat read is tried again this often until it is there
LIVE_MAX_PLACES = 400               # bids per live window (the requote simulation: median 142, max 401)
REBATE = 0.2 * 0.07                 # paper maker rebate per share: REBATE * p * (1 - p)
ET = ZoneInfo("America/New_York")
SESSION_OPEN_MIN = 18 * 60 + 15     # the first gold window of a session starts at 18:15 ET
SESSION_CLOSE_MIN = 17 * 60         # the last one ends at 17:00 ET
# Trading days (ET) with no quotes: the US exchange holidays and early closes of the CME metals calendar, when the
# Chainlink XAU/USD stream can stop while the 24/7 futures move (a frozen stream settles every window Up). A trading
# day starts at 18:00 ET the evening before. The list must be extended before 2027-02-15.
HOLIDAYS_ET = frozenset(date.fromisoformat(d) for d in (
    "2026-11-26", "2026-11-27", "2026-12-24", "2026-12-25", "2026-12-31", "2027-01-01", "2027-01-18",
    "2027-02-15"))
RECENT_KEEP_S = 120.0               # the last trades kept for the price at a past time (fill time, markouts)
_EPS = 1e-9

Quote = Dict[str, Tuple[float, float]]


def _phi(z: float) -> float:
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def floor_tick(x: float) -> float:
    return round(math.floor(x / TICK + 1e-9) * TICK, 2)


def session_open(t: float) -> bool:
    """True inside the gold session: Sunday 18:15 ET to Friday 17:00 ET, except 17:00 to 18:15 ET each day."""
    et = datetime.fromtimestamp(t, ET)
    minute = et.hour * 60 + et.minute
    day = et.weekday()                              # Monday 0 ... Sunday 6
    if day == 5:
        return False
    if day == 6:
        return minute >= SESSION_OPEN_MIN
    if day == 4:
        return minute < SESSION_CLOSE_MIN
    return minute < SESSION_CLOSE_MIN or minute >= SESSION_OPEN_MIN


def trading_day(t: float) -> date:
    """The ET trading day of t: from 18:00 ET it is the next calendar day."""
    return (datetime.fromtimestamp(t, ET) + timedelta(hours=6)).date()


def holiday(t: float) -> bool:
    return trading_day(t) in HOLIDAYS_ET


class Tape:
    """Binance USDT-M XAUUSDT futures trades (stream `perp_spot`, every trade): the last trade, and the last price of
    each second of trade time for TAPE_KEEP_S (the open price and the volatility)."""

    def __init__(self) -> None:
        self.price: Optional[float] = None
        self.trade_s: Optional[float] = None        # exchange time of the last trade
        self.rcv_s: Optional[float] = None          # our receive time of the last trade
        self._secs: List[int] = []                  # bar seconds, ascending
        self._px: Dict[int, float] = {}
        self._sigma: Tuple[Optional[int], Optional[float]] = (None, None)
        # (trade time, receive time, price) of the last RECENT_KEEP_S of trades, in trade-time order.
        self._recent: deque = deque()

    def add_update(self, update: Dict[str, Any]) -> None:
        """A normalized `perp_spot` update (value, timestamp = trade ms, received_timestamp ms)."""
        try:
            price = float(update["value"])
            trade_s = float(update["timestamp"]) / 1000.0
            rcv_s = float(update["received_timestamp"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            return
        self.add(price, trade_s, rcv_s)

    def add(self, price: float, trade_s: float, rcv_s: float) -> None:
        if not price > 0 or not math.isfinite(trade_s):
            return
        if self.trade_s is None or trade_s >= self.trade_s:
            self.price, self.trade_s = price, trade_s
        self.rcv_s = rcv_s if self.rcv_s is None else max(self.rcv_s, rcv_s)
        recent = self._recent
        if not recent or trade_s >= recent[-1][0]:
            recent.append((trade_s, rcv_s, price))
        else:                                       # a late trade: keep the trade-time order
            items = list(recent)
            bisect.insort(items, (trade_s, rcv_s, price))
            recent.clear()
            recent.extend(items)
        while recent and recent[0][0] < recent[-1][0] - RECENT_KEEP_S:
            recent.popleft()
        sec = int(math.floor(trade_s))
        if sec not in self._px:
            if self._secs and sec < self._secs[-1]:
                bisect.insort(self._secs, sec)
            else:
                self._secs.append(sec)
        if self._sigma[0] is not None and sec <= self._sigma[0]:
            self._sigma = (None, None)              # a late trade inside the memo's bars (new bar or not)
        self._px[sec] = price
        if len(self._secs) > TAPE_KEEP_S + 600:
            cut = bisect.bisect_left(self._secs, self._secs[-1] - TAPE_KEEP_S)
            for old in self._secs[:cut]:
                del self._px[old]
            del self._secs[:cut]

    def age_s(self, now: float) -> float:
        """Seconds since the last trade: the larger of now - its exchange time and now - our receive time (inf with
        no trade). A box clock behind Binance makes the first too small, the second keeps the guard."""
        if self.trade_s is None:
            return math.inf
        return max(0.0, now - self.trade_s, now - (self.rcv_s if self.rcv_s is not None else self.trade_s))

    def latency_ms(self) -> Optional[float]:
        """Receive time less trade time of the last trade, ms (one-way latency plus the clock offset)."""
        if not self._recent:
            return None
        trade_s, rcv_s, _ = self._recent[-1]
        return (rcv_s - trade_s) * 1000.0

    def latencies_ms(self, t0: float, t1: float) -> List[float]:
        """Receive less trade time of each kept trade with a trade time in [t0, t1), ms."""
        return [(r - t) * 1000.0 for t, r, _ in self._recent if t0 <= t < t1]

    def price_at(self, t: float) -> Optional[float]:
        """The last trade price with a trade time at or before t: exact over the last RECENT_KEEP_S, else the
        1 s bar of the second before; None before the tape starts."""
        recent = self._recent
        if recent and recent[0][0] <= t:
            i = bisect.bisect_right(recent, (t, math.inf, math.inf))
            return recent[i - 1][2]
        return self._bar_at(int(math.floor(t)) - 1)

    def move_bp(self, t: float, lookback: float) -> Optional[float]:
        """The futures move over [t - lookback, t] in bp (the paper twin's delay model input)."""
        now, then = self.price_at(t), self.price_at(t - lookback)
        if now is None or then is None:
            return None
        return (now / then - 1.0) * 1e4

    def _bar_at(self, sec: int) -> Optional[float]:
        """The last price of the latest bar at or before second `sec` (None before the tape starts)."""
        i = bisect.bisect_right(self._secs, sec)
        return None if i == 0 else self._px[self._secs[i - 1]]

    def open_price(self, start: int) -> Optional[float]:
        """P0: the last trade with a trade time before `start`, if it is at most OPEN_MAX_AGE_S before it."""
        i = bisect.bisect_right(self._secs, start - 1)
        if i == 0 or self._secs[i - 1] < start - OPEN_MAX_AGE_S:
            return None
        return self._px[self._secs[i - 1]]

    def sigma(self, t: float) -> Optional[float]:
        """SD of the 10 s log returns of the 1 s bars over the last SIGMA_WINDOW_S before t, per sqrt(s) (log
        units); None with less than SIGMA_MIN_S of tape. Kept per second."""
        top = int(math.floor(t)) - 1
        if self._sigma[0] == top:
            return self._sigma[1]
        if not self._secs or self._secs[0] > top - SIGMA_MIN_S:
            return None
        points = []
        for k in range(SIGMA_WINDOW_S // SIGMA_STEP_S, -1, -1):
            sec = top - SIGMA_STEP_S * k
            if sec < self._secs[0]:
                continue
            price = self._bar_at(sec)
            if price is not None:
                points.append(math.log(price))
        returns = [b - a for a, b in zip(points, points[1:])]
        value = None
        if len(returns) >= SIGMA_MIN_S // SIGMA_STEP_S:
            mean = sum(returns) / len(returns)
            var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
            value = math.sqrt(var / SIGMA_STEP_S)
        self._sigma = (top, value)
        return value


def fair_up(price: float, open_px: float, ptb: float, sigma: float, tau: float) -> float:
    """F_up = Phi(x / sqrt(sigma^2 tau + sb^2)), x = ln(P / K) - ln(P0 / K)."""
    x = math.log(price / ptb) - math.log(open_px / ptb)
    sd = math.sqrt(sigma * sigma * max(tau, 0.0) + SB * SB)
    return _phi(x / sd)


def fair_value(tape: Optional[Tape], state: Dict[str, Any], start: int, end: int, t: float) -> Optional[float]:
    """F_up at t (now or a past time: the price is the last trade at or before t) with the window's K and P0 (no
    guards: the fill markouts use it after the quote time)."""
    ptb, open_px = state.get("ptb"), state.get("open_px")
    if tape is None or tape.price is None or not ptb or not open_px:
        return None
    price = tape.price_at(t)
    sigma = tape.sigma(t)
    if sigma is None or price is None:
        return None
    return fair_up(price, open_px, ptb, sigma, end - t)


def inputs(tape: Optional[Tape], state: Dict[str, Any], start: int, end: int, now: float,
           params: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The fair value and its inputs at `now`, or (None, the reason for no quotes)."""
    params = params or {}
    if end - start != WINDOW_S:
        return None, "series"
    if not (session_open(now) and session_open(start)):
        return None, "session"
    if holiday(start) or holiday(now):
        return None, "holiday"
    if tape is None or tape.price is None:
        return None, "no_feed"
    age = tape.age_s(now)
    if age > params.get("feed_pull_ms", FEED_PULL_AGE_S * 1000) / 1000.0 + _EPS:
        return None, "feed"
    ptb = state.get("ptb")
    if not ptb:
        return None, "no_strike"
    open_px = state.get("open_px")
    if open_px is None:
        open_px = tape.open_price(start)
        if open_px is None:
            return None, "no_open"
        state["open_px"] = open_px                  # fixed for the window
    premium_bp = math.log(open_px / ptb) * 1e4
    if abs(premium_bp - PREMIUM_BP) > PREMIUM_BAND_BP + _EPS:
        return None, "premium"
    sigma = tape.sigma(now)
    if sigma is None or sigma <= 0:
        return None, "sigma"
    tau = end - now
    up = fair_up(tape.price, open_px, ptb, sigma, tau)
    return {
        "fair_up": round(up, 5), "px": tape.price, "open_px": open_px, "ptb": ptb,
        "premium_bp": round(premium_bp, 3), "x_bp": round((math.log(tape.price / ptb) * 1e4 - premium_bp), 3),
        "sigma_bp": round(sigma * 1e4, 5), "tau_s": round(tau, 3), "feed_age_ms": round(age * 1000.0, 1),
        "feed_lat_ms": None if tape.latency_ms() is None else round(tape.latency_ms(), 1),
        "fresh": age <= params.get("feed_age_ms", FEED_MAX_AGE_S * 1000) / 1000.0 + _EPS,
    }, None


def own_bids(state: Dict[str, Any]) -> Dict[str, List[Tuple[float, float]]]:
    """Our bids that the public book shows, {tok: [(price, open shares)]}: the live bot's own (`live_resting`) and,
    for the paper twin, its live sibling's (`sibling_resting`, set by the strategy)."""
    out: Dict[str, List[Tuple[float, float]]] = {"U": [], "D": []}
    for key in ("live_resting", "sibling_resting"):
        for tok, bid in (state.get(key) or {}).items():
            if tok in out and bid is not None and bid[1] > _EPS:
                out[tok].append((float(bid[0]), float(bid[1])))
    return out


def others_bid(levels: Optional[List[Tuple[float, float]]], own: List[Tuple[float, float]]) -> Optional[float]:
    """The best bid price with shares of other makers: each level less our open shares at its price (when the level
    shows fewer shares than ours, the book does not show our bid yet and all of it is others')."""
    for price, size in levels or ():
        ours = sum(shares for p, shares in own if abs(p - price) < 1e-6)
        others = size - ours if size >= ours - 1e-6 else size
        if others > 1e-6:
            return price
    return None


def _count(state: Dict[str, Any], key: str) -> None:
    stats = state.setdefault("feed_stats", {})
    stats[key] = stats.get(key, 0) + 1


def quote(v) -> Quote:
    """Rule v1: the bids wanted now, {token: (price, shares)} (see the module docstring)."""
    state = v.state
    held: Dict[str, Tuple[float, float]] = state.setdefault("held", {})     # token -> (price, fair at placement)
    params = v.params or {}
    info, why = inputs(getattr(v, "tape", None), state, v.start, v.end, v.now, params)
    if info is not None and state.get("settle_hold"):
        info, why = None, "settle_hold"
    log: Dict[str, Any] = {"why": why, "side": {}}
    state["gold"] = log
    _count(state, "turns")
    if why is not None:
        _count(state, f"why_{why}")
    if info is None:
        held.clear()
        return {}
    log.update(info)
    if not info["fresh"]:
        _count(state, "stale_1s")
    if v.filled["U"] + v.filled["D"] >= MAX_WINDOW_SHARES - _EPS:
        held.clear()
        log["why"] = "inventory"
        return {}
    half = params.get("half_spread_cents", HALF_SPREAD * 100) / 100.0
    keep = params.get("keep_cents", KEEP * 100) / 100.0
    refair = params.get("requote_cents", REQUOTE_FAIR * 100) / 100.0
    resting = state.get("resting_px") or {}         # the window's resting bids, {token: price} (the strategy)
    own = own_bids(state)
    books, tokens = getattr(v, "books", None), getattr(v, "tokens", None)
    out: Quote = {}
    for tok in "UD":
        fair = info["fair_up"] if tok == "U" else 1.0 - info["fair_up"]
        levels = None
        if books is not None and tokens is not None:
            levels = books.levels(tokens[0] if tok == "U" else tokens[1], "SELL")
        bid, ask = others_bid(levels, own[tok]), v.ask(tok)
        cap = floor_tick(fair - half)
        last = held.get(tok)
        side = {"fair": round(fair, 5), "cap": cap, "bid": bid, "ask": ask, "top": v.bid(tok)}
        log[tok] = side
        reason = None
        if v.filled[tok] > 0 or v.filled[tok] >= MAX_SIDE_SHARES - _EPS:
            reason = "filled"                           # one fill per token: a partial fill closes it
        elif bid is None:
            # Never make the first level of an empty book, nor stay alone on a level only our bids hold.
            reason = "no_bid" if levels is not None else "no_book"
        elif not info["fresh"]:
            # The last futures trade is 1 to 3 s old: no new bid and no re-quote. A bid that rests stays while it
            # is under its cap (the fair value has not changed, only the time left).
            if last is not None and resting.get(tok) is not None and abs(resting[tok] - last[0]) < _EPS \
                    and last[0] <= cap + _EPS:
                out[tok] = (last[0], SHARES)
                side["price"] = last[0]
                continue
            reason = "feed_age"
        if reason is not None:
            held.pop(tok, None)
            log["side"][tok] = reason
            continue
        target = min(bid, cap)
        side["target"] = target
        if (last is not None and last[0] <= cap + _EPS and abs(last[0] - target) <= keep + _EPS
                and abs(fair - last[1]) <= refair + _EPS):
            price = last[0]                             # keep the price and the queue place
        else:
            price = target
            held[tok] = (price, fair)
        if not BAND[0] - _EPS <= price <= BAND[1] + _EPS:
            reason = "band"
        elif ask is not None and price >= ask - _EPS:
            reason = "cross"
        if reason is not None:
            held.pop(tok, None)
            log["side"][tok] = reason
            continue
        side["price"] = price
        out[tok] = (price, SHARES)
    return out


def strike_from_event(event: Any) -> Optional[float]:
    """The market's priceToBeat from a Gamma event (eventMetadata), or None."""
    try:
        price = float(((event or {}).get("eventMetadata") or {})["priceToBeat"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return price if price > 0 and math.isfinite(price) else None


def outcome_from_event(event: Any) -> Optional[str]:
    """'U' or 'D' once the market is resolved: finalPrice >= priceToBeat (eventMetadata), else the market's
    outcomePrices; None before the resolution."""
    if not isinstance(event, dict):
        return None
    meta = event.get("eventMetadata") or {}
    try:
        final, ptb = float(meta["finalPrice"]), float(meta["priceToBeat"])
        if final > 0 and ptb > 0:
            return "U" if final >= ptb else "D"
    except (KeyError, TypeError, ValueError):
        pass
    for market in event.get("markets") or []:
        prices = market.get("outcomePrices")
        if isinstance(prices, str):
            try:
                import json
                prices = json.loads(prices)
            except ValueError:
                prices = None
        try:
            up, down = float(prices[0]), float(prices[1])
        except (TypeError, ValueError, IndexError):
            continue
        if market.get("closed") and {up, down} == {0.0, 1.0}:
            return "U" if up == 1.0 else "D"
    return None
