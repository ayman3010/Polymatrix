"""SOL and XRP 15m touch maker `alt15mk`, paper forward test (strategy-lab/mechanism_alt15m_touch_paper.md, section 2:
the rule, frozen 2026-11-21 before any paper fill). A copy of wallet alpharo27's in-window bids.

Each clock turn, per token: b = the best bid of the other makers (level-2 book). A 5-share post-only bid at b if
  * 0.05 <= b <= band_hi (setting, default 0.95) and b is under the best ask;
  * the token's filled shares minus the other token's are under 15 (inventory cap);
  * gate (setting margin_cents, default 2): F_tok - b >= margin with the lab fair value (Chainlink TWAP model with the
    Binance lead) and fresh feeds; margin_cents < 0 turns the gate and the feed condition off.
The bid follows b (the strategy cancels and re-places a bid whose wanted price changed). A filled bid is posted again
on the next turn. Fills are held to settlement. Paper only.

`alt15late` (explore, 2026-11-22) is the same quote with the stop at end - 3 s instead of end - 60 s: the wallet's
in-window P&L per USD is highest in the last 2 minutes (+7.3% and +11.7%, README step 5).
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

from _workers.services.strategies.lab.gold_maker import others_bid, own_bids

COINS = frozenset({"sol", "xrp", "bnb", "doge"})
WINDOW_S = 900
START_S = 2.0                       # quotes from start + 2 s ...
STOP_BEFORE_END_S = 60.0            # ... to end - 60 s (the last minute is the Chainlink TWAP minute)
LATE_STOP_BEFORE_END_S = 3.0        # alt15late: to end - 3 s (the rows expire at the end)
SHARES = 5.0
MARGIN = 0.02                       # setting margin_cents (< 0: no gate)
BAND = (0.05, 0.95)
CAP_SHARES = 15.0                   # filled[tok] - filled[other] must stay under this
SPOT_NEW_S = 2.0
CHAIN_NEW_S = 3.0
WARMUP_S = 300.0
_EPS = 1e-9

Quote = Dict[str, Tuple[float, float]]


def fair_up(signals, coin: str, start: int, end: int, now: float) -> Tuple[Optional[float], Optional[str]]:
    """F_up now with fresh feeds, or (None, the reason)."""
    if signals is None:
        return None, "no_feed"
    if signals.chain_span_s(coin, now) < WARMUP_S:
        return None, "warmup"
    if signals.stream_age_s(now) > SPOT_NEW_S + _EPS or signals.chain_age_s(coin, now) > CHAIN_NEW_S + _EPS:
        return None, "feed"
    up = signals.fair_up(coin, start, end, now, binance=True)
    if up is None or not math.isfinite(up):
        return None, "no_fair"
    return float(up), None


def quote(v) -> Quote:
    """The bids wanted now, {token: (price, shares)}."""
    state = v.state
    params = v.params or {}
    log: Dict[str, Any] = {"why": None, "side": {}}
    state["alt15"] = log
    if v.end - v.start != WINDOW_S or v.coin not in COINS:
        log["why"] = "series"
        return {}
    margin_c = params.get("margin_cents", MARGIN * 100)
    gated = margin_c is not None and float(margin_c) >= 0
    band_hi = float(params.get("band_hi", BAND[1]))
    up = None
    if gated:
        up, why = fair_up(v.signals, v.coin, v.start, v.end, v.now)
        if up is None:
            log["why"] = why
            return {}
        log["fair_up"] = round(up, 5)
    own = own_bids(state)
    books, tokens = getattr(v, "books", None), getattr(v, "tokens", None)
    out: Quote = {}
    for tok in "UD":
        other = "D" if tok == "U" else "U"
        levels = None
        if books is not None and tokens is not None:
            levels = books.levels(tokens[0] if tok == "U" else tokens[1], "SELL")
        bid = others_bid(levels, own[tok]) if levels is not None else v.bid(tok)
        ask = v.ask(tok)
        reason = None
        if bid is None:
            reason = "no_bid"
        elif not BAND[0] - _EPS <= bid <= band_hi + _EPS:
            reason = "band"
        elif ask is not None and bid >= ask - _EPS:
            reason = "cross"
        elif v.filled[tok] - v.filled[other] >= CAP_SHARES - _EPS:
            reason = "cap"
        elif gated and (up if tok == "U" else 1.0 - up) - bid < float(margin_c) / 100.0 - _EPS:
            reason = "fair"
        if reason is not None:
            log["side"][tok] = reason
            continue
        out[tok] = (round(float(bid), 4), SHARES)
    return out
