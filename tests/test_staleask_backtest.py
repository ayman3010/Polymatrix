"""Synthetic checks of the stale-ask strategy in the backtest engine: Binance move -> decision -> FAK fill at the
book after the hold; no look-ahead; the buys / buy_gap_s / alternate gates.

Run with the server environment:  server/.venv/bin/python -m pytest tests -q
"""
from dataclasses import replace
from decimal import Decimal as D

from server.backtesting.infra.binance import FEED_AGE_US, _event as binance_event
from server.backtesting.infra.data import market_from_slug
from server.backtesting.infra.engine import Journal, Simulator
from server.backtesting.infra.policy import LocalDataPolicy
from server.backtesting.infra.strategy_catalog import normalize_parameters
from server.backtesting.infra.strategy_graph import execution_settings
from server.backtesting.infra.types import SECOND, Event, utc_us
from server.backtesting.strategies.staleask.staleask_rules import StaleAsk

S = utc_us('2026-10-24T12:00:00Z')
MARKET = market_from_slug(f'btc-updown-5m-{S // SECOND}')
HOLD_US = 200_000
# No extra Chainlink delay here: the synthetic reports carry their own receive times.
CONFIG = replace(execution_settings('staleask', 'book_first'), taker_delay_us=HOLD_US, book_fresh_us=600 * SECOND,
                 underlying_offset_us=0)
BASE = 100_000.0


def level_at(jumps, t):
    level = BASE
    for when in sorted(jumps):
        if when <= t:
            level = jumps[when]
    return level


