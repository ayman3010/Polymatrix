"""Thin-coin 5m maker probe `thinmk` (strategy-lab/mechanism_copy_thin5m_open.md, section 6: live probe v1, frozen
2026-11-14 before the build).

A probe, not an edge test (owner rule 8.6): it measures our queue place, fill rate, fill time and markouts on the
DOGE, BNB and HYPE 5m Up/Down markets in the first 180 s of each window (copy-top pattern P3), with 5-share post-only
bids, live beside a linked paper twin that runs this same code. CT1, the plain touch bid of P3, is closed (queue-place:
a touch bid loses on ETH, SOL and XRP 5m also at the front), so every bid here has the fair value behind it.

Rule v1 (section 6 of the note):
  * quote from start + START_S to start + STOP_S (the first 180 s); the stop cancels every bid; fills are held;
  * fair value F_up = P(TWAP60 at the end >= TWAP60 at the start) from the lab TWAP model (`Signals.fair_up` with the
    Binance lead: the latest Chainlink spot moved by the Binance spot return since that report);
  * per token, b = the best bid of the other makers (the level-2 bids less our own open bids: live, this bot's; the
    paper twin, also its live sibling's). Bid 5 shares at b only if F_tok - b >= MARGIN (1c), b is in 20c to 80c and
    under the ask. Never above b, never under it, never on a level that only we hold: the bid sits on the side that
    the Binance move since the open favours, or on both sides near 50c;
  * each clock turn: the bid is cancelled when F_tok - price < MARGIN, and re-placed at the new b when the other
    makers' best bid moves (the strategy cancels a bid whose wanted price changed);
  * feed guards (v1.1): no new bid when the Binance spot stream (the last price change of any coin) is older than
    SPOT_NEW_S (2 s) or the coin's last Chainlink report older than CHAIN_NEW_S (3 s), by receive time; a resting bid
    is pulled when either is older than PULL_S (5 s). The coin's own Binance price may stay still for seconds (DOGE
    moves by 1.6 bp ticks); after 5 s without a change the fair value has no Binance input and nothing is quoted;
  * no quotes in the first WARMUP_S after a restart (the volatility needs 300 s of Chainlink reports);
  * one fill per token and market (a partial fill closes the token): at most 5 shares per token, 10 per market;
  * no bids while `state["settle_hold"]` is set (the live bot holds a fill of an ended market that is not settled).
  * churn fix v1.2 (2026-11-14, after the first live session: 289 live posts in 25 min, the bid followed every move of
    the touch in the first seconds of a window, and rejoined the ghost of its own cancelled bid):
      - a bid is posted on a token at most once per REPLACE_GAP_S (the strategy keeps `state["posted_at"]`, the time
        of the last post or refused post per token); inside that gap a resting bid whose touch moved is held at its
        price while the fair value still covers it by the margin, in 20c to 80c and under the ask (`hold`); a fair
        move, a guard or a fill still cancels it at once;
      - our own bids that were cancelled less than GHOST_S ago count as ours in the book (`state["ghost_bids"]`,
        the live bot's own; the twin, its live sibling's), as the book can still show them;
      - at most LIVE_MAX_PLACES posts per window (live and twin).
  * pair guard v1.2 (note section 6.3, 2026-11-14, after BNB Up 5 @0.59 then Down 5 @0.67 = 1.26 per 1.00 payout):
    after a fill on one token, a bid b on the other token only if p_fill + b + f(p_fill) + f(b) <= PAIR_MAX (0.99),
    with p_fill the average fill price (`v.paid`) and f the maker fee per share (0: every bid is post-only). If the
    check fails once, the other token gets no bid for the rest of the window (`state["pair_block"]`), and a resting
    bid there is cancelled (reason `pair`). The live bot and the paper twin run this same code.
The loss stop is the bot's stop loss, checked with the stake in flight (the worst loss of the open and unbooked bids).

`quote` is the MakerRule quote function. It writes this turn's inputs to `state["gold"]` (the quote-log key of the
strategy, shared with goldmk), which the strategy puts on its `quote` and `unquote` lines of the order event log.
The module imports nothing from rules.py (rules.py imports it).
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

from _workers.services.strategies.lab.gold_maker import others_bid, own_bids

COINS = frozenset({"doge", "bnb", "hype"})
WINDOW_S = 300                      # 5m markets only
START_S = 2.0                       # quotes from start + 2 s ...
STOP_S = 180.0                      # ... to start + 180 s; the stop cancels every bid
SHARES = 5.0                        # the exchange minimum order size
MARGIN = 0.01                       # bid at b only if F_tok - b >= 1c   (setting margin_cents)
BAND = (0.20, 0.80)                 # bid prices quoted
SPOT_NEW_S = 2.0                    # no new bid when the Binance spot stream is older          (setting spot_age_ms)
CHAIN_NEW_S = 3.0                   # ... or the last Chainlink report is older                 (setting chain_age_ms)
PULL_S = 5.0                        # resting bids are pulled when either is older              (setting pull_ms)
WARMUP_S = 300.0                    # no quotes until the process holds 300 s of Chainlink reports (the volatility)
MAX_SIDE_SHARES = 5.0
MAX_WINDOW_SHARES = 10.0
REPLACE_GAP_S = 1.0                 # v1.2: at most one post per token per second (a requote waits; `hold`)
GHOST_S = 1.0                       # v1.2: a cancelled bid of ours counts as ours in the book this long
LIVE_MAX_PLACES = 60                # v1.2: posts per window (both tokens), live and twin
PAIR_MAX = 0.99                     # v1.2 pair guard: p_fill + b + fees <= 0.99 after a fill  (setting pair_max_cents)
MAKER_FEE = 0.0                     # fee per share of a maker fill (post-only bids): f(p) = 0
REBATE = 0.2 * 0.07                 # paper maker rebate per share: REBATE * p * (1 - p)
_EPS = 1e-9

Quote = Dict[str, Tuple[float, float]]


def fair_up(signals, coin: str, start: int, end: int, t: float) -> Optional[float]:
    """F_up at t (now or a past time) from the TWAP model with the Binance lead; None without the inputs."""
    if signals is None:
        return None
    return signals.fair_up(coin, start, end, t, binance=True)


def inputs(signals, coin: str, start: int, end: int, now: float,
           params: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The fair value and the feed ages at `now`, or (None, the reason for no quotes)."""
    params = params or {}
    if end - start != WINDOW_S or coin not in COINS:
        return None, "series"
    if signals is None:
        return None, "no_feed"
    spot_age = signals.stream_age_s(now)
    chain_age = signals.chain_age_s(coin, now)
    if signals.chain_span_s(coin, now) < WARMUP_S:
        return None, "warmup"
    pull = params.get("pull_ms", PULL_S * 1000) / 1000.0
    if spot_age > pull + _EPS or chain_age > pull + _EPS:
        return None, "feed"
    up = fair_up(signals, coin, start, end, now)
    if up is None or not math.isfinite(up):
        return None, "no_fair"
    fresh = (spot_age <= params.get("spot_age_ms", SPOT_NEW_S * 1000) / 1000.0 + _EPS
             and chain_age <= params.get("chain_age_ms", CHAIN_NEW_S * 1000) / 1000.0 + _EPS)
    return {
        "fair_up": round(up, 5), "tau_s": round(end - now, 3),
        "feed_age_ms": round(spot_age * 1000.0, 1), "chain_age_ms": round(chain_age * 1000.0, 1),
        "px_age_ms": _ms(signals.spot_age_s(coin, now)),
        "px": signals.binance_at(coin, now), "ptb": signals.strike(coin, start), "fresh": fresh,
    }, None


