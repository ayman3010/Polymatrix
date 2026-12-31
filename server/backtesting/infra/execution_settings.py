"""User-adjustable execution assumptions, applied on top of each strategy family's defaults."""
from dataclasses import replace
from decimal import Decimal, InvalidOperation

from .config import Config

MS = 1_000

# key, label, min, max, step; values are plain numbers so the UI renders them generically.
FIELDS = [
    dict(key='data_delay_ms', label='Market data delay (ms)', min=0, max=5000, step=1,
         help='Time from the collector receiving a book or price update until the strategy can act on it.'),
    dict(key='order_delay_ms', label='Order delay (ms)', min=0, max=5000, step=1,
         help='Time for an order to travel from the strategy to the venue, where it meets the book of that moment.'),
    dict(key='taker_delay_ms', label='Venue taker delay (ms)', min=-1, max=5000, step=1,
         help='Polymarket holds each marketable order this long before it matches the book (5m, 15m and 1h markets; 4h and daily have no hold). -1 follows the dated venue rule: 250 ms to Aug 17, 50 ms to Sep 4, then one draw per order from the measured live holds (444 orders: median 268 ms, p90 about 1 s, max 3.5 s), by the book activity before the order unless the taker hold setting says otherwise.'),
    dict(key='hold_floor_pct', label='Draw holds only above this percentile', min=0, max=90, step=5,
         options=[{'value': 0, 'label': 'All measured holds'}, {'value': 50, 'label': 'Slower half only (cautious)'}],
         help='Used when the venue taker delay is -1, with every taker hold setting. 0 draws from all measured live holds; 50 draws only from the slower half (with the regression: only the residuals above the median), a cautious bound, because live long holds fall on the orders that would win.'),
    # absent: the value a settings object without the key means. Runs saved before the field existed used the
    # random pick, so a rerun or an inspect of one keeps it; the page sends the family default (4) for new runs.
    dict(key='hold_model', label='Taker hold', min=0, max=4, step=1, absent=0,
         options=[{'value': 0, 'label': 'Random pick from the measured holds'},
                  {'value': 1, 'label': 'Regression on the market state'},
                  {'value': 2, 'label': 'By the book activity before the order'},
                  {'value': 3, 'label': 'By the Binance move and the book activity'},
                  {'value': 4, 'label': 'Matched after the price run'}],
         help='Used when the venue taker delay is -1. 0 picks each hold from the measured live holds with no link to the market; it fills too often on fast moves. 1 gives each order a hold from the Binance move, the book update counts in the last 1 s and 500 ms, and the time into the window at send, fit on the live holds (infra/hold_model.py); without a Binance feed it falls back to the random pick. 2 draws each hold from the live holds seen at the same book activity: live holds were long when the market\'s book was quiet in the 500 ms before the order (quietest quarter: median 704 ms; busiest: 234 ms; 444 orders). 3 draws each hold from the live holds seen at the same Binance move in the last 1 s and the same book activity: live holds are long on big moves, when the price runs during the hold; without a Binance feed it uses 2. 4 matches each order once the price has made a share of its run in the 3.5 s after the arrival (the venue book after the send; the share and the no-run holds from the live orders before 2026-10-27 21:00): the live bot is matched after the stale price is gone. It is the default: on Oct 27 to 30 it gave +$38 against live +$11 where the others gave +$64 to +$99 (research/hold-model/taker_hold_after_the_run_2026-10-30.md). The percentile floor applies to 0 to 3 (for 1: only the residuals above that percentile).'),
    dict(key='queue_model', label='Maker queue', min=0, max=1, step=1, absent=0,
         options=[{'value': 0, 'label': 'Prints only'},
                  {'value': 1, 'label': 'Prints and cancels ahead (calibrated)'}],
         help='How a resting order moves up its price level. 0: only prints at its price move it up. 1: a drop in the displayed size that the prints do not explain is cancels, spread pro rata over the level, so it also moves the order up. Fit on the live maker probe of Oct 28 (106 live fills): 0 caught 41% of the live fills, 1 caught about 80% and filled about as often as live.'),
    dict(key='queue_ahead_pct', label='Queue ahead at join (%)', min=0, max=100, step=5, advanced=True,
         help='Share of the displayed size at its price that a new resting order waits behind. 100 puts it at the back of the queue. With cancels ahead, 50 fit the live maker probe best.'),
    dict(key='usable_depth_pct', label='Usable displayed depth (%)', min=1, max=100, step=1,
         help='Share of each displayed price level an order may take. 100% means the order fills against everything shown within its limit.'),
    dict(key='compute_ms', label='Decision compute time (ms)', min=0, max=5000, step=1, advanced=True),
    dict(key='ack_ms', label='Fill confirmation delay (ms)', min=0, max=5000, step=1, advanced=True,
         help='Time until the strategy learns an order filled or was cancelled.'),
    dict(key='cancel_ms', label='Cancel delay (ms)', min=0, max=5000, step=1, advanced=True,
         help='Time from a cancel decision until the venue removes the order. A resting order can still fill in this time.'),
    dict(key='strict_books', label='Inconsistent books', min=0, max=1, step=1, advanced=True,
         options=[{'value': 0, 'label': 'Trade on them (book first)'}, {'value': 1, 'label': 'Reject fills (strict)'}]),
    dict(key='max_market_stake_usd', label='Max stake per market ($)', min=1, max=10000, step=1, advanced=True,
         help='Orders that would commit more than this to one market are rejected. The account starts with $10,000.'),
]
# Taker fees are always charged. Older clients and saved runs still send 'fees': 1; 'fees': 0 is refused.
LEGACY_FEES_KEY = 'fees'
KEYS = {f['key'] for f in FIELDS} | {LEGACY_FEES_KEY}


