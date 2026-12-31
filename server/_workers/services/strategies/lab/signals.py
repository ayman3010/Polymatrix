"""Price inputs the lab rules share: Chainlink spot and TWAP60 reports, Binance spot, and a TWAP fair value.

Fair value: a market settles Up iff the TWAP60 report at the end E is at least the one at the start S
(`late_favourite/twap_lock.py`). The end TWAP is the mean of the Chainlink spot reports with observation
seconds E-60 .. E-1. The reports already received are fixed; each later report is the latest spot plus a
random walk with the realised per-second volatility. So the unknown part of the sum is normal with mean
n_unknown * spot and variance sigma^2 * V(a, b) (`twap_lock._V`), and P(Up) = Phi(z).

`binance=True` moves the latest Chainlink spot by the Binance return since that report was observed
(Chainlink follows Binance about 0.75 s late: exchange-lead-twap results).
"""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

from _workers.services.strategies.late_favourite.twap_lock import KEEP_SECONDS, TWAP_N, ListChainBuffer, _V_scalar

CHAINLINK_LAG_S = 0.75
SIGMA_WINDOW_S = 300          # seconds of Chainlink reports for the fair-value volatility
BINANCE_KEEP_S = 400.0
BINANCE_STALE_S = 5.0
SNAPSHOT_MAX_AGE_S = 0.2      # rebuild the Chainlink arrays at most this often
AT_MEMO_MAX = 64              # binance_at answers kept per coin until its next tick
# Window starts are multiples of 300 s. Their TWAP60 reports are kept for a day: a 4h window's strike is older
# than the Chainlink buffer (twap_lock.KEEP_SECONDS) for most of the window.
STRIKE_STEP_S = 300
STRIKE_KEEP_S = 86400
STRIKE_MARKET_KEEP = 64       # market start prices kept per coin (one per window read after a restart)
_MISSING = object()
STAMPS_KEEP = 512             # tick stamps kept per spot key (tick_stamps)
CROSS_SCAN_MAX_S = 5.0        # extreme_crossings reads at most this many seconds of new ticks
# Other spot feeds are kept beside Binance under their own key ("btc@coinbase"): the Binance methods
# (binance_at, move_bp, sigma_bp) read them when given that key. The update streams that carry them:
SPOT_FEEDS = {"spot": "binance", "coinbase_spot": "coinbase", "perp_spot": "perp"}
FEEDS = ("binance", "coinbase", "perp")  # the bots' feed setting: 0, 1, 2 (perp: Binance USD-M futures)


def feed_key(coin: str, feed: str = "binance") -> str:
    """The key of a coin's spot ticks from one feed: the coin for Binance, "<coin>@<feed>" for another."""
    return coin if feed == "binance" else f"{coin}@{feed}"


def _phi(z: float) -> float:
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def fair_up(ch, S: int, E: int, t: float, spot_scale: float = 1.0, iu: Optional[int] = None,
            strike: Optional[float] = None, vol_scale: float = 1.0) -> Optional[float]:
    """P(Up) at time t for the window [S, E) from Chainlink lists `ch` (a ListChainBuffer snapshot).

    `iu`, when the caller has it, is min(ch.received(t) - 1, ch.i(E - 1)) for this `ch` and `t`. `strike` is used
    when `ch` no longer holds the start S, and only once `ch` holds SIGMA_WINDOW_S of reports (after a restart,
    a volatility from a few seconds of reports is far off). `vol_scale` multiplies the realised volatility (1 = as
    measured; the stale-ask setting vol_scale)."""
    K, _ = ch.strike(S)
    kept = not (K == K)
    if kept:
        if strike is None:
            return None
        K = strike
    if iu is None:
        iu = ch.received(t) - 1              # latest report received by t
        iu = min(iu, ch.i(E - 1))
    if iu < 0 or (kept and iu < SIGMA_WINDOW_S):
        return None
    u_s = iu + ch.base
    spot = ch.px[iu] * spot_scale
    i_a = ch.i(E - TWAP_N)
    if iu >= i_a:
        if i_a < 0:
            return None                      # part of the end window is older than the buffer
        known = ch.cs[iu + 1] - ch.cs[i_a]
    else:
        known = 0.0
    need = TWAP_N * K - known
    lo = max(E - TWAP_N, u_s + 1)
    n_unk = max((E - 1) - lo + 1, 0)
    if n_unk == 0:
        return 1.0 if -need >= 0 else 0.0
    i0 = max(iu - SIGMA_WINDOW_S, 0)
    sig = math.sqrt(max(ch.cs2[iu + 1] - ch.cs2[i0 + 1], 0.0) / max(iu - i0, 1))
    sig = max(sig, 1e-6 * spot) * vol_scale
    V = _V_scalar(lo - u_s, (E - 1) - u_s)
    return _phi((n_unk * spot - need) / (sig * math.sqrt(V)))


