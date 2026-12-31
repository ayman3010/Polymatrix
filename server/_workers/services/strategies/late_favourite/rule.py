"""F1 rule R_G ("R_F plus lock gate z_s >= 3.5"), one decision tick at a time.

Frozen in `research/edge_hunt/F1_forward_test_late_favourite/frozen.json`:
  * ticks k = 15, 14, ..., 4 seconds before the window end E (phase P4 on 5m); cancel decided at k = 3;
  * favourite = Up if the Up-book mid >= 0.5, else Down;
  * own touch = the favourite token's best bid, in milli (Down's bid = 1 - Up's ask);
  * quote at the own touch (offset 0) when 970 <= touch < 996 and z_s oriented to the favourite >= 3.5;
  * re-peg: one live order; cancel when the rule stops passing or the favourite flips; cancel and re-place
    at the new touch when the touch rises above the resting price; total filled capped at the clip size.
The helpers below are the f1core functions of the same names, reduced to one tick.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

TICKS = tuple(range(15, 3, -1))     # 15 .. 4
CANCEL_K = 3
BAND_LO = 970
BAND_HI = 996
GATE_Z = 3.5


def valid_price_milli(pm):
    """snap an own-token price (1/1000) to a valid tick, rounding DOWN: 0.001 ticks at <=0.04 / >=0.96, else 0.01."""
    pm = int(pm)
    if pm < 1 or pm > 999:
        return None
    if 40 < pm < 960:
        pm = (pm // 10) * 10
    return pm if pm >= 1 else None


def own_bid_milli(tok, bid, ask):
    if tok == "U":
        if not (bid == bid) or bid < 0.0005:
            return None
        return int(round(bid * 1000))
    if not (ask == ask) or ask > 0.9995:
        return None
    return int(round((1 - ask) * 1000))


@dataclass(frozen=True)
class Candidate:
    k: int
    tok: str            # "U" or "D"
    touch: int          # own best bid, milli
    price: int          # quote price, milli
    zf: float           # z_s oriented to tok
    passes: bool


def candidate(k: int, up_bid: Optional[float], up_ask: Optional[float], z_up: float) -> Optional[Candidate]:
    """The R_G quote candidate at tick k (f1core.attrs_at with side 'fav', then passes())."""
    bid = float("nan") if up_bid is None else float(up_bid)
    ask = float("nan") if up_ask is None else float(up_ask)
    if not (bid == bid and ask == ask):
        return None
    tok = "U" if (bid + ask) / 2 >= 0.5 else "D"
    touch = own_bid_milli(tok, bid, ask)
    if touch is None:
        return None
    price = valid_price_milli(touch)
    if price is None:
        return None
    zf = z_up if tok == "U" else -z_up
    ok = (BAND_LO <= touch < BAND_HI) and (zf == zf) and zf >= GATE_Z
    return Candidate(k=k, tok=tok, touch=touch, price=price, zf=float(zf), passes=ok)


@dataclass(frozen=True)
class Resting:
    tok: str
    price: int


def step(resting: Optional[Resting], cand: Optional[Candidate], filled: float, size: float):
    """One re-peg step (f1core.plan_repeg).  Returns (cancel_resting, new_order or None)."""
    ok = cand is not None and cand.passes
    cancel = False
    if resting is not None:
        if (not ok) or cand.tok != resting.tok or cand.price > resting.price:
            cancel = True
            resting = None
    new = None
    if resting is None and ok and size - filled > 1e-9:
        new = Resting(tok=cand.tok, price=cand.price)
    return cancel, new
