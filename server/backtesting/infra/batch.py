"""Approved strategies over a UTC interval, without per-market chart traces."""
from .provenance import source_hashes
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
import gzip
import heapq
import json
from pathlib import Path
from time import monotonic

from .strategy_catalog import normalize_parameters
from .evaluation import check_metrics
from .data import PMDataReader, deferred_duckdb_connection, market_from_slug, write_json
from .engine import Journal, LazyBookSimulator
from .binance import BinanceFeed, default_root
from .compiled_feed import prepare_feed
from .venues import incident_events
from .policy import LocalDataPolicy
from . import execution_settings as execution_overrides
from . import hold_model
from .config import ACTIVITY_HOLD, HOLD_MOVE_ACTIVITY_FIT, MOVE_ACTIVITY_HOLD, REGRESSION_HOLD
from .strategy_catalog import STRATEGIES
from .strategy_graph import ROOT, BUILTINS, REPLAYS, access_policy, execution_settings, feed_events, feed_market
from .types import SECOND, ZERO, dec, utc_us

SERIES = ('btc:5m', 'eth:5m', 'sol:5m', 'xrp:5m', 'btc:15m', 'eth:15m', 'sol:15m', 'xrp:15m')


class BatchPolicy(LocalDataPolicy):
    def market(self, market):
        super().market(market)
        access_policy(market)


def specification(strategy, start, end, series, parameters=None, book_policy='book_first', decision_mode=None,
                  execution=None):
    parameters = normalize_parameters(strategy, parameters)
    if strategy not in BUILTINS and strategy not in REPLAYS:
        raise ValueError('Unknown strategy')
    if series not in (*SERIES, 'all:5m', 'all:15m'):
        raise ValueError('Available market types: BTC/ETH/SOL 5m, BTC 15m, or all coins for either duration')
    config = execution_settings(strategy, book_policy, decision_mode, execution)
    if not isinstance(start, str) or not isinstance(end, str):
        raise ValueError('UTC start and end are required')
    start_us, end_us = utc_us(start), utc_us(end)
    policy = BatchPolicy(start_us, end_us)
    asset, frame = series.split(':')
    step = int(frame[:-1])*60*SECOND
    if start_us % step or end_us % step:
        raise ValueError('Start and end must align to the selected market duration')
    assets = [a.split(':')[0] for a in SERIES if a.endswith(':'+frame)] if asset == 'all' else [asset]
    markets = [market_from_slug(f'{coin}-updown-{frame}-{t//SECOND}')
               for t in range(start_us,end_us,step) for coin in assets]
    for market in markets:
        policy.market(market)
    return parameters, markets, policy, config, decision_mode


def reader_sources(reader, strategy=None):
    books = sum(reader.market_file(market, 'l2') is not None for market in reader.markets)
    if not books:
        raise FileNotFoundError('No local market data in the selected interval')
    reader.record_reference_prices()
    if strategy in REPLAYS:         # the maker replays also read the trade prints
        for market in reader.markets:
            reader.market_file(market, 'trades')


def in_sample(strategy, start, end=None):
    """True when the run overlaps the days the strategy was fitted or tuned on (all days through
    `trained_through`, or from `trained_from` when the strategy names it)."""
    spec = next((s for s in STRATEGIES if s['id'] == strategy), {})
    trained, first = spec.get('trained_through'), spec.get('trained_from')
    if not trained:
        return False
    # End is exclusive: a run that ends at 00:00 of the first fitted day does not overlap it.
    return start[:10] <= trained and (first is None or end is None or utc_us(end) > utc_us(first + 'T00:00:00Z'))


