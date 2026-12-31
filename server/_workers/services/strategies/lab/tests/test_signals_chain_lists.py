"""The list snapshots of ListChainBuffer give exactly the numbers of the numpy `_ChainArrays` they replace."""

import math
import os
import random
import sys

import numpy as np

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab import signals  # noqa: E402
from _workers.services.strategies.late_favourite.twap_lock import (  # noqa: E402
    TWAP_N, ChainBuffer, ListChainBuffer, _V, _V_scalar)


def _bits(x):
    """A float's exact value (sign of zero included); every NaN counts as the same."""
    return "nan" if x != x else float(x).hex()


def _numpy_fair_up(ch, S, E, t, spot_scale=1.0):
    """`signals.fair_up` before the lists: numpy searches and numpy scalars."""
    K, _ = ch.strike(S)
    if not (K == K):
        return None
    iu = int(np.searchsorted(ch.rcv, t, side="right")) - 1
    iu = min(iu, ch.i(E - 1))
    if iu < 0:
        return None
    u_s = iu + ch.base
    spot = float(ch.px[iu]) * spot_scale
    i_a = ch.i(E - TWAP_N)
    if iu >= i_a:
        if i_a < 0:
            return None
        known = float(ch.cs[iu + 1] - ch.cs[i_a])
    else:
        known = 0.0
    need = TWAP_N * K - known
    lo = max(E - TWAP_N, u_s + 1)
    n_unk = max((E - 1) - lo + 1, 0)
    if n_unk == 0:
        return 1.0 if -need >= 0 else 0.0
    i0 = max(iu - signals.SIGMA_WINDOW_S, 0)
    sig = math.sqrt(max(float(ch.cs2[iu + 1] - ch.cs2[i0 + 1]), 0.0) / max(iu - i0, 1))
    sig = max(sig, 1e-6 * spot)
    V = float(_V(lo - u_s, (E - 1) - u_s))
    return signals._phi((n_unk * spot - need) / (sig * math.sqrt(V)))


def _outcome(f, *args):
    try:
        r = f(*args)
    except (IndexError, ValueError, ArithmeticError) as e:     # a NaN spot can divide by a zero sigma
        return ("raises", type(e).__name__)
    if isinstance(r, tuple):
        return tuple(_bits(v) if isinstance(v, float) else v for v in r)
    return _bits(r) if isinstance(r, float) else r


def _view_matches(view, arrays):
    n = len(arrays.px)
    assert view.base == arrays.base and view.n == n and view.ntw == len(arrays.tw_obs)
    for name in ("px", "rcv", "cs", "cs2"):
        assert [_bits(v) for v in getattr(view, name)[:len(getattr(arrays, name))]] == \
            [_bits(v) for v in getattr(arrays, name).tolist()], name
    assert view.have_count[:n + 1] == [0] + np.cumsum(arrays.have).tolist()
    assert view.tw_obs[:view.ntw] == arrays.tw_obs.tolist()
    assert [_bits(v) for v in view.tw_px[:view.ntw]] == [_bits(v) for v in arrays.tw_px.tolist()]