def from_config(config: Config) -> dict:
    """The settings a configuration currently implies, in UI units."""
    return {
        'data_delay_ms': config.inbound_us // MS,
        'order_delay_ms': config.outbound_us // MS,
        'fees': 1,
        'taker_delay_ms': -1 if config.taker_delay_us is None else config.taker_delay_us // MS,
        'hold_floor_pct': int(config.hold_floor_quantile * 100),
        'hold_model': config.hold_model,
        'queue_model': int(config.queue_cancels),
        'queue_ahead_pct': int(config.queue_ahead_fraction * 100),
        'usable_depth_pct': int(config.depth_fraction * 100),
        'compute_ms': config.compute_us // MS,
        'ack_ms': config.ack_us // MS,
        'cancel_ms': config.cancel_us // MS,
        'strict_books': int(config.book_policy == 'strict'),
        'max_market_stake_usd': int(config.initial_cash * config.market_risk),
    }


def normalize(raw, defaults: dict) -> dict:
    """Validate a partial settings object; missing keys keep the family defaults."""
    raw = {} if raw is None else raw
    if not isinstance(raw, dict) or set(raw) - KEYS:
        raise ValueError('Unknown or malformed execution settings')
    if LEGACY_FEES_KEY in raw and (isinstance(raw[LEGACY_FEES_KEY], bool) or raw[LEGACY_FEES_KEY] != 1):
        raise ValueError('Taker fees are always on; a backtest cannot switch them off')
    result = {}
    for f in FIELDS:
        # Runs saved before a field existed keep that field's family default, or its `absent` value when the
        # default would change what the saved run did.
        value = raw.get(f['key'], f.get('absent', defaults[f['key']]))
        try:
            if isinstance(value, bool):
                raise ValueError()
            number = Decimal(str(value))
            if (not number.is_finite() or not Decimal(f['min']) <= number <= Decimal(f['max'])
                    or number % Decimal(f['step'])):
                raise ValueError()
        except (ValueError, InvalidOperation):
            raise ValueError(f"{f['label']} must be between {f['min']} and {f['max']} in steps of {f['step']}") from None
        result[f['key']] = int(number)
    return result


def apply(config: Config, settings: dict) -> Config:
    stake = Decimal(settings['max_market_stake_usd'])
    market_risk = min(Decimal(1), stake / config.initial_cash)
    return replace(
        config,
        inbound_us=settings['data_delay_ms'] * MS,
        outbound_us=settings['order_delay_ms'] * MS,
        compute_us=settings['compute_ms'] * MS,
        ack_us=settings['ack_ms'] * MS,
        cancel_us=settings['cancel_ms'] * MS,
        taker_delay_us=None if settings['taker_delay_ms'] < 0 else settings['taker_delay_ms'] * MS,
        hold_floor_quantile=Decimal(settings['hold_floor_pct']) / 100,
        hold_model=settings['hold_model'],
        queue_cancels=bool(settings['queue_model']),
        queue_ahead_fraction=Decimal(settings['queue_ahead_pct']) / 100,
        depth_fraction=Decimal(settings['usable_depth_pct']) / 100,
        participation=Decimal(1),
        book_policy='strict' if settings['strict_books'] else config.book_policy,
        market_risk=market_risk,
        asset_risk=max(config.asset_risk, market_risk),
        total_risk=max(config.total_risk, market_risk),
    )
