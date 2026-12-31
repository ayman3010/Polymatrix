import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.monitoring.order_controller import OrderController  # noqa: E402
from _workers.services.strategies.lab import rules  # noqa: E402
from _workers.services.strategies.lab.signals import Signals  # noqa: E402
from _workers.services.strategies.lab_strategy import LabStrategy  # noqa: E402
from _workers.services.streams.order_book_state import OrderBookState  # noqa: E402


def _book(asset, bid, ask, bid_size=100.0, ask_size=100.0):
    return {"event_type": "book", "asset_id": asset, "bids": [{"price": str(bid), "size": str(bid_size)}],
            "asks": [{"price": str(ask), "size": str(ask_size)}]}


def _chainlink(signals, coin, seconds, price, twap=None):
    """Spot reports for every second in `seconds` (received 1 s later) and optional TWAP60 reports."""
    for s in seconds:
        p = price(s) if callable(price) else price
        signals.record(coin, {"stream": "chainlink_spot", "value": p, "timestamp": s * 1000,
                              "received_timestamp": (s + 1) * 1000})
        if twap is not None:
            signals.record(coin, {"stream": "chainlink_twap", "window_seconds": 60, "value": twap(s),
                                  "timestamp": s * 1000, "received_timestamp": (s + 1) * 1000})


def test_names_route_to_the_lab():
    assert OrderController.registry_key_for_strategy_name("btc_lab_fairvalue_5m") == OrderController.LAB_KEY
    assert rules.rule_name("btc_lab_fairvalue_5m", "_lab_") == "fairvalue"
    assert LabStrategy.extract_coin_type(LabStrategy(None), "eth_lab_lastsec_15m") == "eth"
    assert LabStrategy._extract_market_type("eth_lab_lastsec_15m") == "15m"
    for name in list(rules.TAKER_RULES) + list(rules.MAKER_RULES):
        assert rules.rule_name(f"btc_lab_{name}_5m", "_lab_") == name


def test_fair_value_follows_the_twap_rule():
    S, E = 10_000, 10_300
    flat = Signals()
    _chainlink(flat, "btc", range(S - 400, S + 200), lambda s: 60000 + (s % 2), twap=lambda s: 60000.5)
    assert abs(flat.fair_up("btc", S, E, S + 150) - 0.5) < 0.05

    up = Signals()       # spot 30 USD above the strike with 20 s left: settled Up for practical purposes
    _chainlink(up, "btc", range(S - 400, E - 20), lambda s: 60000 + (s % 2) + (30 if s > S else 0),
               twap=lambda s: 60000.5)
    assert up.fair_up("btc", S, E, E - 19) > 0.99
    assert up.previous_up("btc", S, 5) is True          # equal strikes count as Up

    down = Signals()     # all end-window reports known and below the strike
    _chainlink(down, "btc", range(S - 400, E), lambda s: 60000 - (5 if s > S else 0) + (s % 2),
               twap=lambda s: 60000.5)
    assert down.fair_up("btc", S, E, E + 1) == 0.0


def test_binance_move_and_volatility():
    sig = Signals()
    for i in range(200):
        sig.record("btc", {"stream": "spot", "value": 60000 * (1 + (1e-4 if i % 2 else 0)),
                           "received_timestamp": (1000 + i) * 1000})
    assert abs(sig.move_bp("btc", 1199, 1) - 1.0) < 1e-6
    assert 0.9 < sig.sigma_bp("btc", 1199, 1) < 1.1
    assert sig.binance_at("btc", 1210) is None          # stale after 5 s


