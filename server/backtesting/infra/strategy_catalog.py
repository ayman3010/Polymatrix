"""Fixed strategies available to the local backtesting UI."""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

STRATEGIES = [
    {'id':'staleask','name':'Lab stale ask after a Binance move',
     'description':'The live stale-ask bot\'s rule. On every Binance price update, the bot\'s TWAP fair value of the window (Chainlink reports received so far, moved by the Binance return since the latest one) is checked for a 5¢ move within 1 s (2 s dead time per side). After a move, buy the side whose fair value rose with one FAK order capped at fair − margin, if its ask is at or below that limit. The order meets the book after the compute and order delays plus one measured exchange hold (none on 4h markets). Hold to settlement; taker fee 0.07·p·(1−p).',
     'chart_supported':True, 'earliest':'2026-10-05'},
    {'id':'lockfav','name':'Locked favourite taker in the last minute',
     'description':'Research rule research/nested-window/lockfav.py (strategy-lab/mechanism_lockfav_15m.md). After every Chainlink spot report received in the last seconds of the window, the bot\'s TWAP fair value from the Chainlink reports only (realised volatility × vol_scale) gives P(Up). When P(side) ≥ theta and the best ask of that side is at or under the cap, one FAK BUY of the share count at that ask; one attempt per window. The order meets the book after the compute and order delays plus one measured exchange hold. Hold to settlement; taker fee 0.07·p·(1−p). The 5m result of Oct 5 to 25 (θ 0.999, cap 98¢) is the tuning sample.',
     'chart_supported':False, 'earliest':'2026-10-05', 'trained_from':'2026-10-05', 'trained_through':'2026-10-25'},
    {'id':'spot10','name':'Lab spot10 maker after a 10 s Binance move',
     'description':'The paper bot btc_lab_spot10_5m\'s rule (lab/rules.py _spot10) on a 0.1 s clock: while the 10 s Binance move is above 2.2 bp, rest a post-only bid at the best bid of the side the move favours (one $ clip per side and window, bids from the start to 3 s before the end), and cancel it when the move ends or the best bid moves. Paper fill model (paper_resting_orders.py): the bid joins the back of the queue at its price; sell prints at the price eat the queue first; prints through the price and buys of the other token at 1 − p fill it. No fee, paper maker rebate; hold to settlement. BTC only.',
     'chart_supported':True, 'earliest':'2026-08-14', 'trained_from':'2026-10-06', 'trained_through':'2026-10-12'},
    {'id':'pairladder','name':'Lab pair ladder under the fair value (wallet 0x764f)',
     'description':'The paper bot btc_lab_pairladder_5m\'s rule (lab/rules.py _pairladder, strategy-lab/mechanism_fair_pair_ladder.md) on a 0.1 s clock: from 5 s after the open to 30 s before the end, rest a 5-share post-only bid on each side at the best bid, never above the bot\'s Binance fair value (vol × 1.4) minus the edge, between the lowest bid and 95¢. A side fills up to the clip count per window; no bid on a side that holds 10 shares more than the other, or while the 10 s Binance move against it is at or above the pull. Paper fill model as spot10. Pairs and the leftover leg are held to settlement (a live bot merges the pairs: same P&L). No fee, paper maker rebate. BTC only.',
     'chart_supported':True, 'earliest':'2026-08-14', 'trained_from':'2026-10-21', 'trained_through':'2026-10-27'},
    {'id':'fav90','name':'Lab favourite bid at 90 to 99¢ in the last minute',
     'description':'The paper bot btc_lab_fav90_5m\'s rule (lab/rules.py _fav90) on a 0.1 s clock: from 60 s to 3 s before the end, rest one post-only bid at the best bid of the side bid at 90 to 99¢ (one $ clip per window), and cancel it when the best bid moves. Paper fill model as spot10. No fee, paper maker rebate; hold to settlement. BTC only.',
     'chart_supported':True, 'earliest':'2026-08-14'},
    {'id':'signalbid','name':'Lab signal bid after a 1 s Binance move (wallet 0xc533)',
     'description':'The paper bot btc_lab_signalbid_5m\'s rule (lab/rules.py _signalbid, strategy-lab/mechanism_signal_bid.md) on a 0.1 s clock: from 5 s after the open to 30 s before the end, when the 1 s Binance move is 0.3 bp or more toward a side, rest a 5-share post-only bid one tick above that side\'s best bid (never at or over the ask), between the lowest and highest bid. The bid keeps its price for 2 s after the last trigger and is cancelled on a 0.3 bp move against the side; a side fills up to the clip count per window. Paper fill model as spot10. No fee, paper maker rebate; hold to settlement. BTC only.',
     'chart_supported':True, 'earliest':'2026-10-05'},
]


