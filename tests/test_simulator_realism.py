"""Synthetic-book checks for the simulator realism fixes and execution settings.

Run with the server environment:  server/.venv/bin/python -m pytest tests -q
"""
from dataclasses import replace
from decimal import Decimal as D

import pytest

from server.backtesting.infra import config as hold_config
from server.backtesting.infra.config import MEASURED_HOLDS_MS, Config, measured_hold_us
from server.backtesting.infra.engine import Journal, Simulator
from server.backtesting.infra.policy import LocalDataPolicy
from server.backtesting.infra.strategy_graph import execution_settings
from server.backtesting.infra.types import SECOND, Event, Label, Market, OrderIntent, utc_us
from server.backtesting.infra.data import market_from_slug

START = utc_us('2026-09-26T00:00:00Z')
MARKET = market_from_slug(f'btc-updown-5m-{START // SECOND}')
FAST = replace(Config(), buffer_us=0, inbound_us=0, compute_us=0, outbound_us=0, ack_us=0,
               decision_on_clock=True, decision_interval_us=SECOND)


class Script:
    """Submit the given intents at fixed decision times; record every view."""
    def __init__(self, plan):
        self.plan, self.views, self.signals = dict(plan), [], {}

    def on_decision(self, view):
        self.views.append(view)
        return list(self.plan.pop(view.now_us, []))


def book(t, row, asks, bids=((D('0.40'), D('100')),)):
    return Event(t, t, 'l2', row, 'book', market=MARKET.slug, asset='btc', bids=tuple(bids), asks=tuple(asks))


def delta(t, row, side, price, size):
    return Event(t, t, 'l2', row, 'delta', market=MARKET.slug, asset='btc', side=side, price=D(price), size=D(size))


def buy(size, limit, outcome='Up'):
    return OrderIntent(MARKET.slug, 'BUY', D(size), D(limit), tif='FAK', outcome=outcome)


def simulate(events, plan, config=FAST, labels=()):
    strategy = Script(plan)
    sim = Simulator([MARKET], strategy, config, MARKET.start_us, MARKET.end_us,
                    journal=Journal(None), access_policy=LocalDataPolicy(MARKET.start_us, MARKET.end_us))
    result = sim.run(iter(events), list(labels))
    return sim, strategy, result


def filled(sim):
    return [o.filled for o in sim.broker.orders.values()]


ASKS = ((D('0.50'), D('20')), (D('0.51'), D('30')))


def test_taker_fills_full_displayed_depth_within_limit():
    sim, _, _ = simulate([book(START + 500_000, 1, ASKS)], {START + SECOND: [buy(40, '0.51')]})
    assert filled(sim) == [D('40')]                      # 20 @ .50 + 20 @ .51, no haircut


def test_limit_is_respected():
    sim, _, _ = simulate([book(START + 500_000, 1, ASKS)], {START + SECOND: [buy(40, '0.50')]})
    assert filled(sim) == [D('20')]                      # nothing above the limit


def test_usable_depth_setting_limits_each_level():
    config = execution_settings('staleask', 'book_first', execution={'usable_depth_pct': 50})
    config = replace(config, buffer_us=0, inbound_us=0, compute_us=0, outbound_us=0, ack_us=0,
                     decision_on_clock=True, decision_on_delivery=False, top_of_book_only=False)
    sim, _, _ = simulate([book(START + 500_000, 1, ASKS)], {START + SECOND: [buy(40, '0.51')]}, config)
    assert filled(sim) == [D('25')]                      # 10 + 15


def test_consumed_liquidity_returns_when_feed_updates_level():
    events = [book(START + 500_000, 1, ASKS), delta(START + 2_500_000, 2, 'SELL', '0.50', '25')]
    plan = {START + SECOND: [buy(20, '0.50')], START + 2 * SECOND: [buy(20, '0.50')],
            START + 3 * SECOND: [buy(20, '0.50')]}
    sim, _, _ = simulate(events, plan, config=replace(FAST, taker_delay_us=150_000))   # a fixed hold: matches before 2.5 s
    assert filled(sim) == [D('20'), D('0'), D('20')]     # depleted until the feed changes the level


