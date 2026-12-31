"""afterbell (Oct 14, research/other-pathways): a 99c bid on the winner after the market end."""
import asyncio
from datetime import datetime, timedelta, timezone

from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab.signals import Signals
from _workers.services.strategies.lab.tests.test_lab import _book, _chainlink, _setup, _turn
from _workers.services.strategies.lab_strategy import LabStrategy

S, E = 10_000, 10_300


def _settled(end_twap=60010.0, spot_end=60010.0, last=E):
    """Strike 60000.5 at S; spot reports at spot_end after the open (received 1 s later) through `last` - 1."""
    sig = Signals()
    _chainlink(sig, "btc", range(S - 400, last), lambda s: spot_end if s > S else 60000 + (s % 2),
               twap=lambda s: 60000.5)
    _end_report(sig, E, end_twap)
    return sig


def _end_report(sig, end, value):
    """The official TWAP60 report observed at the end, received 1.5 s later."""
    sig.record("btc", {"stream": "chainlink_twap", "window_seconds": 60, "value": value, "timestamp": end * 1000,
                       "received_timestamp": (end + 1.5) * 1000})


def _view(sig, now, up_bid=0.98, up_ask=None, **kw):
    return rules.View(signals=sig, coin="btc", start=S, end=E, now=now, up_bid=up_bid, up_ask=up_ask, **kw)


def test_afterbell_bids_99c_on_the_settled_winner_after_the_end():
    sig = _settled()
    assert rules._afterbell(_view(sig, E + 2)) == {"U": (0.99, 5.05)}
    assert rules._afterbell(_view(sig, E + 2, up_bid=0.98, up_ask=0.99)) == {"U": (0.98, 5.1)}   # never crosses
    assert rules._afterbell(_view(sig, E - 1)) == {}                                           # not over yet
    assert rules._afterbell(_view(sig, E + 2, filled={"U": 5.05, "D": 0.0})) == {"U": (0.99, 0.0)}
    down = _settled(end_twap=59990.0, spot_end=59990.0)
    assert rules._afterbell(_view(down, E + 2, up_bid=None, up_ask=0.02)) == {"D": (0.99, 5.05)}


def test_afterbell_needs_both_reports_to_agree_and_skips_a_near_tie():
    assert rules._afterbell(_view(_settled(end_twap=60000.6, spot_end=60000.6), E + 2)) == {}   # 0.02 bp gap
    assert rules._afterbell(_view(_settled(spot_end=59990.0), E + 2)) == {}     # the spot reports say Down
    assert rules._afterbell(_view(_settled(last=E - 5), E + 2)) == {}           # end reports still missing
    no_end = Signals()            # no official end report yet: our own average alone is not enough
    _chainlink(no_end, "btc", range(S - 400, E), lambda s: 60010.0 if s > S else 60000.0,
               twap=lambda s: 60000.5 if s <= S else float("nan"))
    assert rules.afterbell_winner(_view(no_end, E + 2)) is None


def test_afterbell_rows_expire_after_the_end_and_the_next_window_stays_on_the_grid():
    strat = LabStrategy(None)
    assert strat._after_close_s("btc_lab_afterbell_5m") == rules.AFTERBELL_S
    assert strat._after_close_s("btc_lab_spot10_5m") == 0
    slug, _, minutes, expires, start_ts = strat.define_market_props(None, "btc_lab_afterbell_5m")
    assert start_ts % 300 == 0 and slug == f"btc-updown-5m-{start_ts}"
    assert expires == datetime.fromtimestamp(start_ts + 300 + rules.AFTERBELL_S, timezone.utc)
    nxt = strat.define_market_props(expires, "btc_lab_afterbell_5m")
    assert nxt[4] == start_ts + 300 and nxt[3] == expires + timedelta(seconds=300)
    plain = strat.define_market_props(None, "btc_lab_spot10_5m")
    assert plain[3] == datetime.fromtimestamp(plain[4] + 300, timezone.utc)


def _afterbell_setup(expires_after_end_s):
    strat, books, executor, booked, _, start, end = _setup("btc_lab_afterbell_5m")
    for by_token in strat.monitor_service.active_orders.values():
        for orders in by_token.values():
            for row in orders:
                row["market_slug"] = f"btc-updown-5m-{start}"
                row["expires_at"] = datetime.fromtimestamp(end + expires_after_end_s, timezone.utc)
    return strat, books, executor, booked, start, end


def test_afterbell_orders_ask_for_the_extra_seconds_at_creation(monkeypatch):
    """create_future_order takes expires_at from the market endDate, so the extra seconds are a separate argument."""
    from _workers.services.strategies import crypto_updown_strategy as cu
    calls = []
    monkeypatch.setattr(cu.future_orders_service, "create_future_order", lambda **kw: calls.append(kw))
    strat = LabStrategy(None)
    strat.define_market_tokens = lambda slug: ("UP", "DN")
    strat.generate_strategy_orders({"strat_name": "btc_lab_afterbell_5m", "monitor_interval": 300})
    strat.generate_strategy_orders({"strat_name": "btc_lab_spot10_5m", "monitor_interval": 300})
    assert {c["strat_name"]: c["expires_after_end_s"] for c in calls} == {
        "btc_lab_afterbell_5m": rules.AFTERBELL_S, "btc_lab_spot10_5m": 0}


def test_afterbell_window_stays_on_the_market_clock_when_rows_expire_at_the_end():
    """Rows made before the fix expire at the end: the slug still puts the window on the market's clock, so the
    rule never quotes before the end (on the box it bid in the last 50 s of the market and lost 33% per $)."""
    strat, books, _, _, start, end = _afterbell_setup(0)
    books.apply(_book("UP", 0.97, 0.98))

    async def run():
        await _turn(strat, end - 30)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert (window.start, window.end) == (start, end) and window.begin == end + rules.AFTERBELL_START_S
    assert window.resting == {}


def test_afterbell_window_quotes_after_the_end_fills_and_books():
    strat, books, executor, booked, start, end = _afterbell_setup(rules.AFTERBELL_S)
    sig = strat.signals
    _chainlink(sig, "btc", range(start - 400, end), lambda s: 60010.0 if s > start else 60000 + (s % 2),
               twap=lambda s: 60000.5)
    _end_report(sig, end, 60010.0)

    async def run():
        books.apply(_book("UP", 0.97, 0.98))
        await _turn(strat, end - 30)                    # before the end: the rule waits
        window = strat._windows[("s1", "c")]
        assert (window.start, window.end) == (start, end) and window.resting == {}
        books.apply(_book("UP", 0.985, 1.0))
        await _turn(strat, end + 2)                     # the first 10 s after the end: still waits
        assert window.resting == {}
        await _turn(strat, end + rules.AFTERBELL_START_S + 1)
        assert {t: (p.price, p.shares) for t, p in window.resting.items()} == {"U": (0.99, 5.05)}
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.98, "size": 20})
        await _turn(strat, end + rules.AFTERBELL_START_S + 2)
        assert window.filled("U") == 5.05
        await _turn(strat, end + rules.AFTERBELL_S - 5)
        return window

    window = asyncio.run(run())
    assert window.done and [oid for oid, _ in booked] == ["u1"]
    assert abs(booked[0][1]["fillPrice"] - 0.99) < 1e-9
