"""Render a single-market strategy simulation, using only causal strategy views."""
from __future__ import annotations

from .provenance import source_hashes

import argparse
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
import importlib
import json
from pathlib import Path

from ..strategies.staleask.staleask_rules import STRATEGY_ID as STALEASK_ID, StaleAsk
from ..strategies.lockfav.lockfav_rules import STRATEGY_ID as LOCKFAV_ID, LockFav
from .binance import BinanceFeed, default_root
from .config import Config
from .strategy_catalog import normalize_parameters
from .data import PMDataReader, digest, market_from_slug, write_json
from .engine import Journal, Simulator
from .policy import LocalDataPolicy
from .types import SECOND, OrderIntent, utc_us
from . import execution_settings as execution_overrides

ROOT = Path(__file__).resolve().parents[3]
# Strategy id -> constructor(markets, **parameters).
BUILTINS = {STALEASK_ID: StaleAsk, LOCKFAV_ID: LockFav}
# Strategies with their own replay (infra/batch.py run_replay), not the engine; their one-market chart is
# infra/replay_chart.py.
REPLAYS = frozenset({'spot10', 'pairladder', 'fav90', 'signalbid'})
# The bots read Chainlink from the Polymarket relay (age p50 1.5 s); PMData received the same reports about 0.5 s
# sooner (p50 1.03 s). Against the stale-ask paper twins of Oct 24 (990 decisions), an extra 350 ms gave the best
# agreement (89% of decisions within 100 ms; 0 ms: 74%, 470 ms: 85%, 600 ms: 73%).
CHAINLINK_RELAY_EXTRA_US = 350_000


def execution_settings(strategy_id, book_policy, decision_mode=None, execution=None):
    """Execution configuration shared by chart, batch and job submission.

    `execution` holds the user's delay/fee/depth settings; omitted keys keep the
    strategy family's defaults.
    """
    config = _family_config(strategy_id, book_policy, decision_mode)
    if execution is None:
        return config
    settings = execution_overrides.normalize(execution, execution_overrides.from_config(config))
    return execution_overrides.apply(config, settings)


def _family_config(strategy_id, book_policy, decision_mode=None):
    if book_policy not in ('book_first', 'strict'):
        raise ValueError('Unknown execution policy')
    if strategy_id not in BUILTINS and strategy_id not in REPLAYS:
        raise ValueError('Unknown strategy')
    if decision_mode is not None:
        raise ValueError('Decision mode is not a setting of this strategy')
    # Decisions come from the feed (StaleAsk.observe_feed), not from a clock or from every book update. The
    # measured delays are the Config defaults; the strategy reads the whole book, the venue walks every level.
    return replace(Config(), book_policy=book_policy, buffer_us=0, decision_on_clock=False,
                   decision_on_delivery=False, underlying_offset_us=CHAINLINK_RELAY_EXTRA_US)


def feed_market(strategy, parameters):
    """The Binance market of the strategy's feed setting: "perp" for a stale-ask feed 2, else "spot"."""
    if strategy != 'staleask':
        return 'spot'
    from ..strategies.staleask.staleask_rules import stale_ask
    return 'perp' if stale_ask.spot_feed_for(parameters or {}) == 'perp' else 'spot'


def feed_events(reader, market_list, policy, config, binance_root=None, market='spot'):
    """(events, Binance feed): each market's books over its whole window (from the last snapshot before it, with
    the venue incident envelopes), the Chainlink reports and the Binance updates, in receipt order."""
    import heapq
    feed = BinanceFeed(Path(binance_root) if binance_root else default_root(),
                       tuple(sorted({m.asset for m in market_list})), policy.start_us, policy.end_us, market=market)
    books = reader.quote_events(windows={m.slug: (m.start_us, m.end_us) for m in market_list},
                                inbound_us=config.inbound_us)
    return heapq.merge(books, reader.reference_events(), feed.events(), key=lambda e: e.key), feed


def access_policy(market, strategy=None):
    policy = LocalDataPolicy(market.start_us, market.end_us)
    policy.market(market)
    return policy


def display_quote(book):
    """Replay display convention; executable depth and validity stay unchanged."""
    if book is None or book.reason == 'stale':
        return {'bid': None, 'ask': None}
    # Snapshots have depth but no reported BBO. Zero means an absent side,
    # matching Replay's quote_from_row rather than averaging it as a price.
    bid = book.reported_bid or (book.bids[0][0] if book.bids else None)
    ask = book.reported_ask or (book.asks[0][0] if book.asks else None)
    return {'bid': bid, 'ask': ask}