def _queries(rng, view, arrays):
    """Searches, strikes and fair values at random times, against the numpy code."""
    first, last = arrays.base, arrays.base + len(arrays.px) - 1
    rcv = arrays.rcv
    for _ in range(12):
        t = rng.choice([rng.uniform(first - 5, last + 5), float(rng.randint(first, last + 2)) + 0.85,
                        float(rng.choice(rcv)),                                   # a receipt time exactly
                        math.nextafter(float(rng.choice(rcv)), -math.inf),        # just before one
                        rng.choice([math.nan, math.inf, -math.inf, float(last + 1)])])
        assert view.received(t) == int(np.searchsorted(rcv, t, side="right"))
        S = rng.choice([rng.randint(first - 90, last + 5), (last // 300) * 300, (last // 300) * 300 - 300])
        E = S + rng.choice([300, 900, 60, 3600])
        for T in (S, E, rng.uniform(first, last)):
            assert _outcome(view.twap_obs, T) == _outcome(arrays.twap_obs, T)
            assert _outcome(view.own_twap, T) == _outcome(arrays.own_twap, T)
        assert _outcome(view.strike, S) == _outcome(arrays.strike, S)
        scale = 1.0 if rng.random() < 0.5 else 1 + rng.gauss(0, 1e-3)
        assert _outcome(signals.fair_up, view, S, E, t, scale) == _outcome(_numpy_fair_up, arrays, S, E, t, scale)


def _run(seed, keep, steps, nan_rate=0.0, nan_rcv_rate=0.0, snap_rate=0.3):
    rng = random.Random(seed)
    ref, lists = ChainBuffer(keep_seconds=keep), ListChainBuffer(keep_seconds=keep)
    sec, px = 1_760_000_000 + rng.randrange(300), 100.0 * rng.uniform(0.01, 900)
    held, compared = [], 0
    if nan_rate:
        for buf in (ref, lists):
            buf.add_spot(sec, math.nan, sec + 0.5)          # the first second without a price: px starts NaN
    for _ in range(steps):
        sec += 1 if rng.random() > 0.05 else rng.randint(2, 40)          # gaps
        px *= math.exp(rng.gauss(0, 3e-4))
        adds = []
        if rng.random() > 0.04:
            adds.append(("spot", sec, px, sec + rng.uniform(0.2, 2)))
        if rng.random() < 0.02:
            adds.append(("spot", sec - rng.randint(1, 30), px, sec + 0.5))   # late, fills a gap or a duplicate
        if rng.random() < 0.02:
            adds.append(("spot", sec, px * 1.01, sec + 3))                    # duplicate: the first one wins
        if rng.random() > 0.1:
            adds.append(("twap", sec, px * (1 + rng.gauss(0, 1e-5)), sec + rng.uniform(0.2, 2)))
        if rng.random() < 0.03:
            adds.append(("twap", sec - rng.randint(1, 30), px, sec + 0.4))   # late TWAP report
        if rng.random() < nan_rate:
            adds.append(("spot", sec + 1, math.nan, sec + 1.5))               # NaN price
        if rng.random() < nan_rcv_rate:
            adds.append(("spot", sec + 2, px, math.nan))                      # NaN receipt time
        for kind, obs, price, rcv in adds:
            for buf in (ref, lists):
                (buf.add_spot if kind == "spot" else buf.add_twap)(obs, price, rcv)
        if rng.random() < snap_rate:
            arrays, view = ref.snapshot(), lists.snapshot()
            assert (arrays is None) == (view is None)
            if view is not None:
                _view_matches(view, arrays)
                _queries(rng, view, arrays)
                held.append((view, arrays))
                compared += 1
    # Views handed out earlier read the same numbers after every later append and rebuild.
    for view, arrays in held[::7]:
        _view_matches(view, arrays)
        _queries(rng, view, arrays)
    return compared


def test_list_snapshots_match_the_arrays():
    assert sum(_run(seed, keep, 700) for seed, keep in enumerate((60, 60, 200, 200, 600))) > 800


def test_list_snapshots_match_with_nan_prices_and_receipt_times():
    assert sum(_run(10 + seed, 60, 500, nan_rate=0.05, nan_rcv_rate=0.02) for seed in range(4)) > 400


def test_list_snapshots_match_with_production_history():
    assert _run(20, ListChainBuffer().keep_seconds, 2300, snap_rate=0.06) > 100


def test_newer_reports_extend_and_older_ones_rebuild():
    ref, lists = ChainBuffer(keep_seconds=60), ListChainBuffer(keep_seconds=60)
    s, held = 1_760_000_000, []

    def add(kind, obs):
        for buf in (ref, lists):
            (buf.add_spot if kind == "spot" else buf.add_twap)(obs, 100.0 + obs % 7, obs + 0.9)

    def check():
        view, arrays = lists.snapshot(), ref.snapshot()
        _view_matches(view, arrays)
        held.append((view, arrays))
        return view

    for k in (0, 1, 2, 4, 5):
        add("spot", s + k)
        add("twap", s + k)
    first = check()
    add("spot", s + 6)
    add("twap", s + 8)
    second = check()
    assert second.px is first.px and second.tw_obs is first.tw_obs        # extended in place
    add("twap", s + 7)                                                    # older than s + 8: rebuild
    third = check()
    assert third.tw_obs is not second.tw_obs
    add("spot", s + 9)
    fourth = check()
    assert fourth.px is third.px
    add("spot", s + 3)                                                    # fills a gap: rebuild
    assert check().px is not fourth.px
    for k in range(10, 400):                                              # a trim every 120 reports
        add("spot", s + k)
        add("twap", s + k)
        check()
    for view, arrays in held:                                             # old views did not change
        _view_matches(view, arrays)


def test_a_far_jump_rebuilds_instead_of_filling_second_by_second():
    ref, lists = ChainBuffer(keep_seconds=60), ListChainBuffer(keep_seconds=60)
    s, last = 1_760_000_000, 1_760_000_029

    def add(obs):
        for buf in (ref, lists):
            buf.add_spot(obs, 100.0 + obs % 7, obs + 0.9)

    for k in range(30):
        add(s + k)
    first = lists.snapshot()
    add(last + 180)                                                       # keep + 120 seconds ahead: extended
    second = lists.snapshot()
    assert second.px is first.px
    _view_matches(second, ref.snapshot())
    add(last + 180 + 181)                                                 # one second more: rebuilt
    third = lists.snapshot()
    assert third.px is not second.px
    _view_matches(third, ref.snapshot())


def test_strikes_kept_per_view_match_the_arrays():
    rng = random.Random(4)
    ref, lists = ChainBuffer(keep_seconds=600), ListChainBuffer(keep_seconds=600)
    s = 1_760_000_000
    for k in range(900):
        spot, twap = 100.0 + rng.gauss(0, 1), 100.0 + rng.gauss(0, 1)
        if rng.random() < 0.97:                                           # some seconds without a report
            for buf in (ref, lists):
                buf.add_spot(s + k, spot, s + k + 0.9)
        if k % 60 == 0 or rng.random() < 0.3:                             # official reports now and then
            for buf in (ref, lists):
                buf.add_twap(s + k, twap, s + k + 0.9)
        if k % 50:
            continue
        view, arrays = lists.snapshot(), ref.snapshot()
        for S in [rng.randint(s - 100, s + k + 100) for _ in range(150)] * 2:      # each S asked twice
            assert _outcome(view.strike, S) == _outcome(arrays.strike, S)
            assert len(view._strikes) <= 64


def test_scalar_v_matches_numpy():
    rng = random.Random(3)
    pairs = [(a, b) for a in range(1, 70) for b in range(a, 70)]
    pairs += [(a, a + rng.randint(0, 10**6)) for a in (rng.randint(1, 10**9) for _ in range(20000))]
    for a, b in pairs:
        assert _V_scalar(a, b).hex() == float(_V(a, b)).hex()


def _numpy_signals(sig, arrays, coin, name, *args):
    """The Signals methods before the lists, on the numpy arrays of the same reports."""
    if arrays is None:
        return None
    if name == "last_report_second":
        iu = int(np.searchsorted(arrays.rcv, args[0], side="right")) - 1
        return iu + arrays.base if iu >= 0 else None
    if name == "official_twap":
        k = arrays.twap_obs(args[0])
        return k if k == k else None
    if name == "strike":
        try:
            K, _ = arrays.strike(args[0])
        except (IndexError, ValueError):
            return None
        return K if K == K else None
    S, E, t, binance = args
    scale = 1.0
    if binance:
        iu = min(int(np.searchsorted(arrays.rcv, t, side="right")) - 1, arrays.i(E - 1))
        if iu < 0:
            return None
        then = sig.binance_at(coin, iu + arrays.base - signals.CHAINLINK_LAG_S)
        now = sig.binance_at(coin, t)
        if then is None or now is None:
            return None
        scale = now / then
    try:
        return _numpy_fair_up(arrays, S, E, t, scale)
    except (IndexError, ValueError):
        return None


def test_signals_methods_match_the_numpy_code():
    rng = random.Random(30)
    sig, ref = signals.Signals(), ChainBuffer()
    sec, px, checked = 1_760_000_000, 60_000.0, 0
    for step in range(1500):
        sec += 1 if rng.random() > 0.03 else rng.randint(2, 20)
        for k in sorted(rng.random() for _ in range(rng.randint(0, 8))):        # Binance ticks
            px *= math.exp(rng.gauss(0, 1e-4))
            sig.record("btc", {"stream": "spot", "value": px, "received_timestamp": (sec - 1 + k) * 1000})
        late = sec - rng.randint(1, 9)
        for stream, obs in (("chainlink_spot", sec), ("chainlink_twap", sec), ("chainlink_spot", late)):
            if obs == late and rng.random() > 0.03:
                continue                                                          # a late report now and then
            rcv_ms = int((sec + rng.uniform(0.3, 2.0)) * 1000)
            sig.record("btc", {"stream": stream, "window_seconds": 60, "value": px, "timestamp": obs * 1000,
                               "received_timestamp": rcv_ms})
            (ref.add_spot if stream == "chainlink_spot" else ref.add_twap)(obs, px, rcv_ms / 1000.0)
        if step < 100 or step % 3:
            continue
        sig._snapshots.clear()                     # the next call reads the reports held now
        arrays = ref.snapshot()
        for _ in range(6):
            r = float(rng.choice(arrays.rcv))
            t = rng.choice([sec + rng.uniform(-400, 3), r, math.nextafter(r, -math.inf)])
            S = (sec // 300) * 300 - 300 * rng.randint(0, 2) + rng.choice([0, 0, rng.randint(-50, 50)])
            E = S + rng.choice([300, 900])
            for name, args in (("last_report_second", (t,)), ("official_twap", (E,)), ("strike", (S,)),
                               ("fair_up", (S, E, t, False)), ("fair_up", (S, E, sec + rng.uniform(-3, 1), True))):
                if name == "fair_up":
                    got = sig.fair_up("btc", *args[:3], binance=args[3])
                else:
                    got = getattr(sig, name)("btc", *args)
                want = _numpy_signals(sig, arrays, "btc", name, *args)
                assert _bits(got) == _bits(want) if isinstance(want, float) else got == want, (name, args, got, want)
                checked += 1
    assert checked > 10000
    assert isinstance(sig._chains["btc"], ListChainBuffer)


def test_vol_scale_moves_the_fair_toward_one_half():
    """vol_scale 1 is the fair as before, bit for bit; a larger factor puts the same price nearer 50c."""
    sig = signals.Signals()
    S = 1_760_000_100 - 1_760_000_100 % 300
    for sec in range(S - 400, S + 240):
        px = 60_000.0 + (sec % 3) + (5.0 if sec >= S + 200 else 0.0)
        for stream in ("chainlink_spot", "chainlink_twap"):
            sig.record("btc", {"stream": stream, "window_seconds": 60, "value": px, "timestamp": sec * 1000,
                               "received_timestamp": (sec + 0.5) * 1000})
    t = S + 240
    base = sig.fair_up("btc", S, S + 300, t)
    assert _bits(sig.fair_up("btc", S, S + 300, t, vol_scale=1.0)) == _bits(base)
    wide = sig.fair_up("btc", S, S + 300, t, vol_scale=1.4)
    assert base > 0.5 and 0.5 < wide < base