def _setup(name, minutes=5, live=False, monitor_interval=None):
    start = 1_700_000_100
    end = start + 60 * minutes
    books = OrderBookState()
    executor = OrderExecutionService()
    executor.set_order_books(books)
    booked, taken = [], []

    async def handle_success(order_id, order, response, active_orders=None):
        booked.append((order_id, response))
        return {"success": True}

    executor._handle_successful_execution = handle_success
    executor.future_orders_service = SimpleNamespace(
        claim_paper_order=lambda order_id, require_unexpired=True: {"id": order_id},
        stop_loss_view=lambda strat_id: None,           # no bot row: no stop loss
    )
    executor._paper_fee_info = lambda token_id, condition_id: (0.07, 1.0)

    def row(oid, outcome, token):
        return {"id": oid, "outcome": outcome, "token_id": token, "status": "started", "strat_id": "s1",
                "strat_name": name, "order_size_usdc": 5.0, "live_trading": live,
                "market_slug": "btc-updown-x", "expires_at": datetime.fromtimestamp(end, timezone.utc)}

    async def handle_triggered(order, price, price_data):
        taken.append((order["id"], price, price_data))

    monitor = SimpleNamespace(
        active_orders={"c": {"UP": [row("u1", "up", "UP")], "DN": [row("d1", "down", "DN")]}},
        websocket_service=SimpleNamespace(order_books=books),
        resting_order_executor=executor,
        _as_utc=lambda dt: dt,
        _handle_triggered_order=handle_triggered,
    )
    return LabStrategy(monitor), books, executor, booked, taken, start, end


async def _turn(strat, now):
    await strat.on_clock(now)
    await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])


def test_taker_buys_once_after_the_delay():
    strat, books, _, _, taken, start, end = _setup("btc_lab_fav8090_5m")

    async def run():
        books.apply(_book("UP", 0.84, 0.85))
        await _turn(strat, end - 70)                    # before the rule's time band
        assert taken == []
        await _turn(strat, end - 55)                    # decides Up ...
        await _turn(strat, end - 54.9)
        assert taken == []
        books.apply(_book("UP", 0.86, 0.87))
        await _turn(strat, end - 54.7)                  # ... and buys at the book 0.25 s later
        await _turn(strat, end - 50)
        return strat._windows[("s1", "c")]

    window = asyncio.run(run())
    assert [(oid, price) for oid, price, _ in taken] == [("u1", 0.87)]
    assert taken[0][2]["best_ask"] == 0.87 and window.done


def test_taker_down_side_and_no_signal():
    strat, books, _, _, taken, start, end = _setup("btc_lab_fav8090_5m")

    async def run():
        books.apply(_book("UP", 0.14, 0.15))            # Down ask is 0.86
        await _turn(strat, end - 55)
        await _turn(strat, end - 54)

    asyncio.run(run())
    assert [(oid, round(price, 2)) for oid, price, _ in taken] == [("d1", 0.86)]

    strat, books, _, _, taken, start, end = _setup("btc_lab_fav8090_5m")

    async def quiet():
        books.apply(_book("UP", 0.60, 0.61))
        for k in range(60, 40, -1):
            await _turn(strat, end - k)

    asyncio.run(quiet())
    assert taken == [] and strat._windows[("s1", "c")].done


def test_live_rows_are_skipped():
    strat, books, _, booked, taken, start, end = _setup("btc_lab_fav8090_5m", live=True)

    async def run():
        books.apply(_book("UP", 0.84, 0.85))
        await _turn(strat, end - 55)
        await _turn(strat, end - 54)

    asyncio.run(run())
    assert taken == [] and booked == []


def test_favourite_bid_rests_fills_and_books():
    strat, books, executor, booked, _, start, end = _setup("btc_lab_favbid_5m")

    async def run():
        books.apply(_book("UP", 0.93, 0.94))
        await _turn(strat, end - 100)
        window = strat._windows[("s1", "c")]
        assert {t: (p.price, p.shares) for t, p in window.resting.items()} == {"U": (0.93, 5.37)}
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.92, "size": 50})
        await _turn(strat, end - 99)
        assert window.filled("U") == 5.37 and window.resting == {}
        await _turn(strat, end - 20)
        return window

    window = asyncio.run(run())
    assert window.done and [oid for oid, _ in booked] == ["u1"]
    assert booked[0][1]["takingAmount"] == "5.370000"


