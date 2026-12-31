"""Causal TWAP-lock statistic z_s from live Chainlink reports.

`z_series`, `_V` and `Phi` are copied from the edge hunt's `chainz.py` (H4 `h4lib.py`) so the live strategy
computes the same number the F1 forward test simulates.  `ChainBuffer` replaces the parquet-backed `Chain`:
it holds the RTDS reports in memory and exposes the same dense per-second arrays.

TWAP convention: the official TWAP60 report with observation second T is the mean of the 60 one-second
Chainlink spot reports with observation seconds T-60 .. T-1.  Up wins iff TWAP60(E) >= TWAP60(S).
"""
from __future__ import annotations

import math
import threading
from bisect import bisect_left, bisect_right
from itertools import islice
from typing import Dict, List, Optional, Tuple

import numpy as np

TWAP_N = 60
SIG_WIN = 300     # seconds of previous spot reports used for realised vol
# Spot history kept in memory.  z_s needs SIG_WIN seconds before the decision plus the 60 s window.
KEEP_SECONDS = 1800
_erfc = np.vectorize(math.erfc)


def Phi(x):
    x = np.asarray(x, float)
    return 0.5 * _erfc(-x / math.sqrt(2.0))


class ChainBuffer:
    """Chainlink spot and official TWAP60 reports for one pair, keyed by observation second.

    `snapshot()` returns an object with the attributes `z_series` reads (base, px, rcv, have, cs, cs2,
    tw_obs, tw_px, tw_rcv, i) built exactly like `chainz.Chain.__init__`.
    """

    def __init__(self, keep_seconds: int = KEEP_SECONDS):
        self.keep_seconds = keep_seconds
        self._spot: Dict[int, Tuple[float, float]] = {}
        self._twap: Dict[int, Tuple[float, float]] = {}
        self._lock = threading.Lock()
        # The arrays are rebuilt only after the reports change: (version they were built at, arrays).
        self._version = 0
        self._snapshot: Tuple[int, Optional["_ChainArrays"]] = (-1, None)

    def add_spot(self, obs_s: int, price: float, rcv_s: float) -> None:
        with self._lock:
            # First report per observation second wins (Chain drops later duplicates).
            if int(obs_s) not in self._spot:
                self._spot[int(obs_s)] = (float(price), float(rcv_s))
                self._version += 1
                self._trim(self._spot, obs_s)

    def add_twap(self, obs_s: int, price: float, rcv_s: float) -> None:
        with self._lock:
            if int(obs_s) not in self._twap:
                self._twap[int(obs_s)] = (float(price), float(rcv_s))
                self._version += 1
                self._trim(self._twap, obs_s)

    def _trim(self, store: Dict[int, Tuple[float, float]], newest: int) -> None:
        if len(store) > self.keep_seconds + 120:
            cutoff = int(newest) - self.keep_seconds
            for k in [k for k in store if k < cutoff]:
                del store[k]

    def first_spot_second(self) -> Optional[int]:
        with self._lock:
            return min(self._spot) if self._spot else None

    def snapshot(self) -> Optional["_ChainArrays"]:
        """The arrays for the reports held now; the same (read-only) object until a report is added."""
        with self._lock:
            version, cached = self._snapshot
            if version == self._version:
                return cached
            version = self._version
            spot = sorted(self._spot.items())
            twap = sorted(self._twap.items())
        arrays = _ChainArrays(spot, twap) if spot else None
        with self._lock:
            if self._version == version:
                self._snapshot = (version, arrays)
        return arrays


class _ChainArrays:
    def __init__(self, spot, twap):
        so = np.array([k for k, _ in spot], dtype=np.int64)
        self.base = int(so[0])
        n = int(so[-1]) - self.base + 1
        px = np.full(n, np.nan)
        rcv = np.full(n, np.nan)
        px[so - self.base] = [v[0] for _, v in spot]
        rcv[so - self.base] = [v[1] for _, v in spot]
        # forward fill gaps (price and receipt time of the source report: no information is created)
        idx = np.where(~np.isnan(px), np.arange(n), 0)
        np.maximum.accumulate(idx, out=idx)
        self.px = px[idx]
        self.rcv = np.maximum.accumulate(rcv[idx])      # running max: monotone receipt time
        self.have = ~np.isnan(px)
        self.cs = np.r_[0.0, np.cumsum(self.px)]
        dp = np.r_[0.0, np.diff(self.px)]
        self.cs2 = np.r_[0.0, np.cumsum(dp * dp)]
        self.tw_obs = np.array([k for k, _ in twap], dtype=np.int64)
        self.tw_px = np.array([v[0] for _, v in twap], dtype=np.float64)
        self.tw_rcv = (np.maximum.accumulate(np.array([v[1] for _, v in twap], dtype=np.float64))
                       if twap else np.array([], dtype=np.float64))

    def i(self, u):
        return int(u) - self.base

    def own_twap(self, T):
        """mean of the 60 spot reports with obs in [T-60, T-1]."""
        a, b = self.i(T - TWAP_N), self.i(T - 1)
        if a < 0 or b >= len(self.px):
            return np.nan
        if self.have[a:b + 1].sum() < 55:
            return np.nan
        return float((self.cs[b + 1] - self.cs[a]) / TWAP_N)

    def twap_obs(self, T):
        j = np.searchsorted(self.tw_obs, T)
        if j < len(self.tw_obs) and self.tw_obs[j] == T:
            return float(self.tw_px[j])
        return np.nan

    def strike(self, S):
        k = self.twap_obs(S)
        if k == k:
            return k, "official"
        k = self.own_twap(S)
        return k, ("own" if k == k else "none")