class Signals:
    """Per-coin price state, filled from the monitor's RTDS updates."""

    def __init__(self) -> None:
        self._chains: Dict[str, ListChainBuffer] = {}
        self._snapshots: Dict[str, Tuple[float, object]] = {}
        self._binance: Dict[str, Deque[Tuple[float, float]]] = {}
        self._sigma_cache: Dict[Tuple[str, int, float], Optional[float]] = {}
        # The same Binance ticks grouped by receipt second, in arrival order (a mirror of `_binance`), so a
        # lookup reads a few seconds instead of the whole 400 s. `_unordered[coin]` counts held ticks that
        # arrived with an earlier receipt time than the tick before them; while it is not 0, `binance_at`
        # walks the ticks as before.
        self._binance_seconds: Dict[str, Dict[int, List[Tuple[float, float]]]] = {}
        self._unordered: Dict[str, int] = {}
        self._binance_last: Dict[str, float] = {}
        # Per coin, the seconds strictly inside the last sigma window and the squared 1 s returns between
        # them; dropped when a tick lands in (or leaves) one of those seconds.
        self._sigma_inner: Dict[str, Tuple[Tuple[int, int], List[Tuple[int, float]], List[float]]] = {}
        # binance_at answers per coin and t: the rules of one clock turn ask for the same t many times. Dropped
        # when a tick of that coin arrives.
        self._at_memo: Dict[str, Dict[float, Optional[float]]] = {}
        # Per coin, window start -> strike: the official TWAP60 report at the start (first one wins, as in the
        # Chainlink buffer), and the market's own start price (`set_strike`), used only without the report.
        self._strikes: Dict[str, Dict[int, float]] = {}
        self._market_strikes: Dict[str, Dict[int, float]] = {}
        # Per coin, the latest receive time of a Chainlink spot report (the feed age of the thinmk guard).
        self._chain_rcv: Dict[str, float] = {}
        # Per coin, the receive time of the first Chainlink spot report of this process (the volatility warm-up).
        self._chain_first: Dict[str, float] = {}
        # Per spot key, the stamps of the latest ticks: (receive s, exchange trade ms, receive perf_counter). The
        # decision timing lines of the fast makers (signal_post) read the stamps of the tick that fired them.
        self._stamps: Dict[str, Deque[Tuple[float, Optional[float], Optional[float]]]] = {}

    def record(self, coin: str, update: Dict) -> None:
        stream = update.get("stream")
        try:
            value = float(update["value"])
            rcv_s = float(update["received_timestamp"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            return
        if stream in SPOT_FEEDS:
            coin = feed_key(coin, SPOT_FEEDS[stream])
            self._at_memo.pop(coin, None)
            ticks = self._binance.setdefault(coin, deque())
            seconds = self._binance_seconds.setdefault(coin, {})
            if rcv_s < self._binance_last.get(coin, rcv_s):
                self._unordered[coin] = self._unordered.get(coin, 0) + 1
            self._binance_last[coin] = rcv_s
            tick = (rcv_s, value)
            ticks.append(tick)
            stamps = self._stamps.get(coin)
            if stamps is None:
                stamps = self._stamps[coin] = deque(maxlen=STAMPS_KEEP)
            stamps.append((rcv_s, update.get("timestamp"), update.get("received_perf")))
            second = int(rcv_s)
            seconds.setdefault(second, []).append(tick)
            self._touch_sigma(coin, second)
            while ticks and ticks[0][0] < rcv_s - BINANCE_KEEP_S:
                old_rcv = ticks.popleft()[0]
                old_second = int(old_rcv)
                bucket = seconds[old_second]
                bucket.pop(0)
                if not bucket:
                    del seconds[old_second]
                if ticks and ticks[0][0] < old_rcv:
                    self._unordered[coin] -= 1      # the next tick arrived out of order after this one
                self._touch_sigma(coin, old_second)
            return
        if stream not in ("chainlink_spot", "chainlink_twap"):
            return
        if stream == "chainlink_twap" and int(update.get("window_seconds") or 0) != 60:
            return
        try:
            obs_s = int(update["timestamp"]) // 1000
        except (KeyError, TypeError, ValueError):
            return
        chain = self._chains.get(coin)
        if chain is None:
            chain = self._chains[coin] = ListChainBuffer()
        if stream == "chainlink_spot":
            chain.add_spot(obs_s, value, rcv_s)
            self._chain_rcv[coin] = max(self._chain_rcv.get(coin, rcv_s), rcv_s)
            self._chain_first[coin] = min(self._chain_first.get(coin, rcv_s), rcv_s)
        else:
            chain.add_twap(obs_s, value, rcv_s)
            if obs_s % STRIKE_STEP_S == 0:
                strikes = self._strikes.setdefault(coin, {})
                strikes.setdefault(obs_s, value)
                for start in [k for k in strikes if k < obs_s - STRIKE_KEEP_S]:
                    del strikes[start]

    def set_strike(self, coin: str, S: int, price: float) -> None:
        """The start price of window S from the market (after a restart, the report at S is gone). An official
        report kept for S wins."""
        strikes = self._market_strikes.setdefault(coin, {})
        strikes[int(S)] = float(price)
        for start in sorted(strikes)[:-STRIKE_MARKET_KEEP]:
            del strikes[start]

    # --- Chainlink ---------------------------------------------------------

    def chain(self, coin: str):
        cached = self._snapshots.get(coin)
        now = time.monotonic()
        if cached is not None and now - cached[0] < SNAPSHOT_MAX_AGE_S:
            return cached[1]
        buffer = self._chains.get(coin)
        snap = buffer.snapshot() if buffer else None
        self._snapshots[coin] = (now, snap)
        return snap

    def fair_up(self, coin: str, S: int, E: int, t: float, binance: bool = False,
                vol_scale: float = 1.0, feed: str = "binance") -> Optional[float]:
        """With `binance`, the latest Chainlink spot moved by the return of the spot `feed` (Binance or another)."""
        ch = self.chain(coin)
        if ch is None:
            return None
        scale, iu = 1.0, None
        if binance:
            iu = min(ch.received(t) - 1, ch.i(E - 1))
            if iu < 0:
                return None
            spot = feed_key(coin, feed)
            then = self.binance_at(spot, iu + ch.base - CHAINLINK_LAG_S)
            now = self.binance_at(spot, t)
            if then is None or now is None:
                return None
            scale = now / then
        try:
            return fair_up(ch, S, E, t, scale, iu, self._kept_strike(coin, S, E), vol_scale)
        except (IndexError, ValueError):
            return None

    def strike(self, coin: str, S: int) -> Optional[float]:
        ch = self.chain(coin)
        if ch is None:
            return None
        try:
            K, _ = ch.strike(S)
        except (IndexError, ValueError):
            return None
        return K if K == K else None

    def _kept_strike(self, coin: str, S: int, E: int) -> Optional[float]:
        """The kept official report at S; else, for a window longer than the Chainlink buffer, the market's start
        price (a shorter window that began before a restart keeps the old rule: no strike)."""
        kept = self._strikes.get(coin, {}).get(S)
        if kept is None and E - S > KEEP_SECONDS:
            return self._market_strikes.get(coin, {}).get(S)
        return kept

    def has_strike(self, coin: str, S: int, E: int) -> bool:
        """True when `fair_up` has a strike for window [S, E): in the Chainlink buffer or kept."""
        return self._kept_strike(coin, S, E) is not None or self.strike(coin, S) is not None

    def last_report_second(self, coin: str, t: float) -> Optional[int]:
        """Observation second of the latest Chainlink spot report received by t."""
        ch = self.chain(coin)
        if ch is None:
            return None
        iu = ch.received(t) - 1
        return iu + ch.base if iu >= 0 else None

    def official_twap(self, coin: str, T: int) -> Optional[float]:
        """The official TWAP60 report observed at T, or None (no fallback to our own average)."""
        ch = self.chain(coin)
        if ch is None:
            return None
        k = ch.twap_obs(T)
        return k if k == k else None

    def previous_up(self, coin: str, S: int, minutes: int) -> Optional[bool]:
        """Outcome of the window that ended at S (the TWAP rule), or None without the reports."""
        now_k, prev_k = self.strike(coin, S), self.strike(coin, S - 60 * minutes)
        if now_k is None or prev_k is None:
            return None
        return now_k >= prev_k

    def chain_age_s(self, coin: str, now: float) -> float:
        """Seconds since the latest Chainlink spot report was received (inf with none)."""
        rcv = self._chain_rcv.get(coin)
        return math.inf if rcv is None else max(0.0, now - rcv)

    def chain_span_s(self, coin: str, now: float) -> float:
        """Seconds of Chainlink spot reports this process holds for the coin (0 with none): fair_up takes its
        volatility from up to SIGMA_WINDOW_S of them, so a shorter span after a restart gives a noisy fair value."""
        first = self._chain_first.get(coin)
        return 0.0 if first is None else max(0.0, now - first)

    # --- Binance -----------------------------------------------------------

    def spot_age_s(self, coin: str, now: float, feed: str = "binance") -> float:
        """Seconds since the latest price change of the spot feed was received (inf with none). The direct feed
        forwards price changes only, so a quiet price ages too."""
        rcv = self._binance_last.get(feed_key(coin, feed))
        return math.inf if rcv is None else max(0.0, now - rcv)

    def stream_age_s(self, now: float, feed: str = "binance") -> float:
        """Seconds since the latest price change of any coin of the spot feed was received (inf with none): the age
        of the stream itself. A coin with a coarse tick (DOGE 1.6 bp) keeps its price for seconds on a live stream."""
        suffix = "" if feed == "binance" else f"@{feed}"
        rcvs = [rcv for key, rcv in self._binance_last.items()
                if (("@" not in key) if not suffix else key.endswith(suffix))]
        return math.inf if not rcvs else max(0.0, now - max(rcvs))

    def binance_at(self, coin: str, t: float) -> Optional[float]:
        """Latest Binance price received at or before t (None without fresh data)."""
        memo = self._at_memo.get(coin)
        if memo is not None:
            p = memo.get(t, _MISSING)
            if p is not _MISSING:
                return p
        p = self._binance_at(coin, t)
        if memo is None or len(memo) >= AT_MEMO_MAX:
            memo = self._at_memo[coin] = {}
        memo[t] = p
        return p

    def _binance_at(self, coin: str, t: float) -> Optional[float]:
        ticks = self._binance.get(coin)
        if not ticks or ticks[0][0] > t:
            return None
        if not self._unordered.get(coin):
            # Ticks in receipt order: the answer is in the receipt seconds of the last 5 s before t.
            seconds = self._binance_seconds[coin]
            stale = t - BINANCE_STALE_S
            for second in range(int(t), int(stale) - 1, -1):
                for rcv, p in reversed(seconds.get(second, ())):
                    if rcv <= t:
                        return p if rcv >= stale else None
            return None
        for rcv, p in reversed(ticks):
            if rcv <= t:
                # No update for 5 s before t: treat the feed as stale.
                return p if rcv >= t - BINANCE_STALE_S else None
        return None

    def extreme_crossings(self, coin: str, since: float, until: float, lookback: float, threshold_bp: float,
                          since_n: int = 0) -> Tuple[Dict[str, Tuple[float, float, int, float]], Optional[Tuple[float, int]]]:
        """The first tick per direction, read after the cursor (since, since_n) and received by `until`, whose price
        is `threshold_bp` or more away from the extreme of the ticks received in the `lookback` seconds before it
        (arrival order; the tick itself is not in its own reference set). Each tick is a decision: the trigger fires
        on the trade that crosses, not on a later clock step.

        Receive times have 1 ms resolution, so several ticks can share one: a tick is identified by its receive time
        and its arrival index `n` among the ticks of that receive time. The cursor (since, since_n) reads the ticks
        received after `since`, and the ticks received at `since` from index since_n on.
        Returns {"U": (bp above the minimum, receive s, n, receive s of the last crossing tick), "D": (bp under the
        maximum, ...)} and the new cursor (receive s of the newest tick read, ticks read at that receive s), or None
        with no new tick."""
        out: Dict[str, Tuple[float, float, int, float]] = {}
        seconds = self._binance_seconds.get(coin)
        if not seconds or until < since:
            return out, None
        floor = until - CROSS_SCAN_MAX_S
        if since < floor:
            since, since_n = floor, 0
        ticks = [tick for second in range(int(since - lookback), int(until) + 1) for tick in seconds.get(second, ())
                 if since - lookback <= tick[0] <= until]
        if self._unordered.get(coin):
            ticks.sort(key=lambda tick: tick[0])      # stable: ticks of one receive time keep their arrival order
        lows: Deque[int] = deque()       # indexes of a rising run of prices (the front is the window minimum)
        highs: Deque[int] = deque()      # indexes of a falling run of prices (the front is the window maximum)
        cursor = None
        same_rcv, same_n = None, 0       # arrival index of the tick among the ticks of its receive time
        for i, (rcv, price) in enumerate(ticks):
            if rcv == same_rcv:
                same_n += 1
            else:
                same_rcv, same_n = rcv, 0
            while lows and ticks[lows[0]][0] < rcv - lookback:
                lows.popleft()
            while highs and ticks[highs[0]][0] < rcv - lookback:
                highs.popleft()
            if rcv > since or (rcv == since and same_n >= since_n):
                cursor = (rcv, same_n + 1)
                if lows:
                    up = (price / ticks[lows[0]][1] - 1.0) * 1e4
                    if up >= threshold_bp - 1e-9:
                        hit = out.get("U")
                        out["U"] = (up, rcv, same_n, rcv) if hit is None else (hit[0], hit[1], hit[2], rcv)
                if highs:
                    down = (1.0 - price / ticks[highs[0]][1]) * 1e4
                    if down >= threshold_bp - 1e-9:
                        hit = out.get("D")
                        out["D"] = (down, rcv, same_n, rcv) if hit is None else (hit[0], hit[1], hit[2], rcv)
            while lows and ticks[lows[-1]][1] >= price:
                lows.pop()
            lows.append(i)
            while highs and ticks[highs[-1]][1] <= price:
                highs.pop()
            highs.append(i)
        return out, cursor

    def tick_stamps(self, coin: str, rcv_s: float, n: Optional[int] = None
                    ) -> Optional[Tuple[Optional[float], Optional[float]]]:
        """(exchange trade ms, receive perf_counter) of the kept tick received at `rcv_s` with arrival index `n`
        among the ticks of that receive time (extreme_crossings), or of the newest such tick with no `n`; None
        when it is not kept."""
        same = []
        whole = False                   # True once a tick received before rcv_s shows the group is all kept
        for rcv, trade_ms, perf in reversed(self._stamps.get(coin) or ()):
            if rcv == rcv_s:
                if n is None:
                    return trade_ms, perf
                same.append((trade_ms, perf))
            elif rcv < rcv_s:
                whole = True
                break
        if n is None or not whole or n >= len(same):
            return None
        return same[len(same) - 1 - n]

    def move_bp(self, coin: str, t: float, lookback: float) -> Optional[float]:
        now, then = self.binance_at(coin, t), self.binance_at(coin, t - lookback)
        if now is None or then is None:
            return None
        return (now / then - 1.0) * 1e4

    def sigma_bp(self, coin: str, t: float, horizon: float, window: float = 300.0) -> Optional[float]:
        """Realised Binance volatility over `horizon` seconds, in bp, from 1 s returns over `window`."""
        key = (coin, int(t), horizon)
        if key not in self._sigma_cache:
            if len(self._sigma_cache) > 256:
                self._sigma_cache.clear()
            self._sigma_cache[key] = self._sigma_bp(coin, t, horizon, window)
        return self._sigma_cache[key]

    def _sigma_bp(self, coin: str, t: float, horizon: float, window: float) -> Optional[float]:
        """From the last tick (in arrival order) of each receipt second with t - window <= receipt <= t."""
        ticks = self._binance.get(coin)
        if not ticks or ticks[0][0] > t - window / 2:
            return None
        by_second = self._binance_seconds[coin]
        lo, hi = int(t - window), int(t)
        # Every tick of a second strictly between lo and hi is inside the window: those seconds and the
        # returns between them are kept until a tick changes one of them or the window moves.
        inner = self._sigma_inner.get(coin)
        if inner is None or inner[0] != (lo, hi):
            points = [(second, by_second[second][-1][1]) for second in range(lo + 1, hi) if second in by_second]
            squares = []
            for (a, pa), (b, pb) in zip(points, points[1:]):
                r = math.log(pb / pa) / math.sqrt(b - a)
                squares.append(r * r)
            inner = ((lo, hi), points, squares)
            self._sigma_inner[coin] = inner
        _, points, squares = inner
        first = self._last_between(by_second.get(lo), t - window, t)
        last = self._last_between(by_second.get(hi), t - window, t) if hi > lo else None
        count = len(points) + (first is not None) + (last is not None)
        if count < 30:
            return None
        squares = list(squares)
        if first is not None:
            # points is not empty here: count >= 30
            b, pb = points[0]
            r = math.log(pb / first) / math.sqrt(b - lo)
            squares.insert(0, r * r)
        if last is not None:
            a, pa = points[-1] if points else (lo, first)
            r = math.log(last / pa) / math.sqrt(hi - a)
            squares.append(r * r)
        var = sum(squares) / (count - 1)
        return math.sqrt(var * horizon) * 1e4

    def max_gap_s(self, coin: str, lo: float, hi: float) -> float:
        """The longest stretch with no tick (receipt seconds) in [lo, hi], counted from lo to the first tick and
        from the last tick to hi; hi - lo with no tick. The Binance outage skip of the L1 hour end-game code."""
        by_second = self._binance_seconds.get(coin) or {}
        prev, gap = lo, 0.0
        for second in range(int(lo), int(hi) + 1):
            bucket = by_second.get(second)
            if not bucket:
                continue
            # Inside one second a gap is under 1 s: the first and the last tick of the second are enough.
            for rcv, _ in (bucket[0], bucket[-1]) if int(lo) < second < int(hi) else bucket:
                if lo <= rcv <= hi:
                    gap = max(gap, rcv - prev)
                    prev = max(prev, rcv)
        return max(gap, hi - prev)

    def _touch_sigma(self, coin: str, second: int) -> None:
        inner = self._sigma_inner.get(coin)
        if inner is not None and inner[0][0] < second < inner[0][1]:
            del self._sigma_inner[coin]

    @staticmethod
    def _last_between(bucket, lo: float, hi: float) -> Optional[float]:
        for rcv, p in reversed(bucket or ()):
            if lo <= rcv <= hi:
                return p
        return None
