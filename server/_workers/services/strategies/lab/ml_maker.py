"""ML maker quote filter mlmaker_v1 (strategy-lab/mechanism_ml_maker_protect.md, frozen 2026-11-01).

Each second, for each token of a BTC 5m window: post a 5-share bid at the best bid for the next second only when the
frozen LightGBM model forecasts a quote value (fill chance x 5 s markout + rebate, cents per share) above 0.

The model was trained in server/backtesting/research/ml-maker-protect/ (phase4_freeze.py) on 25 features. They are
computed here from the bot's own data with the same definitions:
  * Binance (as of DECISION_DELAY_S before now, as in training): mom_{spot,perp}_trade_{L} = fair(now) - fair(now
    without the last L s of the feed's move), gap_{spot,perp}_trade = fair - Up mid, in cents; fair is
    Signals.fair_up(binance=True) with the feed (the Chainlink TWAP model moved by the feed's return since the
    latest Chainlink report - 0.75 s); delta_bp = d fair (c) / d spot (bp).
  * Polymarket (now): pm_imb (Up L1 imbalance), pm_flow5 (Up taker flow in shares over 5 s), bid, spread_c,
    queue (size at our bid), tte_s, and the activity: n_chg_500 (book changes, 500 ms), age_book_ms, n_trades_5s,
    sold_1s / bought_1s (size sold into / bought from our token's side, 1 s), q_chg_1s (change of the size at our
    bid over 1 s).
A Down-token row flips every directional feature (the list in the frozen spec). A missing value is NaN; the model's
splits read NaN as 0 (no missing-value branch in the frozen model).

The model is evaluated in pure Python from the LightGBM text file (no lightgbm on the box).
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

MODEL_DIR = Path(__file__).resolve().parent / "models"
MODEL_NAME = "mlmaker_v1"
DECISION_DELAY_S = 0.1
LOOKBACKS = (0.25, 0.5, 1, 2, 5)
FEEDS = (("spot", "binance"), ("perp", "perp"))
NAN = float("nan")


class TreeModel:
    """A LightGBM regression model read from its text dump: the sum of the leaf values of all trees."""

    def __init__(self, text: str) -> None:
        self.feature_names: List[str] = []
        self.trees: List[Tuple[list, list, list, list, list, list]] = []
        block: Dict[str, str] = {}
        in_tree = False
        for line in text.splitlines():
            if line.startswith("feature_names="):
                self.feature_names = line.split("=", 1)[1].split()
            elif line.startswith("Tree="):
                if in_tree:
                    self._add(block)
                block, in_tree = {}, True
            elif in_tree and "=" in line:
                k, v = line.split("=", 1)
                block[k] = v
            elif in_tree and line.strip() == "" and block:
                self._add(block)
                block, in_tree = {}, False
        if in_tree and block:
            self._add(block)

    def _add(self, b: Dict[str, str]) -> None:
        leaves = [float(x) for x in b["leaf_value"].split()]
        if int(b["num_leaves"]) == 1:
            self.trees.append(([], [], [], [], [], leaves))
            return
        dtype = [int(x) for x in b["decision_type"].split()]
        if any(d & 1 for d in dtype):
            raise ValueError("categorical splits are not supported")
        self.trees.append(([int(x) for x in b["split_feature"].split()],
                           [float(x) for x in b["threshold"].split()], dtype,
                           [int(x) for x in b["left_child"].split()],
                           [int(x) for x in b["right_child"].split()], leaves))

    def predict(self, x: Sequence[float]) -> float:
        total = 0.0
        for feat, thr, dtype, left, right, leaves in self.trees:
            if not feat:
                total += leaves[0]
                continue
            node = 0
            while node >= 0:
                v = x[feat[node]]
                missing = (dtype[node] >> 2) & 3            # 0 none, 1 zero, 2 NaN
                if v != v:                                  # NaN
                    if missing == 2:
                        node = left[node] if dtype[node] & 2 else right[node]
                        continue
                    v = 0.0
                elif missing == 1 and abs(v) <= 1e-35:
                    node = left[node] if dtype[node] & 2 else right[node]
                    continue
                node = left[node] if v <= thr[node] else right[node]
            total += leaves[~node]
        return total


class FrozenModel:
    """The frozen model and its spec; the file hash must match the spec (the freeze commit)."""

    def __init__(self, name: str = MODEL_NAME, directory: Path = MODEL_DIR) -> None:
        raw = (directory / f"{name}.txt").read_bytes()
        self.spec = json.loads((directory / f"{name}.json").read_text())
        if hashlib.sha256(raw).hexdigest() != self.spec["sha256"]:
            raise ValueError(f"{name}: model file does not match the frozen sha256")
        self.model = TreeModel(raw.decode())
        self.features: List[str] = list(self.spec["features"])
        if self.model.feature_names != self.features:
            raise ValueError(f"{name}: feature list differs from the spec")
        self.flip = set(self.spec["sign_flip_for_down_token"])
        self.threshold = float(self.spec["threshold_c"])

    def score(self, values: Dict[str, float]) -> float:
        return self.model.predict([values.get(f, NAN) for f in self.features])


_MODEL: Optional[FrozenModel] = None


def model() -> FrozenModel:
    global _MODEL
    if _MODEL is None:
        _MODEL = FrozenModel()
    return _MODEL


def _nan(v: Optional[float]) -> float:
    return NAN if v is None else float(v)


def binance_features(signals, coin: str, start: int, end: int, t: float, up_mid: Optional[float]) -> Dict[str, float]:
    """Up-token Binance features at time t (the caller passes now - DECISION_DELAY_S): momentum, gaps, delta."""
    from _workers.services.strategies.lab import signals as sig

    out: Dict[str, float] = {}
    ch = signals.chain(coin)
    if ch is None:
        return out
    iu = min(ch.received(t) - 1, ch.i(end - 1))
    if iu < 0:
        return out
    strike = signals._kept_strike(coin, start, end)

    def fair(scale: float) -> Optional[float]:
        try:
            f = sig.fair_up(ch, start, end, t, scale, iu, strike, 1.0)
        except (IndexError, ValueError):
            return None
        return None if f is None else f * 100.0

    base = None
    for name, feed in FEEDS:
        key = sig.feed_key(coin, feed)
        then = signals.binance_at(key, iu + ch.base - sig.CHAINLINK_LAG_S)
        now = signals.binance_at(key, t)
        if then is None or now is None:
            continue
        f_now = fair(now / then)
        if f_now is None:
            continue
        if name == "spot":
            base = now / then
        if up_mid is not None:
            out[f"gap_{name}_trade"] = f_now - up_mid * 100.0
        for L in LOOKBACKS:
            back = signals.binance_at(key, t - L)
            if back is None:
                continue
            f_back = fair(back / then)
            if f_back is not None:
                out[f"mom_{name}_trade_{L:g}"] = f_now - f_back
    if base is None:
        f0 = fair(1.0)
        base = 1.0 if f0 is not None else None
    if base is not None:
        e = 1e-5                                         # 0.1 bp each way
        hi, lo = fair(base * (1 + e)), fair(base * (1 - e))
        if hi is not None and lo is not None:
            out["delta_bp"] = (hi - lo) / (2 * e * 1e4)
    return out


def row_features(up: Dict[str, float], tok: str, book: Dict[str, Optional[float]], flip: set) -> Dict[str, float]:
    """One token's feature row: the Up-token features (signed for the token) and the token's own book state."""
    sign = 1.0 if tok == "U" else -1.0
    out = {k: (v * sign if k in flip else v) for k, v in up.items()}
    out.update({k: _nan(v) for k, v in book.items()})
    return out


# --- the quote rule -----------------------------------------------------------------------------------------------

SHARES = 5.0
BAND = (0.05, 0.95)          # the labels skip a best bid outside this band
STOP_BEFORE_END_S = 10       # the labels stop 10 s before the end
LOG_SAMPLE = 20              # decisions with no quote: one in this many is logged (feature parity checks)
Q_HIST_S = 3.0


def _activity(books, up_tok: str, dn_tok: str) -> Dict[str, float]:
    """Market activity as the labels count it: price_change rows of both tokens (2 per frame; the book keeps one
    entry per frame), the age of the last book event, and the prints of both tokens."""
    changes = books.changes_in(up_tok, 0.5)
    age = books.quote_age_s(up_tok)
    up5, dn5 = books.trades_in(up_tok, 5.0), books.trades_in(dn_tok, 5.0)
    up1, dn1 = books.trades_in(up_tok, 1.0), books.trades_in(dn_tok, 1.0)
    flow = (sum(s if side == "BUY" else -s for side, _, s in up5)
            - sum(s if side == "BUY" else -s for side, _, s in dn5))
    return {"n_chg_500": NAN if changes is None else 2.0 * changes,
            "age_book_ms": NAN if age is None else age * 1000.0,
            "n_trades_5s": float(len(up5) + len(dn5)), "pm_flow5": flow,
            "_up_sell_1s": sum(s for side, _, s in up1 if side == "SELL"),
            "_up_buy_1s": sum(s for side, _, s in up1 if side == "BUY"),
            "_dn_sell_1s": sum(s for side, _, s in dn1 if side == "SELL"),
            "_dn_buy_1s": sum(s for side, _, s in dn1 if side == "BUY")}


def _sample_queues(v) -> None:
    """Keep the touch (price, size) of both tokens at every clock turn, for q_chg_1s."""
    from collections import deque
    hist = v.state.setdefault("qhist", {})
    for tok, price, size in (("U", v.up_bid, v.up_bid_size),
                             ("D", None if v.up_ask is None else round(1 - v.up_ask, 4), v.up_ask_size)):
        if price is None or size is None:
            continue
        h = hist.setdefault(tok, deque())
        h.append((v.now, price, size))
        while h and h[0][0] < v.now - Q_HIST_S:
            h.popleft()


def _q_change(state: Dict, tok: str, now: float, price: float, size: float) -> float:
    """Size at our bid now minus the last size seen at the same price 1 s or more ago (NaN when none in the
    samples): the labels read the level's size at t - 1 s."""
    for t, p, q in reversed(state.get("qhist", {}).get(tok, ())):
        if t <= now - 1.0 and abs(p - price) < 1e-9:
            return size - q
    return NAN