def chainlink(jumps):
    """One spot report a second at the Binance level (with a small alternation) and one TWAP60 report, both
    received 1 s after observation."""
    events = []
    for obs in range(S // SECOND - 400, S // SECOND + 300):
        price = D(str(level_at(jumps, obs * SECOND) + (0.5 if obs % 2 else -0.5)))
        rcv = (obs + 1) * SECOND
        events.append(Event(rcv, obs * SECOND, 'cl/spot', obs, 'spot', asset='btc', price=price))
        events.append(Event(rcv, obs * SECOND, 'cl/twap', obs, 'twap60', asset='btc', price=D(str(BASE))))
    return events


def binance(jumps):
    """A trade every 200 ms from S - 60 s, with a small alternation; `jumps` maps a trade time (us) to a new level."""
    events, level, row = [], BASE, 0
    for t in range(S - 60 * SECOND, S + 290 * SECOND, 200_000):
        level = jumps.get(t, level)
        row += 1
        events.append(binance_event(t + FEED_AGE_US, t, 'binance:BTCUSDT', row, 'btc', level + 0.01 * (row % 2)))
    return events


def book(t, row, asks, bids):
    return Event(t, t, 'l2', row, 'book', market=MARKET.slug, asset='btc', bids=tuple(bids), asks=tuple(asks))


def delta(t, row, side, price, size):
    return Event(t, t, 'l2', row, 'delta', market=MARKET.slug, asset='btc', side=side, price=D(price), size=D(size))


STATIC = book(S + SECOND, 1, ((D('0.55'), D('1000')),), ((D('0.45'), D('1000')),))


def simulate(jumps, books=(STATIC,), config=CONFIG, **params):
    strategy = StaleAsk([MARKET], **normalize_parameters('staleask', params))
    events = sorted([*chainlink(jumps), *binance(jumps), *books], key=lambda e: e.key)
    sim = Simulator([MARKET], strategy, config, MARKET.start_us, MARKET.end_us, journal=Journal(None),
                    access_policy=LocalDataPolicy(MARKET.start_us, MARKET.end_us), client_top_of_book_only=True)
    sim.run(iter(events), [])
    return sim, strategy


EARLY = S + 100 * SECOND     # the test moves; later fair moves of the toy price series are not checked


def sent(strategy):
    return [r for r in strategy.records if r['status'] == 'sent' and r['decision_us'] < EARLY]


def test_binance_move_decides_at_receipt_and_fills_on_the_book_after_the_hold():
    jump = S + 60 * SECOND
    decision = jump + FEED_AGE_US                   # the update is received 107 ms after the trade
    arrival = decision + CONFIG.compute_us + CONFIG.outbound_us
    # The 55c ask is gone before the order arrives and a 60c ask is shown until the hold ends: the order must fill
    # at 60c, the book at arrival + hold, not at the decision's 55c.
    books = (STATIC, delta(decision + 5_000, 2, 'SELL', '0.55', '0'), delta(decision + 5_000, 3, 'SELL', '0.60', '50'),
             delta(arrival + HOLD_US + 50_000, 4, 'SELL', '0.60', '0'))
    sim, strategy = simulate({jump: BASE + 15}, books)
    (record,) = sent(strategy)
    assert record['side'] == 'U' and record['decision_us'] == decision and record['ask_at_decision'] == 0.55
    assert record['fair'] - record['fair_before'] >= 0.05 and record['limit'] >= 0.60
    order = next(iter(sim.broker.orders.values()))
    assert order.intent.tif == 'FAK' and order.intent.side == 'BUY' and order.intent.outcome == 'Up'
    assert order.submitted_us == decision and order.arrival_us == arrival
    fills = [r for r in sim.journal.records if r['kind'] == 'fill']
    assert [(f['time_us'], f['price']) for f in fills if f['time_us'] < EARLY] == [(arrival + HOLD_US, D('0.60'))]
    assert fills[0]['fee'] == (fills[0]['size'] * D('0.07') * D('0.60') * D('0.40')).quantize(D('0.00001'))
    assert record['outcome'] is None or record['outcome'] == 'filled'


def test_no_look_ahead_on_the_feed_or_the_book():
    jump = S + 60 * SECOND
    decision = jump + FEED_AGE_US
    # A cheaper ask that appears 1 ms after the decision must not be used by it: the ask at the decision is above
    # the limit, so nothing is sent.
    books = (book(S + SECOND, 1, ((D('0.99'), D('1000')),), ((D('0.45'), D('1000')),)),
             delta(decision + 1_000, 2, 'SELL', '0.50', '100'))
    sim, strategy = simulate({jump: BASE + 15}, books)
    decisions = [r for r in strategy.records if r['side'] == 'U']
    assert decisions and decisions[0]['decision_us'] == decision and decisions[0]['ask_at_decision'] == 0.99
    assert decisions[0]['status'] == 'no_stale_ask'
    assert all(o.submitted_us > decision for o in sim.broker.orders.values())
    # Every decision comes at or after the receive time of the Binance update that made it.
    assert all(r['decision_us'] >= r['receive_us'] == r['binance_event_us'] + FEED_AGE_US for r in strategy.records)


UDU = {S + 60 * SECOND: BASE + 15, S + 70 * SECOND: BASE - 15, S + 80 * SECOND: BASE + 15}
UU = {S + 60 * SECOND: BASE + 15, S + 64 * SECOND: BASE, S + 70 * SECOND: BASE + 15}


def test_one_buy_per_side_by_default():
    _, strategy = simulate(UU)
    assert [r['side'] for r in sent(strategy)] == ['U']
    # The second Up move is a decision too, but the side has its one buy: no record, no order.
    assert len([r for r in strategy.records if r['side'] == 'U' and r['decision_us'] < EARLY]) == 1


def test_buys_and_gap():
    _, two = simulate(UU, buys=2, buy_gap_s=0)
    assert [r['side'] for r in sent(two)] == ['U', 'U']
    _, gap = simulate(UU, buys=2, buy_gap_s=60)
    assert [r['side'] for r in sent(gap)] == ['U']        # the second Up move comes 10 s after the first buy


def test_alternate_sides_take_turns():
    _, plain = simulate(UDU, buys=2, buy_gap_s=60)
    assert [r['side'] for r in sent(plain)] == ['U', 'D']  # the last Up move is inside the 60 s gap
    _, alternate = simulate(UDU, buys=2, buy_gap_s=60, alternate=1)
    assert [r['side'] for r in sent(alternate)] == ['U', 'D', 'U']
    _, repeat = simulate(UU, buys=2, buy_gap_s=0, alternate=1)
    assert [r['side'] for r in sent(repeat)] == ['U']      # after an Up buy only a Down buy may come next


def test_ask_age_and_quiet_book_filters():
    """min_ask_age_s: an ask level that appeared 0.3 s before the decision is logged as fresh_ask, one that rested
    1 s is bought. min_book_events: a book with no level change in the 500 ms before the decision is quiet_book,
    one with three changes is bought. Every line carries the age and the count."""
    jump = S + 60 * SECOND
    decision = jump + FEED_AGE_US
    # Ages and counts are on the strategy's own clock: a level is as old as its delivery (venue receipt plus the
    # data delay, 6 ms here), as the live bot measures it on its own receive time.
    fresh = (STATIC, delta(decision - 300_000, 2, 'SELL', '0.55', '0'), delta(decision - 300_000, 3, 'SELL', '0.54', '50'))
    rested = (STATIC, delta(decision - SECOND - 10_000, 2, 'SELL', '0.55', '0'), delta(decision - SECOND - 10_000, 3, 'SELL', '0.54', '50'))
    _, strategy = simulate({jump: BASE + 15}, fresh, min_ask_age_s=1)
    (record,) = [r for r in strategy.records if r['side'] == 'U' and r['decision_us'] < EARLY]
    assert record['status'] == 'fresh_ask' and record['ask_at_decision'] == 0.54 and record['ask_age_ms'] == 294.0
    assert record['min_ask_age'] == 1 and record['book_events'] == 2          # the two deltas, 294 ms before
    _, strategy = simulate({jump: BASE + 15}, rested, min_ask_age_s=1)
    (record,) = sent(strategy)
    assert record['ask_age_ms'] == 1004.0 and record['book_events'] == 0
    # With a 600 ms data delay the strategy's book lags the venue's: the deltas the venue saw 0.8 s before the
    # decision reach the strategy 0.2 s before it, so they are inside its 500 ms window and the ask is 0.2 s old.
    slow = replace(CONFIG, inbound_us=600_000)
    lagged = (STATIC, delta(decision - 800_000, 2, 'SELL', '0.55', '0'), delta(decision - 800_000, 3, 'SELL', '0.54', '50'),
              delta(decision - 790_000, 4, 'BUY', '0.30', '5'))
    _, strategy = simulate({jump: BASE + 15}, lagged, slow, min_ask_age_s=1, min_book_events=3)
    record = next(r for r in strategy.records if r['side'] == 'U' and r['decision_us'] < EARLY)
    assert record['status'] == 'fresh_ask' and record['ask_age_ms'] == 200.0 and record['book_events'] == 3
    busy = (STATIC, *(delta(decision - 200_000 + k * 50_000, 2 + k, 'BUY', f'0.{30 + k}', '5') for k in range(3)))
    _, strategy = simulate({jump: BASE + 15}, (STATIC,), min_book_events=3)
    (record,) = [r for r in strategy.records if r['side'] == 'U' and r['decision_us'] < EARLY]
    assert record['status'] == 'quiet_book' and record['book_events'] == 0 and record['min_book_events'] == 3
    _, strategy = simulate({jump: BASE + 15}, busy, min_book_events=3)
    (record,) = sent(strategy)
    assert record['book_events'] == 3 and record['ask_age_ms'] >= 59_000.0        # the static 55c ask from S + 1 s


def test_job_modules_import():
    """The Simulate and Strategy tabs run these modules in a subprocess."""
    import importlib
    for name in ('batch', 'backtest_jobs', 'strategy_graph', 'strategy_catalog'):
        importlib.import_module(f'server.backtesting.infra.{name}')


def test_vol_scale_reaches_the_replayed_fair():
    """vol_scale 1.4: the replay computes the bot's fair with the wider volatility (nearer 50c on the same jump)
    and records the factor; without the setting the factor is 1."""
    jump = S + 60 * SECOND
    _, plain = simulate({jump: BASE + 15})
    _, wide = simulate({jump: BASE + 15}, vol_scale=1.4)
    first = lambda strategy: next(r for r in strategy.records if r['side'] == 'U')
    assert first(plain)['vol_scale'] == 1.0 and first(wide)['vol_scale'] == 1.4
    assert 0.5 < first(wide)['fair'] < first(plain)['fair']


def test_binance_feed_keeps_each_coin_on_its_own_updates():
    import numpy as np
    from server.backtesting.infra.binance import BinanceFeed
    feed = BinanceFeed(None, ('btc', 'eth'), S, S + SECOND)
    feed._arrays = {'btc': (np.array([S, S + 2]), np.array([1.0, 2.0])),
                    'eth': (np.array([S + 1]), np.array([3.0]))}
    assert [(e.asset, e.source, e.price) for e in feed.events()] == [
        ('btc', 'binance:BTCUSDT', 1.0), ('eth', 'binance:ETHUSDT', 3.0), ('btc', 'binance:BTCUSDT', 2.0)]


def test_retry_at_fair_sends_one_more_fak_when_the_first_buys_nothing():
    """The 55c ask is taken during the first order's hold, and a new ask at the fair value stays: the first FAK is
    killed; with retry_at_fair the bot sends one more FAK at once (at the answer), capped at the decision's fair
    value, and it fills. Without the setting, nothing more is sent."""
    jump = S + 60 * SECOND
    decision = jump + FEED_AGE_US
    _, probe = simulate({jump: BASE + 15})
    fair = sent(probe)[0]['fair']
    from server._workers.services.strategies.lab import stale_ask
    at_fair = stale_ask.limit_price(fair, 0.0)
    assert at_fair > sent(probe)[0]['limit']
    arrival = decision + CONFIG.compute_us + CONFIG.outbound_us
    books = (STATIC, delta(arrival + 50_000, 2, 'SELL', '0.55', '0'),        # taken during the hold
             delta(arrival + 50_000, 3, 'SELL', f'{at_fair:.2f}', '50'))
    sim, strategy = simulate({jump: BASE + 15}, books, retry_at_fair=1)
    first, retry = [r for r in strategy.records if r['side'] == 'U' and r['decision_us'] < EARLY]
    assert (first.get('attempt', 1), first['outcome']) == (1, 'no_match')
    assert retry['attempt'] == 2 and retry['status'] == 'sent' and retry['outcome'] == 'filled'
    assert retry['limit'] == at_fair and retry['margin'] == 0.0 and retry['fair'] == first['fair']
    assert retry['decision_us'] >= arrival + HOLD_US + CONFIG.ack_us           # at the answer of the killed FAK
    first_order, retry_order = [o for o in sim.broker.orders.values() if o.submitted_us < EARLY]
    assert retry_order.submitted_us == retry['decision_us'] and retry_order.intent.limit == D(f'{at_fair:.2f}')
    fills = [r for r in sim.journal.records if r['kind'] == 'fill' and r['time_us'] < EARLY]
    assert [f['price'] for f in fills] == [D(f'{at_fair:.2f}')]
    _, plain = simulate({jump: BASE + 15}, books)
    assert [(r['status'], r['outcome']) for r in plain.records if r['side'] == 'U' and r['decision_us'] < EARLY] == [
        ('sent', 'no_match')]


def test_perp_feed_and_move_event():
    """Feed 2 with event_move_bp: the replay decides on the perp's own 1 s move (no fair value before the event),
    as LabStrategy._stale_ask_event; a move under the setting makes no decision. Feed 1 has no replay data."""
    import pytest
    from server.backtesting.infra.strategy_graph import feed_market
    jump = S + 60 * SECOND
    _, big = simulate({jump: BASE + 30}, feed=2, event_move_bp=2.7)      # +3 bp
    (record,) = sent(big)
    assert record['side'] == 'U' and record['fair_before'] is None and record['decision_us'] == jump + FEED_AGE_US
    assert big.stream == 'perp_spot' and big.feed == 'perp'
    _, small = simulate({jump: BASE + 15}, feed=2, event_move_bp=2.7)    # +1.5 bp
    assert not [r for r in small.records if r['decision_us'] < EARLY]
    with pytest.raises(ValueError):
        StaleAsk([MARKET], **normalize_parameters('staleask', {'feed': 1}))
    assert feed_market('staleask', normalize_parameters('staleask', {'feed': 2})) == 'perp'
    assert feed_market('staleask', normalize_parameters('staleask', {})) == 'spot'


def test_perp_feed_reads_market_trades_only(tmp_path):
    import gzip
    import json
    from server.backtesting.infra.binance import BinanceFeed
    folder = tmp_path / 'raw' / '2026-10-24'
    folder.mkdir(parents=True)
    rows = [(S // 1000 + 10, '100.0', 'MARKET'), (S // 1000 + 20, '90.0', 'INSURANCE_FUND'),
            (S // 1000 + 30, '101.0', 'MARKET')]
    with gzip.open(folder / 'perp_BTCUSDT_trade_20261024T12_1.jsonl.gz', 'wt') as stream:
        for t, p, x in rows:
            stream.write(json.dumps({'r': t * 1000, 'd': {'e': 'trade', 'T': t, 'p': p, 'X': x}}) + '\n')
    feed = BinanceFeed(tmp_path, ('btc',), S, S + 60 * SECOND, market='perp')
    times, prices = feed.load('btc')
    assert prices.tolist() == [100.0, 101.0] and times.tolist() == [S + 10_000, S + 30_000]
    assert not BinanceFeed(tmp_path, ('btc',), S, S + 60 * SECOND).record_files()