def _ms(seconds: float) -> Optional[float]:
    return round(seconds * 1000.0, 1) if math.isfinite(seconds) else None


def _count(state: Dict[str, Any], key: str) -> None:
    stats = state.setdefault("feed_stats", {})
    stats[key] = stats.get(key, 0) + 1


def pair_cost(paid: float, bid: float) -> float:
    """The cost per share of the pair: p_fill + b + f(p_fill) + f(b), with f the maker fee (0)."""
    return paid + bid + MAKER_FEE * paid + MAKER_FEE * bid


def quote(v) -> Quote:
    """Rule v1: the bids wanted now, {token: (price, shares)} (see the module docstring)."""
    state = v.state
    params = v.params or {}
    info, why = inputs(v.signals, v.coin, v.start, v.end, v.now, params)
    if info is not None and state.get("settle_hold"):
        info, why = None, "settle_hold"
    log: Dict[str, Any] = {"why": why, "side": {}}
    state["gold"] = log
    _count(state, "turns")
    if why is not None:
        _count(state, f"why_{why}")
    if info is None:
        return {}
    log.update(info)
    if not info["fresh"]:
        _count(state, "stale")
    if v.filled["U"] + v.filled["D"] >= MAX_WINDOW_SHARES - _EPS:
        log["why"] = "inventory"
        return {}
    margin = params.get("margin_cents", MARGIN * 100) / 100.0
    resting = state.get("resting_px") or {}         # the window's resting bids, {token: price} (the strategy)
    own = own_bids(state)
    for tok, ghosts in (state.get("ghost_bids") or {}).items():      # v1.2: our cancelled bids the book may show
        if tok in own:
            own[tok].extend((float(p), float(z)) for p, z in ghosts if z > _EPS)
    posted = state.get("posted_at") or {}
    pair_max = params.get("pair_max_cents", PAIR_MAX * 100) / 100.0
    paid = getattr(v, "paid", None) or {}
    books, tokens = getattr(v, "books", None), getattr(v, "tokens", None)
    out: Quote = {}
    for tok in "UD":
        fair = info["fair_up"] if tok == "U" else 1.0 - info["fair_up"]
        levels = None
        if books is not None and tokens is not None:
            levels = books.levels(tokens[0] if tok == "U" else tokens[1], "SELL")
        bid, ask = others_bid(levels, own[tok]), v.ask(tok)
        side = {"fair": round(fair, 5), "bid": bid, "ask": ask, "top": v.bid(tok),
                "edge_c": None if bid is None else round(100.0 * (fair - bid), 3)}
        log[tok] = side
        reason = None
        tok_other = "D" if tok == "U" else "U"
        p_fill = None
        if v.filled[tok_other] > _EPS:                  # an unknown fill price blocks (1.0: fail closed)
            p_fill = paid.get(tok_other)
            p_fill = 1.0 if p_fill is None else float(p_fill)
        if p_fill is not None:
            side["paid_other"] = round(p_fill, 5)
        if v.filled[tok] > 0 or v.filled[tok] >= MAX_SIDE_SHARES - _EPS:
            reason = "filled"                           # one fill per token: a partial fill closes it
        elif tok in (state.get("pair_block") or ()):
            reason = "pair"                             # v1.2: the pair guard failed once in this window
        elif bid is None:
            reason = "no_bid" if levels is not None else "no_book"
        elif p_fill is not None and pair_cost(p_fill, bid) > pair_max + _EPS:
            reason = "pair"                             # v1.2: the pair would cost more than 0.99: no bid for the window
            state.setdefault("pair_block", []).append(tok)
        elif not BAND[0] - _EPS <= bid <= BAND[1] + _EPS:
            reason = "band"
        elif ask is not None and bid >= ask - _EPS:
            reason = "cross"
        elif fair - bid < margin - _EPS:
            reason = "fair"                             # the fair value does not cover the bid by 1c: no bid
        elif not info["fresh"] and resting.get(tok) is None:
            reason = "feed_age"                         # a stale feed places no new bid; a resting one may stay
        elif not info["fresh"] and abs(resting[tok] - bid) > _EPS:
            reason = "feed_age"                         # ... but is not moved to a new price
        if reason is not None:
            log["side"][tok] = reason
            continue
        held = resting.get(tok)
        if (held is not None and abs(held - bid) > _EPS
                and v.now < posted.get(tok, -math.inf) + params.get("replace_gap_ms", REPLACE_GAP_S * 1000) / 1000.0
                and fair - held >= margin - _EPS and BAND[0] - _EPS <= held <= BAND[1] + _EPS
                and (ask is None or held < ask - _EPS)
                and (p_fill is None or pair_cost(p_fill, held) <= pair_max + _EPS)):
            log["side"][tok] = "hold"                   # v1.2: the touch moved inside the replace gap: keep the bid
            side["price"] = held
            out[tok] = (held, SHARES)
            continue
        side["price"] = bid
        out[tok] = (bid, SHARES)
    return out