class ListChainBuffer(ChainBuffer):
    """A ChainBuffer whose snapshot is a `_ChainView` over Python lists (the lab signals read it per tick).

    When every report added since the last snapshot is newer than the ones the lists hold, the lists are
    extended; anything else (the first snapshot, an older or late report, a trim) rebuilds them through
    `_ChainArrays`. Both give the same numbers bit for bit: numpy's cumsum and running max are left folds, and
    appending continues them. The lists are only ever appended to (a rebuild makes new ones) and a view reads
    the lengths of its own refresh, so a view never changes.
    """

    def __init__(self, keep_seconds: int = KEEP_SECONDS):
        super().__init__(keep_seconds)
        self._built = -1          # the version the lists hold; -1: rebuild at the next snapshot

    def snapshot(self) -> Optional["_ChainView"]:
        """The view for the reports held now; the same object until a report is added."""
        # Built under the lock, so the reports it reads match the version.
        with self._lock:
            version, cached = self._snapshot
            if version == self._version:
                return cached
            view = None
            if self._spot:
                if not self._extend():
                    self._rebuild()
                view = _ChainView(self._base, self._px, self._rcv, self._rcv_nan, self._cs, self._cs2,
                                  self._have_count, self._tw_obs, self._tw_px)
            self._snapshot = (self._version, view)
            return view

    def _rebuild(self) -> None:
        arrays = _ChainArrays(sorted(self._spot.items()), sorted(self._twap.items()))
        self._base = arrays.base
        self._px, self._rcv = arrays.px.tolist(), arrays.rcv.tolist()
        self._cs, self._cs2 = arrays.cs.tolist(), arrays.cs2.tolist()
        self._have_count = [0] + np.cumsum(arrays.have).tolist()      # reports per prefix: own_twap's count
        self._tw_obs, self._tw_px = arrays.tw_obs.tolist(), arrays.tw_px.tolist()
        nan = np.flatnonzero(np.isnan(arrays.rcv))
        self._rcv_nan = int(nan[0]) if len(nan) else None
        # The report the last second is filled from: the latest one with a price, else the first one.
        have = np.flatnonzero(arrays.have)
        self._fill = self._spot[self._base + (int(have[-1]) if len(have) else 0)]
        self._last_spot = self._base + len(self._px) - 1
        self._last_twap = self._tw_obs[-1] if self._tw_obs else None
        self._counts = (len(self._spot), len(self._twap))
        self._built = self._version

    def _extend(self) -> bool:
        """Append the reports added since the lists were built; False when they need a rebuild instead."""
        if self._built < 0:
            return False
        new_spot = len(self._spot) - self._counts[0]
        new_twap = len(self._twap) - self._counts[1]
        if new_spot + new_twap != self._version - self._built:
            return False                    # a trim deleted reports: the base moves
        # The stores keep insertion order: the newest keys are the ones added since.
        spot = list(islice(reversed(self._spot), new_spot))[::-1]
        twap = list(islice(reversed(self._twap), new_twap))[::-1]
        if not (_ascending(self._last_spot, spot) and _ascending(self._last_twap, twap)):
            return False                    # an older or late report
        if spot and spot[-1] - self._last_spot > self.keep_seconds + 120:
            return False                    # a far jump (a bad timestamp): the rebuild fills or fails as main does
        for obs in spot:
            self._append_spot(obs)
        for obs in twap:
            self._tw_obs.append(obs)
            self._tw_px.append(self._twap[obs][0])
        if twap:
            self._last_twap = twap[-1]
        self._counts = (len(self._spot), len(self._twap))
        self._built = self._version
        return True

    def _append_spot(self, obs: int) -> None:
        """The seconds after the last one up to obs, as `_ChainArrays` builds them: a gap repeats the last report."""
        price, rcv = self._spot[obs]
        px, rcvs, cs, cs2, have_count = self._px, self._rcv, self._cs, self._cs2, self._have_count
        for second in range(self._last_spot + 1, obs + 1):
            have = second == obs and price == price
            if have:
                self._fill = (price, rcv)
            fill_px, fill_rcv = self._fill
            prev = rcvs[-1]
            r = prev if prev >= fill_rcv or prev != prev else fill_rcv      # np.maximum: NaN carries forward
            if r != r and self._rcv_nan is None:
                self._rcv_nan = len(rcvs)
            rcvs.append(r)
            d = fill_px - px[-1]
            px.append(fill_px)
            cs.append(cs[-1] + fill_px)
            cs2.append(cs2[-1] + d * d)
            have_count.append(have_count[-1] + (1 if have else 0))
        self._last_spot = obs


