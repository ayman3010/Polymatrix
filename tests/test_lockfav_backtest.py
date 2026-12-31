"""Locked favourite taker (strategies/lockfav) on a synthetic feed: the signal comes from the Chainlink reports in
the last minute, the order goes at the ask when it is under the cap, one attempt per window, and the compiled
feed gives the same signals as the full feed."""
from dataclasses import replace
from decimal import Decimal as D

from server.backtesting.infra.data import market_from_slug
from server.backtesting.infra.engine import Journal, Simulator
from server.backtesting.infra.policy import LocalDataPolicy
from server.backtesting.infra.strategy_catalog import normalize_parameters
from server.backtesting.infra.strategy_graph import execution_settings
from server.backtesting.infra.types import SECOND, utc_us
from server.backtesting.strategies.lockfav.lockfav_rules import LockFav, compile_lockfav_feed
from tests.test_staleask_backtest import S, BASE, chainlink, binance, book

MARKET = market_from_slug(f'btc-updown-5m-{S // SECOND}')
CONFIG = replace(execution_settings('lockfav', 'book_first'), taker_delay_us=200_000, book_fresh_us=600 * SECOND,
                 underlying_offset_us=0)
E = MARKET.end_us


def simulate(jumps, books, **params):
    strategy = LockFav([MARKET], **normalize_parameters('lockfav', params))
    events = sorted([*chainlink(jumps), *binance(jumps), *books], key=lambda e: e.key)
    sim = Simulator([MARKET], strategy, CONFIG, MARKET.start_us, MARKET.end_us, journal=Journal(None),
                    access_policy=LocalDataPolicy(MARKET.start_us, MARKET.end_us), client_top_of_book_only=True)
    sim.run(iter(events), [])
    return sim, strategy


def test_locked_up_buys_the_up_ask_under_the_cap_once():
    up = book(S + SECOND, 1, ((D('0.97'), D('1000')),), ((D('0.96'), D('1000')),))
    sim, strategy = simulate({S + 10 * SECOND: BASE + 80}, [up])
    sent = [r for r in strategy.records if r['status'] == 'sent']
    assert len(sent) == 1 and sent[0]['side'] == 'U' and sent[0]['fair'] >= 0.999
    assert E - 60 * SECOND <= sent[0]['decision_us'] < E - SECOND
    assert sent[0]['limit'] == 0.97
    fills = [o for o in sim.broker.orders.values() if o.filled > 0]
    assert len(fills) == 1 and float(fills[0].filled) == 5
    # every later signal of the window is dropped: one attempt
    assert all(r['status'] == 'sent' for r in strategy.records)


def test_ask_over_the_cap_is_not_bought_and_the_window_is_not_done():
    up = book(S + SECOND, 1, ((D('0.99'), D('1000')),), ((D('0.98'), D('1000')),))
    sim, strategy = simulate({S + 10 * SECOND: BASE + 80}, [up])
    assert strategy.records and all(r['status'] == 'ask_over_cap' for r in strategy.records)
    assert not sim.broker.orders


def test_locked_down_buys_the_down_side():
    down = book(S + SECOND, 1, ((D('0.05'), D('1000')),), ((D('0.03'), D('1000')),))   # Up ask 5c: Down ask 97c
    sim, strategy = simulate({S + 10 * SECOND: BASE - 80}, [down])
    sent = [r for r in strategy.records if r['status'] == 'sent']
    assert len(sent) == 1 and sent[0]['side'] == 'D'
    assert next(iter(sim.broker.orders.values())).intent.outcome == 'Down'


def test_no_signal_when_the_window_is_not_locked():
    up = book(S + SECOND, 1, ((D('0.55'), D('1000')),), ((D('0.45'), D('1000')),))
    _, strategy = simulate({}, [up])
    assert not strategy.records


def test_compiled_feed_matches_the_full_feed():
    jumps = {S + 10 * SECOND: BASE + 80}
    refs = sorted(chainlink(jumps), key=lambda e: e.key)
    params = normalize_parameters('lockfav', {})
    compiled = compile_lockfav_feed([MARKET], refs, inbound_us=0, underlying_offset_us=0, parameters=params)
    full = LockFav([MARKET], **params)
    wanted = []
    for event in refs:
        for slug in full.observe_feed(event, event.receipt_us):
            side, fair, _ = full.windows[slug].candidates.pop()
            wanted.append((event.receipt_us, slug, side, round(fair, 9)))
    got = [(e.receipt_us, slug, side, round(fair, 9)) for e in compiled for slug, side, fair in e.compiled_candidates]
    assert got == wanted and len(got) > 30
