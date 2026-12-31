"""deploy/box/maker_probe_report.py on a synthetic order event log and recorder: live fills from `matched` changes,
markouts with the rebate, the cancel trip, the print that filled a live bid, and the stop checks."""
import gzip
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("maker_probe_report", ROOT / "deploy/box/maker_probe_report.py")
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)

T0 = 1_793_000_000_000_000            # µs
UP, DN = "111", "222"


def _write_events(directory, rows):
    directory.mkdir()
    with open(directory / "2026-10-29.jsonl", "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _live_rows():
    base = {"strat_id": "L", "market_slug": "btc-updown-5m-1", "liquidity": "maker", "mode": "live"}
    return [
        {**base, "ts_us": T0, "event": "send", "order_id": "u1", "token_id": UP, "price": 0.47, "queue_ahead": 100.0},
        {**base, "ts_us": T0 + 30_000, "event": "ack", "order_id": "u1", "token_id": UP, "key": "K1", "price": 0.47,
         "post_ms": 30.0, "success": True},
        {**base, "ts_us": T0 + 2_000_000, "event": "matched", "order_id": "u1", "token_id": UP, "key": "K1",
         "filled": 5.0, "price": 0.47},
        {**base, "ts_us": T0 + 3_000_000, "event": "markout", "key": "K1", "horizon_s": 1, "markout_c": -1.0},
        {**base, "ts_us": T0 + 62_000_000, "event": "markout", "key": "K1", "horizon_s": 60, "markout_c": 2.0},
        {**base, "ts_us": T0 + 4_000_000, "event": "cancel", "order_id": "d1", "token_id": DN, "key": "K2",
         "status": "canceled", "cancel_ms": 41.0},
    ]


def _paper_rows():
    base = {"strat_id": "P", "market_slug": "btc-updown-5m-1", "liquidity": "maker", "mode": "paper"}
    return [
        {**base, "ts_us": T0 + 10, "event": "place", "order_id": "pu1", "token_id": UP, "key": "paper-1", "price": 0.47,
         "queue_ahead": 100.0},
        # The paper resting book logs fills without the bot's id (only the key), as on the box.
        {"ts_us": T0 + 500_000, "event": "fill", "mode": "paper", "order_id": "pu1", "key": "paper-1", "shares": 5.0,
         "through": False},
        {"ts_us": T0 + 600_000, "event": "fill", "mode": "paper", "order_id": "x", "key": "paper-other", "shares": 5.0},
        {**base, "ts_us": T0 + 20, "event": "place", "order_id": "pd1", "token_id": DN, "key": "paper-2", "price": 0.51},
        {**base, "ts_us": T0 + 700_000, "event": "fill", "key": "paper-2", "shares": 5.0, "through": True},
    ]


def test_live_and_paper_summaries_and_the_twin_check(tmp_path):
    _write_events(tmp_path / "ev", _live_rows() + _paper_rows())
    rows = report.read_events(tmp_path / "ev", None, {"L", "P"})
    live, paper = report.summarize(rows, "L"), report.summarize(rows, "P")
    assert live["bids"] == 1 and live["fills"] == 1 and live["shares"] == 5.0
    assert live["queue_ahead_at_join"]["median"] == 100.0
    assert abs(live["markouts"]["60s"]["mean_c_with_rebate"] - (2.0 + report.rebate_c(0.47))) < 1e-9
    assert live["cancel"]["median_ms"] == 41.0 and live["cancel"]["status"] == {"canceled": 1}
    assert paper["fills"] == 2 and live["sides_over_5_shares"] == 0
    agree = report.disagreement(live, paper)
    assert agree == {"pairs": 2, "differ": 1, "share": 0.5}      # paper filled Down, live did not
    assert report.stops(live, agree) == []                        # under 50 pairs: no twin stop yet


def test_a_live_fill_is_matched_to_the_print_that_reached_it(tmp_path):
    day = "2026-10-29"
    (tmp_path / day).mkdir()
    meta = {"r": T0, "d": {"event": "market", "slug": "btc-updown-5m-1", "tokens": [UP, DN]}}
    ms = T0 // 1000

    def frame(dt_ms, asset, side, price, size):
        return {"r": (ms + dt_ms) * 1000, "d": json.dumps({"event_type": "last_trade_price", "asset_id": asset,
                                                           "side": side, "price": str(price), "size": str(size),
                                                           "timestamp": str(ms + dt_ms)})}
    frames = [frame(100, UP, "SELL", 0.47, 60),        # queue 100 -> 40
              frame(150, UP, "SELL", 0.48, 500),       # above our price: not ours
              frame(400, DN, "BUY", 0.53, 30),         # a Down buy at 0.53 trades against Up bids at 0.47: 40 -> 10
              frame(900, UP, "SELL", 0.47, 20)]        # 10 ahead + our 5: the queue reaches us here
    with gzip.open(tmp_path / day / "meta_events_20261029T00_x.jsonl.gz", "wt") as fh:
        fh.write(json.dumps(meta) + "\n")
    with gzip.open(tmp_path / day / "clob_btc_5m_20261029T00_x.jsonl.gz", "wt") as fh:
        for f in frames:
            fh.write(json.dumps(f) + "\n")
    prints, pair = report.read_prints(tmp_path, [day], {UP})
    assert pair[UP] == DN and len(prints[UP]) == 3 and len(prints[DN]) == 1
    fill = {"token_id": UP, "price": 0.47, "ts_us": T0, "fill_us": T0 + 2_000_000, "shares": 5.0, "queue_ahead": 100.0}
    m = report.match_live_fill(fill, prints, pair)
    assert m["matched"] and not m["through"] and m["exchange_ms"] == ms + 900
    assert m["traded_at_price_before"] == 90.0 and m["detect_lag_ms"] == 1100


def test_stop_checks_fire_on_their_lines():
    live = {"sides_over_5_shares": 1, "markouts": {"60s": {"n": 200, "mean_c_with_rebate": -2.5}}}
    lines = report.stops(live, {"pairs": 60, "share": 0.3})
    assert len(lines) == 3 and all(line.startswith("STOP") for line in lines)


def test_a_lower_matched_read_is_stale_and_never_counts_a_fill_twice(tmp_path):
    rows = _live_rows()
    k1 = {k: v for k, v in rows[2].items() if k not in ("ts_us", "filled")}
    rows += [{**k1, "ts_us": T0 + 2_100_000, "filled": 0.0}, {**k1, "ts_us": T0 + 2_200_000, "filled": 5.0}]
    _write_events(tmp_path / "ev", rows)
    live = report.summarize(report.read_events(tmp_path / "ev", None, {"L"}), "L")
    assert live["fills"] == 1 and live["shares"] == 5.0
