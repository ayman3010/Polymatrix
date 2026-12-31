"""The lab's rules. Each one is a small, fixed, rule-based paper strategy on one Up/Down market window.

A bot's strat_name is `{coin}_lab_{rule}_{interval}`, for example `btc_lab_fairvalue_5m`.

Taker rules buy one side once per window at the ask and hold to resolution. `decide` runs on every clock turn
inside [begin, stop) and returns "U", "D" or None; the strategy sends the order TAKER_DELAY_S later, at
the book of that moment, like a live order that lands after the exchange delay.

Maker rules rest post-only bids. `quote` runs on every clock turn inside [begin, stop) and returns the bids
it wants now, {token: (price, shares)}; the strategy cancels and re-places orders to match, then at
`stop` cancels everything and books the filled shares. Fills are held to resolution.

Where the numbers come from (project files under /mnt/project-files):
  coinflip           control: a random side at the open shows the cost of the fee and the spread alone.
  streak / reverse   classic serial correlation between consecutive windows.
  momentum / fade    classic short-term trend and mean reversion on a 2-sigma Binance move.
  fairvalue          H2 "calibrated but not sharp": TWAP fair value vs the ask, 5c margin (edge-return).
  openfair           H5 opening drift: the strike is the TWAP of the minute before the open.
  lastsec            H1 TWAP lock with the Binance lead, 10 to 4 s before the end (exchange-lead-twap).
  fav8090            the 80 to 90c favourite 60 to 45 s before the end (edge-return market-only lead).
  prewindow          wallet study: bids 2c under the mid before the open (artifact-takeaways #1).
  deepmaker          the "almach" ladder: both sides 2c under the mid, Binance pull, 15 s to 75 s left.
  spotbid            top-trader study: a bid on the side the spot just moved toward (+1.9% holdout).
  favbid             top-trader study: bids on 90c+ favourites (+0.6% holdout).
  calmbid            edge-return round 2: bid under the fair value in a calm book (+6.6% test week).
  spot10 / fav90     top-traders-week: the two maker rules that held in both halves of Oct 6 to 12, with the
                     study's own parameters (10 s move above the 90th percentile; 90c+ in the last 60 s).
  hourmaker          longer-timeframes: hourly markets settle on the Binance 1h candle, and maker bids lost less
                     on 1h than on 5m and 15m in the top-traders-week backtest. Both sides 2c under a Binance
                     fair value, never above the best bid, in the first 45 minutes, with the spot10 pull.
  hourpair           the same quotes, traded as round trips: one clip per side; after one side fills, the
                     other bid moves up to 1c under fair (pair cost at most 99c); 15 minutes before the end
                     an unpaired side is closed by buying the other side at the ask.
  Batch 2 (Oct 13, the "New strategy ideas" file merged with this thread's list): information the market
  itself shows, not our own price model.
  trailing / trailbid  top-traders-week: the trailing side at 10 to 45c is where buyers won; the leader at
                     55 to 70c is where they lost (takers +24% / -14% per $ on BTC 15m, makers +9.8% / -3.5%).
  btclead            known-edges H7: BTC leads the alts; an alt bids on the side a 10 s BTC move favours while
                     its own move is still small (own-move bids lost on ETH and SOL).
  hourfav / hourend  the 1h end game: the Binance print is the settlement, with no oracle lag and no TWAP.
  lastprint          exchange-lead-twap: the outcome is fixed about 3 s before the end and the book still trades.
  staleask           speed study (trader-niulai4): a 5c fair-value move within 1 s leaves asks behind. The
                     strategy reacts to each Binance update (not to the clock) and buys the stale ask 12 ms plus
                     a drawn exchange hold later (`lab/stale_ask.py`, `LabStrategy._stale_ask_event`); `decide`
                     here never fires.
                     staleaskm2 / m1 / m0 / p2: the same taker with the limit at fair - 2c, - 1c, fair, + 2c.
                     On 4h (btc_lab_staleask_4h) the same rule has no exchange hold: the 4h markets have no taker
                     delay, and the 5m replay of Oct 18 to 24 made +4.1% per $ with no hold, -0.8% with the real one.
  *scratch           the stranded maker leg costs 40c per share: a leg 3c under water at the bid is closed by
                     buying the other side at the ask (deepmaker, spot10 and spotbid twins).
  nested / nestbid   known-edges H3: the last 5m window of a 15m window settles on the same end TWAP, so the
                     5m book bounds and prices the 15m side (no model; the 5m book has 4 times the flow).
  spot10fav / microfav  one-day ranking (Oct 14): maker fills under 55c lost 8.8% per $, at 55c or more won
                     4.1%; the twins quote the favourite side only.
  reversebid         one-day ranking: reverse +7.2% against streak -13.9%; a maker version without the taker cost.
  spot10sig / deepsig  the 3c scratch fired on 86% to 97% of the fills; these twins scratch only while a 10 s
                     Binance move above 2.2 bp goes against the leg.
  spot10floor / trailbid30  three-day ranking (Oct 16): maker fills at 1 to 9c lost 38.8% per $ (153 fills);
                     trailbid fills at 30 to 45c made +27.8%, at 10 to 30c -12.6%. The twins drop the cheap bids.
  microbid           pulsearb replay: one tick under the microprice made money where joining the bid lost.
  protmaker          strategy-lab/mechanism_protected_maker.md: the exchange holds takers, never cancels; bids at
                     the best bid (never above fair - 2c) pulled on each Binance move that leaves them stale.
  pairladder         research/trader-764f (wallet 0x764f): bids on both sides under a Binance fair value, several
                     fills per side, a cap on the unpaired shares, a pull only on a large 10 s move; pairs held.
  afterbell          research/other-pathways: the book trades after the end, when the official TWAP already
                     decides the window; a 99c bid on the winner buys from holders who want cash early.
  signalbid          research/trader-dsp (wallet 0xc533): a bid one tick above the best bid right after a 1 s
                     Binance move toward that side, 2 s long; slower sellers hit it (strategy-lab/mechanism_signal_bid.md).
  hourendtk          strategy-lab/mechanism_hour_endgame_v2.md (rule frozen Nov 13): the hourend fair value with the
                     stale-ask taker path, so it can trade live: every Binance update in the last 30 s of a 1h window
                     is a decision; edge F - a - fee >= 1c buys the ask a (one fill per market). Live probe at 5 shares.
  touchprobe         strategy-lab/probe_plan_queue_place.md (Nov 13): a measurement of our queue place: a plain
                     5-share bid at the best bid in 20c to 80c, kept while it is the best bid.
  subcentfav         strategy-lab/mechanism_subcent_favourite.md (rule v1 frozen Nov 13): in the last minute the tick
                     of a 99c favourite is 0.1c, so a bid 0.1c over its best bid is alone ahead of the 99c queue.
  goldmk             strategy-lab/mechanism_gold_maker.md (rule v1.1 frozen Nov 13): gold 15m maker probe; 5-share
                     bids on both tokens at min(best bid of the other makers, fair - 1c) in minutes 0 to 5, the
                     fair value from the Binance XAUUSDT futures (`lab/gold_maker.py`).
  alt15mk            strategy-lab/mechanism_alt15m_touch_paper.md (frozen Nov 21): wallet alpharo27's in-window bids;
                     5-share bids at the other makers' best bid on SOL and XRP 15m, inventory cap 15, optional fair
                     gate (setting margin_cents) (`lab/alt15_maker.py`). Paper forward test.
  cheapfv            backtesting/research/trader-9eb4/README.md (frozen Nov 22): wallet 0x9eb4's late cheap bids;
                     one bid at a fixed cheap price (setting price_cents) on BTC 5m, end - 180 s to end - 30 s,
                     while the TWAP fair value is at least ratio x the price (`lab/cheap_bid.py`). Paper forward test.
  thinmk             strategy-lab/mechanism_copy_thin5m_open.md section 6 (probe v1 frozen Nov 14): copy-top P3 as a
                     probe; 5-share bids at the other makers' best bid when the TWAP fair value covers it by 1c, in the
                     first 180 s of DOGE, BNB and HYPE 5m (`lab/thin_maker.py`).
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from statistics import NormalDist
from typing import Callable, Dict, FrozenSet, Optional, Tuple

from _workers.services.strategies.lab.signals import FEEDS, feed_key

TICK = 0.01
TAKER_DELAY_S = 0.25
MIN_SHARES = 5.0

Quote = Dict[str, Tuple[float, float]]


def taker_fee(price: float) -> float:
    return 0.07 * price * (1 - price)


def floor_tick(x: float) -> float:
    return round(math.floor(x / TICK + 1e-9) * TICK, 2)


def round_tick(x: float) -> float:
    return round(math.floor(x / TICK + 0.5 + 1e-9) * TICK, 2)


def _phi(z: float) -> float:
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def clip_shares(usdc: float, price: float) -> float:
    return max(MIN_SHARES, math.floor(usdc / price * 100 + 1e-6) / 100)


def other(tok: str) -> str:
    return "D" if tok == "U" else "U"


@dataclass
class View:
    """What a rule sees on one clock turn for one window."""

    signals: object
    coin: str
    start: int
    end: int
    now: float
    up_bid: Optional[float]
    up_ask: Optional[float]
    usdc: float = 5.0
    filled: Dict[str, float] = field(default_factory=lambda: {"U": 0.0, "D": 0.0})
    paid: Dict[str, Optional[float]] = field(default_factory=lambda: {"U": None, "D": None})   # average fill price
    state: Dict = field(default_factory=dict)
    up_bid_size: Optional[float] = None       # queue sizes at the Up touch (rules with the "sizes" input)
    up_ask_size: Optional[float] = None
    peer: Optional["Peer"] = None             # the nested 5m market (rules with the "peer" input)
    params: Dict = field(default_factory=dict)  # the bot's settings, with those of an old twin name
    feed: str = "binance"                     # the spot feed of move() and sigma() (MakerRule.feed)
    books: Optional[object] = None            # the level-2 books with prints (rules with the "books" input)
    tokens: Optional[Tuple[str, str]] = None  # (Up token, Down token) (rules with the "books" input)
    tape: Optional[object] = None             # the gold futures tape (rules with the "gold" input: goldmk)
    _cache: Dict = field(default_factory=dict)

    @property
    def minutes(self) -> int:
        return (self.end - self.start) // 60

    def bid(self, tok: str) -> Optional[float]:
        if tok == "U":
            return self.up_bid
        return None if self.up_ask is None else round(1 - self.up_ask, 4)

    def ask(self, tok: str) -> Optional[float]:
        if tok == "U":
            return self.up_ask
        return None if self.up_bid is None else round(1 - self.up_bid, 4)

    @property
    def mid(self) -> Optional[float]:
        if self.up_bid is None or self.up_ask is None or not (0 < self.up_bid < self.up_ask < 1):
            return None
        return (self.up_bid + self.up_ask) / 2

    @property
    def spread(self) -> Optional[float]:
        return None if self.mid is None else self.up_ask - self.up_bid

    def fair(self, tok: str, binance: bool = False) -> Optional[float]:
        key = ("fair", binance)
        if key not in self._cache:
            self._cache[key] = self.signals.fair_up(self.coin, self.start, self.end, self.now, binance=binance)
        p = self._cache[key]
        if p is None:
            return None
        return p if tok == "U" else 1 - p

    def move(self, lookback: float) -> Optional[float]:
        return self.signals.move_bp(feed_key(self.coin, self.feed), self.now, lookback)

    def crossings(self, since: float, lookback: float, threshold_bp: float, since_n: int = 0
                  ) -> Tuple[Dict[str, Tuple[float, float, int, float]], Optional[Tuple[float, int]]]:
        """Signals.extreme_crossings on the rule's feed, for the ticks after the cursor (since, since_n) up to now."""
        return self.signals.extreme_crossings(feed_key(self.coin, self.feed), since, self.now, lookback, threshold_bp,
                                              since_n)

    def sigma(self, horizon: float) -> Optional[float]:
        key = ("sigma", horizon)
        if key not in self._cache:
            self._cache[key] = self.signals.sigma_bp(feed_key(self.coin, self.feed), self.now, horizon)
        return self._cache[key]

    def previous_up(self) -> Optional[bool]:
        return self.signals.previous_up(self.coin, self.start, self.minutes)