def test_prewindow_quotes_both_sides_before_the_open_and_stops_at_it():
    strat, books, executor, booked, _, start, end = _setup("btc_lab_prewindow_15m", minutes=15)

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start - 400)                 # before the rule's band: nothing
        window = strat._windows[("s1", "c")]
        assert window.resting == {}
        await _turn(strat, start - 200)
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.48, "D": 0.47}
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})
        await _turn(strat, start - 199)
        assert window.filled("U") > 0 and set(window.resting) == {"D"}   # one clip per side
        await _turn(strat, start)
        return window

    window = asyncio.run(run())
    assert window.done and window.resting == {} and [oid for oid, _ in booked] == ["u1"]


def test_deep_maker_caps_open_inventory_and_pulls_on_a_spot_move():
    view = rules.View(signals=Signals(), coin="btc", start=0, end=900, now=100, up_bid=0.50, up_ask=0.51)
    assert rules._deepmaker(view) == {"U": (0.48, 10.41), "D": (0.47, 10.63)}
    view.filled = {"U": 10.41, "D": 0.0}
    assert set(rules._deepmaker(view)) == {"D"}
    sig = Signals()
    for t, p in ((97.0, 60000.0), (99.5, 60000.0), (99.9, 60030.0)):
        sig.record("btc", {"stream": "spot", "value": p, "received_timestamp": int(t * 1000)})
    view = rules.View(signals=sig, coin="btc", start=0, end=900, now=100, up_bid=0.50, up_ask=0.51)
    assert set(rules._deepmaker(view)) == {"U"}        # +5 bp: Down bids are stale


def _spot(signals, coin, ticks):
    for t, p in ticks:
        signals.record(coin, {"stream": "spot", "value": p, "received_timestamp": int(t * 1000)})


def test_spot10_needs_a_move_above_the_coins_90th_percentile():
    def quote(coin, move_bp):
        sig = Signals()
        _spot(sig, coin, [(t, 60000.0) for t in range(80, 100)] + [(100, 60000.0 * (1 + move_bp / 1e4))])
        return rules._spot10(rules.View(signals=sig, coin=coin, start=0, end=300, now=100.5,
                                        up_bid=0.55, up_ask=0.56))

    assert quote("btc", 2.0) == {}
    assert quote("btc", 3.0) == {"U": (0.55, 9.09)}
    assert quote("btc", -3.0) == {"D": (0.44, 11.36)}
    assert quote("eth", 3.0) == {}                      # no 90th percentile from the study for ETH


def test_spot10_rests_while_the_move_lasts_one_clip_per_side():
    strat, books, executor, booked, _, start, end = _setup("btc_lab_spot10_5m")
    # Flat, +3 bp at start + 60, back down 3 bp at start + 90.
    _spot(strat.signals, "btc", [(t, 60000.0 * (1.0003 if start + 60 <= t < start + 90 else 1.0))
                                 for t in range(start + 40, start + 110)])

    async def run():
        books.apply(_book("UP", 0.55, 0.56))
        await _turn(strat, start + 59.5)
        window = strat._windows[("s1", "c")]
        assert window.resting == {}
        await _turn(strat, start + 60.5)                # the move favours Up: bid at the Up best bid
        assert {t: (p.price, p.shares) for t, p in window.resting.items()} == {"U": (0.55, 9.09)}
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.54, "size": 50})
        await _turn(strat, start + 61)
        assert window.filled("U") == 9.09 and window.resting == {}
        await _turn(strat, start + 65)                  # the Up clip is full
        assert window.resting == {}
        await _turn(strat, start + 90.5)                # the drop favours Down
        assert {t: (p.price, p.shares) for t, p in window.resting.items()} == {"D": (0.44, 11.36)}
        await _turn(strat, start + 100.5)               # the drop is older than 10 s: cancel
        assert window.resting == {}
        await _turn(strat, end - 3)
        return window

    window = asyncio.run(run())
    assert window.done and [oid for oid, _ in booked] == ["u1"]


