"""The regression hold model (execution setting hold_model = 1): expected holds, no look-ahead, fallback.

Run with the server environment:  server/.venv/bin/python -m pytest tests -q
"""
from dataclasses import replace
from decimal import Decimal as D
import hashlib
import math

from server.backtesting.infra import hold_model
from server.backtesting.infra.config import Config, measured_hold_us
from server.backtesting.infra.engine import Journal, Simulator
from server.backtesting.infra.execution_settings import FIELDS, apply, from_config, normalize
from server.backtesting.infra.hold_model import HoldInputs, features, hold_us, predict
from server.backtesting.infra.policy import LocalDataPolicy
from server.backtesting.infra.types import SECOND, Event, OrderIntent, utc_us
from server.backtesting.infra.data import market_from_slug

START = utc_us('2026-09-26T00:00:00Z')
MARKET = market_from_slug(f'btc-updown-5m-{START // SECOND}')
MS = 1_000
MODEL = replace(Config(), buffer_us=0, inbound_us=0, compute_us=0, outbound_us=12 * MS, ack_us=0,
                decision_on_clock=True, decision_interval_us=SECOND, hold_model=1)


def expected_hold_us(x, key, arrival):
    digest = hashlib.sha1(f"{MARKET.slug}|{key}|{arrival}".encode()).digest()
    r = hold_model.RESIDUALS[int.from_bytes(digest[:4], 'big') % len(hold_model.RESIDUALS)]
    mu = hold_model.COEF[0] + sum(c * min(max(v, lo), hi) for c, v, lo, hi in
                                  zip(hold_model.COEF[1:], x, hold_model.LO, hold_model.HI))
    return int(round(min(hold_model.CAP_MS, 172 + math.exp(mu + r)) * 1000))