@dataclass
class Peer:
    """A second market on the same end TWAP as the rule's window: its top of book and both strikes."""

    up_bid: Optional[float]
    up_ask: Optional[float]
    k_outer: Optional[float]          # the strike of the rule's own window
    k_inner: Optional[float]          # the strike of the nested window

    def bid(self, tok: str) -> Optional[float]:
        if tok == "U":
            return self.up_bid
        return None if self.up_ask is None else round(1 - self.up_ask, 4)

    def ask(self, tok: str) -> Optional[float]:
        if tok == "U":
            return self.up_ask
        return None if self.up_bid is None else round(1 - self.up_bid, 4)

    @property
    def mid(self) -> Optional[float]:
        if self.up_bid is None or self.up_ask is None or not (0 < self.up_bid < self.up_ask < 1):
            return None
        return (self.up_bid + self.up_ask) / 2


def _tradable(price: Optional[float], lo: float = 0.02, hi: float = 0.99) -> bool:
    return price is not None and lo <= price <= hi


# --- taker rules ---------------------------------------------------------------


def _coinflip(v: View) -> Optional[str]:
    tok = "U" if hashlib.sha256(str(v.start).encode()).digest()[0] & 1 else "D"
    return tok if _tradable(v.ask(tok), 0.05, 0.95) else None


def _previous(v: View, same: bool) -> Optional[str]:
    up = v.previous_up()
    if up is None:
        return None
    tok = "U" if up == same else "D"
    return tok if _tradable(v.ask(tok), 0.30, 0.70) else None


def _spot_move(v: View, lookback: float, k: float, floor_bp: float) -> Optional[str]:
    """'U' or 'D' after a Binance move of at least k sigma (and floor_bp) over lookback seconds."""
    move, sigma = v.move(lookback), v.sigma(lookback)
    if move is None or sigma is None or abs(move) < max(k * sigma, floor_bp):
        return None
    return "U" if move > 0 else "D"


def _momentum(v: View) -> Optional[str]:
    tok = _spot_move(v, 30, 2.0, 2.0)
    return tok if tok and _tradable(v.ask(tok), 0.25, 0.75) else None


def _fade(v: View) -> Optional[str]:
    hot = _spot_move(v, 30, 2.0, 2.0)
    return other(hot) if hot and _tradable(v.ask(other(hot)), 0.20, 0.75) else None


def _fair_edge(v: View, margin: float, binance: bool, lo: float, hi: float) -> Optional[str]:
    best, best_edge = None, margin
    for tok in "UD":
        ask, fair = v.ask(tok), v.fair(tok, binance)
        if fair is None or not _tradable(ask, lo, hi):
            continue
        edge = fair - ask - taker_fee(ask)
        if edge >= best_edge:
            best, best_edge = tok, edge
    return best


def _never(v: View) -> Optional[str]:
    """Rules driven by the strategy's own events (not the clock) have no clock decision."""
    return None


def _fav8090(v: View) -> Optional[str]:
    for tok in "UD":
        if _tradable(v.ask(tok), 0.80, 0.90):
            return tok
    return None


@dataclass(frozen=True)
class TakerRule:
    begin: Callable[[int, int], float]
    stop: Callable[[int, int], float]
    decide: Callable[[View], Optional[str]]
    inputs: FrozenSet[str] = frozenset()      # extra View inputs the strategy builds: "peer", "sizes"


TAKER_RULES: Dict[str, TakerRule] = {
    "coinflip": TakerRule(lambda s, e: s + 30, lambda s, e: s + 40, _coinflip),
    "streak": TakerRule(lambda s, e: s + 20, lambda s, e: s + 60, lambda v: _previous(v, True)),
    "reverse": TakerRule(lambda s, e: s + 20, lambda s, e: s + 60, lambda v: _previous(v, False)),
    "momentum": TakerRule(lambda s, e: s + 30, lambda s, e: e - 60, _momentum),
    "fade": TakerRule(lambda s, e: s + 30, lambda s, e: e - 60, _fade),
    "fairvalue": TakerRule(lambda s, e: s + 30, lambda s, e: e - 30,
                           lambda v: _fair_edge(v, 0.05, False, 0.05, 0.95)),
    "openfair": TakerRule(lambda s, e: s + 3, lambda s, e: s + 45,
                          lambda v: _fair_edge(v, 0.02, True, 0.05, 0.95)),
    "lastsec": TakerRule(lambda s, e: e - 10, lambda s, e: e - 4,
                         lambda v: _fair_edge(v, 0.01, True, 0.50, 0.99)),
    "fav8090": TakerRule(lambda s, e: e - 60, lambda s, e: e - 45, _fav8090),
}