def test_fav90_bids_90c_or_more_in_the_last_minute():
    strat, books, executor, booked, _, start, end = _setup("btc_lab_fav90_15m", minutes=15)

    async def run():
        books.apply(_book("UP", 0.07, 0.08))            # Down is bid at 0.92
        await _turn(strat, end - 70)
        window = strat._windows[("s1", "c")]
        assert window.resting == {}
        await _turn(strat, end - 50)
        assert {t: (p.price, p.shares) for t, p in window.resting.items()} == {"D": (0.92, 5.43)}
        books.apply(_book("UP", 0.11, 0.12))            # Down bid 0.88: under the band
        await _turn(strat, end - 40)
        assert window.resting == {}
        await _turn(strat, end - 3)
        return window

    window = asyncio.run(run())
    assert window.done and booked == []


def test_hourly_bots_use_the_name_slug_in_new_york_time():
    from _workers.services.strategies.order_strategy import OrderStrategy

    def slug(coin, *utc):
        return OrderStrategy.hourly_slug(coin, datetime(*utc, tzinfo=timezone.utc))

    assert slug("btc", 2026, 10, 11, 11) == "bitcoin-up-or-down-october-11-2026-7am-et"
    assert slug("eth", 2026, 7, 20, 4) == "ethereum-up-or-down-july-20-2026-12am-et"
    assert slug("btc", 2026, 9, 8, 16) == "bitcoin-up-or-down-september-8-2026-12pm-et"
    assert slug("sol", 2026, 12, 1, 1) == "solana-up-or-down-november-30-2026-8pm-et"     # EST, day before
    strat = LabStrategy(None)
    assert strat._extract_market_type("btc_lab_hourmaker_1h") == "1h"
    market_slug, coin, minutes, _, start_ts = strat.define_market_props(None, "btc_lab_hourmaker_1h")
    assert coin == "btc" and minutes == 60 and start_ts % 3600 == 0
    assert market_slug.startswith("bitcoin-up-or-down-") and market_slug.endswith("-et")
    assert strat.define_market_props(None, "btc_lab_spot10_15m")[0].startswith("btc-updown-15m-")


def test_4h_windows_start_at_new_york_midnight_and_every_4_hours():
    """btc-updown-4h-1792929600 (Oct 25 12:00 UTC, 8am EDT) exists; in winter the starts move to 01:00 UTC."""
    from _workers.services.strategies.order_strategy import OrderStrategy

    def mark(*utc):
        return int(OrderStrategy.next_timestamp_mark(datetime(*utc, tzinfo=timezone.utc), 240).timestamp())

    assert mark(2026, 10, 25, 9, 30) == 1792929600
    assert mark(2026, 10, 25, 12, 0) == 1792929600 + 4 * 3600                 # a start is not "next"
    assert mark(2026, 11, 2, 0, 30) == int(datetime(2026, 11, 2, 1, tzinfo=timezone.utc).timestamp())
    assert mark(2026, 1, 15, 0, 0) == 1768438800                               # Jan 15 01:00 UTC
    assert mark(2026, 10, 25, 23, 0) == int(datetime(2026, 10, 26, 0, tzinfo=timezone.utc).timestamp())
    assert OrderStrategy.next_timestamp_mark(datetime(2026, 10, 25, 9, 31, tzinfo=timezone.utc), 5).minute == 35


def _hour_view(ticks, now, up_bid=0.50, up_ask=0.51, start=3600, end=7200):
    sig = Signals()
    _spot(sig, "btc", ticks)
    return rules.View(signals=sig, coin="btc", start=start, end=end, now=now, up_bid=up_bid, up_ask=up_ask)


# 0.3 bp up and down each second (about 17 bp over the 53 minutes left); 3601 and 4000 are both at 60000.
_FLAT = [(t, 60000.0 if t % 2 == 0 or t == 3601 else 60000.0 * (1 + 3e-5)) for t in range(3400, 4001)]


def test_binance_fair_value_follows_the_candle_rule():
    assert abs(rules.binance_fair_up(_hour_view(_FLAT, 4000)) - 0.5) < 0.02
    rise = [(t, 60000.0 * (1 + 1e-5 * max(t - 3700, 0))) for t in range(3400, 4001)]   # +30 bp, steady
    assert rules.binance_fair_up(_hour_view(rise, 4000)) > 0.99
    assert rules.binance_fair_up(_hour_view(_FLAT, 4000, start=5000, end=8600)) is None   # no open price yet


