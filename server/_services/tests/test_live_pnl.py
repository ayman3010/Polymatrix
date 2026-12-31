"""Live P&L marks: bid walk with the exit fee, the provisional outcome after the window, cost when unknown."""
import json
import os
import sys

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _services import live_pnl_service as lp  # noqa: E402


def test_mark_walks_the_bids_and_charges_the_exit_fee():
    value, fee, marked = lp.mark_position(10, 5.0, [(0.6, 4), (0.5, 100)])
    gross = 4 * 0.6 + 6 * 0.5
    want_fee = 4 * 0.07 * 0.6 * 0.4 + 6 * 0.07 * 0.5 * 0.5
    assert marked and fee == pytest.approx(want_fee)
    assert value == pytest.approx(gross - want_fee)


def test_thin_book_prices_the_rest_at_the_last_bid():
    value, fee, marked = lp.mark_position(10, 5.0, [(0.9, 1), (0.4, 1)])
    assert marked
    assert value + fee == pytest.approx(0.9 + 9 * 0.4)


def test_no_bids_counts_at_cost():
    assert lp.mark_position(10, 5.0, []) == (5.0, 0.0, False)
    assert lp.mark_position(10, 5.0, None) == (5.0, 0.0, False)


def test_provisional_value():
    assert lp.provisional_value(10, "Up", 100.0, 100.0) == 10.0       # a tie goes to Up
    assert lp.provisional_value(10, "down", 100.0, 101.0) == 0.0
    assert lp.provisional_value(10, "down", 100.0, 99.0) == 10.0
    assert lp.provisional_value(10, "up", None, 99.0) is None
    assert lp.provisional_value(10, None, 100.0, 99.0) is None


def test_coin_of():
    assert lp.coin_of("btc-updown-15m-1761400800") == "btc"
    assert lp.coin_of("ethereum-up-or-down-october-25-1pm-et") == "eth"
    assert lp.coin_of("will-it-rain") is None


def _fill(**kw):
    row = {"id": "f1", "strat_id": "s1", "token_id": "T", "market_slug": "btc-updown-15m-1000",
           "outcome": "up", "taking_amount": 10, "making_amount": 5.0, "expires_at": None}
    row.update(kw)
    return row


def _service(tmp_path):
    return lp.LivePnlService(db=None, jump_log=str(tmp_path / "jumps.jsonl"))


def test_open_window_uses_the_book(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None}
    svc._books.apply({"event_type": "book", "asset_id": "T", "bids": [{"price": "0.6", "size": "100"}],
                      "asks": [{"price": "0.62", "size": "100"}]})
    mark = svc.mark_fills([_fill()], now_ms=1_500_000.0)["f1"]
    assert mark["state"] == "book"
    assert mark["value"] == pytest.approx(6.0 - 10 * 0.07 * 0.6 * 0.4)
    assert mark["mid_value"] == pytest.approx(6.1)


def test_no_book_is_unmarked_at_cost(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None}
    mark = svc.mark_fills([_fill()], now_ms=1_500_000.0)["f1"]
    assert mark["state"] == "unmarked" and mark["value"] == 5.0


def test_after_the_end_uses_chainlink(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None}
    for ts, price in ((1_000_000, 100.0), (1_999_000, 99.0), (2_000_000, 101.0)):
        svc._apply_chainlink(json.dumps({"topic": "crypto_prices_chainlink", "type": "update",
                                         "payload": {"symbol": "btc/usd", "timestamp": ts, "value": price}}))
    marks = svc.mark_fills([_fill(), _fill(id="f2", outcome="down")], now_ms=2_010_000.0)
    assert marks["f1"]["state"] == "pending" and marks["f1"]["value"] == 10.0
    assert marks["f2"]["state"] == "pending" and marks["f2"]["value"] == 0.0


