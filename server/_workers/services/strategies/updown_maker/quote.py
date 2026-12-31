"""Two-sided maker quotes on one Up/Down market, one decision at a time.

Both tokens form one book: a Down bid at q is an Up ask at 1 - q. The maker only BUYS: an Up bid is its bid,
a Down bid is its ask. A filled Up share plus a filled Down share is a pair that pays exactly $1, so the
spread is earned when both sides fill, plus the maker rebate on every fill.

The rules follow what the earlier research found (market-making-literature, ten-second-maker-pair, edge hunt):
  * Centre on the microprice and quote half a tick behind it. So a side joins the touch only when its
    queue is the larger one (the book leans its way), and otherwise rests one tick back. Joining the best
    bid on both sides with no model lost 4.7 to 6.9% per $; quoting one tick below the microprice is the
    only rule a public replay found positive (pulsearb).
  * Quote only while the book is calm and the price is not decided: mid in [MID_LO, MID_HI] and a spread
    of at most MAX_SPREAD. Stranded long-shot legs and near-decided markets ate the margin before.
  * Stop well before the end: the fee covers a stale quote only while the Up price moves slowly. The
    required half-spread is near zero until about 10 minutes before the end of a 15m window and about
    2 minutes before the end of a 5m window (literature review 5.3).
  * Pull the side a fast Binance move hurts, and keep it out for a cool-off. Fills in the 3 s after an
    adverse Binance move carry the whole maker loss (Yak0vkaSup). A slower 10 s move counts too: maker bids
    on the side a 10 s move goes against lost 21% per $ in the top-traders study.
  * Once one side has filled, the completing side joins its best bid (no offset) so the pair completes
    sooner: one day of paper fills paired only 24% of the shares, and the single legs carried the loss.
  * Cap the open inventory at one clip so a half-filled pair cannot grow; the other side keeps quoting
    to complete it, but never at a price that makes the window's pairs cost more than 1 - PAIR_EDGE.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Tuple

TICK = 0.01
MID_LO = 0.20
MID_HI = 0.80
MAX_SPREAD = 0.02
OFFSET = 0.005                  # quote this far behind the microprice
OPEN_DELAY_S = 20               # let the price to beat settle into the book after the open
STOP_BEFORE_S = {5: 120, 15: 300}
PULL_RULES = ((2.0, 3.0), (10.0, 5.0))   # (lookback s, Binance move in bp) that pulls the hurt side ...
PULL_COOLDOWN_S = 5.0           # ... for this long
MAX_INVENTORY_CLIPS = 1         # open (unpaired) shares allowed, in clips
MAX_CLIPS_PER_SIDE = 10         # total shares bought per side per window, in clips
PAIR_EDGE = 0.01                # the completed pairs of a window must cost at most 1 - this


def stop_before(minutes: int) -> int:
    return STOP_BEFORE_S.get(int(minutes), 120)


def microprice(bid: float, bid_size: Optional[float], ask: float, ask_size: Optional[float]) -> float:
    """Mid weighted toward the thinner side; the plain mid when sizes are unknown."""
    if not bid_size or not ask_size or bid_size <= 0 or ask_size <= 0:
        return (bid + ask) / 2
    return (bid * ask_size + ask * bid_size) / (bid_size + ask_size)


def _floor_tick(x: float) -> float:
    return round(math.floor(x / TICK + 1e-9) * TICK, 2)


def _ceil_tick(x: float) -> float:
    return round(math.ceil(x / TICK - 1e-9) * TICK, 2)


@dataclass(frozen=True)
class Book:
    bid: Optional[float]            # Up best bid
    ask: Optional[float]            # Up best ask
    bid_size: Optional[float] = None
    ask_size: Optional[float] = None


def targets(
    book: Book,
    filled_up: float,
    filled_down: float,
    clip: float,
    pull_up: bool = False,
    pull_down: bool = False,
    cost_up: float = 0.0,
    cost_down: float = 0.0,
) -> Tuple[Optional[float], Optional[float]]:
    """(Up bid price, Down bid price) to rest now; None means no order on that side.

    `cost_up` / `cost_down` are the USDC paid for the filled shares; they cap the completing side's bid.
    """
    bid, ask = book.bid, book.ask
    if bid is None or ask is None or not (0 < bid < ask < 1):
        return None, None
    mid = (bid + ask) / 2
    if not (MID_LO <= mid <= MID_HI) or ask - bid > MAX_SPREAD + 1e-9:
        return None, None
    micro = microprice(bid, book.bid_size, ask, book.ask_size)
    up = min(bid, _floor_tick(micro - OFFSET))
    # The Down bid is an Up ask: at or above the best ask, behind the microprice.
    down = round(1 - max(ask, _ceil_tick(micro + OFFSET)), 2)
    inventory = filled_up - filled_down
    cap = MAX_INVENTORY_CLIPS * clip - 1e-9
    if inventory > 1e-9:
        down = _cap(round(1 - ask, 2), filled_up, cost_up, filled_down, cost_down)
    elif inventory < -1e-9:
        up = _cap(bid, filled_down, cost_down, filled_up, cost_up)
    if pull_up or inventory >= cap or filled_up >= MAX_CLIPS_PER_SIDE * clip - 1e-9 or up is None or up < TICK:
        up = None
    if pull_down or -inventory >= cap or filled_down >= MAX_CLIPS_PER_SIDE * clip - 1e-9 or down is None or down < TICK:
        down = None
    return up, down


def _cap(price: float, long_sh: float, long_cost: float, short_sh: float, short_cost: float) -> Optional[float]:
    """The completing side's price, lowered so that matching the open shares keeps both legs' average
    prices summing to at most 1 - PAIR_EDGE; None when no price on the grid does."""
    open_sh = long_sh - short_sh
    limit = ((1 - PAIR_EDGE - long_cost / long_sh) * long_sh - short_cost) / open_sh
    limit = _floor_tick(limit)
    return min(price, limit) if limit >= TICK else None


def binance_pull(*moves_bp: Optional[float]) -> Tuple[bool, bool]:
    """(pull Up, pull Down) for Binance moves in basis points, one per PULL_RULES lookback (None: no data).

    A fast rise makes Up dearer: sellers hit stale Down bids, so pull Down. A fast drop pulls Up.
    """
    up = down = False
    for move, (_, limit) in zip(moves_bp, PULL_RULES):
        if move is not None:
            up = up or move <= -limit
            down = down or move >= limit
    return up, down