def _ascending(last: Optional[int], keys: List[int]) -> bool:
    """Every key is newer than last and than the key before it."""
    for k in keys:
        if last is not None and k <= last:
            return False
        last = k
    return True


class _ChainView:
    """The `_ChainArrays` numbers of one snapshot, read from shared lists up to the lengths of its refresh.

    The searches use bisect where `_ChainArrays` uses np.searchsorted: the same index on sorted lists.
    """

    __slots__ = ("base", "n", "ntw", "rcv_hi", "px", "rcv", "cs", "cs2", "have_count", "tw_obs", "tw_px", "_strikes")

    def __init__(self, base, px, rcv, rcv_nan, cs, cs2, have_count, tw_obs, tw_px):
        self.base = base
        self.n = len(px)
        self.ntw = len(tw_obs)
        # np.searchsorted orders NaN after every number. A NaN receipt time (the running max carries it to the
        # end) leaves a number to be searched among the entries before it.
        self.rcv_hi = self.n if rcv_nan is None else rcv_nan
        self.px, self.rcv, self.cs, self.cs2, self.have_count = px, rcv, cs, cs2, have_count
        self.tw_obs, self.tw_px = tw_obs, tw_px
        self._strikes = {}        # strike(S) per S: the view never changes, so neither does a strike

    def i(self, u):
        return int(u) - self.base

    def received(self, t) -> int:
        """np.searchsorted(rcv, t, side="right"): one past the latest second whose report was received by t."""
        return bisect_right(self.rcv, t, 0, self.rcv_hi if t == t else self.n)

    def own_twap(self, T):
        """mean of the 60 spot reports with obs in [T-60, T-1]."""
        a, b = self.i(T - TWAP_N), self.i(T - 1)
        if a < 0 or b >= self.n:
            return math.nan
        if self.have_count[b + 1] - self.have_count[a] < 55:
            return math.nan
        return (self.cs[b + 1] - self.cs[a]) / TWAP_N

    def twap_obs(self, T):
        j = bisect_left(self.tw_obs, T, 0, self.ntw)
        if j < self.ntw and self.tw_obs[j] == T:
            return self.tw_px[j]
        return math.nan

    def strike(self, S):
        """(K, source) as `_ChainArrays.strike` gives it."""
        hit = self._strikes.get(S)
        if hit is not None:
            return hit
        k = self.twap_obs(S)
        if k == k:
            hit = k, "official"
        else:
            k = self.own_twap(S)
            hit = k, ("own" if k == k else "none")
        if len(self._strikes) >= 64:
            self._strikes.clear()
        self._strikes[S] = hit
        return hit


def _V(a, b):
    """sum_{i,j=a..b} min(i,j) for integer lags 1<=a<=b (vectorised over arrays)."""
    a = np.asarray(a, float); b = np.asarray(b, float)
    n = b - a + 1
    s1 = (a + b) * n / 2.0
    s2 = (b * (b + 1) * (2 * b + 1) - (a - 1) * a * (2 * a - 1)) / 6.0
    return s1 + (s2 - s1 - n * (a * a - a))


def _V_scalar(a, b) -> float:
    """`_V` for one (a, b) pair on Python floats: the same operations in the same order, so the same double."""
    a = float(a); b = float(b)
    n = b - a + 1
    s1 = (a + b) * n / 2.0
    s2 = (b * (b + 1) * (2 * b + 1) - (a - 1) * a * (2 * a - 1)) / 6.0
    return s1 + (s2 - s1 - n * (a * a - a))