def decide(v) -> Tuple[Dict[str, Tuple[float, float]], Dict[str, Dict]]:
    """The quotes of this second and the logged rows (features and score per token)."""
    fm = model()
    books, (up_tok, dn_tok) = v.books, v.tokens
    sec = int(v.now)
    if books is None or v.up_bid is None or v.up_ask is None or v.up_ask <= v.up_bid:
        return {}, {}
    up_mid = (v.up_bid + v.up_ask) / 2
    up = binance_features(v.signals, v.coin, v.start, v.end, v.now - DECISION_DELAY_S, up_mid)
    bq, aq = v.up_bid_size, v.up_ask_size
    if bq is not None and aq is not None and bq + aq > 0:
        up["pm_imb"] = (bq - aq) / (bq + aq)
    act = _activity(books, up_tok, dn_tok)
    up["pm_flow5"] = act.pop("pm_flow5")
    common = {k: act[k] for k in ("n_chg_500", "age_book_ms", "n_trades_5s")}
    out, rows = {}, {}
    for tok, bid, ask, queue in (("U", v.up_bid, v.up_ask, bq),
                                 ("D", round(1 - v.up_ask, 4), round(1 - v.up_bid, 4), aq)):
        if queue is None or queue <= 0 or not BAND[0] - 1e-9 <= bid <= BAND[1] + 1e-9:
            continue
        sold = act["_up_sell_1s"] + act["_dn_buy_1s"] if tok == "U" else act["_dn_sell_1s"] + act["_up_buy_1s"]
        bought = act["_up_buy_1s"] + act["_dn_sell_1s"] if tok == "U" else act["_dn_buy_1s"] + act["_up_sell_1s"]
        book = {"bid": bid, "spread_c": (ask - bid) * 100.0, "queue": queue, "tte_s": float(v.end - sec),
                **common, "sold_1s": sold, "bought_1s": bought,
                "q_chg_1s": _q_change(v.state, tok, v.now, bid, queue)}
        x = row_features(up, tok, book, fm.flip)
        s = fm.score(x)
        rows[tok] = {"score": round(s, 4), "x": {k: (None if x.get(k, NAN) != x.get(k, NAN) else round(x[k], 5))
                                                 for k in fm.features}}
        if s > fm.threshold:
            out[tok] = (bid, SHARES)
    return out, rows


