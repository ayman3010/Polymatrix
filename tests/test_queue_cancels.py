"""Maker queue model: cancels ahead of a resting bid move it up (config.queue_cancels).

Run with the server environment:  server/.venv/bin/python -m pytest tests -q
"""
from dataclasses import replace
from decimal import Decimal as D

from server.backtesting.infra.strategy_graph import execution_settings
from server.backtesting.infra.types import SECOND, Event, OrderIntent

from test_simulator_realism import FAST, MARKET, START, book, delta, filled, simulate

ASKS = ((D('0.50'), D('20')),)


def trade(t, row, price, size, side='SELL'):
    return Event(t, t, 'trades', row, 'trade', market=MARKET.slug, asset='btc', side=side, price=D(price), size=D(size))


def bid(size, limit):
    return OrderIntent(MARKET.slug, 'BUY', D(size), D(limit), tif='GTC', post_only=True)


def run(events, config):
    sim, _, _ = simulate([book(START + 500_000, 1, ASKS)] + events, {START + SECOND: [bid(10, '0.40')]}, config)
    return filled(sim)


def test_without_cancels_only_prints_move_the_bid_up():
    # 100 ahead; half of it cancels, then 55 print: the bid is still behind the other 45.
    events = [delta(START + 2 * SECOND, 2, 'BUY', '0.40', '50'), trade(START + 3 * SECOND, 3, '0.40', '55')]
    assert run(events, FAST) == [D('0')]


def test_cancels_ahead_move_the_bid_up_pro_rata():
    events = [delta(START + 2 * SECOND, 2, 'BUY', '0.40', '50'), trade(START + 3 * SECOND, 3, '0.40', '55')]
    assert run(events, replace(FAST, queue_cancels=True)) == [D('5')]


def test_a_drop_the_prints_explain_is_not_also_cancels():
    # The level drops by the 30 that printed in the same update: 70 stay ahead, so a later print of 75 fills 5.
    t = START + 2 * SECOND
    events = [delta(t, 2, 'BUY', '0.40', '70'), trade(t, 3, '0.40', '30'), trade(START + 3 * SECOND, 4, '0.40', '75')]
    assert run(events, replace(FAST, queue_cancels=True)) == [D('5')]


def test_join_fraction_and_cancels_together():
    # Joins behind half of the 100 shown; 40 of 100 cancel, so 30 stay ahead.
    events = [delta(START + 2 * SECOND, 2, 'BUY', '0.40', '60'), trade(START + 3 * SECOND, 3, '0.40', '34')]
    assert run(events, replace(FAST, queue_cancels=True, queue_ahead_fraction=D('0.5'))) == [D('4')]


def test_queue_settings_reach_the_config_and_saved_runs_keep_prints_only():
    config = execution_settings('staleask', 'book_first', execution={'queue_model': 1, 'queue_ahead_pct': 50})
    assert (config.queue_cancels, config.queue_ahead_fraction) == (True, D('0.5'))
    assert execution_settings('staleask', 'book_first', execution={}).queue_cancels is False