def _availability(start, exclusive):
    last = (date.fromisoformat(exclusive) - timedelta(days=1)).isoformat()
    return (f'Local PMData and Binance trades on disk: {start} through {last} UTC. End is exclusive: {exclusive} '
            '00:00 UTC includes that last day. Missing markets and Binance gaps are reported.')


def execution_defaults(strategy_id):
    """The strategy's execution assumptions."""
    from .execution_settings import from_config
    from .strategy_graph import execution_settings
    return {'default': from_config(execution_settings(strategy_id, 'book_first'))}


def catalogue(data_root=None):
    from .data import DEFAULT_PMDATA, local_l2_window
    from .binance import VISION_ROOT, default_root
    window = local_l2_window(Path(data_root) if data_root is not None else DEFAULT_PMDATA)
    binance = sorted({p.name for p in (default_root() / 'raw').glob('20*') if p.is_dir()}
                     | {p.stem[-10:] for p in VISION_ROOT.glob('BTCUSDT/BTCUSDT-aggTrades-20*.zip')})
    result = []
    for strategy in STRATEGIES:
        item = {key: value for key, value in strategy.items() if key != 'earliest'}
        item['execution_defaults'] = execution_defaults(strategy['id'])
        earliest = strategy['earliest']
        if window is None or not binance:
            item.update(available_start=earliest, available_end=earliest,
                        availability='No local PMData or Binance trades found. Download markets, then refresh.')
        else:
            start = max(earliest, window[0], binance[0])
            exclusive = min(window[1], (date.fromisoformat(binance[-1]) + timedelta(days=1)).isoformat())
            if start >= exclusive:
                item.update(available_start=earliest, available_end=earliest,
                            availability='No local PMData with Binance trades in this strategy window.')
            else:
                item.update(available_start=start, available_end=exclusive,
                            availability=_availability(start, exclusive))
        result.append(item)
    return result


def field(key, label, default, minimum, maximum, step=1):
    return dict(key=key, label=label, default=default, min=minimum, max=maximum, step=step)

# 'updown' and 'updown-v2' are no longer backtested; their settings stay here for the live UpDown bots
# (server/_services/updown_parameters.py).
PARAMETERS = {
    'updown': [field('monitoring_seconds', 'Monitor final (seconds)', 30, 1, 900),
               field('low_cents', 'Initial ask strictly above (¢)', 0, 0, 99),
               field('high_cents', 'Initial ask at most (¢)', 80, 1, 100),
               field('trigger_cents', 'Initial trigger ≥ (¢)', 85, 1, 99),
               field('budget_usdc', 'Budget per purchase (USDC, before fees)', 5, 1, 1000, .01),
               {**field('reversal_enabled', 'Opposite-side purchase', 1, 0, 1),
                'options':[{'value':1,'label':'Enabled'},{'value':0,'label':'Disabled'}]},
               field('reversal_multiplier', 'Opposite trigger multiplier', .78, 0, 1, .01),
               field('reversal_floor_cents', 'Opposite trigger floor (¢)', 70, 1, 99),
               field('reversal_budget_multiplier', 'Opposite budget multiplier', 1, .1, 5, .1),
               field('max_spread_cents', 'Spread strictly below (¢)', 5, 1, 50),
               field('slippage_cents', 'Slippage allowance (¢)', 1, 0, 10, .1)],
}
# Best frozen V2 candidate in the bounded study, not a validated profitable strategy.
V2_DEFAULTS = dict(high_cents=70, max_spread_cents=3, reversal_multiplier=.9)
PARAMETERS['updown-v2'] = [{**p, 'default':V2_DEFAULTS.get(p['key'],p['default'])}
                         for p in PARAMETERS['updown']] + [
    {**field('acceleration_horizon_seconds', 'Acceleration total horizon (seconds)', 6, 1, 120, 1),
     'help':'Rolling midpoint-tick history used for a quadratic acceleration estimate. Must be shorter than monitoring when the filter is enabled.'},
    {**field('min_acceleration_cents_per_s2', 'Minimum acceleration (¢/s²; blank disables)', 0., 0, 100, .01),
     'nullable':True,
     'help':'Applies only to the initial buy, using that token midpoint. Recent velocity must also be positive; the rescue has no initial-eligibility or movement gate.'},
]
def _options(labels):
    return [{'value': i, 'label': label} for i, label in enumerate(labels)]