# --- maker rules ---------------------------------------------------------------


def _ladder(v: View, depth: float) -> Quote:
    """Bids on both tokens `depth` under each token's mid, while the book is undecided and tight."""
    mid = v.mid
    if mid is None or v.spread > 0.03 + 1e-9 or not (0.20 <= mid <= 0.80):
        return {}
    out: Quote = {}
    for tok, tok_mid in (("U", mid), ("D", 1 - mid)):
        price = floor_tick(tok_mid - depth)
        if price >= TICK:
            out[tok] = (price, clip_shares(v.usdc, price))
    return out


def _prewindow(v: View) -> Quote:
    # One clip per side: a filled pair costs at most 96c.
    return {
        tok: (price, shares - v.filled[tok])
        for tok, (price, shares) in _ladder(v, 0.02).items()
    }


DEEP_MAX_CLIPS = 4
PULL_BP, PULL_LOOKBACK_S, PULL_COOLDOWN_S = 3.0, 2.0, 5.0


def _deepmaker(v: View) -> Quote:
    move = v.move(PULL_LOOKBACK_S)
    pulled = v.state.setdefault("pulled_until", {})
    if move is not None and abs(move) >= PULL_BP:
        # A rise leaves Down bids stale (sellers hit them); a drop leaves Up bids stale.
        pulled["D" if move > 0 else "U"] = v.now + PULL_COOLDOWN_S
    out: Quote = {}
    for tok, (price, clip) in _ladder(v, 0.02).items():
        open_shares = v.filled[tok] - v.filled[other(tok)]
        if pulled.get(tok, 0) > v.now or open_shares >= clip - 1e-9 or v.filled[tok] >= DEEP_MAX_CLIPS * clip:
            continue
        out[tok] = (price, clip - max(open_shares, 0.0))
    return out


def _one_clip(v: View, tok: str, price: Optional[float]) -> Quote:
    if price is None or price < TICK:
        return {}
    remaining = clip_shares(v.usdc, price) - v.filled["U"] - v.filled["D"]
    return {tok: (price, remaining)}


SPOT_HOLD_S = 10.0


def _spotbid(v: View) -> Quote:
    held = v.state.get("hold")
    if held is None or held[1] <= v.now:
        tok = _spot_move(v, 5, 1.5, 1.5)
        held = (tok, v.now + SPOT_HOLD_S) if tok else None
        v.state["hold"] = held
    if held is None:
        return {}
    tok = held[0]
    bid = v.bid(tok)
    return _one_clip(v, tok, bid) if _tradable(bid, 0.20, 0.80) else {}


def _favbid(v: View) -> Quote:
    mid = v.mid
    if mid is None:
        return {}
    tok = "U" if mid >= 0.5 else "D"
    bid = v.bid(tok)
    return _one_clip(v, tok, bid) if bid is not None and 0.90 <= bid < 0.97 else {}


def _calmbid(v: View) -> Quote:
    move = v.move(2)
    if v.spread is None or v.spread > TICK + 1e-9 or move is None or abs(move) >= 2.0:
        return {}
    for tok in "UD":
        fair, bid = v.fair(tok, True), v.bid(tok)
        if fair is None or bid is None or fair < 0.60:
            continue
        price = min(bid, floor_tick(fair - 0.02))
        return _one_clip(v, tok, price) if price >= 0.05 else {}
    return {}


# Top-traders-week study (Oct 6 to 12): a maker buy that fills after a 10 s Binance move above the coin's
# 90th percentile toward its side made +2.9% per $ on 5m and +6.9% on 15m; a maker buy at 90c or more in the
# last 60 s of 15m markets made +1.4% (BTC t 6.1, SOL and XRP also positive).
SPOT10_LOOKBACK_S = 10.0
SPOT10_P90_BP = {"btc": 2.2}
CLOSE_BEFORE_END_S = 3.0          # the late-favourite maker's cancel time: the rows expire at the end


def _spot10(v: View) -> Quote:
    """Bid on the side a large 10 s Binance move favours, only while the move lasts. One clip per side.

    Setting min_bid_cents: no bid under that price (spot10fav was 55, spot10floor 10)."""
    p90, move = SPOT10_P90_BP.get(v.coin), v.move(SPOT10_LOOKBACK_S)
    if p90 is None or move is None or abs(move) <= p90:
        return {}
    tok = "U" if move > 0 else "D"
    bid = v.bid(tok)
    if not _tradable(bid) or bid < v.params.get("min_bid_cents", 0) / 100.0 - 1e-9:
        return {}
    return {tok: (bid, clip_shares(v.usdc, bid) - v.filled[tok])}


def _fav90(v: View) -> Quote:
    """Bid at the best bid of the side bid at 90 to 99c. One clip per window."""
    for tok in "UD":
        bid = v.bid(tok)
        if _tradable(bid, 0.90, 0.99):
            return _one_clip(v, tok, bid)
    return {}


# Longer-timeframes thread (Oct 13). An hourly market is Up iff the Binance 1h candle closes at or above its open,
# so the fair value needs Binance only: P(Up) = Phi(ln(spot / open) / sigma over the seconds left).
HOUR_EDGE, HOUR_EDGE_MIN, HOUR_EDGE_MAX = 0.02, 0.01, 0.03   # a resting bid stays while 1c to 3c under fair
HOUR_PULL_S = 10.0
HOUR_FAIR_BAND = (0.15, 0.85)


def binance_fair_up(v: View) -> Optional[float]:
    """P(Up) for a window that settles on the Binance candle: close >= open."""
    open_px = v.state.get("open")
    if open_px is None:
        open_px = v.signals.binance_at(v.coin, v.start + 1)  # the first second's price: the candle open
        if open_px is None:
            return None
        v.state["open"] = open_px
    spot, sigma = v.signals.binance_at(v.coin, v.now), v.sigma(max(v.end - v.now, 1.0))
    if spot is None or not sigma:
        return None
    return 0.5 * math.erfc(-math.log(spot / open_px) * 1e4 / sigma / math.sqrt(2.0))


def _pull_against(v: View) -> Dict[str, float]:
    """Pull the side a 10 s Binance move above the coin's 90th percentile goes against, for HOUR_PULL_S.

    A rise leaves Down bids stale (sellers hit them); a drop leaves Up bids stale. Returns {side: until}."""
    move, p90 = v.move(SPOT10_LOOKBACK_S), SPOT10_P90_BP.get(v.coin)
    pulled = v.state.setdefault("pulled_until", {})
    if move is not None and p90 is not None and abs(move) > p90:
        pulled["D" if move > 0 else "U"] = v.now + HOUR_PULL_S
    return pulled


def _quote_under_fair(v: View, fair_up: float, pulled: Dict[str, float], band=HOUR_FAIR_BAND) -> Quote:
    """Both sides 2c under `fair_up`, never above the best bid, kept in place while 1c to 3c under fair.

    A side quotes only while its fair value is inside `band` and it is not pulled. At most one unpaired clip is
    open, and at most DEEP_MAX_CLIPS clips per side."""
    last = v.state.setdefault("price", {})
    out: Quote = {}
    for tok, fair in (("U", fair_up), ("D", 1 - fair_up)):
        bid = v.bid(tok)
        if pulled.get(tok, 0) > v.now or bid is None or not (band[0] <= fair <= band[1]):
            continue
        price = last.get(tok)
        if price is None or not (fair - HOUR_EDGE_MAX - 1e-9 <= price <= fair - HOUR_EDGE_MIN + 1e-9):
            price = floor_tick(fair - HOUR_EDGE)        # keep the queue place while the bid is still 1c to 3c under
        price = min(price, bid)
        if price < 0.05:
            continue
        clip = clip_shares(v.usdc, price)
        open_shares = v.filled[tok] - v.filled[other(tok)]
        if open_shares >= clip - 1e-9 or v.filled[tok] >= DEEP_MAX_CLIPS * clip:
            continue
        last[tok] = price
        out[tok] = (price, clip - max(open_shares, 0.0))
    return out


def _hourmaker(v: View) -> Quote:
    fair_up = binance_fair_up(v)
    if fair_up is None:
        return {}
    return _quote_under_fair(v, fair_up, _pull_against(v))