def test_same_timestamp_rows_are_one_observation():
    config = replace(FAST, decision_on_clock=False, decision_on_delivery=True)
    t = START + 2 * SECOND
    events = [book(START + 500_000, 1, ASKS), delta(t, 2, 'SELL', '0.50', '0'), delta(t, 3, 'SELL', '0.49', '5')]
    _, strategy, _ = simulate(events, {}, config)
    at_t = [v for v in strategy.views if v.now_us == t]
    assert len(at_t) == 1                                # one decision, never a half-applied update
    assert at_t[0].book(MARKET.slug).asks[0] == (D('0.49'), D('5'))


def test_pnl_upper_counts_only_one_paying_side():
    events = [book(START + 500_000, 1, ASKS, bids=((D('0.48'), D('100')),))]
    plan = {START + SECOND: [buy(10, '0.51'), buy(10, '0.53', outcome='Down')]}
    _, _, result = simulate(events, plan)
    row = result['markets'][0]
    assert row['unresolved_shares'] == D('10')
    assert row['pnl_upper'] - row['pnl_lower'] == D('10')


def test_recovered_label_settles_after_close_and_releases_cash():
    events = [book(START + 500_000, 1, ASKS)]
    label = Label(MARKET.slug, True, None, 'recovered')
    sim, _, result = simulate(events, {START + SECOND: [buy(10, '0.51')]}, labels=[label])
    assert MARKET.slug in sim.broker.settled
    assert result['markets'][0]['unresolved_shares'] == 0
    assert result['cash'] > FAST.initial_cash             # winning Up shares paid and released


def test_execution_settings_round_trip_and_validation():
    config = execution_settings('staleask', 'book_first', execution={
        'data_delay_ms': 250, 'order_delay_ms': 300, 'fees': 1, 'strict_books': 1, 'max_market_stake_usd': 500})
    assert (config.inbound_us, config.outbound_us, config.fee_multiplier, config.book_policy) == (250_000, 300_000, 1, 'strict')
    assert config.initial_cash * config.market_risk == 500
    with pytest.raises(ValueError):
        execution_settings('staleask', 'book_first', execution={'data_delay_ms': 6000})
    with pytest.raises(ValueError):
        execution_settings('staleask', 'book_first', execution={'unknown': 1})


def test_fees_cannot_be_switched_off():
    for fees in (0, False):
        with pytest.raises(ValueError):
            execution_settings('staleask', 'book_first', execution={'fees': fees})
    for bad in (dict(fee_multiplier=D('0')), dict(fee_multiplier=D('0.5')), dict(fee_rate=D('0')),
                dict(fee_rate=D('0.02'))):
        with pytest.raises(ValueError):
            replace(Config(), **bad)
    assert 'fees' not in {f['key'] for f in __import__(
        'server.backtesting.infra.execution_settings', fromlist=['FIELDS']).FIELDS}


def test_every_taker_fill_pays_the_polymarket_fee():
    """Fails if any taker fill, buy or sell, is booked without 0.07 * p * (1 - p) per share."""
    bids = ((D('0.48'), D('100')),)
    events = [book(START + 500_000, 1, ASKS, bids=bids), book(START + 7 * SECOND, 2, ASKS, bids=bids)]
    # The sell comes after the buy's run-hold window (3.5 s) and the longest no-run hold, so it has the shares.
    plan = {START + SECOND: [buy(40, '0.51')],
            START + 8 * SECOND: [OrderIntent(MARKET.slug, 'SELL', D('10'), D('0.40'), tif='FAK', outcome='Up')]}
    sim, _, result = simulate(events, plan)
    fills = [r for r in sim.broker.record.records if r['kind'] == 'fill' and r['role'] == 'taker']
    assert {f['side'] for f in fills} == {'BUY', 'SELL'}
    for f in fills:
        expected = (f['size'] * D('0.07') * f['price'] * (1 - f['price'])).quantize(D('0.00001'))
        assert f['fee'] > 0 and f['fee'] == expected, f
    assert result['markets'][0]['fees'] == sum(f['fee'] for f in fills)


def test_taker_hold_is_a_measured_draw_and_the_order_meets_the_book_at_its_end():
    """The hold is one of the live holds, fixed by the order, and the match reads the book when the hold ends."""
    arrival = START + SECOND
    independent = replace(FAST, hold_model=0)
    hold = measured_hold_us(MARKET.slug, 'Up|BUY', arrival)
    assert hold // 1000 in MEASURED_HOLDS_MS and independent.taker_delay(arrival, MARKET, 'Up|BUY', 300) == hold
    assert FAST.taker_delay(arrival, MARKET, 'Up|BUY') == hold          # no activity count: the same draw
    for gone_at, expected in ((arrival + hold - 1_000, D('0')), (arrival + hold + 1_000, D('20'))):
        events = [book(START + 500_000, 1, ASKS), delta(gone_at, 2, 'SELL', '0.50', '0')]
        sim, _, _ = simulate(events, {arrival: [buy(20, '0.50')]}, config=independent)
        assert filled(sim) == [expected]