def run(output, strategy, start, end, series, parameters=None, book_policy='book_first',
        decision_mode=None, data_root=None, execution=None, binance_root=None):
    began=monotonic()
    parameters, markets, policy, config, decision_mode=specification(
        strategy,start,end,series,parameters,book_policy,decision_mode,execution)
    reader=PMDataReader(Path(data_root) if data_root else ROOT/'server/backtesting/data/pmdata',markets,policy,
                        include_trades=False, include_prices=True)
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    if strategy in REPLAYS:
        return run_replay(output, strategy, start, end, series, parameters, config, markets, policy, reader,
                          binance_root, began)
    hashes=source_hashes()
    def progress(**fields):
        write_json(output/'progress.tmp',fields)
        (output/'progress.tmp').replace(output/'progress.json')
    progress(stage='Loading data',completed_markets=0,total_markets=len(markets))
    labels=reader.labels()
    if not reader.sources:
        raise FileNotFoundError('No local market data in the selected interval')
    strategy_obj=BUILTINS[strategy](markets, **parameters)
    count=0;last_progress=0
    def report(stage, now):
        nonlocal count, last_progress
        count += 1
        # Touch the clock only every few hundred events; the saved result uses the simulator counts.
        if count & 255:
            return
        elapsed = monotonic()-last_progress
        if elapsed <= 1:
            return
        progress(stage=stage, events=count, total_markets=len(markets),
                 completed_markets=sum(m.end_us <= now for m in markets), elapsed_seconds=monotonic()-began)
        last_progress = monotonic()
    feed = BinanceFeed(Path(binance_root) if binance_root else default_root(),
                       tuple(sorted({m.asset for m in markets})), policy.start_us, policy.end_us,
                       market=feed_market(strategy, parameters))
    if getattr(BUILTINS[strategy], 'feed', 'binance') == 'chainlink':
        from ..strategies.lockfav.lockfav_rules import prepare_lockfav_feed
        prepared = prepare_lockfav_feed(reader, markets, policy, config, feed, parameters)
    else:
        prepared = prepare_feed(reader, markets, policy, config, feed, parameters)
    count = prepared.binance_updates - len(prepared.events) + len(prepared.references)
    venue = incident_events(markets) if reader.venue_policy == 'halt_envelopes' else ()
    merged = heapq.merge(venue, prepared.events, key=lambda e: e.key)
    def events():
        for event in merged:
            report('Simulating', event.receipt_us)
            yield event
    def book_rows(market):
        nonlocal count
        book = reader.lazy_book(market, inbound_us=config.inbound_us, connection=connection)
        if book is not None:
            count += len(book.receipts)
        return book
    sim=LazyBookSimulator(markets,strategy_obj,config,policy.start_us,policy.end_us,
                  journal=Journal(output/'simulation'),store_equity=False,access_policy=policy,
                  client_top_of_book_only=True, book_rows=book_rows, binance_arrays=prepared.binance_arrays,
                  reference_events=prepared.references)
    with deferred_duckdb_connection(memory_limit='256MB', threads='1', preserve_insertion_order='false') as connection:
        result=sim.run(events(),labels)
    strategy_obj.events = prepared.binance_updates
    reader.verify_sources()
    fills=[];orders=[];decisions={};flagged_orders=set();pending_decision=None
    with gzip.open(output/'simulation/ledger.jsonl.gz','rt') as stream:
        for line in stream:
            row=json.loads(line)
            if row['kind']=='fill':fills.append(row)
            elif row['kind']=='order':
                orders.append(row)
                if row.get('action') == 'submit' and pending_decision is not None:
                    slug=pending_decision['action']['market']
                    if pending_decision.get('book_diagnostics',{}).get(slug,{}).get('mismatch'):
                        flagged_orders.add(row['order_id'])
                    pending_decision=None
            elif row['kind']=='decision' and 'limit' in row['action']:
                decisions[row['action']['market']]=row
                pending_decision=row
    checks=check_metrics(result,sim.broker.orders,strategy_obj.signals,fills,labels)
    missing=set(reader.missing);winners={l.market:('Up' if l.winner_up else 'Down') for l in labels}
    fills_by=defaultdict(list);orders_by=defaultdict(list)
    for row in fills:fills_by[row['market']].append(row)
    # Ledger order events can omit market; associate through the broker order.
    for row in orders:
        order=sim.broker.orders.get(row.get('order_id'))
        if order:orders_by[order.intent.market].append(row)
    cumulative=ZERO;peak=ZERO;drawdown=ZERO;daily=defaultdict(lambda:ZERO)
    affected_pnl=ZERO;affected_fills=0;affected_notional=ZERO
    for row in checks['markets']:
        slug=row['market'];fs=fills_by[slug]
        row.update(winner=winners.get(slug),fills=fs,orders=orders_by[slug],
                   data_available=not any(p.endswith('/'+slug+'.parquet') and '/l2/' in p for p in missing))
        row['status']='missing_data' if not row['data_available'] else 'filled' if fs else 'unfilled_attempt' if row['orders'] else 'no_signal'
        row['decision']=decisions.get(slug)
        decision_flag=any(f['order_id'] in flagged_orders for f in fs)
        row['mismatch_affected']=bool(fs) and (decision_flag or any(f.get('book_diagnostics',{}).get('mismatch') for f in fs))
        if row['mismatch_affected']:affected_pnl+=row['pnl_lower']
        for f in fs:
            if f['order_id'] in flagged_orders or f.get('book_diagnostics',{}).get('mismatch'):
                affected_fills+=1;affected_notional+=dec(f['size'])*dec(f['price'])
        cumulative+=row['pnl_lower'];peak=max(peak,cumulative);drawdown=max(drawdown,peak-cumulative)
        row['cumulative_pnl']=cumulative
        daily[datetime.fromtimestamp(row['start_us']/SECOND,timezone.utc).date().isoformat()]+=row['pnl_lower']
    if not checks['unresolved_filled_markets']:
        expected=sum((dec(f['size'])*(int(winners[f['market']]==f['outcome'])-dec(f['price']))
                      -dec(f['fee'])+dec(f['rebate_accrual']) for f in fills),ZERO)
        if abs(expected-checks['pnl_net']) > dec('0.00000001'):
            raise ValueError('Fill/settlement P&L reconciliation failed')
    statuses=Counter(r['status'] for r in strategy_obj.records)
    summary={k:v for k,v in checks.items() if k!='markets'}
    summary.update(elapsed_seconds=monotonic()-began,events=count,
                   missing_markets=sum(not r['data_available'] for r in checks['markets']),
                   no_signal_markets=sum(r['status']=='no_signal' for r in checks['markets']),
                   pnl_upper=sum(r['pnl_upper'] for r in checks['markets']),
                   terminal_cash=result['cash'],unpaid_rebates=result['unpaid_rebates'],receivables=result['receivables'],
                   peak_committed=result['peak_committed'],settled_market_drawdown=drawdown,
                   flagged_fills=affected_fills,flagged_notional=affected_notional,affected_position_pnl=affected_pnl,
                   decisions=len(strategy_obj.records),decision_statuses=dict(statuses),
                   binance_updates=strategy_obj.events)
    configuration={'strategy':strategy,'parameters':parameters,'start':start,'end':end,'series':series,
                   'execution':asdict(config), 'execution_settings':execution_overrides.from_config(config),
                   'in_sample':in_sample(strategy,start,end),
                   'trained_through':next((s.get('trained_through') for s in STRATEGIES if s['id']==strategy),None),
                   'chart_supported':True, 'model_windows':{},
                   'included_series':sorted({f'{m.asset}:{(m.end_us-m.start_us)//(60*SECOND)}m' for m in markets})}
    feed_report=feed.report()
    payload={'summary':summary,'markets':checks['markets'],'daily':[{'date':d,'pnl':p} for d,p in sorted(daily.items())],
             'coverage':result['coverage'],'missing_files':sorted(missing|set(feed_report['missing_hours'])),
             'binance':feed_report,'decisions':strategy_obj.records,
             'configuration':configuration,
             'notes':['One chronological account with $10,000 initial cash; not independent accounts per market.',
                      'End time is exclusive. Missing markets remain in the scheduled universe.',
                      'Drawdown uses cumulative terminal market P&L, not intramarket mark-to-market equity.',
                      'Win rate excludes unfilled and unresolved markets. Unresolved P&L is shown as lower/upper bounds.',
                      'Decisions run on every Binance price change, received 107 ms after the trade (direct feed, measured), with the live bot\'s fair value, move detector, limit and gates. Chainlink reports arrive at their PMData receive time plus 350 ms (the relay of the bots is slower) plus the market-data delay.',
                      'A decision sends one FAK buy capped at the limit for the stake divided by the limit in shares. It meets the book after the compute and order delays plus one draw from the measured exchange holds on 5m, 15m and 1h markets (none on 4h). No retry; hold to settlement; taker fee 0.07·p·(1−p).',
                      'Binance gaps (missing hours, salvaged files, 60 s or more without an update) are listed under binance.gaps; the bots see no fair value there and do not trade.']}
    if getattr(BUILTINS[strategy], 'feed', 'binance') == 'chainlink':
        payload['notes'][4]=('Decisions run after every Chainlink spot report received in the last seconds of the window '
            '(PMData receive time plus 350 ms for the relay of the bots plus the market-data delay), with the bot\'s '
            'fair value from the Chainlink reports only (no Binance move). A signal is P(side) at or above theta; the '
            'order goes at the best ask of that side when it is at or under the cap; one attempt per window.')
    draws=sim.broker.hold_draws
    if config.hold_model == REGRESSION_HOLD and config.taker_delay_us is None:
        payload['notes'][5]=payload['notes'][5].replace('one draw from the measured exchange holds',
            f"one hold from the regression hold model (infra/hold_model.py, fit {hold_model.FIT['date']} on "
            f"{hold_model.FIT['orders']} live orders; {draws['model']} model holds, {draws['fallback']} random picks "
            "where a covariate was missing)")
    elif config.hold_model == ACTIVITY_HOLD and config.taker_delay_us is None:
        payload['notes'][5]=payload['notes'][5].replace('one draw from the measured exchange holds',
            f"one draw from the measured exchange holds of the market's book-activity quarter at send (level changes "
            f"in the last 500 ms; a quiet book holds longer; infra/config.py HOLD_SAMPLES_BY_ACTIVITY_MS, 444 live "
            f"orders; {draws['activity']} draws)")
    elif config.hold_model == MOVE_ACTIVITY_HOLD and config.taker_delay_us is None:
        payload['notes'][5]=payload['notes'][5].replace('one draw from the measured exchange holds',
            f"one draw from the measured exchange holds of the same Binance move (1 s before the send) and book "
            f"activity (level changes in the last 500 ms; infra/config.py HOLD_SAMPLES_BY_MOVE_ACTIVITY_MS, "
            f"{HOLD_MOVE_ACTIVITY_FIT.get('orders', 0)} live orders; {draws['move_activity']} draws, "
            f"{draws['activity']} by the book activity alone where the Binance feed was missing)")
    if configuration['in_sample']:
        payload['notes'].insert(0, f"IN-SAMPLE: this strategy's defaults were fitted or tuned on data through "
                                   f"{configuration['trained_through']}; this interval overlaps that period.")
    write_json(output/'web_result.json',payload)
    write_json(output/'manifest.json',{'source_hashes':{**reader.sources, **feed.sources},'infra_hashes':hashes,'config':asdict(config),
                                      'configuration':payload['configuration'],'strategy_inputs':{},'final_holdout_opened':policy.end_us > utc_us('2026-09-14T00:00:00Z')})
    progress(stage='Completed',completed_markets=len(markets),total_markets=len(markets),events=count,elapsed_seconds=monotonic()-began)
    return payload