# Live bot settings only (no backtest): strategy-lab rules whose twins differed in one number
# (server/_workers/services/strategies/lab/rules.py, LEGACY_RULES).
LAB_BUDGET = field('budget_usdc', 'Budget per purchase (USDC, before fees)', 5, 1, 1000, .01)
LAB_SCRATCH = {**field('scratch', 'Exit a losing leg', 0, 0, 2), 'options': _options((
    'No', 'At 3¢ under the price paid', 'At 3¢ under, on a Binance move against it'))}
PARAMETERS['lab'] = [LAB_BUDGET]           # a lab rule with no setting of its own
# Stake of one stale-ask buy (lab/stale_ask.py SIZING): the budget, a share count at the ask, or Kelly on the
# bot's fair value, f = (p - c)/(1 - c) with c = ask + fee; stake = f x budget (half: f/2), at most the budget.
STALE_SIZING = {**field('sizing', 'Sizing rule', 0, 0, 3), 'options': _options((
    'Fixed dollars', 'Fixed shares', 'Kelly', 'Half Kelly'))}
STALE_BUDGET = {**LAB_BUDGET, 'visible_when': {'key': 'sizing', 'values': [0, 2, 3]},
                'help': 'Kelly: the stake is f × this budget, f = (p − c)/(1 − c), p = fair value, c = ask + fee. '
                        'f is often 2–10%; a stake under $1 or 5 shares is not sent.'}
STALE_SHARES = {**field('shares', 'Shares per purchase', 10, 5, 1000, .01),
                'visible_when': {'key': 'sizing', 'values': [1]}}
PARAMETERS['staleask'] = [field('margin_cents', 'Limit below fair value (¢; negative pays above)', 3, -5, 20),
                          STALE_SIZING, STALE_BUDGET, STALE_SHARES,
                          field('buys', 'Buys per side and window', 1, 1, 20),
                          field('buy_gap_s', 'Seconds between buys on one side', 60, 0, 3600),
                          field('min_gap_cents', 'Buy only when the ask is at least this far under fair (¢; 0 = off)', 0, 0, 50),
                          field('min_gap_pct', 'Or at least this share of the ask under fair (%; 0 = off)', 0, 0, 500),
                          {**field('alternate', 'Sides take turns (Up, Down, Up…)', 0, 0, 1),
                           'options': _options(('Off', 'On'))},
                          field('min_ask_age_s', 'Buy only when the best ask has rested this long (s; 0 = off)', 0, 0, 60, .1),
                          field('min_book_events', 'No order when the book had fewer level changes in the last 0.5 s (0 = off)', 0, 0, 1000),
                          field('vol_scale', 'Fair-value volatility times this (1 = as measured)', 1, 0.5, 3, .1),
                          {**field('retry_at_fair', 'If the order buys nothing, retry once at the fair value', 0, 0, 1),
                           'options': _options(('Off', 'On'))},
                          {**field('feed', 'Price feed', 0, 0, 2),
                           'options': _options(('Binance', 'Coinbase', 'Binance perp'))},
                          field('event_move_bp', 'Event: the feed moves this many bp in 1 s (0 = the 5c fair-value move)', 0, 0, 50, .1),
                          field('max_ask_cents', 'Highest price paid (¢; 0 = no cap)', 0, 0, 99)]
PARAMETERS['lockfav'] = [field('theta', 'Buy when P(side) is at least', 0.999, 0.9, 0.9999, .0001),
                         field('cap_cents', 'Highest ask (¢)', 98, 50, 99),
                         field('from_s', 'First decision (seconds before the end)', 60, 1, 600),
                         field('to_s', 'Last decision (seconds before the end)', 1, 0, 599),
                         field('vol_scale', 'Fair-value volatility times this (1 = as measured)', 1.4, 0.5, 3, .1),
                         field('shares', 'Shares per purchase', 5, 5, 1000)]
