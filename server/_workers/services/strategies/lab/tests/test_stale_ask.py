import json
import os
import sys

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab import stale_ask  # noqa: E402
from _workers.services.strategies.lab.stale_ask import (  # noqa: E402
    DelayRecord, FairMoveDetector, StaleAskLog, feed_of, limit_price, walk_levels,
)


def test_detector_needs_a_value_one_second_old():
    d = FairMoveDetector()
    assert d.update(100.0, 0.50) is None            # nothing to compare with yet
    assert d.update(100.5, 0.70) is None            # the oldest value is only 0.5 s old
    assert d.update(101.0, 0.56) == "U"             # +6c against the value at 100.0
    assert d.base == 0.50


def test_detector_threshold_and_direction():
    d = FairMoveDetector()
    d.update(10.0, 0.60)
    assert d.update(11.0, 0.64) is None             # 4c: no event
    d = FairMoveDetector()
    d.update(10.0, 0.60)
    assert d.update(11.0, 0.55) == "D"              # exactly 5c down
    d = FairMoveDetector()
    d.update(10.0, 0.60)
    assert d.update(11.2, 0.70) == "U"              # compares with the latest value at or before t - 1 s


def test_detector_dead_time_is_per_side():
    d = FairMoveDetector()
    d.update(0.0, 0.50)
    assert d.update(1.0, 0.60) == "U"
    assert d.update(2.0, 0.70) is None              # 1 s after the last Up event
    assert d.update(3.0, 0.60) == "D"               # the Down side has its own dead time
    assert d.update(3.5, 0.74) is None              # +4c against 0.70 at 2.0
    assert d.update(4.5, 0.85) == "U"               # +11c, 3.5 s after the first Up event


def test_detector_drops_old_history():
    d = FairMoveDetector()
    for k in range(100):
        d.update(k * 0.1, 0.5)
    assert len(d._history) <= int(stale_ask.HISTORY_KEEP_S / 0.1) + 2


def test_limit_is_fair_minus_margin_on_the_tick():
    assert limit_price(0.80) == 0.77
    assert limit_price(0.807) == 0.77
    assert limit_price(0.03) == 0.0


def test_walk_takes_levels_up_to_the_limit_and_the_clip():
    levels = [(0.60, 3.0), (0.62, 100.0), (0.70, 100.0)]
    fill = walk_levels(levels, limit=0.65, clip_usdc=5.0)
    assert fill.levels[0] == (0.60, 3.0)
    assert abs(fill.spent - 5.0) < 1e-9                        # 1.80 at 60c, then 3.20 at 62c
    assert abs(fill.shares - (3.0 + 3.2 / 0.62)) < 1e-9
    expected_fee = 3.0 * 0.07 * 0.6 * 0.4 + (3.2 / 0.62) * 0.07 * 0.62 * 0.38
    assert abs(fill.fee - expected_fee) < 1e-9
    assert 0.60 < fill.avg_price < 0.62


def test_walk_stops_at_the_limit_and_handles_no_book():
    fill = walk_levels([(0.60, 2.0), (0.66, 100.0)], limit=0.65, clip_usdc=50.0)
    assert fill.shares == 2.0 and fill.levels == [(0.60, 2.0)]
    assert walk_levels([(0.70, 10.0)], limit=0.65, clip_usdc=5.0).shares == 0.0
    assert walk_levels(None, limit=0.65, clip_usdc=5.0).avg_price is None


def _record(**kw):
    base = dict(market_slug="btc-updown-5m-1", side="U", row_id="r1", feed="direct",
                binance_event_ms=1_000_000.0, receive_ms=1_000_107.0, decision_ms=1_000_108.0,
                send_ms=1_000_109.0, planned_fill_ms=1_000_271.0, fair=0.80, fair_before=0.74, limit=0.77,
                ask_at_decision=0.70, book_at_decision=[(0.70, 50.0)], seconds_left=120.0)
    base.update(kw)
    return DelayRecord(**base)


def test_delay_record_computes_l_and_feed_age():
    r = _record()
    assert r.l_ms == 109.0 and r.feed_age_ms == 107.0
    r.record_fill(1_000_272.0, [(0.71, 4.0), (0.75, 100.0)], walk_levels([(0.71, 4.0), (0.75, 100.0)], 0.77, 5.0))
    assert r.fill_ms == 1_000_272.0 and r.sim_shares > 0 and 0.71 <= r.sim_avg_price <= 0.75
    assert r.book_at_fill[0] == (0.71, 4.0)
    no_time = _record(binance_event_ms=None)
    assert no_time.l_ms is None and no_time.feed_age_ms is None


def test_log_writes_one_json_line_per_record(tmp_path):
    path = tmp_path / "stale.jsonl"
    log = StaleAskLog(str(path))
    log.write(_record(status="sent"))
    log.write(_record(side="D", status="no_stale_ask"))
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert [x["side"] for x in lines] == ["U", "D"]
    assert lines[0]["l_ms"] == 109.0 and lines[0]["status"] == "sent"
    assert lines[0]["book_at_decision"] == [[0.70, 50.0]]


def test_log_path_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv(stale_ask.LOG_PATH_ENV, str(tmp_path / "x.jsonl"))
    assert StaleAskLog().path == str(tmp_path / "x.jsonl")