def z_series(ch, S, E, ks, K, anchor="own", sig_win=SIG_WIN):
    """z, P(Up), m, sigma for decision times t = E - k, k in ks (seconds before window end, positive)."""
    ks = np.asarray(ks, float)
    t = E - ks
    # last known spot second per tick: largest u with rcv[u] <= t, u <= E-1
    iu = np.searchsorted(ch.rcv, t, side="right") - 1
    iu = np.minimum(iu, ch.i(E - 1))
    u_s = iu + ch.base
    ok = iu >= 0
    iu = np.maximum(iu, 0)
    spot = ch.px[iu]
    # unknown window reports: obs in [max(E-60, u_s+1), E-1]
    lo_u = np.maximum(E - TWAP_N, u_s + 1)
    n_unk = (E - 1) - lo_u + 1
    n_unk = np.maximum(n_unk, 0)
    a = lo_u - u_s                 # lag of the first unknown report (>=1)
    b = (E - 1) - u_s              # lag of the last unknown one
    # realised vol
    i0 = np.maximum(iu - sig_win, 0)
    sig = np.sqrt(np.maximum(ch.cs2[iu + 1] - ch.cs2[i0 + 1], 0.0) / np.maximum(iu - i0, 1))
    sig = np.maximum(sig, 1e-6 * spot)
    V = np.where(n_unk > 0, _V(np.maximum(a, 1), np.maximum(b, 1)), 0.0)
    if anchor == "own":
        i_a = ch.i(E - TWAP_N)
        i_b = np.minimum(iu, ch.i(E - 1))          # known window reports: from E-60 to u_s
        A = np.where(i_b >= i_a, ch.cs[np.maximum(i_b, i_a - 1) + 1] - ch.cs[i_a], 0.0)
        need = TWAP_N * K - A
    else:
        # latest known official report T' with rcv <= t and obs <= u_s+1
        j = np.searchsorted(ch.tw_rcv, t, side="right") - 1
        j = np.maximum(j, 0)
        Tp = np.minimum(ch.tw_obs[j], u_s + 1)
        jj = np.searchsorted(ch.tw_obs, Tp)
        jj = np.minimum(jj, len(ch.tw_obs) - 1)
        exact = ch.tw_obs[jj] == Tp
        # fallback: step back to the latest official obs <= Tp
        jb = np.searchsorted(ch.tw_obs, Tp, side="right") - 1
        jb = np.maximum(jb, 0)
        use = np.where(exact, jj, jb)
        Tp = ch.tw_obs[use]
        tw = ch.tw_px[use]
        # known part of the added reports: obs in [T', u_s]
        iT = Tp - ch.base
        added_known = np.where(u_s >= Tp, ch.cs[iu + 1] - ch.cs[np.maximum(iT, 0)], 0.0)
        # Dropped reports: obs in [T'-60, E-61]
        d_lo = Tp - TWAP_N
        d_hi = E - TWAP_N - 1
        dropped = ch.cs[ch.i(d_hi) + 1] - ch.cs[np.maximum(d_lo - ch.base, 0)]
        need = TWAP_N * K - TWAP_N * tw - added_known + dropped
        a = np.ones_like(a)
        n_unk = (E - 1) - u_s
        V = np.where(n_unk > 0, _V(np.maximum(a, 1), np.maximum(n_unk, 1)), 0.0)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = (n_unk * spot - need) / (sig * np.sqrt(V))
    z = np.where(n_unk <= 0, np.where(n_unk * spot - need >= 0, np.inf, -np.inf), z)
    z = np.where(ok, z, np.nan)
    if anchor == "official":
        # the 'dropped' range reaches E-61: it is only causal when that second is already known
        bad = (u_s < E - TWAP_N - 1)
        if bad.any():
            zo, _, _, _, _ = z_series(ch, S, E, ks, K, anchor="own", sig_win=sig_win)
            z = np.where(bad, zo, z)
    p = Phi(np.where(np.isinf(z), np.sign(z) * 40, z))
    return z, p, n_unk, sig, u_s


def z_at(ch: _ChainArrays, S: int, E: int, k: int) -> Tuple[float, float, str]:
    """(z_s oriented to Up, strike K, strike source) at decision time E - k, as F1's MState computes it."""
    K, ksrc = ch.strike(S)
    if not (K == K):
        return float("nan"), K, ksrc
    if len(ch.tw_obs) == 0:
        # F1 records a z_series error here and the gate fails.
        return float("nan"), float(K), ksrc
    z, _, _, _, _ = z_series(ch, S, E, [k], K, anchor="official")
    return float(z[0]), float(K), ksrc
