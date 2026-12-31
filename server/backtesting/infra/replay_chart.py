"""One-market chart of a maker replay (strategies/spot10/spot10_replay.py: spot10, pairladder, fav90, signalbid).

The replay runs the paper bot's own rule and paper fill model on PMData books and prints, not the engine, so it
has no engine trace. This module writes the same files as a one-market engine run (summary.json, manifest.json,
web_result.json in the shape of web_result.py), so the Strategy chart shows the book, the bids and the fills."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from . import execution_settings as execution_overrides
from .binance import BinanceFeed, default_root
from .data import PMDataReader, write_json
from .provenance import source_hashes
from .strategy_catalog import normalize_parameters
from .types import SECOND, utc_us
from .web_result import (POST_MARKET_SECONDS, _hold_price_through, _local_settlement, _merge_price_rows,
                         _post_close_prices, display_sample)

# The rules read up to 300 s of Binance history (the 5-minute sigma), so the chart run loads Binance from 6
# minutes before the open; the batch replay has the earlier markets' history instead.
BINANCE_WARMUP_US = 360 * SECOND


def replay_inputs(market, guard, data_root, binance_root=None):
    """(reader, feed) with every source the chart run reads recorded, the same for the job spec and the run."""
    reader = PMDataReader(Path(data_root), [market], guard)
    if reader.market_file(market, 'l2') is None:
        raise FileNotFoundError('No local L2 data for this market')
    reader.record_reference_prices()
    reader.market_file(market, 'trades')
    feed = BinanceFeed(Path(binance_root) if binance_root else default_root(), (market.asset,),
                       market.start_us - BINANCE_WARMUP_US, guard.end_us)
    feed.record_files()
    return reader, feed


def _quote(t_us, bid, ask):
    both = bid is not None and ask is not None
    return {'t': t_us / 1000, 'bestBid': bid, 'bestAsk': ask,
            'mid': (bid + ask) / 2 if both else bid if bid is not None else ask,
            'spread': ask - bid if both else None}


def _top(book):
    return (float(book['bids'][0][0]) if book['bids'] else None, float(book['asks'][0][0]) if book['asks'] else None)


def chart_payload(market, row, fills, placements, trace, reference, summary):
    """The web_result.py payload from the replay of one market."""
    winner = None if row['winner'] is None else row['winner'].lower()
    pnl, trades, books = {'up': 0.0, 'down': 0.0}, [], {}
    placed = {p['key']: p for p in placements}
    for index, f in enumerate(fills):
        out, oid = f['outcome'].lower(), f"{f['order_id']}:{index}"
        pnl[out] += f['size'] * ((1 if winner == out else 0) - f['price']) + summary['rebate_per_fill'][index]
        p = placed[f['order_id']]
        books[oid] = {'decision': {**p['book'], 'receipt_us': p['time_us']},
                      'execution': {**f['book'], 'receipt_us': f['time_us']},
                      'decision_us': p['time_us'], 'execution_us': f['time_us']}
        trades.append({**_quote(f['time_us'], *_top(f['book'])), 'id': oid, 'outcome': out, 'side': 'BUY',
                       'price': f['price'], 'size': f['size'], 'usdcSize': f['price'] * f['size'],
                       'liquidity': 'maker', 'mismatch': False,
                       'diagnostics': {'through': f['through'], 'print_price': f['print_price']}})
    attempts = []
    for p in placements:
        status = 'filled' if p['filled'] >= p['shares'] - 1e-9 else 'partially_filled' if p['filled'] > 0 else 'cancelled'
        attempts.append({'order_id': p['key'], 'outcome': 'Up' if p['tok'] == 'U' else 'Down', 'side': 'BUY',
                         'limit': str(p['price']), 'size': str(p['shares']), 'time_us': p['time_us'],
                         'status': status, 'reason': None, 'filled_shares': p['filled']})
    keep = [f['time_us'] / 1000 for f in fills]
    quotes = display_sample([_quote(*q) for q in trace.get('quotes', ()) if q[0] >= market.start_us - 60 * SECOND],
                            lambda r: r['mid'], keep)
    chart_end_ms = market.end_us / 1000 + POST_MARKET_SECONDS * 1000
    if quotes and quotes[-1]['t'] < chart_end_ms:
        quotes.append({**quotes[-1], 't': chart_end_ms})
    spot_tail, twap_tail = _post_close_prices(market, market.end_us / 1000, chart_end_ms)
    refs = {name: display_sample(rows, lambda r: r['price'], keep) for name, rows in reference.items()}
    open_price, close_price = _local_settlement(market)
    return {'summary': {k: v for k, v in summary.items() if k != 'rebate_per_fill'},
            'diagnostics': {'flagged_fills': 0, 'flagged_notional': 0.0, 'affected_positions': [],
                            'affected_position_pnl': 0.0 if winner else None, 'mismatch_decisions': 0},
            'books': books, 'attempts': attempts,
            'replay': {'market': {'slug': market.slug, 'title': market.slug, 'startMs': market.start_us / 1000,
                                  'chartStartMs': market.start_us / 1000 - 60_000, 'endMs': market.end_us / 1000,
                                  'chartEndMs': chart_end_ms, 'openPrice': open_price, 'closePrice': close_price},
                       'quotes': quotes,
                       'spot': _hold_price_through(_merge_price_rows(refs['spot'], spot_tail), chart_end_ms),
                       'twap': _hold_price_through(_merge_price_rows(refs['twap60'], twap_tail), chart_end_ms),
                       'trades': trades, 'pnl': {**pnl, 'total': pnl['up'] + pnl['down']},
                       'source': 'backtesting', 'preserveGaps': True}}


def _reference(reader, market):
    """Chainlink spot and TWAP60 at their PMData receipt, from 60 s before the open to the end."""
    out = {'spot': [], 'twap60': []}
    for event in reader.reference_events():
        if event.asset == market.asset and market.start_us - 60 * SECOND <= event.receipt_us < market.end_us:
            out['spot' if event.kind == 'spot' else 'twap60'].append(
                {'t': event.receipt_us / 1000, 'price': float(event.price)})
    return out


def run(market, strategy, output, guard, config, parameters, data_root, binance_root=None):
    from ..strategies.spot10 import spot10_replay
    parameters = normalize_parameters(strategy, parameters)
    reader, feed = replay_inputs(market, guard, data_root, binance_root)
    row, fills, placements, trace = spot10_replay.run_one(
        market, reader, feed, parameters, strategy_id=strategy, cancels_ahead=config.queue_cancels,
        ahead_fraction=float(config.queue_ahead_fraction))
    reference = _reference(reader, market)
    reader.verify_sources()
    output = Path(output)
    output.mkdir(parents=True)
    summary = {'parameters': parameters, 'market': market.slug, 'strategy': strategy, 'orders': len(placements),
               'fills': len(fills), 'winner': row['winner'] or 'unresolved', 'pnl_net': row['pnl_lower'],
               'fees': 0.0, 'rebates': row['rebates'], 'shares': str(round(row['filled_shares'], 6)),
               'missing_files': reader.missing, 'book_policy': config.book_policy,
               'execution': execution_overrides.from_config(config),
               'rebate_per_fill': [spot10_replay.rebate(f['size'], f['price']) for f in fills],
               'note': f'Replay of the paper maker btc_lab_{strategy}_5m on this market (strategies/spot10/'
                       'spot10_replay.py): the bot\'s rule and paper fill model on a 0.1 s clock, the live post and cancel delays, '
                       'no fee, paper maker rebate. Binance from 6 minutes before the open. Unknown settlement uses '
                       'the lower P&L bound.'}
    payload = chart_payload(market, row, fills, placements, trace, reference, summary)
    write_json(output / 'summary.json', payload['summary'])
    write_json(output / 'manifest.json', {'config': asdict(config), 'source_hashes': {**reader.sources, **feed.sources},
                                          'strategy_source': 'server/backtesting/strategies/spot10/spot10_replay.py',
                                          'infra_hashes': source_hashes(), 'strategy_inputs': {},
                                          'final_holdout_opened': market.end_us > utc_us('2026-09-14T00:00:00Z'),
                                          'summary': payload['summary']})
    write_json(output / 'web_result.json', payload)
    return output
