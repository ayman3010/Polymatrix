"""Model replay: one BTC 5m market's exact quotes with the ten-second taker classifiers' outputs.

Reads the out-of-sample predictions written by
``research/ten-second-taker-classifiers`` (walk-forward predictions for
Sep 1-27, frozen-model predictions for the final week Sep 28 - Oct 4) and the raw PMData
L2 book. Quotes are every best bid/ask change on local receipt time, the clock the
labels and features use.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import duckdb
import numpy as np
import pandas as pd

from _clients.pmdata_service import (
    PRE_MARKET_SECONDS,
    POST_MARKET_SECONDS,
    local_market_parquet,
    parse_crypto_minute_slug,
    pmdata_service,
)

RESEARCH_DATA = Path(__file__).resolve().parents[1] / "backtesting/data/research/ten-second-taker-classifiers"
RESEARCH_CODE = Path(__file__).resolve().parents[2] / "research/ten-second-taker-classifiers"
# The scorer needs LightGBM; it runs in the research environment, not the server's.
SCORER_PYTHON = Path(__file__).resolve().parents[2] / ".venv/bin/python"
PMDATA_BTC_5M = Path(__file__).resolve().parents[1] / "backtesting/data/pmdata/polymarket/l2/btc/5m"
SPLITS = {
    "walk": {"label": "Walk-forward (Sep 1-27)", "source": "walk-forward model of that day"},
    "final": {"label": "Final week (Sep 28 - Oct 4)", "source": "frozen model, scored once"},
    "any": {"label": "Any market", "source": "frozen models, scored on request"},
}
ROLE_NOTE = {
    "training": "In the training days: the frozen models saw this market, so scores are in-sample.",
    "final_test": "In the final test week: out-of-sample.",
    "unseen": "After all model data: out-of-sample.",
}
GROUP = "early"  # first-four-minute classifiers: 300 to 61 s before expiry
HORIZON_MS = 10_000


def _work_root() -> Path:
    return Path(os.environ.get("TSTC_WORK") or RESEARCH_DATA)


def _market_title(start_s: int) -> str:
    start = datetime.fromtimestamp(start_s, timezone.utc)
    end = datetime.fromtimestamp(start_s + 300, timezone.utc)
    return f"Bitcoin Up or Down - {start:%b %-d}, {start:%H:%M}-{end:%H:%M} UTC"


class ModelReplayService:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._preds: Dict[str, pd.DataFrame] = {}

    def _predictions(self, split: str) -> pd.DataFrame:
        if split not in SPLITS:
            raise ValueError(f"Unknown split '{split}'")
        with self._lock:
            if split in self._preds:
                return self._preds[split]
        runs = _work_root() / "runs"
        cols = ["market", "day", "tau", "grid_us", "y", "p_gbm"]
        sides = {}
        for side in ("up", "down"):
            if split == "walk":
                files = sorted((runs / f"{side}_{GROUP}").glob("oof_*.parquet"))
                if not files:
                    raise LookupError("Walk-forward predictions are not on this machine")
                frame = pd.concat([pd.read_parquet(f, columns=cols) for f in files], ignore_index=True)
            else:
                path = runs / "frozen" / "final_predictions" / f"{side}_{GROUP}.parquet"
                if not path.is_file():
                    raise LookupError("Final-week predictions are not on this machine")
                frame = pd.read_parquet(path, columns=cols)
            sides[side] = frame.rename(columns={"y": f"y_{side}", "p_gbm": f"p_{side}"})
        merged = sides["up"].merge(sides["down"], on=["market", "day", "tau", "grid_us"], how="outer")
        merged = merged.sort_values(["market", "grid_us"]).reset_index(drop=True)
        with self._lock:
            self._preds[split] = merged
        return merged

    def _drive_check(self) -> None:
        if not PMDATA_BTC_5M.resolve().exists():
            raise LookupError("The PMData drive (SanDisk) is not mounted. Reconnect it and reload.")

    def _any_markets(self) -> Dict[str, Any]:
        self._drive_check()
        days = []
        for day_dir in sorted(p for p in PMDATA_BTC_5M.iterdir() if p.is_dir() and not p.name.startswith(".")):
            slugs = sorted(f.stem for f in day_dir.glob("btc-updown-5m-*.parquet"))
            if not slugs:
                continue
            days.append({"day": day_dir.name, "markets": [{
                "slug": slug,
                "label": f"{datetime.fromtimestamp(int(slug.rsplit('-', 1)[1]), timezone.utc):%H:%M} UTC",
                "rows": None, "upRate": None, "downRate": None,
            } for slug in slugs]})
        return {"split": "any", "splits": [{"key": k, **v} for k, v in SPLITS.items()], "days": days}

    def _score(self, slug: str) -> Dict[str, Any]:
        python = os.environ.get("TSTC_PYTHON") or str(SCORER_PYTHON)
        env = {**os.environ, "TSTC_WORK": str(_work_root())}
        try:
            done = subprocess.run([python, "score_market.py", slug, "--json"], cwd=RESEARCH_CODE, env=env,
                                  capture_output=True, text=True, timeout=300)
        except FileNotFoundError:
            raise LookupError(f"Scoring Python not found at {python}; set TSTC_PYTHON")
        if done.returncode != 0:
            last = (done.stderr.strip().splitlines() or ["unknown error"])[-1]
            raise LookupError(f"Scoring failed: {last}")
        out = json.loads(done.stdout.strip().splitlines()[-1])
        out["rows"] = pd.DataFrame(out["rows"])
        return out

    def markets(self, split: str) -> Dict[str, Any]:
        if split == "any":
            return self._any_markets()
        preds = self._predictions(split)
        per = preds.groupby(["day", "market"]).agg(rows=("tau", "size"),
                                                   up_rate=("y_up", "mean"), down_rate=("y_down", "mean"))
        days: Dict[str, List[Dict[str, Any]]] = {}
        for (day, market), row in per.iterrows():
            start_s = int(market.rsplit("-", 1)[1])
            days.setdefault(day, []).append({
                "slug": market,
                "label": f"{datetime.fromtimestamp(start_s, timezone.utc):%H:%M} UTC",
                "rows": int(row.rows),
                "upRate": None if pd.isna(row.up_rate) else round(float(row.up_rate), 3),
                "downRate": None if pd.isna(row.down_rate) else round(float(row.down_rate), 3),
            })
        return {
            "split": split,
            "splits": [{"key": k, **v} for k, v in SPLITS.items()],
            "days": [{"day": d, "markets": sorted(m, key=lambda x: x["slug"])} for d, m in sorted(days.items())],
        }

    def _quotes(self, slug: str, start_us: int, end_us: int) -> List[Dict[str, Any]]:
        path = local_market_parquet(slug)
        if path is None:
            root = Path(__file__).resolve().parents[1] / "backtesting/data/pmdata"
            if not root.resolve().exists():
                raise LookupError("The PMData drive (SanDisk) is not mounted. Reconnect it and reload.")
            raise LookupError("No local PMData L2 for this market")
        lo = datetime.fromtimestamp(start_us / 1e6 - PRE_MARKET_SECONDS, timezone.utc).replace(tzinfo=None)
        hi = datetime.fromtimestamp(end_us / 1e6 + POST_MARKET_SECONDS, timezone.utc).replace(tzinfo=None)
        with duckdb.connect() as con:
            df = con.execute(
                "SELECT local_timestamp, event_type, best_bid, best_ask, bid_prices, ask_prices "
                "FROM read_parquet(?) WHERE event_type IN ('book', 'price_change') "
                "AND local_timestamp >= ? AND local_timestamp < ?",
                [str(path), lo, hi],
            ).fetchdf()
        if df.empty:
            return []
        book = (df["event_type"] == "book").to_numpy()
        bid = df["best_bid"].to_numpy(float).copy()
        ask = df["best_ask"].to_numpy(float).copy()
        if book.any():
            bid[book] = [max(a) if a is not None and len(a) else np.nan for a in df.loc[book, "bid_prices"]]
            ask[book] = [min(a) if a is not None and len(a) else np.nan for a in df.loc[book, "ask_prices"]]
        ts = pd.to_datetime(df["local_timestamp"]).to_numpy("datetime64[us]").astype(np.int64)  # microseconds
        order = np.argsort(ts, kind="stable")
        ts, bid, ask = ts[order], bid[order], ask[order]
        last = np.r_[ts[1:] != ts[:-1], True]
        out = []
        prev = None
        for t, b, a in zip(ts[last], bid[last], ask[last]):
            b = None if not np.isfinite(b) or b <= 0 else round(float(b), 4)
            a = None if not np.isfinite(a) or a >= 1 else round(float(a), 4)
            if (b, a) == prev:
                continue
            prev = (b, a)
            out.append({"t": round(int(t) / 1000, 3), "bestBid": b, "bestAsk": a})  # milliseconds
        return out

    def market(self, split: str, slug: str) -> Dict[str, Any]:
        parsed = parse_crypto_minute_slug(slug)
        if parsed["symbol"] != "btc" or parsed["minutes"] != 5:
            raise ValueError("The classifiers cover BTC 5-minute markets only")
        role, feature_source = None, None
        if split == "any":
            self._drive_check()
            scored = self._score(parsed["slug"])
            role, feature_source = scored["role"], scored["feature_source"]
            rows = scored["rows"]
            rows = rows[rows["valid"].astype(bool)].copy()
        else:
            preds = self._predictions(split)
            rows = preds[preds["market"] == parsed["slug"]].copy()
            rows["group"] = GROUP
        if rows.empty:
            raise LookupError("No model predictions for this market in this split")
        market = {"slug": parsed["slug"], "start_us": parsed["start_us"], "end_us": parsed["end_us"]}
        start_ms, end_ms = parsed["start_us"] // 1000, parsed["end_us"] // 1000
        quotes = self._quotes(parsed["slug"], parsed["start_us"], parsed["end_us"])
        if not quotes:
            raise LookupError("No historical quotes for this market")
        try:
            tape = pmdata_service.tape_for_market(market)
        except Exception:
            tape = []
        try:
            twap = pmdata_service.twap60_for_market(market)
        except Exception:
            twap = []
        try:
            spot = pmdata_service.spot_for_market(market)
        except Exception:
            spot = []
        try:
            binance = pmdata_service.binance_spot_for_market(market)
        except Exception:
            binance = []
        try:
            coinbase = pmdata_service.coinbase_spot_for_market(market)
        except Exception:
            coinbase = []
        try:
            open_price, close_price = pmdata_service.settlement_prices_for_market(market)
        except Exception:
            open_price, close_price = None, None

        def num(v, d=4):
            return None if v is None or pd.isna(v) else round(float(v), d)

        predictions = [{
            "t": int(r.grid_us) // 1000, "tau": int(r.tau),
            "pUp": num(r.p_up), "pDown": num(r.p_down),
            "yUp": None if pd.isna(r.y_up) else int(r.y_up),
            "yDown": None if pd.isna(r.y_down) else int(r.y_down),
            "group": r.group,
        } for r in rows.itertuples(index=False)]
        return {
            "market": {
                "slug": parsed["slug"],
                "title": _market_title(parsed["start_s"]),
                "startMs": start_ms,
                "endMs": end_ms,
                "chartStartMs": start_ms - PRE_MARKET_SECONDS * 1000,
                "chartEndMs": end_ms + POST_MARKET_SECONDS * 1000,
                "openPrice": open_price,
                "closePrice": close_price,
            },
            "split": split,
            "modelSource": SPLITS[split]["source"],
            "role": role,
            "roleNote": ROLE_NOTE.get(role) if role else None,
            "featureSource": feature_source,
            "horizonMs": HORIZON_MS,
            "quotes": quotes,
            "trades": tape,
            "twap": twap,
            "spot": spot,
            "binance": binance,
            "coinbase": coinbase,
            "predictions": predictions,
            "clock": "local receipt time",
        }


model_replay_service = ModelReplayService()