def display_mid(quote):
    bid, ask = quote['bid'], quote['ask']
    return (bid + ask) / 2 if bid is not None and ask is not None else bid if bid is not None else ask


class TraceStrategy:
    """Observe the same immutable view as the strategy; no labels or venue state."""
    def __init__(self, strategy, market):
        self.strategy, self.market = strategy, market
        self.points, self.attempts = [], []
        observe = getattr(strategy, 'observe_feed', None)
        if observe is not None:
            self.observe_feed = observe
        self.decide_on_order_end = getattr(strategy, 'decide_on_order_end', False)

    def observe(self, view):
        m = self.market
        if m.start_us - 60*SECOND <= view.now_us < m.end_us:
            point = {'time_us': view.now_us}
            for outcome in ('Up', 'Down'):
                book = view.book(m.slug, outcome)
                point[outcome] = {'bid': book.bids[0][0] if book and book.bids else None,
                                  'ask': book.asks[0][0] if book and book.asks else None,
                                  'valid': bool(book and book.valid),
                                  'reason': book.reason if book else 'no_book',
                                  'mismatch': book.mismatch if book else False,
                                  'bid_error': book.bid_error if book else 0, 'ask_error': book.ask_error if book else 0}
            up = view.book(m.slug)
            # Display-only reported BBO; never substitute it for executable depth.
            point['reported_quote'] = display_quote(up)
            for feed in ('spot', 'twap60'):
                p = view.latest_price(m.asset, feed)
                point[feed] = p.price if p else None
            opening = view.opening(m)
            point['opening_twap'] = opening.price if opening else None
            if self.points and self.points[-1]['time_us'] == view.now_us:
                self.points[-1] = point
            else:
                self.points.append(point)
    def on_decision(self, view):
        self.observe(view)
        m = self.market
        actions = self.strategy.on_decision(view)
        for action in actions:
            if isinstance(action, OrderIntent):
                if action.market != m.slug:
                    raise ValueError('Single-market graph strategy attempted another market')
                self.attempts.append({'time_us': view.now_us, **asdict(action),
                                      'decision_book': asdict(view.book(m.slug))})
        return actions


class ChartSimulator(Simulator):
    """Observe delivered data without adding strategy decision opportunities."""
    def __init__(self, markets, strategy, config, start_us, end_us, **kwargs):
        super().__init__(markets, strategy, config, start_us, end_us, **kwargs)
        self.premarket_observer = self._observe_premarket
        self.last_chart_observation_us = None

    def _deliver(self, now, events):
        super()._deliver(now, events)
        market = self.strategy.market
        # Chart every book update; a Binance or reference-price update alone at most once a second.
        every_update = (now >= self.decision_start_us.get(market.slug, self.start_us)
                        and any(e.kind in {'book', 'delta', 'tick'} for e in events))
        if (self.start_us <= now < self.end_us and
                (every_update or self.last_chart_observation_us is None
                 or now-self.last_chart_observation_us >= SECOND)):
            self.strategy.observe(self._view(now))
            self.last_chart_observation_us = now

    def _observe_premarket(self, now):
        market = self.strategy.market
        if not market.start_us - 60 * SECOND <= now < market.start_us:
            return
        if (self.last_chart_observation_us is not None and
                now-self.last_chart_observation_us < SECOND):
            return
        book = self.client_books[market.slug].view(
            now, self.config, top_only=self.client_top_of_book_only)
        self.strategy.observe(replace(self._view(now), books=((market.slug, book),)))
        self.last_chart_observation_us = now