def test_feed_of_tells_direct_from_relay():
    direct = {"raw": {"e": "aggTrade", "T": 1, "p": "1"}}
    relay = {"raw": {"topic": "crypto_prices", "payload": {"timestamp": 1}}}
    assert feed_of(direct) == "direct" and feed_of(relay) == "relay" and feed_of({}) == "relay"


def test_sizing_rule_and_kelly_stake():
    from _workers.services.strategies.lab import stale_ask as sa
    assert sa.sizing_for(None) == "usd" and sa.sizing_for({"sizing": 2}) == "kelly"
    assert sa.sizing_for({"sizing": 3}) == "half_kelly" and sa.sizing_for({"sizing": 1}) == "shares"
    assert sa.sizing_for({"sizing": 9}) == "usd" and sa.sizing_for({"sizing": True}) == "usd"
    # The owner's example: fair 58c, ask 50c, fee 1.75c -> c = 0.5175, f = (0.58 - 0.5175) / 0.4825 = 0.1295.
    f = sa.kelly_fraction(0.58, 0.50)
    b = (1 - 0.5175) / 0.5175
    assert abs(f - (0.58 * b - 0.42) / b) < 1e-12 and round(f, 4) == 0.1295
    assert sa.stake_for("kelly", 10.0, None, 0.58, 0.50, 0.55) == (1.2953, 0.1295)
    assert sa.stake_for("half_kelly", 10.0, None, 0.58, 0.50, 0.55) == (0.6477, 0.1295)
    assert sa.stake_for("kelly", 10.0, None, 0.99, 0.10, 0.96)[0] == 9.8881       # f < 1: under the budget
    assert sa.stake_for("kelly", 10.0, None, 0.50, 0.57, 0.47)[0] == 0.0          # no edge: no stake
    assert sa.stake_for("shares", 10.0, {"shares": 12}, 0.6, 0.5, 0.55) == (6.6, None)   # at the limit
    assert sa.stake_for("shares", 10.0, {"shares": 5000}, 0.6, 0.5, 0.55) == (1000.0, None)     # capped
    assert sa.stake_for("usd", 10.0, None, 0.6, 0.5, 0.55) == (10.0, None)
    assert sa.stake_for("kelly", 10.0, None, 0.6, None, 0.55) == (10.0, None)
    # The venue minimum: 1 USDC and 5 shares at the limit (the FAK is sized at its cap).
    assert sa.below_minimum(0.99, 0.1) and sa.below_minimum(3.0, 0.63) and not sa.below_minimum(3.15, 0.63)


def test_the_exchange_hold_paper_draws_is_a_measured_one_and_fixed_by_the_decision():
    holds = {stale_ask.hold_ms("btc-updown-5m-1", "U", 1792884313556.0 + k) for k in range(200)}
    assert holds <= set(stale_ask.HOLD_SAMPLES_MS) and len(holds) > 1
    assert stale_ask.hold_ms("m", "U", 1.0) == stale_ask.hold_ms("m", "U", 1.0)
    assert min(stale_ask.HOLD_SAMPLES_MS) >= 150                      # never under the published taker delay


def test_paper_draws_only_from_the_slower_half_of_the_live_holds():
    assert stale_ask.HOLD_FLOOR_QUANTILE == 0.5
    median = sorted(stale_ask.HOLD_SAMPLES_MS)[len(stale_ask.HOLD_SAMPLES_MS) // 2]
    holds = {stale_ask.hold_ms("btc-updown-5m-1", "U", 1792884313556.0 + k) for k in range(500)}
    assert min(holds) >= median and len(holds) > 50
    for bucket, events in enumerate((0, 200, 300, 900)):
        samples = stale_ask.HOLD_BUCKETS_MS[bucket]
        drawn = {stale_ask.hold_ms("btc-updown-5m-1", "U", 1792884313556.0 + k, events) for k in range(300)}
        assert drawn <= set(samples) and min(drawn) >= samples[len(samples) // 2]


def test_a_4h_market_has_no_taker_delay_so_paper_draws_no_hold():
    assert not stale_ask.has_taker_delay("btc-updown-4h-1792929600")
    assert {stale_ask.hold_ms("eth-updown-4h-1792929600", "U", 1792884313556.0 + k) for k in range(50)} == {0}
    for slug in ("btc-updown-5m-1792938900", "btc-updown-15m-1792938600", "bitcoin-up-or-down-october-25-2026-10am-et"):
        assert stale_ask.has_taker_delay(slug) and stale_ask.hold_ms(slug, "U", 1.0) in stale_ask.HOLD_SAMPLES_MS


def test_buys_per_side_and_the_gap_between_them_are_settings():
    assert stale_ask.buys_for(None) == 1 and stale_ask.buys_for({"buys": 0}) == 1 and stale_ask.buys_for({"buys": 5}) == 5
    assert stale_ask.buys_for({"buys": 2.5}) == 1 and stale_ask.buys_for({"buys": True}) == 1
    assert stale_ask.buy_gap_for(None) == 60.0 and stale_ask.buy_gap_for({"buy_gap_s": 0}) == 0.0