PAIR_MAX_COST = 0.99


def _hourpair(v: View) -> Quote:
    """One clip per side around the Binance fair value; the lagging side bids up to complete the pair."""
    fair_up = binance_fair_up(v)
    if fair_up is None:
        return {}
    move, p90 = v.move(SPOT10_LOOKBACK_S), SPOT10_P90_BP.get(v.coin)
    pulled = v.state.setdefault("pulled_until", {})
    if move is not None and p90 is not None and abs(move) > p90:
        pulled["D" if move > 0 else "U"] = v.now + HOUR_PULL_S
    last = v.state.setdefault("price", {})
    out: Quote = {}
    for tok, fair in (("U", fair_up), ("D", 1 - fair_up)):
        bid, ask, paid_other = v.bid(tok), v.ask(tok), v.paid[other(tok)]
        if pulled.get(tok, 0) > v.now or bid is None or ask is None:
            continue
        lagging = v.filled[other(tok)] > v.filled[tok] + 1e-9 and paid_other is not None
        if lagging:
            # Complete the pair: up to 1c under fair, inside the spread, and the pair costs at most 99c.
            price = min(floor_tick(fair - HOUR_EDGE_MIN), round(ask - TICK, 2),
                        floor_tick(PAIR_MAX_COST - paid_other))
        else:
            if not (HOUR_FAIR_BAND[0] <= fair <= HOUR_FAIR_BAND[1]):
                continue
            price = last.get(tok)
            if price is None or not (fair - HOUR_EDGE_MAX - 1e-9 <= price <= fair - HOUR_EDGE_MIN + 1e-9):
                price = floor_tick(fair - HOUR_EDGE)
            price = min(price, bid)
        if price < 0.05:
            continue
        clip = clip_shares(v.usdc, price)
        target = v.filled[other(tok)] if lagging else clip
        if v.filled[tok] >= target - 1e-9:
            continue
        last[tok] = price
        out[tok] = (price, target - v.filled[tok])
    return out


def _hourpair_close(v: View) -> Optional[Tuple[str, float]]:
    """At the stop: (side, shares) to buy at the ask so the window ends paired, or None.

    Only a side with no maker fill can be bought: each side's row books one fill."""
    for tok in "UD":
        gap = v.filled[other(tok)] - v.filled[tok]
        if gap >= MIN_SHARES and v.filled[tok] <= 0:
            return tok, gap
    return None


# --- batch 2 (Oct 13) ---------------------------------------------------------------
# Scored like the rest: by price band (10-30c, 30-45c, 45-55c, 55-70c, 70-90c, 90c+), with unfilled bids counted.

MID_WINDOW = (2 / 15, 12 / 15)          # minute 2 to minute 12 of a 15m window, scaled to the window length


def _mid_window(fraction: float) -> Callable[[int, int], float]:
    return lambda s, e: s + (e - s) * fraction


def _trailing(v: View) -> Optional[str]:
    """Buy the trailing side at 30 to 45c: the leader side at 55 to 70c is where takers lose."""
    for tok in "UD":
        if _tradable(v.ask(tok), 0.30, 0.45):
            return tok
    return None


def _trailbid(v: View) -> Quote:
    """Bid at the best bid of the side bid at 10 to 45c. One clip per window; pulled after a move against it.

    Settings band_low_cents and band_high_cents: the band (trailbid30 was 30 to 45c)."""
    low = round(v.params.get("band_low_cents", 10) / 100.0, 4)
    high = round(v.params.get("band_high_cents", 45) / 100.0, 4)
    pulled = _pull_against(v)
    for tok in "UD":
        bid = v.bid(tok)
        if _tradable(bid, low, high):
            return {} if pulled.get(tok, 0) > v.now else _one_clip(v, tok, bid)
    return {}


MEDIAN_ABS_Z = 0.6745                   # the median of |N(0, 1)|: a move below it is "no move" for the coin


def _btclead(v: View) -> Quote:
    """An alt bids at its best bid on the side a 10 s BTC move above 2.2 bp favours, while the alt's own 10 s
    move is still below its median (its book has not repriced yet). One clip per side, while the move lasts."""
    lead = v.signals.move_bp("btc", v.now, SPOT10_LOOKBACK_S)
    if v.coin == "btc" or lead is None or abs(lead) <= SPOT10_P90_BP["btc"]:
        return {}
    own, sigma = v.move(SPOT10_LOOKBACK_S), v.sigma(SPOT10_LOOKBACK_S)
    if own is None or sigma is None or abs(own) >= MEDIAN_ABS_Z * sigma:
        return {}
    tok = "U" if lead > 0 else "D"
    bid = v.bid(tok)
    if not _tradable(bid):
        return {}
    return {tok: (bid, clip_shares(v.usdc, bid) - v.filled[tok])}


HOUR_QUIET_UTC = range(0, 6)            # the 1h end-game rules skip weekends and 00:00 to 06:00 UTC: thin books
HOUREND_S = 10.0
HOUREND_MARGIN = 0.01


def hour_window_allowed(start: int) -> bool:
    at = datetime.fromtimestamp(start, timezone.utc)
    return at.weekday() < 5 and at.hour not in HOUR_QUIET_UTC


def _hourfav(v: View) -> Quote:
    """fav90 on the hourly market: the 90c+ favourite in the last 60 s, when the Binance close is nearly known."""
    return _fav90(v) if hour_window_allowed(v.start) else {}


def _hourend(v: View) -> Optional[str]:
    """Last 10 s of an hourly window: the Binance print is the settlement, so the fair value needs no oracle."""
    if not hour_window_allowed(v.start):
        return None
    if v.now < v.end - HOUREND_S:
        if "open" not in v.state and v.now < v.start + 30:   # keep the candle open while the feed still has it
            open_px = v.signals.binance_at(v.coin, v.start + 1)
            if open_px is not None:
                v.state["open"] = open_px
        return None
    fair_up = binance_fair_up(v)
    if fair_up is None:
        return None
    best, best_edge = None, HOUREND_MARGIN
    for tok, fair in (("U", fair_up), ("D", 1 - fair_up)):
        ask = v.ask(tok)
        if not _tradable(ask, 0.50, 0.99):
            continue
        edge = fair - ask - taker_fee(ask)
        if edge >= best_edge:
            best, best_edge = tok, edge
    return best


LASTPRINT_P = 0.995


def _lastprint(v: View) -> Optional[str]:
    """Last 3 s: once the reports already in the closing TWAP decide the window, buy any ask the fee allows."""
    for tok in "UD":
        fair, ask = v.fair(tok, True), v.ask(tok)
        if fair is None or fair < LASTPRINT_P or not _tradable(ask, 0.50, LASTPRINT_P):
            continue
        if fair - ask - taker_fee(ask) >= 0:
            return tok
    return None


SCRATCH_UNDER = 0.03


def _scratch(v: View) -> Optional[Tuple[str, float]]:
    """(other side, shares) to buy at the ask when a filled leg is 3c or more under water at the bid, else None.

    The pair then costs at most paid + ask: the loss is capped near 3c plus the spread and the fee, against
    the 40c per share a stranded leg loses on average. The other side's row must have no maker fill."""
    for tok in "UD":
        paid, bid = v.paid[tok], v.bid(tok)
        if paid is None or bid is None or v.filled[other(tok)] > 0 or v.filled[tok] < MIN_SHARES:
            continue
        if bid <= paid - SCRATCH_UNDER + 1e-9:
            return other(tok), v.filled[tok]
    return None


# The last 5m window of a 15m window settles on the same end TWAP. If K15 <= K5 then Up5 implies Up15, so the
# 15m Up token is worth at least the 5m Up token (mirror for Down when K15 > K5).
NESTED_MARGIN = 0.01
NESTED_FAIR_BAND = (0.10, 0.90)
TWAP_HORIZON_S = 42.0                   # a 60 s average has, in variance terms, about 42 s less to run


def nested_side(peer: Peer) -> str:
    """The outer side the inner market's same side implies."""
    return "U" if peer.k_outer <= peer.k_inner else "D"


def _nested(v: View) -> Optional[str]:
    """Buy the 15m side when the 5m market bids more for the claim it implies: a bound violation, no model."""
    peer = v.peer
    if peer is None or peer.k_outer is None or peer.k_inner is None:
        return None
    tok = nested_side(peer)
    ask, inner_bid = v.ask(tok), peer.bid(tok)
    if inner_bid is None or not _tradable(ask):
        return None
    return tok if inner_bid - ask - taker_fee(ask) >= NESTED_MARGIN else None


