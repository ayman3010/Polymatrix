"""Fill model of a resting maker bid with the taker lock delay (calibrated on the Oct 28 live maker probe).

The exchange matches a taker order against our resting bid when the taker arrives, and the trade print comes after
the taker's hold. A cancel that reaches the exchange after the taker's arrival fails ("not_canceled") even when
the print comes later: 106 of 110 filled live bids got "not_canceled", and all 1,016 unfilled ones "canceled".
So a print received at r fills our bid only if our bid was live at the taker's arrival r - FEED_US - L, where L is
that taker's hold: 0 with probability `p_unheld` (not every taker order is held), else one draw of the live hold
samples (HOLD_SAMPLES_MS, our own taker orders). Our bid is live at the exchange from its ack - ONE_WAY_US to its
cancel send + ONE_WAY_US.

Queue: the bid joins behind `fraction` x the displayed size at its price. Prints at our price take the size ahead
first; with `cancels`, each size drop at our level not explained by prints takes its pro-rata share of the size
ahead. A print through our price fills the bid at once. Same rules as deploy/box/calibrate_maker_fills.py, plus the
lock delay.
"""
from __future__ import annotations

import bisect
import random
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
FEED_US = 15_000          # print exchange time -> box receive time, median (recorder, Oct 28)
ONE_WAY_US = 12_000       # box -> exchange, one way (cancels and maker posts are not held)
EPS = 1e-9


def hold_samples_ms() -> list[int]:
    text = (REPO / "server/_workers/services/strategies/lab/stale_ask.py").read_text()
    body = re.search(r"HOLD_SAMPLES_MS[^=]*=\s*\((.*?)\)", text, re.S).group(1)
    return sorted(int(x) for x in re.findall(r"\d+", body))


HOLDS_US = [h * 1000 for h in hold_samples_ms()]


def simulate(bid: dict, own: tuple, paired: tuple, fraction: float, cancels: bool, p_unheld: float,
             rng: random.Random) -> dict:
    """One draw of the model fill of `bid` (keys price, size, queue, join, end; µs). `own` and `paired` are
    (events, times) with events (receive µs, kind, price, size, side), kind 'trade' or 'level' (bid size at a price).
    Returns {'filled': shares, 'at': receive µs of the completing print, 'arrival': taker arrival µs}."""
    price, size = bid["price"], bid["size"]
    lo, hi = bid["join"] - ONE_WAY_US, bid["end"] + ONE_WAY_US
    max_hold = HOLDS_US[-1] + FEED_US
    ahead = bid["queue"] * fraction
    events = []
    for evs, times, is_pair in ((own[0], own[1], False), (paired[0], paired[1], True)):
        a = bisect.bisect_left(times, lo)
        b = bisect.bisect_right(times, hi + max_hold)
        for e in evs[a:b]:
            r, kind, p, q, side = e
            if kind == "trade":
                if is_pair:
                    if side != "BUY":
                        continue
                    p = round(1 - p, 4)
                elif side != "SELL":
                    continue
                hold = 0 if rng.random() < p_unheld else rng.choice(HOLDS_US)
                arrival = r - FEED_US - hold
                if lo <= arrival <= hi:
                    events.append((arrival, 1, p, q, r))
            elif not is_pair and kind == "level" and abs(p - price) < EPS and r <= hi:
                events.append((r, 0, p, q, r))
    a = bisect.bisect_left(own[1], lo)
    level = None
    i = a - 1
    while i >= 0:                                   # displayed size at our price before the join
        r, kind, p, q, _ = own[0][i]
        if kind == "level" and abs(p - price) < EPS:
            level = q
            break
        i -= 1
    events.sort()
    filled, traded_since = 0.0, 0.0
    for t, is_trade, p, q, r in events:
        if is_trade:
            if p < price - EPS:
                return {"filled": size, "at": r, "arrival": t}
            if abs(p - price) < EPS:
                traded_since += q
                if q <= ahead:
                    ahead -= q
                else:
                    filled = min(size, filled + q - ahead)
                    ahead = 0.0
                    if filled >= size - EPS:
                        return {"filled": size, "at": r, "arrival": t}
        else:
            if cancels and level is not None and q < level:
                drop = max(0.0, level - q - traded_since)
                others = max(level - (size - filled), EPS)
                ahead = max(0.0, ahead - drop * min(1.0, ahead / others))
            level, traded_since = q, 0.0
    return {"filled": filled, "at": None if filled <= EPS else bid["end"], "arrival": None}