def test_hourmaker_bids_under_fair_never_above_the_best_bid_and_pulls_on_a_move():
    view = _hour_view(_FLAT, 4000.5)
    assert rules._hourmaker(view) == {"U": (0.48, 10.41), "D": (0.48, 10.41)}
    # A higher bid on the book does not lift ours; a lower one caps it.
    assert rules._hourmaker(_hour_view(_FLAT, 4000.5, up_bid=0.40, up_ask=0.41)) == {
        "U": (0.40, 12.5), "D": (0.48, 10.41)}
    view.filled = {"U": 10.41, "D": 0.0}                # one open clip on Up: only Down quotes
    assert set(rules._hourmaker(view)) == {"D"}
    jump = _FLAT + [(4001, 60000.0 * 1.0004)]           # +4 bp in 10 s: Down bids are stale
    assert set(rules._hourmaker(_hour_view(jump, 4001.5))) == {"U"}


def test_hourmaker_keeps_its_bid_while_it_is_1c_to_3c_under_fair():
    view = _hour_view(_FLAT, 4000.5)
    view.state["price"] = {"U": 0.47, "D": 0.46}        # 3c and 4c under a fair value of 50c
    assert {tok: price for tok, (price, _) in rules._hourmaker(view).items()} == {"U": 0.47, "D": 0.48}


def test_hourpair_completes_the_pair_and_caps_its_cost():
    view = _hour_view(_FLAT, 4000.5)
    assert rules._hourpair(view) == {"U": (0.48, 10.41), "D": (0.48, 10.41)}
    view = _hour_view(_FLAT, 4000.5)
    view.filled, view.paid = {"U": 10.41, "D": 0.0}, {"U": 0.48, "D": None}
    # Up is full; Down bids 1c under fair (49c), inside the spread, for the Up shares.
    assert rules._hourpair(view) == {"D": (0.49, 10.41)}
    view = _hour_view(_FLAT, 4000.5)
    view.filled, view.paid = {"U": 10.41, "D": 0.0}, {"U": 0.55, "D": None}
    assert rules._hourpair(view) == {"D": (0.44, 10.41)}      # pair cost at most 99c


def test_hourpair_close_names_the_unfilled_side():
    view = _hour_view(_FLAT, 4000.5)
    assert rules._hourpair_close(view) is None
    view.filled = {"U": 10.41, "D": 0.0}
    assert rules._hourpair_close(view) == ("D", 10.41)
    view.filled = {"U": 10.41, "D": 3.0}                      # a partly filled side keeps its row: no close
    assert rules._hourpair_close(view) is None


def test_hourpair_window_closes_an_open_side_at_the_ask():
    strat, books, executor, booked, taken, start, end = _setup("btc_lab_hourpair_1h", minutes=60)
    _spot(strat.signals, "btc", [(t, 60000.0 if t % 2 == 0 or t == start + 1 else 60000.0 * (1 + 3e-5))
                                 for t in range(start - 200, start + 400)])

    async def run():
        books.apply(_book("UP", 0.50, 0.51))
        await _turn(strat, start + 300.5)
        window = strat._windows[("s1", "c")]
        assert {t: p.price for t, p in window.resting.items()} == {"U": 0.48, "D": 0.48}
        executor.record_market_trade({"asset_id": "UP", "side": "SELL", "price": 0.47, "size": 50})
        await _turn(strat, start + 301)
        assert window.filled("U") == 10.41
        await _turn(strat, end - 900)                        # stop: Down still empty, buy it at the ask
        return window

    window = asyncio.run(run())
    assert window.done and [oid for oid, _ in booked] == ["u1"]
    assert [(oid, round(price, 2)) for oid, price, _ in taken] == [("d1", 0.5)]
    assert window.rows["D"]["order_size_usdc"] == round(10.41 * 0.5, 4)