def test_after_the_end_without_a_start_tick_uses_the_market_start_price(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": 102.0}
    svc._apply_chainlink(json.dumps({"topic": "crypto_prices_chainlink", "payload": {
        "symbol": "btc/usd", "data": [{"timestamp": 1_990_000, "value": 100.0},
                                      {"timestamp": 2_000_500, "value": 101.0}]}}))
    mark = svc.mark_fills([_fill()], now_ms=2_010_000.0)["f1"]
    assert mark["state"] == "pending" and mark["value"] == 0.0      # 101 < 102: Up lost


def test_after_the_end_without_chainlink_is_unmarked(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": 100.0}
    mark = svc.mark_fills([_fill()], now_ms=2_010_000.0)["f1"]
    assert mark["state"] == "unmarked" and mark["value"] == 5.0


def test_settled_fill_logs_the_jump(tmp_path):
    class Db:
        def __init__(self):
            self.open = [_fill()]

        def execute_query(self, query, params=None, fetch_all=False, fetch_one=False):
            if "ANY(%s)" in query:
                return [{"id": "f1", "pnl": 5.0, "market_slug": "btc-updown-15m-1000"}]
            return self.open

    db = Db()
    svc = lp.LivePnlService(db=db, jump_log=str(tmp_path / "jumps.jsonl"))
    svc._load_event = lambda slug: None
    svc._events["btc-updown-15m-1000"] = {"end_ms": 9e15, "start_ms": 1.0, "open": None}
    svc._books.apply({"event_type": "book", "asset_id": "T", "bids": [{"price": "0.8", "size": "100"}], "asks": []})
    svc._refresh()
    assert svc._wanted == {"T"}
    db.open = []
    svc._refresh()
    line = json.loads((tmp_path / "jumps.jsonl").read_text().strip())
    open_pnl = 8.0 - 10 * 0.07 * 0.8 * 0.2 - 5.0
    assert line["fill_id"] == "f1" and line["last_state"] == "book"
    assert line["settle_jump"] == pytest.approx(5.0 - open_pnl, abs=1e-6)
    assert svc._wanted == set() and "T" not in svc._books.books


def test_quote_value_takes_a_missing_ask_at_1_and_a_missing_bid_at_0():
    assert lp.quote_value(10, 0.999, None) == pytest.approx(9.995)     # the winner near the end
    assert lp.quote_value(10, None, 0.001) == pytest.approx(0.005)     # the loser near the end
    assert lp.quote_value(10, 0.4, 0.6) == pytest.approx(5.0)
    assert lp.quote_value(10, None, None) is None


def test_resolution_prices():
    market = {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": '["1", "0"]'}
    assert lp.resolution_prices(market) == {"up": 1.0, "down": 0.0}
    assert lp.resolution_prices({**market, "closed": False}) is None
    assert lp.resolution_prices({**market, "closed": False, "umaResolutionStatus": "resolved"}) == {"up": 1.0, "down": 0.0}
    assert lp.resolution_prices({**market, "outcomePrices": '["0.9995", "0.0005"]'}) is None


def _book(svc, token, bids, asks):
    svc._books.apply({"event_type": "book", "asset_id": token,
                      "bids": [{"price": str(p), "size": str(s)} for p, s in bids],
                      "asks": [{"price": str(p), "size": str(s)} for p, s in asks]})


def test_loser_with_asks_and_no_bids_is_worth_zero_before_the_end(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None}
    _book(svc, "T", [], [(0.001, 20000)])
    mark = svc.mark_fills([_fill()], now_ms=1_990_000.0)["f1"]
    assert mark["state"] == "book" and mark["value"] == 0.0
    _book(svc, "T", [], [])
    assert svc.mark_fills([_fill()], now_ms=1_990_000.0)["f1"]["state"] == "unmarked"


def test_after_the_end_the_book_beats_chainlink(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None}
    for ts, price in ((1_000_000, 100.0), (2_000_000, 99.0)):     # Chainlink says Down: the RTDS tick can be wrong
        svc._apply_chainlink(json.dumps({"topic": "crypto_prices_chainlink",
                                         "payload": {"symbol": "btc/usd", "timestamp": ts, "value": price}}))
    _book(svc, "T", [(0.999, 50000)], [])                          # the market says Up
    mark = svc.mark_fills([_fill()], now_ms=2_030_000.0)["f1"]
    assert mark["state"] == "book" and mark["value"] == pytest.approx(9.995)


def test_after_the_end_the_resolution_beats_the_book(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None,
                                          "resolved": {"up": 0.0, "down": 1.0}}
    _book(svc, "T", [(0.999, 50000)], [])
    marks = svc.mark_fills([_fill(), _fill(id="f2", outcome="Down")], now_ms=2_100_000.0)
    assert marks["f1"]["state"] == "resolved" and marks["f1"]["value"] == 0.0
    assert marks["f2"]["state"] == "resolved" and marks["f2"]["value"] == 10.0


def test_market_resolved_message_marks_the_winner(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None}
    svc._apply_market(json.dumps({"event_type": "market_resolved", "assets_ids": ["T", "U"],
                                  "winning_asset_id": "U", "winning_outcome": "Down"}), {"T", "U"})
    marks = svc.mark_fills([_fill(), _fill(id="f2", token_id="U", outcome="down")], now_ms=2_150_000.0)
    assert marks["f1"]["state"] == "resolved" and marks["f1"]["value"] == 0.0
    assert marks["f2"]["state"] == "resolved" and marks["f2"]["value"] == 10.0


def test_an_empty_book_after_the_end_keeps_the_last_quote(tmp_path):
    svc = _service(tmp_path)
    svc._events["btc-updown-15m-1000"] = {"end_ms": 2_000_000.0, "start_ms": 1_000_000.0, "open": None}
    _book(svc, "T", [(0.999, 50000)], [])
    assert svc.mark_fills([_fill()], now_ms=2_030_000.0)["f1"]["value"] == pytest.approx(9.995)
    _book(svc, "T", [], [])                                     # a new subscription sends the closed book empty
    mark = svc.mark_fills([_fill()], now_ms=2_150_000.0)["f1"]
    assert mark["state"] == "book" and mark["value"] == pytest.approx(9.995)