def nested_fair_up(v: View, peer: Peer) -> Optional[float]:
    """P(Up) of the outer window from the inner market's mid: its z-score moved by the strike gap in sigmas."""
    p = peer.mid
    if p is None or not peer.k_outer or not peer.k_inner:
        return None
    sigma = v.sigma(max(v.end - v.now - TWAP_HORIZON_S, 1.0))
    if not sigma:
        return None
    z = NormalDist().inv_cdf(min(max(p, 0.03), 0.97)) + math.log(peer.k_inner / peer.k_outer) * 1e4 / sigma
    return _phi(z)


def _nestbid(v: View) -> Quote:
    """hourmaker's quotes around the fair value the 5m book implies, in the last 5 minutes of a 15m window."""
    fair_up = None if v.peer is None else nested_fair_up(v, v.peer)
    if fair_up is None:
        return {}
    return _quote_under_fair(v, fair_up, _pull_against(v), band=NESTED_FAIR_BAND)


MICRO_BAND = (0.20, 0.80)


def _microbid(v: View, fav_only: bool = False) -> Quote:
    """Both sides one tick under the microprice: joins the best bid only with buy pressure in the queue.

    With `fav_only` (or the setting fav_only 1, the old microfav), only the side whose microprice is FAV_MIN or
    more quotes."""
    fav_only = fav_only or bool(v.params.get("fav_only"))
    bid, ask, bid_size, ask_size = v.up_bid, v.up_ask, v.up_bid_size, v.up_ask_size
    if v.mid is None or v.spread > 0.03 + 1e-9 or not bid_size or not ask_size:
        return {}
    micro = (bid * ask_size + ask * bid_size) / (bid_size + ask_size)
    if not (MICRO_BAND[0] <= micro <= MICRO_BAND[1]):
        return {}
    pulled = _pull_against(v)
    out: Quote = {}
    for tok, tok_micro, tok_bid in (("U", micro, bid), ("D", 1 - micro, round(1 - ask, 4))):
        price = min(round_tick(tok_micro - TICK), tok_bid)
        if (fav_only and tok_micro < FAV_MIN - 1e-9) or pulled.get(tok, 0) > v.now or price < 0.05:
            continue
        clip = clip_shares(v.usdc, price)
        open_shares = v.filled[tok] - v.filled[other(tok)]
        if open_shares >= clip - 1e-9 or v.filled[tok] >= DEEP_MAX_CLIPS * clip:
            continue
        out[tok] = (price, clip - max(open_shares, 0.0))
    return out


# research/other-pathways (Oct 14): the market trades for 1 to 3 minutes after the end. Holders sell the winner at
# 99c to get cash before the resolution; maker bids at 99c on the winner made +1.0% per $ in Oct 6 to 12 fills,
# and +1.02% per $ in each of 3 weeks (Sep 15 to Oct 6) with the bid from 10 s after the end. From 5 s after the
# end it was +0.86%: 2 large fills on the side that lost.
AFTERBELL_START_S = 10
AFTERBELL_S = 60                        # the rows live this long after the end (the window's state lives 60 s)
AFTERBELL_PRICE = 0.99
AFTERBELL_FLOOR = 0.50
AFTERBELL_MIN_GAP_BP = 0.2              # skip a near tie between the two official TWAP reports


def afterbell_winner(v: View) -> Optional[str]:
    """The settled side once the end is past: the official end TWAP against the strike, confirmed by the spot
    reports (all 60 known), or None while either is missing or the two TWAPs are within the tie margin."""
    if v.now < v.end:
        return None
    k_start, k_end = v.signals.strike(v.coin, v.start), v.signals.official_twap(v.coin, v.end)
    if not k_start or not k_end or abs(k_end / k_start - 1) * 1e4 < AFTERBELL_MIN_GAP_BP:
        return None
    last = v.signals.last_report_second(v.coin, v.now)
    if last is None or last < v.end - 1:
        return None                         # a spot report of the end window is still on its way
    tok = "U" if k_end >= k_start else "D"
    fair = v.fair(tok)
    return tok if fair is not None and fair >= 1.0 else None


def _afterbell(v: View) -> Quote:
    """One clip on the winner at 99c (a tick under its ask when the ask is at 99c or less), after the end."""
    tok = afterbell_winner(v)
    if tok is None:
        return {}
    ask = v.ask(tok)
    price = AFTERBELL_PRICE if ask is None or ask > AFTERBELL_PRICE else round(ask - TICK, 2)
    return _one_clip(v, tok, price) if price >= AFTERBELL_FLOOR else {}


# --- batch 3 (Oct 14): variants from the one-day ranking -----------------------------------------------
# Maker fills under 55c lost 8.8% per $ on the first day (1,410 fills), fills at 55c or more won 4.1% (1,444
# fills), with the same sign on 9 of the 12 maker bots. A resting bid on the cheap side fills when the price runs
# through it. The *fav twins quoted the favourite side only: now the settings min_bid_cents 55 and fav_only 1.
FAV_MIN = 0.55


# reverse (buy the side that lost the previous window) was +7.2% per $ on the first day while its mirror streak
# was -13.9%: the taker cost is about 9% per $ (coinflip). The maker version keeps the rebate.
REVERSEBID_BAND = (0.30, 0.70)


def _reversebid(v: View) -> Quote:
    """Bid at the best bid of the side that lost the previous window, while it is bid 30 to 70c. One clip,
    pulled for 10 s after a 10 s Binance move against it."""
    up = v.previous_up()
    if up is None:
        return {}
    tok = "D" if up else "U"
    bid = v.bid(tok)
    if not _tradable(bid, *REVERSEBID_BAND) or _pull_against(v).get(tok, 0) > v.now:
        return {}
    return _one_clip(v, tok, bid)


def _scratch_sig(v: View) -> Optional[Tuple[str, float]]:
    """The 3c scratch, gated by the signal: it fires only while a 10 s Binance move above the coin's 90th
    percentile goes against the filled leg. The plain scratch fired on 86% to 97% of the fills on the first day."""
    hit = _scratch(v)
    if hit is None:
        return None
    move, p90 = v.move(SPOT10_LOOKBACK_S), SPOT10_P90_BP.get(v.coin)
    if move is None or p90 is None:
        return None
    leg = other(hit[0])
    against = move < -p90 if leg == "U" else move > p90
    return hit if against else None


# Protected maker (strategy-lab/mechanism_protected_maker.md, Oct 27). The exchange holds every 5m taker order
# 175 ms or more and never holds a cancel, so a bid pulled on the Binance move leaves before a taker who reacts to
# the same move can hit it. The pull runs on each Binance update (LabStrategy._maker_spot_event), not on the clock.
PROT_EDGE = 0.02                        # never bid above fair - 2c
PROT_PULL_FAIR = 0.02                   # pull when the side's fair falls 2c under its value at the placement
PROT_PULL_BP, PROT_MOVE_S = 2.0, 1.0    # or when the 1 s Binance move is 2 bp or more against the side
PROT_REQUOTE_S = 0.25                   # no new bid on a side until 250 ms after its last pull
PROT_BAND = (0.10, 0.90)
PROT_KEEP = 0.01                        # a resting bid stays while within 1c of its target and not over the cap
PROT_VOL_SCALE = 1.4                    # the best fair in the Oct 27 fair-value test (F1, Brier 0.2108 vs 0.2137)


def _against(move: Optional[float], tok: str) -> bool:
    """A 1 s Binance move that leaves the bid on `tok` stale: a drop for Up, a rise for Down."""
    return move is not None and (move <= -PROT_PULL_BP if tok == "U" else move >= PROT_PULL_BP)


