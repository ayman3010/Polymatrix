"""BTC 5m cheap fair-value bid `cheapfv`, paper forward test (backtesting/research/trader-9eb4/README.md, section
"Paper test": the rule, frozen 2026-11-22 before any paper fill). A copy of wallet 0x9eb4's late cheap bids.

Each clock turn from end - 180 s to end - 30 s, per token: one post-only bid at the fixed price q (setting
price_cents, default 1) if
  * the lab fair value of the token (Chainlink TWAP60 model with the Binance lead, fresh feeds) is at least
    ratio x q (setting ratio, default 2);
  * q is under the best ask of the token;
  * the token's filled shares in this window are under order_size_usdc / q (one ticket per token and window).
The bid is pulled when a condition fails and posted again when all hold. Fills are held to settlement. Paper only.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, Tuple

from _workers.services.strategies.lab.alt15_maker import fair_up

COINS = frozenset({"btc"})
WINDOW_S = 300
BEGIN_BEFORE_END_S = 180.0
STOP_BEFORE_END_S = 30.0
PRICE_CENTS = 1
RATIO = 2.0
MIN_SHARES = 5.0
_EPS = 1e-9
logger = logging.getLogger(__name__)

Quote = Dict[str, Tuple[float, float]]


def quote(v) -> Quote:
    """The bids wanted now, {token: (price, shares)}."""
    params = v.params or {}
    log: Dict[str, Any] = {"why": None, "side": {}}
    v.state["cheapfv"] = log
    if v.end - v.start != WINDOW_S or v.coin not in COINS:
        log["why"] = "series"
        return {}
    q = round(float(params.get("price_cents", PRICE_CENTS)) / 100.0, 2)
    ratio = float(params.get("ratio", RATIO))
    if not 0.01 - _EPS <= q <= 0.5:
        log["why"] = "price"
        return {}
    up, why = fair_up(v.signals, v.coin, v.start, v.end, v.now)
    if up is None:
        log["why"] = why
        return {}
    log["fair_up"] = round(up, 5)
    full = math.floor(float(v.usdc) / q + 1e-6)
    out: Quote = {}
    for tok in "UD":
        fair = up if tok == "U" else 1.0 - up
        ask = v.ask(tok)
        left = full - float(v.filled[tok])
        reason = None
        if fair < ratio * q - _EPS:
            reason = "fair"
        elif ask is not None and q >= ask - _EPS:
            reason = "cross"
        elif left < MIN_SHARES - _EPS:
            reason = "cap"
        if reason is not None:
            log["side"][tok] = reason
            continue
        out[tok] = (q, float(left))
        told = v.state.setdefault("cheapfv_told", set())
        if tok not in told:                     # one line per token and window: the first bid wanted
            told.add(tok)
            logger.info("Lab cheapfv %s-%s first bid %s: %.2f x %.0f, fair %.4f, ask %s, %.0f s left",
                        v.coin, v.start, tok, q, left, fair, ask, v.end - v.now)
    return out