PARAMETERS['spot10'] = [field('min_bid_cents', 'Lowest bid (¢)', 0, 0, 99), LAB_SCRATCH, LAB_BUDGET]
PARAMETERS['pairladder'] = [field('edge_cents', 'Bid at most this far under fair value (¢)', 1.5, 0, 10, .5),
                            field('min_bid_cents', 'Lowest bid (¢)', 20, 1, 95),
                            field('max_fills', '5-share clips per side and window', 4, 1, 20),
                            field('pull_bp', 'No bid while the 10 s Binance move against the side is at least (bp)', 5, .5, 50, .5)]
PARAMETERS['fav90'] = [LAB_BUDGET]
PARAMETERS['signalbid'] = [field('min_bid_cents', 'Lowest bid (¢)', 20, 1, 95),
                           field('max_bid_cents', 'Highest bid (¢)', 80, 5, 99),
                           field('max_fills', '5-share clips per side and window', 4, 1, 20),
                           {**field('feed', 'Price feed', 0, 0, 2),
                            'options': _options(('Binance', 'Coinbase', 'Binance perp'))},
                           field('move_s', 'Trigger lookback (s)', 1.0, 0.1, 10, 0.05),
                           field('move_bp', 'Trigger move (bp)', 0.3, 0.01, 10, 0.01),
                           field('hold_s', 'Bid rests after the last trigger (s)', 2.0, 0.5, 60, 0.5),
                           {**field('cancel_bp', 'Cancel on a move against the side of (bp; empty = the trigger move)', None, 0.1, 10, 0.1), 'nullable': True},
                           field('imb_min', 'Lowest own L1 imbalance (-1 = off)', -1, -1, 1, 0.05),
                           {**field('trigger_mode', 'Trigger', 0, 0, 1),
                            'options': _options(('Move over the lookback', 'Each trade against the lookback extreme'))}]
PARAMETERS['deepmaker'] = [LAB_SCRATCH, LAB_BUDGET]
PARAMETERS['spotbid'] = [LAB_SCRATCH, LAB_BUDGET]
PARAMETERS['trailbid'] = [field('band_low_cents', 'Lowest bid (¢)', 10, 2, 99),
                          field('band_high_cents', 'Highest bid (¢)', 45, 2, 99), LAB_BUDGET]
PARAMETERS['microbid'] = [{**field('fav_only', 'Sides', 0, 0, 1), 'options': _options((
    'Both', 'Favourite only (microprice 55¢ or more)'))}, LAB_BUDGET]
for strategy in STRATEGIES:
    strategy['parameters'] = PARAMETERS[strategy['id']]


def normalize_parameters(strategy, raw=None):
    if strategy not in PARAMETERS:
        raise ValueError('Unknown strategy')
    raw = {} if raw is None else raw
    if strategy == 'signalbid' and isinstance(raw, dict):
        raw = {k: v for k, v in raw.items() if k != 'fast'}    # removed 2026-11-01: the fast path is always on
    if not isinstance(raw, dict) or set(raw) - {p['key'] for p in PARAMETERS[strategy]}:
        raise ValueError('Unknown or malformed strategy parameters')
    result = {}
    for p in PARAMETERS[strategy]:
        value = raw.get(p['key'], p['default'])
        if value is None and p.get('nullable'):
            result[p['key']] = None
            continue
        try:
            if isinstance(value, bool): raise ValueError()
            number = Decimal(str(value))
            if not number.is_finite() or not Decimal(str(p['min'])) <= number <= Decimal(str(p['max'])) or number % Decimal(str(p['step'])):
                raise ValueError()
        except (ValueError, InvalidOperation):
            raise ValueError(f"{p['label']} must be between {p['min']} and {p['max']} in steps of {p['step']}") from None
        result[p['key']] = int(number) if p['step'] >= 1 else float(number)
    if strategy == 'lockfav' and result['to_s'] >= result['from_s']:
        raise ValueError('The last decision must be closer to the end than the first')
    if strategy == 'signalbid' and result['min_bid_cents'] > result['max_bid_cents']:
        raise ValueError('Lowest bid must not be above highest bid')
    if strategy == 'trailbid' and result['band_low_cents'] > result['band_high_cents']:
        raise ValueError('Lowest bid must not be above highest bid')
    if strategy in ('updown', 'updown-v2') and result['low_cents'] >= result['high_cents']:
        raise ValueError('Initial lower bound must be below upper bound')
    if (strategy == 'updown-v2' and result['min_acceleration_cents_per_s2'] is not None
            and result['acceleration_horizon_seconds'] >= result['monitoring_seconds']):
        raise ValueError('Acceleration horizon must be shorter than monitoring when the filter is enabled')
    return result