def quote(v) -> Dict[str, Tuple[float, float]]:
    """mlmaker_v1: at each new second, pull last second's bids (one clock turn), then decide once and hold the
    quotes for the rest of the second. Decisions are logged to the order event log ("ml_decision")."""
    st = v.state
    sec = int(v.now)
    _sample_queues(v)
    if v.end - sec <= STOP_BEFORE_END_S:
        return {}
    if st.get("sec") != sec:
        st["sec"], st["quotes"] = sec, None
        if st.pop("posted", False):
            return {}                                   # cancel first: every second's bid joins the back again
    if st["quotes"] is None:
        quotes, rows = decide(v)
        st["quotes"], st["posted"] = quotes, bool(quotes)
        _log(v, sec, quotes, rows)
    return st["quotes"]


def _log(v, sec: int, quotes, rows) -> None:
    if not rows:
        return
    if not quotes and sec % LOG_SAMPLE:
        return
    try:
        from _workers.services.execution.order_event_log import order_event_log
        order_event_log.emit("ml_decision", "paper", model=MODEL_NAME, coin=v.coin, start=v.start, sec=sec,
                             decided_at=round(v.now, 3), quotes={k: q[0] for k, q in quotes.items()},
                             rows=rows, up_bid=v.up_bid, up_ask=v.up_ask)
    except Exception:                                   # logging must never change a quote
        pass