def _protmaker(v: View) -> Quote:
    """Both sides at the best bid, never above fair - 2c, 5 shares, one fill per side. A bid keeps its price (and its
    queue place) while it is not above fair - 2c and within 1c of min(best bid, fair - 2c). No bid on a side while it is
    pulled or while the 1 s move goes against it. Keeps (price, fair) of each side's bid for the pull."""
    fair_up = v.signals.fair_up(v.coin, v.start, v.end, v.now, binance=True, vol_scale=PROT_VOL_SCALE)
    placed = v.state.setdefault("placed", {})
    if fair_up is None:
        placed.clear()
        return {}
    move, pulled = v.move(PROT_MOVE_S), v.state.setdefault("pull_until", {})
    out: Quote = {}
    for tok, fair in (("U", fair_up), ("D", 1 - fair_up)):
        bid = v.bid(tok)
        cap = floor_tick(fair - PROT_EDGE)
        price = None if bid is None else min(bid, cap)
        last = placed.get(tok, (None, None))[0]
        if (price is not None and last is not None and abs(last - price) <= PROT_KEEP + 1e-9
                and last <= cap + 1e-9):
            price = last                                # keep the queue place: within 1c of the target, under the cap
        if (v.filled[tok] > 0 or pulled.get(tok, 0) > v.now or price is None or _against(move, tok)
                or not PROT_BAND[0] - 1e-9 <= price <= PROT_BAND[1] + 1e-9):
            placed.pop(tok, None)
            continue
        if placed.get(tok, (None, None))[0] != price:
            placed[tok] = (price, fair)                 # a new bid: the pull compares the fair with this one
        out[tok] = (price, MIN_SHARES)
    return out


def protmaker_pull(state: Dict, tok: str, fair: Optional[float], move: Optional[float], now: float) -> Optional[str]:
    """Why to pull the resting bid on `tok` now ("move" or "fair"), or None. A pull blocks the side for
    PROT_REQUOTE_S and forgets its placement."""
    placed = state.get("placed", {}).get(tok)
    if _against(move, tok):
        reason = "move"
    elif fair is not None and placed is not None and fair <= placed[1] - PROT_PULL_FAIR + 1e-9:
        reason = "fair"
    else:
        return None
    state.setdefault("pull_until", {})[tok] = now + PROT_REQUOTE_S
    state.get("placed", {}).pop(tok, None)
    return reason


# Pair ladder (strategy-lab/mechanism_fair_pair_ladder.md, Oct 27). Wallet 0x764f (research/trader-764f) bids on
# both sides about 1.4c under a Binance fair value, fills 60 times a window, ends with 85% of its shares in pairs and
# keeps its bids through Binance moves of 2 to 5 bp: +0.9c per share at settlement, other makers -0.03c.
PAIR_EDGE_CENTS = 1.5                   # never bid above fair - 1.5c (setting edge_cents)
PAIR_MIN_BID_CENTS = 20                 # the wallet lost on its fills under 20c (setting min_bid_cents)
PAIR_MAX_BID = 0.95
PAIR_MAX_FILLS = 4                      # 5-share clips per side and window (setting max_fills)
PAIR_MAX_OPEN = 10.0                    # no bid on a side that holds this many shares more than the other side
PAIR_PULL_BP, PAIR_MOVE_S = 5.0, 10.0   # no bid on a side while the 10 s Binance move against it is 5 bp or more


def _pairladder(v: View) -> Quote:
    """Both sides at the best bid, never above fair - edge, 5 shares a clip, up to max_fills clips per side. A bid
    keeps its price (and its queue place) while it is under the cap and within 1c of min(best bid, cap)."""
    fair_up = v.signals.fair_up(v.coin, v.start, v.end, v.now, binance=True, vol_scale=PROT_VOL_SCALE)
    placed = v.state.setdefault("placed", {})
    if fair_up is None:
        placed.clear()
        return {}
    edge = v.params.get("edge_cents", PAIR_EDGE_CENTS) / 100.0
    low = v.params.get("min_bid_cents", PAIR_MIN_BID_CENTS) / 100.0
    max_shares = v.params.get("max_fills", PAIR_MAX_FILLS) * MIN_SHARES
    pull_bp = v.params.get("pull_bp", PAIR_PULL_BP)
    move = v.move(PAIR_MOVE_S)
    out: Quote = {}
    for tok, fair in (("U", fair_up), ("D", 1 - fair_up)):
        bid = v.bid(tok)
        cap = floor_tick(fair - edge)
        price = None if bid is None else min(bid, cap)
        last = placed.get(tok)
        if price is not None and last is not None and abs(last - price) <= PROT_KEEP + 1e-9 and last <= cap + 1e-9:
            price = last
        against = move is not None and (move <= -pull_bp if tok == "U" else move >= pull_bp)
        unpaired = v.filled[tok] - v.filled[other(tok)]
        if (price is None or against or v.filled[tok] >= max_shares - 1e-9 or unpaired >= PAIR_MAX_OPEN - 1e-9
                or not low - 1e-9 <= price <= PAIR_MAX_BID + 1e-9):
            placed.pop(tok, None)
            continue
        placed[tok] = price
        out[tok] = (price, MIN_SHARES)
    return out


# Signal bid (strategy-lab/mechanism_signal_bid.md, Oct 30). Wallet 0xc533 (research/trader-dsp) posts a bid one
# tick above the best bid right after a 1 s Binance move toward that side; slower sellers hit it. Its maker fills
# after such a move made +5.2% per $ (t 5.3), and it gets 2.5 fills after a favourable move per fill after an
# adverse one, where all BTC 5m makers get 0.34.
SIGNAL_MOVE_S, SIGNAL_MOVE_BP = 1.0, 0.3   # the trigger: a 1 s Binance move of 0.3 bp or more toward the side
SIGNAL_HOLD_S = 2.0                         # a bid rests 2 s after the last trigger, less on a move against it
SIGNAL_BAND_CENTS = (20, 80)                # settings min_bid_cents, max_bid_cents
SIGNAL_MAX_FILLS = 4                        # 5-share clips per side and window (setting max_fills)
# Variant 4 (mechanism_signal_bid.md section 11): settings move_s and move_bp set the trigger (the perp feed:
# 0.5 s, 0.16 bp), and setting imb_min gates the bid on the side's own L1 size imbalance on Polymarket
# ((bid size - ask size) / sum; the Down book mirrors the Up book, so its imbalance is minus the Up one).
# Setting trigger_mode (research/signal-maker README section 9, variant V10, 2026-11-15): 0 = the move of the latest
# price over move_s (as before); 1 = each tick is a decision: the first tick whose price is move_bp or more above the
# minimum (Up) or under the maximum (Down) of the ticks of the move_s before it fires, at that tick's time. The side,
# the price, the hold, the band and the cancel rules are the same; in mode 1 a trigger of the other side also cancels.
SIGNAL_TRIGGER_MODES = (0, 1)


def _side_imbalance(v: View, tok: str) -> Optional[float]:
    b, a = v.up_bid_size, v.up_ask_size
    if b is None or a is None or b + a <= 0:
        return None
    imb = (b - a) / (b + a)
    return imb if tok == "U" else -imb