def test_measured_holds_spread_like_the_live_sample():
    draws = sorted(FAST.taker_delay(START + i * 59_999 % (300 * SECOND), MARKET, 'Up|BUY') // 1000 for i in range(5000))
    assert draws[len(draws) // 2] in range(240, 300)                 # live median 268 ms
    assert draws[int(len(draws) * 0.9)] in range(850, 1300)         # live p90 1045 ms
    assert min(draws) >= 173 and max(draws) <= 3522
    assert len(set(draws)) > 150                                    # not a fixed hold


def test_hold_follows_the_market_flag_and_the_dated_rule():
    four_hour = Market('btc-updown-4h-1792929600', 'btc', START, START + 4 * 3600 * SECOND)
    hourly = Market('btc-updown-1h-x', 'btc', START, START + 3600 * SECOND)
    assert FAST.taker_delay(START, four_hour, 'Up|BUY') == 0              # 4h and daily: no hold
    assert replace(FAST, taker_delay_us=150_000).taker_delay(START, four_hour) == 0
    assert FAST.taker_delay(START, hourly, 'Up|BUY') // 1000 in MEASURED_HOLDS_MS
    assert FAST.taker_delay(utc_us('2026-08-10T00:00:00Z'), MARKET) == 250_000
    assert FAST.taker_delay(utc_us('2026-08-20T00:00:00Z'), MARKET) == 50_000
    assert replace(FAST, taker_delay_us=150_000).taker_delay(START, MARKET) == 150_000
    assert FAST.taker_delay(START, None) == hold_config.LONGEST_HOLD_MS * 1000 == 3_530_000   # data windows cover the longest hold



def test_cautious_bound_draws_from_the_slower_half():
    slow = replace(FAST, hold_floor_quantile=D('0.5'))
    draws = [slow.taker_delay(START + i * 1_000, MARKET, 'Up|BUY') // 1000 for i in range(2000)]
    assert min(draws) >= MEASURED_HOLDS_MS[len(MEASURED_HOLDS_MS) // 2]
    with pytest.raises(ValueError):
        replace(FAST, hold_floor_quantile=D('1'))


def test_hold_by_activity_draws_from_the_bucket_of_the_books_recent_changes(monkeypatch):
    """With the tables calibrated, an order after a quiet half second draws from the quiet bucket and one after a
    busy one from the busy bucket; the independent draw and an empty table ignore the activity."""
    monkeypatch.setattr(hold_config, "HOLD_ACTIVITY_EDGES", (2, 4, 6))
    monkeypatch.setattr(hold_config, "HOLD_SAMPLES_BY_ACTIVITY_MS", ((900,), (500,), (300,), (200,)))
    by_activity, independent = replace(FAST, hold_model=2), replace(FAST, hold_model=0)
    assert FAST.hold_model == hold_config.RUN_HOLD == 4 and by_activity.hold_model == hold_config.ACTIVITY_HOLD
    arrival = START + SECOND
    assert [hold_config.activity_bucket(n) for n in (0, 1, 2, 3, 6, 9)] == [0, 0, 1, 1, 3, 3]
    assert by_activity.taker_delay(arrival, MARKET, 'Up|BUY', 0) == 900_000
    assert by_activity.taker_delay(arrival, MARKET, 'Up|BUY', 7) == 200_000
    assert by_activity.taker_delay(arrival, MARKET, 'Up|BUY') == independent.taker_delay(arrival, MARKET, 'Up|BUY', 7)
    assert replace(by_activity, hold_floor_quantile=D('0.5')).taker_delay(arrival, MARKET, 'Up|BUY', 7) == 200_000
    monkeypatch.setattr(hold_config, "HOLD_SAMPLES_BY_ACTIVITY_MS", ())
    assert by_activity.taker_delay(arrival, MARKET, 'Up|BUY', 7) == independent.taker_delay(arrival, MARKET, 'Up|BUY')
    with pytest.raises(ValueError):
        replace(FAST, hold_model=5)
    # Through the broker: seven level changes in the 500 ms before the arrival make it a busy order (200 ms), none
    # a quiet one (900 ms); the ask leaves at 400 ms, so only the busy order fills.
    monkeypatch.setattr(hold_config, "HOLD_SAMPLES_BY_ACTIVITY_MS", ((900,), (500,), (300,), (200,)))
    busy = [delta(arrival - 170_000 + k * 10_000, 10 + k, 'BUY', f'0.{30 + k}', '5') for k in range(7)]
    for extra, expected in ((busy, [D('20')]), ([], [D('0')])):
        events = [book(START + 500_000, 1, ASKS), *extra, delta(arrival + 400_000, 20, 'SELL', '0.50', '0')]
        sim, _, _ = simulate(events, {arrival: [buy(20, '0.50')]}, config=by_activity)
        assert filled(sim) == expected and sim.broker.hold_draws == {'activity': 1}


def test_hold_by_move_and_activity_draws_from_the_cell_of_both(monkeypatch):
    """A big Binance move draws from the slow row, a still one from the fast row; a missing feed (no move) or an
    empty cell falls back to the activity draw."""
    monkeypatch.setattr(hold_config, "HOLD_ACTIVITY_EDGES", (2, 4, 6))
    monkeypatch.setattr(hold_config, "HOLD_SAMPLES_BY_ACTIVITY_MS", ((900,), (500,), (300,), (200,)))
    monkeypatch.setattr(hold_config, "HOLD_MOVE_EDGES_BP", (0.5, 2.0))
    monkeypatch.setattr(hold_config, "HOLD_MOVE_ACTIVITY_EDGES", (5,))
    monkeypatch.setattr(hold_config, "HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS",
                        (((400,), (190,)), ((700,), (250,)), ((2000,), ())))
    both = replace(FAST, hold_model=3)
    assert both.hold_model == hold_config.MOVE_ACTIVITY_HOLD
    arrival = START + SECOND
    assert both.taker_delay(arrival, MARKET, 'Up|BUY', 0, 0.1) == 400_000
    assert both.taker_delay(arrival, MARKET, 'Up|BUY', 9, 0.1) == 190_000
    assert both.taker_delay(arrival, MARKET, 'Up|BUY', 0, 0.5) == 700_000
    assert both.taker_delay(arrival, MARKET, 'Up|BUY', 0, 5.0) == 2_000_000
    assert both.taker_delay(arrival, MARKET, 'Up|BUY', 9, 5.0) == 200_000   # empty cell: the activity quarter
    assert both.taker_delay(arrival, MARKET, 'Up|BUY', 0, None) == 900_000  # no feed: the activity quarter
    assert both.taker_delay(arrival, MARKET, 'Up|BUY', 0) == 900_000


def test_run_hold_matches_once_the_price_has_made_its_run(monkeypatch):
    """hold_model 4: with no price run in the 2 s after the arrival the hold is a no-run live hold; with a run, the
    order meets the book when the ask has done the drawn share f of its run (f = 1: the whole run)."""
    monkeypatch.setattr(hold_config, "RUN_HOLD_SHARES", (1.0,))
    monkeypatch.setattr(hold_config, "RUN_HOLD_NORUN_MS", (300,))
    from server.backtesting.infra import execution
    monkeypatch.setattr(execution, "RUN_HOLD_SHARES", (1.0,))
    monkeypatch.setattr(execution, "RUN_HOLD_NORUN_MS", (300,))
    run = replace(FAST, hold_model=4)
    assert run.hold_model == hold_config.RUN_HOLD
    arrival = START + SECOND
    still = [book(START + 500_000, 1, ASKS)]
    taken = still + [delta(arrival + 500_000, 2, 'SELL', '0.50', '0')]                     # ask 0.50 -> 0.51 at 500 ms
    gone = taken + [delta(arrival + 800_000, 3, 'SELL', '0.51', '0')]                      # nothing under the limit
    for events, expected in ((still, [D('20')]), (taken, [D('20')]), (gone, [D('0')])):
        sim, _, _ = simulate(events, {arrival: [buy(20, '0.60')]}, config=run)
        assert filled(sim) == expected and sim.broker.hold_draws == {'run': 1}
    # The run that the taken case meets is the 0.51 level: the order pays 0.51, not the stale 0.50.
    sim, _, _ = simulate(taken, {arrival: [buy(20, '0.60')]}, config=run)
    order = next(iter(sim.broker.orders.values()))
    assert order.status == "filled" and sim.broker.cash == sim.broker.config.initial_cash - D('20') * D('0.51') - sim.broker.fees[MARKET.slug]


def test_a_book_view_carries_level_ages_and_recent_changes():
    """The age of a level starts when it stops being empty, survives size changes and snapshots, and the Down view
    shows the ages of the Up levels it mirrors; the change count is the deltas of the last 500 ms."""
    from server.backtesting.infra.state import Book
    from server.backtesting.infra.types import View
    venue = Book(D('0.01'))
    venue.apply(book(START, 1, ((D('0.50'), D('100')), (D('0.52'), D('10'))), ((D('0.40'), D('100')),)))
    venue.apply(delta(START + SECOND, 2, 'SELL', '0.49', '7'))           # a new best ask
    venue.apply(delta(START + SECOND + 200_000, 3, 'SELL', '0.49', '9'))  # a size change keeps its age
    venue.apply(delta(START + SECOND + 300_000, 4, 'BUY', '0.40', '50'))
    venue.validate()
    view = venue.view(START + SECOND + 500_000, FAST)
    assert (view.best_ask_age_us, view.best_bid_age_us, view.changes_500ms) == (500_000, SECOND + 500_000, 3)
    down = View(view.receipt_us, (MARKET,), ((MARKET.slug, view),), (), (), D('0'), D('0'), (), (), ()).book(MARKET.slug, 'Down')
    assert (down.best_ask_age_us, down.best_bid_age_us, down.changes_500ms) == (SECOND + 500_000, 500_000, 3)
    venue.apply(book(START + 2 * SECOND, 5, ((D('0.49'), D('9')),), ((D('0.40'), D('50')),)))     # a snapshot after a trade
    venue.apply(delta(START + 2 * SECOND, 6, 'SELL', '0.49', '0'))
    venue.apply(delta(START + 2 * SECOND + 1, 7, 'SELL', '0.49', '3'))                            # empty, then back: new
    venue.validate()
    view = venue.view(START + 2 * SECOND + 100_000, FAST)
    assert (view.best_ask_age_us, view.best_bid_age_us, view.changes_500ms) == (99_999, 2 * SECOND + 100_000, 2)
    # A client copy is stamped at its delivery time; deltas before the snapshot count; old changes are dropped.
    client = Book(D('0.01'))
    client.apply(delta(START, 1, 'SELL', '0.50', '7'), START + 6_000)
    client.apply(delta(START + 100_000, 2, 'SELL', '0.50', '7'), START + 106_000)
    client.apply(book(START + 200_000, 3, ((D('0.50'), D('100')),), ((D('0.40'), D('100')),)), START + 206_000)
    client.validate()
    view = client.view(START + 300_000, FAST)
    assert (view.best_ask_age_us, view.changes_500ms) == (94_000, 2)
    client.apply(delta(START + 5 * SECOND, 4, 'SELL', '0.49', '1'), START + 5 * SECOND + 6_000)
    assert client.changes == [START + 5 * SECOND + 6_000] and client.changes_in(START + 5 * SECOND + 6_000) == 1


def test_slow_holds_setting_reaches_the_engine():
    from server.backtesting.infra import execution_settings as settings
    config = settings.apply(FAST, settings.normalize({'hold_floor_pct': 50}, settings.from_config(FAST)))
    assert config.hold_floor_quantile == D('0.5')
    assert settings.from_config(config)['hold_floor_pct'] == 50
    with pytest.raises(ValueError):
        settings.normalize({'hold_floor_pct': 95}, settings.from_config(FAST))
    config = settings.apply(FAST, settings.normalize({'hold_model': 0}, settings.from_config(FAST)))
    assert config.hold_model == 0 and settings.from_config(config)['hold_model'] == 0
    assert settings.from_config(FAST)['hold_model'] == 4                 # the default the page sends: after the run
    # A settings object without the key (a run saved before the field existed) keeps the independent draw.
    assert settings.normalize({'data_delay_ms': 5}, settings.from_config(FAST))['hold_model'] == 0
    assert settings.normalize({}, settings.from_config(FAST))['hold_floor_pct'] == 0
    with pytest.raises(ValueError):
        settings.normalize({'hold_model': 5}, settings.from_config(FAST))