def run_replay(output, strategy, start, end, series, parameters, config, markets, policy, reader, binance_root,
               began):
    """A maker replay (strategies/spot10, any clock-driven lab maker rule in REPLAYS): the bot's rule and paper
    fill model on PMData books and prints."""
    from ..strategies.spot10 import spot10_replay
    hashes=source_hashes()
    def progress(**fields):
        write_json(output/'progress.tmp',fields)
        (output/'progress.tmp').replace(output/'progress.json')
    progress(stage='Loading data',completed_markets=0,total_markets=len(markets))
    reader_sources(reader, strategy)
    feed=BinanceFeed(Path(binance_root) if binance_root else default_root(),
                     tuple(sorted({m.asset for m in markets})),policy.start_us,policy.end_us)
    rows,fills,counts=spot10_replay.run(markets,reader,feed,parameters,progress,strategy_id=strategy,
                                           cancels_ahead=config.queue_cancels,
                                           ahead_fraction=float(config.queue_ahead_fraction))
    reader.verify_sources()
    stats=spot10_replay.statistics(rows,fills)
    cumulative=peak=drawdown=0.0;daily=defaultdict(float)
    for row in rows:
        cumulative+=row['pnl_lower'];peak=max(peak,cumulative);drawdown=max(drawdown,peak-cumulative)
        row['cumulative_pnl']=cumulative
        row['entry_cost_with_fees']=row['entry_notional']
        row['average_entry_price']=row['entry_notional']/row['filled_shares'] if row['filled_shares'] else None
        row['won_resolution']=(row['winner']==row['outcome']) if row['outcome'] in ('Up','Down') and row['winner'] else None
        row['fills']=[{'kind':'fill','market':f['market'],'order_id':f['order_id'],'time_us':f['time_us'],
                       'outcome':f['outcome'],'side':'BUY','price':dec(round(f['price'],4)),'size':dec(round(f['size'],6)),
                       'fee':dec(0),'rebate_accrual':dec(round(spot10_replay.rebate(f['size'],f['price']),6)),
                       'role':'maker','through':f['through'],'markouts':f['markouts']} for f in row['fills']]
        row['orders']=[];row['decision']=None;row['mismatch_affected']=False
        daily[datetime.fromtimestamp(row['start_us']/SECOND,timezone.utc).date().isoformat()]+=row['pnl_lower']
    entered=[r for r in rows if r['filled_shares']]
    settled=[r for r in entered if r['winner']]
    directional=[r for r in settled if r['outcome']!='Both']
    wins=[r for r in directional if r['won_resolution']]
    profitable=[r for r in settled if r['pnl_lower']>0];losses=[r for r in settled if r['pnl_lower']<0]
    cost=sum(r['entry_notional'] for r in rows);pnl=stats['pnl_net'];shares=sum(r['filled_shares'] for r in rows)
    summary={'scheduled_markets':len(rows),'entry_attempts':counts['placed'],'filled_markets':len(entered),
             'unfilled_attempts':sum(r['status']=='unfilled_attempt' for r in rows),'partial_fills':0,
             'resolution_wins':len(wins),'resolution_losses':len(directional)-len(wins),
             'unresolved_filled_markets':len(entered)-len(settled),
             'win_rate':len(wins)/len(directional) if directional else None,
             'profitable_market_rate':len(profitable)/len(settled) if settled else None,
             'filled_shares':shares,'entry_notional':cost,'entry_cost_with_fees':cost,
             'share_weighted_entry_price':cost/shares if shares else None,
             'pnl_net':pnl,'fees':0.0,'pnl_before_fees':pnl,'rebates':stats['rebates'],
             'return_on_entry_cost':pnl/cost if cost else None,
             'net_per_filled_market':pnl/len(entered) if entered else None,
             'net_per_filled_share':pnl/shares if shares else None,
             'average_profitable_market':sum(r['pnl_lower'] for r in profitable)/len(profitable) if profitable else None,
             'average_losing_market':sum(r['pnl_lower'] for r in losses)/len(losses) if losses else None,
             'profit_factor':sum(r['pnl_lower'] for r in profitable)/-sum(r['pnl_lower'] for r in losses) if losses else None,
             'statuses':{'placed':counts['placed'],'cancelled':counts['cancelled']},'rejection_reasons':{},
             'by_asset':{a:{'filled_markets':sum(r['asset']==a for r in entered),'wins':sum(r['asset']==a for r in wins),
                            'pnl':sum(r['pnl_lower'] for r in rows if r['asset']==a)} for a in sorted({r['asset'] for r in rows})},
             'elapsed_seconds':monotonic()-began,'events':0,
             'missing_markets':sum(not r['data_available'] for r in rows),
             'no_signal_markets':sum(r['status']=='no_signal' for r in rows),
             'pnl_upper':sum(r['pnl_upper'] for r in rows),'settled_market_drawdown':drawdown,
             'flagged_fills':0,'flagged_notional':0.0,'affected_position_pnl':0.0,
             'decisions':counts['placed'],'decision_statuses':{},'binance_updates':0,
             'maker':stats}
    feed_report=feed.report()
    configuration={'strategy':strategy,'parameters':parameters,'start':start,'end':end,'series':series,
                   'execution':asdict(config),'execution_settings':execution_overrides.from_config(config),
                   'in_sample':in_sample(strategy,start,end),
                   'trained_through':next((s.get('trained_through') for s in STRATEGIES if s['id']==strategy),None),
                   'chart_supported':True,'model_windows':{},
                   'included_series':sorted({f'{m.asset}:{(m.end_us-m.start_us)//(60*SECOND)}m' for m in markets})}
    payload={'summary':summary,'markets':rows,'daily':[{'date':d,'pnl':p} for d,p in sorted(daily.items())],
             'coverage':{},'missing_files':sorted(set(reader.missing)|set(feed_report['missing_hours'])),
             'binance':feed_report,'decisions':[],'configuration':configuration,
             'notes':[f'Replay of the paper maker btc_lab_{strategy}_5m (strategies/spot10/spot10_replay.py), not the order '
                      'engine: the bot\'s own rule, Binance signals and paper fill model on a 0.1 s clock, on PMData '
                      'books and prints.'
                      + (' Chainlink reports at their PMData receipt time plus 350 ms feed the fair value.'
                         if strategy in spot10_replay.FAIR_RULES else ''),
                      (f'A bid joins behind {float(config.queue_ahead_fraction):.0%} of the size shown at its price when placed; '
                       'sell prints at the price eat the queue first'
                       + ('; a drop in the shown size that the prints do not explain is cancels, spread pro rata, '
                          'and moves the bid up too' if config.queue_cancels else '')
                       + '; a print through the price, or a buy of the other token at 1 - p or above, fills it. ')
                      +
                      'Each post and cancel waits a delay drawn from the live maker probe of Oct 28 (lab/maker_delays.py, as the paper bot: post p50 69 ms, p90 874 ms). No fee; paper maker rebate 20% of 0.07·p·(1−p).',
                      'Hold to settlement. Unresolved markets: lower bound 0, upper bound 1 per share.',
                      'Binance gaps (missing hours, 5 s with no update) give no move or fair value, so no bid.']}
    if configuration['in_sample']:
        payload['notes'].insert(0, f"IN-SAMPLE: this rule was found on {next(s.get('trained_from') for s in STRATEGIES if s['id']==strategy)} "
                                   f"to {configuration['trained_through']}; this interval overlaps those days.")
    write_json(output/'web_result.json',payload)
    write_json(output/'manifest.json',{'source_hashes':{**reader.sources,**feed.sources},'infra_hashes':hashes,
                                      'config':asdict(config),'configuration':configuration,'strategy_inputs':{},
                                      'final_holdout_opened':policy.end_us > utc_us('2026-09-14T00:00:00Z')})
    progress(stage='Completed',completed_markets=len(markets),total_markets=len(markets),elapsed_seconds=monotonic()-began)
    return payload


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    for key in ('output','strategy','start','end','series'):parser.add_argument('--'+key,required=True)
    parser.add_argument('--parameters',type=json.loads,default={});parser.add_argument('--book-policy',default='book_first')
    parser.add_argument('--execution',type=json.loads,default=None)
    parser.add_argument('--binance-root',type=Path,default=None)
    args=vars(parser.parse_args());run(**args)