def _signalbid(v: View) -> Quote:
    """On each side the move favours, a 5-share bid one tick above the best bid (never at or over the ask),
    kept at its price for SIGNAL_HOLD_S (setting hold_s) after the last trigger. A move of the trigger size against the side cancels
    it, and with imb_min so does a side imbalance under imb_min (no bid then; an unknown imbalance does not block).
    The bid is repriced only when another bid rises above it (a live book shows our own bid at the top)."""
    move_s = v.params.get("move_s", SIGNAL_MOVE_S)
    move = v.move(move_s)
    trigger = v.params.get("move_bp", SIGNAL_MOVE_BP)
    cancel_at = v.params.get("cancel_bp") or trigger    # a move this large against the side cancels the bid
    crossed = None
    if int(v.params.get("trigger_mode") or 0) == 1:
        # Every tick since the last step is a decision (a busy step must not lose the crossing trade).
        # The cursor is (receive s, ticks read at that receive s): receive times have 1 ms resolution, and a tick
        # that arrives in the same ms after this step must still be a decision in the next step.
        seen = v.state.get("trig_seen")
        since, since_n = (v.now - move_s, 0) if seen is None else seen
        crossed, cursor = v.crossings(since, move_s, trigger, since_n)
        if cursor is not None:
            v.state["trig_seen"] = cursor
        if crossed:
            v.state["trig_last"] = {tok: hit for tok, hit in crossed.items()}     # the decision timing line reads it
    imb_min = v.params.get("imb_min")
    if imb_min is not None and imb_min <= -1:
        imb_min = None                                  # -1: the gate is off
    held = v.state.setdefault("held", {})           # token -> (price, until)
    low = v.params.get("min_bid_cents", SIGNAL_BAND_CENTS[0]) / 100.0
    high = v.params.get("max_bid_cents", SIGNAL_BAND_CENTS[1]) / 100.0
    max_shares = v.params.get("max_fills", SIGNAL_MAX_FILLS) * MIN_SHARES
    out: Quote = {}
    for tok, sign in (("U", 1.0), ("D", -1.0)):
        toward = None if move is None else sign * move
        bid, ask = v.bid(tok), v.ask(tok)
        last = held.get(tok)
        imb = None if imb_min is None else _side_imbalance(v, tok)
        if crossed is None:
            fired, fired_at, against = toward is not None and toward >= trigger, v.now, False
        else:
            # The hold counts from the last crossing tick of the side (a busy step can read several); the side whose
            # last crossing is newer wins.
            hit, other_hit = crossed.get(tok), crossed.get(other(tok))
            fired, fired_at = hit is not None, (hit[3] if hit is not None else v.now)
            against = other_hit is not None and (hit is None or other_hit[3] > hit[3])
        if (toward is not None and toward <= -cancel_at) or against or (imb is not None and imb < imb_min - 1e-9):
            last = None                                 # the move or the book turned against the side
        elif fired and bid is not None and ask is not None:
            price = last[0] if last is not None and bid <= last[0] + 1e-9 else round(min(bid + TICK, ask - TICK), 2)
            last = (price, fired_at + v.params.get("hold_s", SIGNAL_HOLD_S))
        if last is None or last[1] <= v.now or v.filled[tok] >= max_shares - 1e-9 \
                or (ask is not None and last[0] >= ask - 1e-9) or not low - 1e-9 <= last[0] <= high + 1e-9:
            held.pop(tok, None)
            continue
        held[tok] = last
        out[tok] = (last[0], MIN_SHARES)
    return out


@dataclass(frozen=True)
class MakerRule:
    begin: Callable[[int, int], float]
    stop: Callable[[int, int], float]
    quote: Callable[[View], Quote]
    close: Optional[Callable[[View], Optional[Tuple[str, float]]]] = None     # a taker buy at the stop
    scratch: Optional[Callable[[View], Optional[Tuple[str, float]]]] = None   # a taker buy during the window,
    inputs: FrozenSet[str] = frozenset()                                       # after which it quotes no more
    after_close_s: int = 0                    # the rows expire this long after the end, so the rule can quote then
    on_spot: bool = False                     # the strategy also pulls its bids on each Binance update (protmaker)
    fast: bool = False                        # the rule also runs on each update of its feed, and a step sends its
                                              # cancels and posts at once instead of one after the other (signalbid)
    feed: str = "binance"                     # the spot feed of View.move and View.sigma, and with fast the feed
                                              # whose updates run a step (setting feed on a FEED_RULES rule)


MAKER_RULES: Dict[str, MakerRule] = {
    "prewindow": MakerRule(lambda s, e: s - 300, lambda s, e: s, _prewindow),
    "deepmaker": MakerRule(lambda s, e: s + 15, lambda s, e: e - 75, _deepmaker),
    "spotbid": MakerRule(lambda s, e: s + 15, lambda s, e: e - 60, _spotbid),
    "favbid": MakerRule(lambda s, e: e - 120, lambda s, e: e - 20, _favbid),
    "calmbid": MakerRule(lambda s, e: s + 30, lambda s, e: e - 30, _calmbid),
    "spot10": MakerRule(lambda s, e: s, lambda s, e: e - CLOSE_BEFORE_END_S, _spot10),
    "fav90": MakerRule(lambda s, e: e - 60, lambda s, e: e - CLOSE_BEFORE_END_S, _fav90),
    "hourmaker": MakerRule(lambda s, e: s + 60, lambda s, e: e - 900, _hourmaker),
    "hourpair": MakerRule(lambda s, e: s + 60, lambda s, e: e - 900, _hourpair, _hourpair_close),
}

TAKER_RULES.update({
    "trailing": TakerRule(_mid_window(MID_WINDOW[0]), _mid_window(MID_WINDOW[1]), _trailing),
    "hourend": TakerRule(lambda s, e: s + 2, lambda s, e: e - 1, _hourend),
    "lastprint": TakerRule(lambda s, e: e - 3, lambda s, e: e - 0.5, _lastprint),
    "nested": TakerRule(lambda s, e: e - 295, lambda s, e: e - CLOSE_BEFORE_END_S, _nested, frozenset({"peer"})),
    **{name: TakerRule(lambda s, e: s + 2, lambda s, e: e - 1, _never)
       for name in ("staleask", "staleaskm2", "staleaskm1", "staleaskm0", "staleaskp2")},
    # Event driven like staleask (`LabStrategy._endgame_event`); the window runs to the hour end.
    "hourendtk": TakerRule(lambda s, e: s + 2, lambda s, e: e, _never),
})
MAKER_RULES.update({
    "trailbid": MakerRule(_mid_window(MID_WINDOW[0]), _mid_window(MID_WINDOW[1]), _trailbid),
    "btclead": MakerRule(lambda s, e: s, lambda s, e: e - CLOSE_BEFORE_END_S, _btclead),
    "hourfav": MakerRule(lambda s, e: e - 60, lambda s, e: e - CLOSE_BEFORE_END_S, _hourfav),
    "nestbid": MakerRule(lambda s, e: e - 295, lambda s, e: e - CLOSE_BEFORE_END_S, _nestbid,
                         inputs=frozenset({"peer"})),
    "microbid": MakerRule(lambda s, e: s + 15, lambda s, e: e - 75, _microbid, inputs=frozenset({"sizes"})),
    "afterbell": MakerRule(lambda s, e: e + AFTERBELL_START_S, lambda s, e: e + AFTERBELL_S - 5, _afterbell, after_close_s=AFTERBELL_S),
})
MAKER_RULES.update({
    "reversebid": MakerRule(lambda s, e: s + 5, lambda s, e: s + 60, _reversebid),
    "protmaker": MakerRule(lambda s, e: s + 20, lambda s, e: e - 30, _protmaker, on_spot=True),
    "pairladder": MakerRule(lambda s, e: s + 5, lambda s, e: e - 30, _pairladder),
    "signalbid": MakerRule(lambda s, e: s + 5, lambda s, e: e - 30, _signalbid, fast=True),
})

# Sub-cent favourite bid (strategy-lab/mechanism_subcent_favourite.md, rule v1 frozen 2026-11-13). At 60, 30 and 10 s
# before the end, a favourite whose best bid is 99c or more gets one 5-share bid 0.1c over that best bid (the tick is
# 0.1c there, so the bid is alone ahead of the 99c queue), unless that price is over 99.8c or at the ask. The bid
# stays to the stop and fills are held. One bid per window: the first decision time that passes sets it (the frozen
# paper rule allows one bid per decision time; the bot keeps one, the one-bid-per-market variant of the note).
SUBCENT_TIMES = (60, 30, 10)
SUBCENT_MIN = 0.99
SUBCENT_MAX = 0.998
SUBCENT_STEP = 0.001


def _subcentfav(v: View) -> Quote:
    held = v.state.get("subcent")
    if held is not None:
        return _one_clip(v, *held)
    seen = v.state.setdefault("subcent_seen", set())
    due = [t for t in SUBCENT_TIMES if v.now >= v.end - t and t not in seen]
    if not due:
        return {}
    seen.update(due)                        # a late first turn decides once for the times it missed
    for tok in "UD":
        bid = v.bid(tok)
        if bid is None or bid < SUBCENT_MIN - 1e-9:
            continue
        price = round(bid + SUBCENT_STEP, 3)
        ask = v.ask(tok)
        if price > SUBCENT_MAX + 1e-9 or (ask is not None and ask <= price + 1e-9):
            return {}
        v.state["subcent"] = (tok, price)
        return _one_clip(v, tok, price)
    return {}


# The bid stays to 1 s before the end (the last 10 s had the best L1 fills). The rows outlive the end by
# SUBCENT_AFTER_S, so a live close that waits for an unconfirmed cancel (up to LIVE_CLOSE_WAIT_S) still books its fill.
SUBCENT_STOP_S = 1
SUBCENT_AFTER_S = 20
MAKER_RULES["subcentfav"] = MakerRule(lambda s, e: e - SUBCENT_TIMES[0], lambda s, e: e - SUBCENT_STOP_S,
                                      _subcentfav, after_close_s=SUBCENT_AFTER_S)