def render(market, trace, fills, summary, output):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter
    import numpy as np

    fig, axes = plt.subplots(2, 1, figsize=(15, 9), sharex=True, layout='constrained')
    elapsed = lambda t: (t-market.start_us)/SECOND
    x = [elapsed(p['time_us']) for p in trace.points]
    number = lambda p: float(p) if p is not None else np.nan
    colors = {'Up': '#059669', 'Down': '#e11d48'}
    for ax, outcome in zip(axes, ('Up', 'Down')):
        color = colors[outcome]
        bids = [number(p[outcome]['bid'])*100 for p in trace.points]
        asks = [number(p[outcome]['ask'])*100 for p in trace.points]
        mids = [number(display_mid(p['reported_quote'])) * 100 for p in trace.points]
        if outcome == 'Down':
            mids = [100-mid for mid in mids]
        ax.step(x, bids, where='post', color=color, alpha=.5, linewidth=.7, label=f'{outcome} bid')
        ax.step(x, asks, where='post', color=color, alpha=.8, linewidth=.8, linestyle='--', label=f'{outcome} ask')
        ax.step(x, mids, where='post', color=color, linewidth=1.2, label=f'{outcome} reported midpoint')
        blocked = [p for p in trace.points if not p[outcome]['valid']]
        if blocked:
            ax.scatter([elapsed(p['time_us']) for p in blocked], [-3]*len(blocked), marker='|', s=18,
                       color='#d97706', label='Book ineligible under current policy')
        attempts = [a for a in trace.attempts if a['outcome']==outcome]
        if attempts:
            ax.scatter([elapsed(a['time_us']) for a in attempts], [float(a['limit'])*100 for a in attempts],
                       facecolors='none', edgecolors='#374151', marker='o', s=100, zorder=5, label='Order submitted (limit)')
        for side, marker in [('BUY','^'), ('SELL','v')]:
            selected = [f for f in fills if f['outcome']==outcome and f['side']==side]
            if selected:
                ax.scatter([elapsed(f['time_us']) for f in selected], [float(f['price'])*100 for f in selected],
                           color=color, edgecolors='black', marker=marker, s=100, zorder=6, label=f'{side} fill')
                for f in selected:
                    ax.annotate(f"{side} {float(f['size']):g} @ {float(f['price'])*100:g}¢",
                                (elapsed(f['time_us']),float(f['price'])*100),xytext=(-12,20),
                                textcoords='offset points',ha='right',fontsize=9,
                                arrowprops={'arrowstyle':'-','color':color})
        ax.set_ylim(-5,105)
        ax.set_ylabel(f'{outcome} token (¢)')
        ax.grid(alpha=.2)
        usd = ax.twinx()
        for key, label, c in [('spot','Chainlink spot','#7c3aed'),('twap60','TWAP 60s','#0284c7'),
                               ('opening_twap','Opening TWAP (once received)','#f97316')]:
            ys = [number(p[key]) for p in trace.points]
            if any(np.isfinite(ys)):
                usd.step(x, ys, where='post', label=label, color=c, linewidth=1,
                         linestyle='--' if key=='opening_twap' else '-')
        usd.set_ylabel(f'{market.asset.upper()} (USD)')
        usd.yaxis.set_major_formatter(FuncFormatter(lambda value,_: f'${value:,.0f}'))
        handles, labels = ax.get_legend_handles_labels()
        h2,l2 = usd.get_legend_handles_labels()
        ax.legend(handles+h2,labels+l2,loc='upper left',fontsize=7,ncol=3)
    axes[-1].set_xlim(-60,(market.end_us-market.start_us)/SECOND)
    axes[-1].xaxis.set_major_formatter(FuncFormatter(lambda v,_: f'{int(v)//60}:{int(v)%60:02d}'))
    axes[-1].set_xlabel('Elapsed since market start (m:ss); quotes/references at strategy availability, fills at execution')
    start = datetime.fromtimestamp(market.start_us/SECOND,timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    fig.suptitle(f"{summary['strategy']}  |  {market.slug}\n{start}  ·  "
                 f"{summary['orders']} orders / {len(fills)} fills  ·  winner: {summary['winner']}  ·  "
                 f"net P&L: ${float(summary['pnl_net']):+.4f}",fontsize=13)
    fig.savefig(output/'graph.png',dpi=160)
    fig.savefig(output/'graph.svg')
    plt.close(fig)


def run(slug, strategy_spec='staleask', *, output=None, data_root=None, book_policy="book_first", render_plot=True,
        parameters=None, execution=None, binance_root=None):
    if strategy_spec not in BUILTINS and strategy_spec not in REPLAYS:
        raise ValueError('Unknown strategy')
    market = market_from_slug(slug)
    policy = access_policy(market, strategy_spec)  # Guard before any data reads.
    config = execution_settings(strategy_spec, book_policy, execution=execution)
    output = Path(output) if output else ROOT/'server/backtesting/results/strategy_graphs'/slug/strategy_spec
    if strategy_spec in REPLAYS:
        if output.exists():
            raise FileExistsError(f'Output already exists; choose a new --output directory: {output}')
        from . import replay_chart
        return replay_chart.run(market, strategy_spec, output, policy, config, parameters,
                                Path(data_root) if data_root else ROOT/'server/backtesting/data/pmdata', binance_root)
    parameters = normalize_parameters(strategy_spec, parameters)
    strategy = BUILTINS[strategy_spec]([market], **parameters)
    if output.exists():
        raise FileExistsError(f'Output already exists; choose a new --output directory: {output}')
    reader = PMDataReader(Path(data_root) if data_root else ROOT/'server/backtesting/data/pmdata',
                          [market], policy, include_prices=True, include_trades=False)
    labels = reader.labels()
    if not reader.sources:
        raise FileNotFoundError(f'No L2 file for {slug}')
    output.mkdir(parents=True)
    trace = TraceStrategy(strategy, market)
    journal = Journal(output/'simulation')
    events, feed = feed_events(reader, [market], policy, config, binance_root,
                               feed_market(strategy_spec, parameters))
    sim = ChartSimulator([market], trace, config, market.start_us, market.end_us,
                         journal=journal, access_policy=policy, client_top_of_book_only=True)
    result = sim.run(events, labels)
    reader.verify_sources()
    import gzip
    with gzip.open(output/'simulation/ledger.jsonl.gz','rt') as stream:
        records = [r for line in stream if (r:=json.loads(line))['kind'] in {'fill','order','settlement'}]
    fills = [r for r in records if r['kind']=='fill']
    summary = {'parameters':parameters,'market':slug,'strategy':strategy_spec,'orders':len(sim.broker.orders),'fills':len(fills),
               'winner':('Up' if labels[0].winner_up else 'Down') if labels else 'unresolved',
               'pnl_net':result['markets'][0]['pnl_lower'], 'fees':result['markets'][0]['fees'],
               'missing_files':reader.missing, 'book_policy':config.book_policy,
               'execution':execution_overrides.from_config(config),
               'shares':sum((f['size'] if not isinstance(f['size'],str) else Decimal(f['size']) for f in fills), Decimal(0)),
               'decisions':strategy.records, 'binance':feed.report(), 'binance_updates':strategy.events,
               'note':'Standalone single-market diagnostic, not strategy validation. Execution policy is recorded explicitly. '
                      'Missing/stale reference values break lines; opening TWAP is drawn only after receipt. '
                      'Unknown settlement uses the lower P&L bound. Strategies receive only this market and its asset history.'}
    write_json(output/'summary.json',summary)
    write_json(output/'trace.json',{'points':trace.points,'attempts':trace.attempts,'fills':fills})
    write_json(output/'result.json',result)
    strategy_source = Path(importlib.import_module(type(strategy).__module__).__file__)
    write_json(output/'manifest.json',{'config':asdict(config),'source_hashes':{**reader.sources, **feed.sources},
        'strategy_source':str(strategy_source),'strategy_sha256':digest(strategy_source),
        'infra_hashes':source_hashes(),
        'strategy_inputs':{},
        'final_holdout_opened':market.end_us > utc_us('2026-09-14T00:00:00Z'),'summary':summary})
    from .web_result import web_result
    payload = web_result(market,trace,fills,records,summary,labels)
    write_json(output/'web_result.json',payload)
    if render_plot:
        render(market,trace,fills,summary,output)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market',required=True)
    parser.add_argument('--strategy',default='staleask',choices=sorted({*BUILTINS, *REPLAYS}))
    parser.add_argument('--output',type=Path)
    parser.add_argument('--data-root',type=Path)
    parser.add_argument('--book-policy',choices=['book_first','strict'],default='book_first')
    parser.add_argument('--no-plot',action='store_true')
    parser.add_argument('--parameters',type=json.loads,default=None,help='JSON object of strategy parameters')
    parser.add_argument('--execution',type=json.loads,default=None,help='JSON object of execution settings (delays, fees, depth)')
    parser.add_argument('--binance-root',type=Path,help='Binance recorder folder (raw/<day>/...)')
    args = parser.parse_args()
    print(run(args.market,args.strategy,output=args.output,data_root=args.data_root,book_policy=args.book_policy,render_plot=not args.no_plot,parameters=args.parameters,execution=args.execution,binance_root=args.binance_root))


if __name__=='__main__':
    main()