def test_synthetic_covariates_give_the_formula_hold():
    x = features(abs_move_1s_bp=2.0, signed_move_1s_bp=2.0, abs_move_100ms_bp=0.5, book_updates_1s=40,
                 book_updates_500ms=0, seconds_into_window=30)
    assert x == (math.log1p(2.0), 2.0, math.log1p(0.5), math.log1p(40), math.log1p(30), 0.0, 1.0)
    for arrival in (START + SECOND, START + 7 * SECOND):
        assert hold_us(x, MARKET.slug, 'Up|BUY', arrival) == expected_hold_us(x, 'Up|BUY', arrival)
    # Covariates outside the training range are clipped; holds stay between the floor and the cap.
    wild = features(1e6, -1e6, 1e6, 1e6, 1e6, 1e6)
    assert predict(wild) == predict(tuple(min(max(v, lo), hi) for v, lo, hi in zip(wild, hold_model.LO, hold_model.HI)))
    holds = [hold_us(features(a, a, a, n, n // 2, 30), MARKET.slug, 'Up|BUY', START + i)
             for i, (a, n) in enumerate((a, n) for a in (0, 1, 5, 30) for n in (0, 1, 10, 200))]
    assert all(172_000 < h <= 3_522_000 for h in holds)
    assert len(set(holds)) > 8


def test_quiet_book_and_moves_change_the_predicted_hold():
    busy = features(0.5, 0.5, 0.1, 60, 30, 60)
    quiet = features(0.5, 0.5, 0.1, 60, 0, 60)
    assert predict(quiet) != predict(busy)
    big_move = features(15, 15, 5, 60, 30, 60)
    assert predict(big_move) > predict(busy)          # the hold is longer after a large Binance move


def _binance(t, row, price):
    return Event(t, t - 107 * MS, 'binance', row, 'binance', asset='btc', price=price)


def _book(t, row, size='100'):
    return Event(t, t, 'l2', row, 'book', market=MARKET.slug, asset='btc', bids=((D('0.40'), D('100')),),
                 asks=((D('0.50'), D(size)),))


def test_inputs_use_only_rows_received_before_the_send_time():
    inputs = HoldInputs()
    send = START + 10 * SECOND
    inputs.price('btc', send - 3 * SECOND, 100_000.0)
    inputs.price('btc', send - 400 * MS, 100_020.0)
    for i in range(5):
        inputs.book(MARKET.slug, send - 900 * MS + i * 100 * MS)     # 5 rows in [S - 1 s, S), 1 in the last 500 ms
    x = inputs.covariates(MARKET, send, 'Up')
    r1 = math.log(100_020 / 100_000) * 1e4
    assert x == features(abs(r1), r1, 0.0, 5, 1, 10.0)
    assert inputs.covariates(MARKET, send, 'Down')[1] == -r1          # the move is signed by the order's side
    # Prices received after S and book rows at or after S do not change the covariates at S.
    inputs.price('btc', send + 1, 90_000.0)
    inputs.price('btc', send + 5 * MS, 80_000.0)
    for i in range(20):
        inputs.book(MARKET.slug, send + i * MS)
    assert inputs.covariates(MARKET, send, 'Up') == x


def _simulate(events, arrival, config=MODEL):
    plan = {arrival - config.outbound_us: [OrderIntent(MARKET.slug, 'BUY', D('10'), D('0.50'), tif='FAK', outcome='Up')]}

    class Script:
        signals = {}

        def on_decision(self, view):
            return list(plan.pop(view.now_us, []))

    sim = Simulator([MARKET], Script(), config, MARKET.start_us, MARKET.end_us, journal=Journal(None),
                    access_policy=LocalDataPolicy(MARKET.start_us, MARKET.end_us))
    sim.run(iter(events), [])
    order = next(iter(sim.broker.orders.values()))
    fill = [r for r in sim.journal.records if r['kind'] == 'fill']
    return sim, order, (fill[0]['time_us'] - order.arrival_us) if fill else None


def test_engine_hold_is_the_model_on_the_state_at_send_with_no_look_ahead():
    send = START + 10 * SECOND
    arrival = send + MODEL.outbound_us
    base = [_binance(START + 5 * SECOND, 1, 100_000.0), _book(START + 6 * SECOND, 2),
            _book(send - 700 * MS, 3), _binance(send - 300 * MS, 4, 100_030.0), _book(send - 200 * MS, 5)]
    sim, order, hold = _simulate(base, arrival)
    r1 = math.log(100_030 / 100_000) * 1e4
    x = features(abs(r1), r1, 0.0, 2, 1, 10.0)
    assert sim.broker.hold_draws == {'model': 1}
    assert hold == expected_hold_us(x, 'Up|BUY', arrival)
    # Data after the send time (during the order leg and the hold) cannot change the hold.
    later = base + [_binance(send + 2 * MS, 6, 120_000.0), _book(send + 5 * MS, 7), _book(arrival + 50 * MS, 8, '200')]
    assert _simulate(later, arrival)[2] == hold


def test_no_binance_feed_falls_back_to_the_random_pick():
    send = START + 10 * SECOND
    arrival = send + MODEL.outbound_us
    sim, order, hold = _simulate([_book(START + 6 * SECOND, 1)], arrival)
    assert sim.broker.hold_draws == {'fallback': 1}
    assert hold == measured_hold_us(MARKET.slug, 'Up|BUY', arrival)
    # Mode 0 is unchanged: the random pick, and the floor quantile applies.
    sim0, _, hold0 = _simulate([_book(START + 6 * SECOND, 1)], arrival, replace(MODEL, hold_model=0))
    assert hold0 == hold and not sim0.broker.hold_draws
    # A fixed taker delay wins over the model.
    assert _simulate([_book(START + 6 * SECOND, 1)], arrival, replace(MODEL, taker_delay_us=400 * MS))[2] == 400 * MS


def test_hold_model_is_a_page_setting():
    field = next(f for f in FIELDS if f['key'] == 'hold_model')
    assert [o['value'] for o in field['options']] == [0, 1, 2, 3, 4]
    defaults = from_config(Config())
    assert defaults['hold_model'] == 4                 # new runs: matched after the price run (owner, 2026-10-30)
    settings = normalize({'hold_model': 1}, defaults)
    assert apply(Config(), settings).hold_model == 1
    assert apply(Config(), normalize({}, defaults)).hold_model == 0      # a run saved before the setting: random pick


def test_the_hold_floor_keeps_only_the_large_residuals():
    """The slower-half setting works with the regression: the residual comes from the upper half, so no hold is
    shorter than the model hold with the median residual, and the floor 0 draw is unchanged."""
    x = (0.5, 0.2, 0.3, 4.0, 3.0, 3.5, 0.0)
    median = sorted(hold_model.RESIDUALS)[len(hold_model.RESIDUALS) // 2]
    lowest = int(round(min(hold_model.CAP_MS, 172 + math.exp(predict(x) + median)) * 1000))
    holds = [hold_us(x, MARKET.slug, 'Up|BUY', START + k, D('0.5')) for k in range(200)]
    assert min(holds) >= lowest and len(set(holds)) > 20
    assert all(hold_us(x, MARKET.slug, 'Up|BUY', START + k, 0) == expected_hold_us(x, 'Up|BUY', START + k)
               for k in range(50))