# Touch probe (strategy-lab/probe_plan_queue_place.md, stage 1, Nov 13): a measurement, not an edge test. A plain
# 5-share bid at the best bid of each token while that bid is in 20c to 80c and the level holds shares of other
# makers; kept while our price is the best bid, cancelled when the touch moves or only our shares are left; one fill
# per token and market. No fair value and no pull: the probe measures our real queue place and fill mechanics.
TOUCH_BAND = (0.20, 0.80)


def _touchprobe(v: View) -> Quote:
    out: Quote = {}
    resting = v.state.get("live_resting") or {}         # live only: {tok: (price, open shares)} of our bids
    for tok in "UD":
        if v.filled[tok] > 0:
            continue                                    # one fill per token and market
        bid = v.bid(tok)
        size = v.up_bid_size if tok == "U" else v.up_ask_size     # a Down bid at 1 - p is an Up ask at p
        if bid is None or size is None or not (TOUCH_BAND[0] - 1e-9 <= bid <= TOUCH_BAND[1] + 1e-9):
            continue
        clip = clip_shares(v.usdc, bid)
        mine = resting.get(tok)
        ours = mine[1] if mine is not None and abs(mine[0] - bid) < 1e-9 else 0.0
        others = size - ours if size >= ours - 1e-9 else size   # the book may not show our new bid yet
        if others <= 1e-6:
            continue                                    # nobody else at the level: do not make a new level
        out[tok] = (bid, clip)
    return out


MAKER_RULES["touchprobe"] = MakerRule(lambda s, e: s + 20, lambda s, e: e - 30, _touchprobe,
                                      inputs=frozenset({"sizes"}))


# ML maker quote filter mlmaker_v1 (strategy-lab/mechanism_ml_maker_protect.md, frozen 2026-11-01): a 5-share bid
# at the best bid of each token, re-posted each second only when the frozen LightGBM model forecasts a positive
# quote value. Paper only (not in LIVE_MAKER_RULES).
from _workers.services.strategies.lab import ml_maker  # noqa: E402

MAKER_RULES["mlmaker"] = MakerRule(lambda s, e: s + 1, lambda s, e: e - ml_maker.STOP_BEFORE_END_S, ml_maker.quote,
                                   inputs=frozenset({"sizes", "books"}))


# Gold 15m maker probe goldmk (strategy-lab/mechanism_gold_maker.md, rule v1 frozen 2026-11-13): 5-share post-only bids
# on both tokens at min(best bid, fair - 1c) in minutes 0 to 5, the fair value from the Binance XAUUSDT futures tape
# (`lab/gold_maker.py`; LabStrategy feeds the tape and reads the market's priceToBeat). Live probe and paper twin.
from _workers.services.strategies.lab import gold_maker  # noqa: E402

MAKER_RULES["goldmk"] = MakerRule(lambda s, e: s + gold_maker.START_S, lambda s, e: e - gold_maker.STOP_BEFORE_END_S,
                                  gold_maker.quote, inputs=frozenset({"gold", "books"}))


# Thin-coin 5m maker probe thinmk (strategy-lab/mechanism_copy_thin5m_open.md section 6, probe v1 frozen 2026-11-14):
# 5-share post-only bids at the other makers' best bid when the TWAP fair value (Binance lead) covers it by 1c, in the
# first 180 s of the DOGE, BNB and HYPE 5m windows (`lab/thin_maker.py`). Live probe and paper twin.
from _workers.services.strategies.lab import thin_maker  # noqa: E402

MAKER_RULES["thinmk"] = MakerRule(lambda s, e: s + thin_maker.START_S, lambda s, e: s + thin_maker.STOP_S,
                                  thin_maker.quote, inputs=frozenset({"thin", "books"}))


# One rule per family (Oct 24): a twin that changed one number of its base rule is that rule with a setting
# (the bot's updown_parameters). Rows and bots with an old twin name get the twin's settings from LEGACY_RULES,
# and their own settings win. Batch 4 (Oct 16) was spot10floor (min_bid_cents 10) and trailbid30 (30 to 45c).
SCRATCHES = {0: None, 1: _scratch, 2: _scratch_sig}      # setting scratch: none, plain 3c, gated by the signal
SCRATCH_RULES = frozenset({"spot10", "deepmaker", "spotbid"})
FEED_RULES = frozenset({"signalbid"})                    # setting feed: the spot feed of the trigger (MakerRule.feed)
IMB_RULES = frozenset({"signalbid"})                     # setting imb_min: the rule reads the touch sizes
LEGACY_RULES: Dict[str, Tuple[str, Dict]] = {
    "spot10fav": ("spot10", {"min_bid_cents": 55}),
    "spot10floor": ("spot10", {"min_bid_cents": 10}),
    "spot10scratch": ("spot10", {"scratch": 1}),
    "spot10sig": ("spot10", {"scratch": 2}),
    "deepscratch": ("deepmaker", {"scratch": 1}),
    "deepsig": ("deepmaker", {"scratch": 2}),
    "spotbidscratch": ("spotbid", {"scratch": 1}),
    "trailbid30": ("trailbid", {"band_low_cents": 30, "band_high_cents": 45}),
    "microfav": ("microbid", {"fav_only": 1}),
}


def resolve(name: str, params: Optional[Dict] = None
            ) -> Tuple[str, Optional[TakerRule], Optional[MakerRule], Dict]:
    """(rule, taker, maker, settings) of a bot's rule name and settings. An old twin name is its base rule with
    the twin's settings; a scratch setting puts that scratch on the maker."""
    base, implied = LEGACY_RULES.get(name, (name, {}))
    settings = {**implied, **(params or {})}
    taker, maker = TAKER_RULES.get(base), MAKER_RULES.get(base)
    if maker is not None and base in SCRATCH_RULES:
        maker = replace(maker, scratch=SCRATCHES.get(settings.get("scratch") or 0))
    if maker is not None and base in FEED_RULES and settings.get("feed"):
        maker = replace(maker, feed=FEEDS[int(settings["feed"])])
    if maker is not None and base in IMB_RULES and (settings.get("imb_min") or -1) > -1:
        maker = replace(maker, inputs=maker.inputs | {"sizes"})
    return base, taker, maker, settings


def rule_name(strat_name: str, segment: str) -> Optional[str]:
    """`btc_lab_fairvalue_5m` -> `fairvalue`."""
    name = str(strat_name or "").lower()
    idx = name.find(segment)
    if idx == -1:
        return None
    rest = name[idx + len(segment):]
    return rest.split("_")[0] or None


# SOL and XRP 15m touch maker alt15mk (strategy-lab/mechanism_alt15m_touch_paper.md, rule frozen 2026-11-21): 5-share
# post-only bids at the other makers' best bid on both tokens, start + 2 s to end - 60 s, inventory cap 15 shares,
# optional fair-value gate (setting margin_cents; < 0 = no gate) (`lab/alt15_maker.py`). Paper forward test only.
from _workers.services.strategies.lab import alt15_maker  # noqa: E402

MAKER_RULES["alt15mk"] = MakerRule(lambda s, e: s + alt15_maker.START_S, lambda s, e: e - alt15_maker.STOP_BEFORE_END_S,
                                   alt15_maker.quote, inputs=frozenset({"books"}))
# alt15late: the alt15mk quote to end - 3 s (explore, 2026-11-22; the wallet's best P&L is in the last 2 minutes).
MAKER_RULES["alt15late"] = MakerRule(lambda s, e: s + alt15_maker.START_S,
                                     lambda s, e: e - alt15_maker.LATE_STOP_BEFORE_END_S,
                                     alt15_maker.quote, inputs=frozenset({"books"}))
# BTC 5m cheap fair-value bid cheapfv (backtesting/research/trader-9eb4/README.md, rule frozen 2026-11-22): one bid at
# a fixed cheap price (setting price_cents) per token from end - 180 s to end - 30 s while the TWAP fair value is at
# least ratio x the price (`lab/cheap_bid.py`). A copy of wallet 0x9eb4's late cheap bids. Paper forward test only.
from _workers.services.strategies.lab import cheap_bid  # noqa: E402

MAKER_RULES["cheapfv"] = MakerRule(lambda s, e: e - cheap_bid.BEGIN_BEFORE_END_S,
                                   lambda s, e: e - cheap_bid.STOP_BEFORE_END_S, cheap_bid.quote)
