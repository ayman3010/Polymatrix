"""Portable, explicit input format for archive readers and independent strategies."""
from __future__ import annotations

import hashlib
import gzip
import tempfile
from contextlib import ExitStack
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


def number(value: Any) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f'Invalid number: {value!r}') from exc
    if not result.is_finite():
        raise ValueError(f"Non-finite number: {value!r}")
    return result


def json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return '0x' + value.hex()
    raise TypeError(type(value).__name__)


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, default=json_default, indent=2, allow_nan=False) + '\n')


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def timestamp_us(value: Any, *, numeric_unit: str) -> int:
    """Never infer ms/us/ns from magnitude. Archive schemas specify the unit."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError('Naive timestamps are not accepted')
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        delta = value.astimezone(timezone.utc) - epoch
        return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if isinstance(value, str) and ('T' in value or '-' in value):
        return timestamp_us(datetime.fromisoformat(value.replace('Z', '+00:00')), numeric_unit=numeric_unit)
    return int(number(value) * {'ms': 1000, 'us': 1, 's': 1_000_000}[numeric_unit])


def condition_id(value: Any) -> str:
    return '0x' + value.hex() if isinstance(value, bytes) else str(value).lower()


def token_id(value: Any) -> str:
    return str(int.from_bytes(value, 'big')) if isinstance(value, bytes) else str(value)


def decoded(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


@dataclass(frozen=True)
class Market:
    condition_id: str
    slug: str
    tokens: tuple[str, str]
    outcomes: tuple[str, str]
    start_us: int
    end_us: int
    rules: str = ''

    @property
    def yes_token(self) -> str:
        """Canonical token for binary markets; archive replay stores this side only."""
        for token, outcome in zip(self.tokens, self.outcomes):
            if str(outcome).strip().casefold() == 'yes':
                return token
        return self.tokens[0]

    @property
    def no_token(self) -> str:
        return self.tokens[1] if self.yes_token == self.tokens[0] else self.tokens[0]

    @classmethod
    def from_dict(cls, raw: dict) -> 'Market':
        result = cls(**{**raw, 'tokens': tuple(raw['tokens']), 'outcomes': tuple(raw['outcomes'])})
        if len(result.tokens) != 2 or len(set(result.tokens)) != 2 or len(result.outcomes) != 2:
            raise ValueError('Only two distinct complementary outcome tokens are supported')
        if result.start_us >= result.end_us:
            raise ValueError('Market must have a positive duration')
        return result


def market_from_gamma(raw: dict) -> tuple[Market, dict]:
    slug = raw['slug']
    match = re.fullmatch(r'(btc|eth|sol|xrp)-updown-(5|15)m-(\d+)', slug)
    if not match:
        raise ValueError(f'Unsupported slug {slug}; expected a 5m or 15m crypto up/down market')
    tokens = tuple(map(str, decoded(raw['clobTokenIds'])))
    outcomes = tuple(decoded(raw['outcomes']))
    start = int(match[3]) * 1_000_000
    market = Market.from_dict(dict(condition_id=raw['conditionId'].lower(), slug=slug,
                                   tokens=tokens, outcomes=outcomes, start_us=start,
                                   end_us=start + int(match[2]) * 60_000_000,
                                   rules=raw.get('description', '')))
    prices = [number(p) for p in decoded(raw.get('outcomePrices', '[]'))]
    winner = None
    if raw.get('closed') is True and len(prices) == 2 and sorted(prices) == [0, 1]:
        winner = tokens[prices.index(Decimal(1))]
    # Evaluation labels are kept outside the Market object exposed to strategies.
    return market, {'winner': winner, 'source': 'gamma_closed_outcome_prices',
                    'closed': raw.get('closed'), 'prices': list(map(str, prices))}


@dataclass(frozen=True)
class Event:
    received_us: int
    exchange_us: int
    market: str
    token: str
    kind: str
    payload: dict
    identity: str
    witness: str = ''

    @classmethod
    def from_dict(cls, raw: dict) -> 'Event':
        return cls(**raw)


def normalize_row(raw: dict, hour: str) -> Event:
    kind = raw['event_type']
    fields = {'book': ('bids', 'asks'), 'price_change': ('price', 'size', 'side', 'best_bid', 'best_ask'),
              'best_bid_ask': ('best_bid', 'best_ask'), 'last_trade_price': ('price', 'size', 'side'),
              'tick_size_change': ('new_tick_size',), 'market_resolved': ('winning_asset_id',)}
    payload = {k: raw[k] for k in fields[kind] if raw.get(k) is not None}
    if kind == 'market_resolved' and 'winning_asset_id' in payload:
        payload['winning_asset_id'] = token_id(payload['winning_asset_id'])
    if raw.get('sequence') is None:
        raise ValueError('V3 row is missing sequence; cannot deduplicate reliably')
    return Event(timestamp_us(raw['timestamp_received'], numeric_unit='us'),
                 timestamp_us(raw['timestamp'], numeric_unit='ms'),
                 condition_id(raw['market']), token_id(raw['asset_id']) if raw.get('asset_id') is not None else '',
                 kind, payload, f'{hour}:{raw["sequence"]}', str(raw.get('source_witness') or ''))


def load_dataset(path: Path) -> tuple[dict, list[Market], list[Event]]:
    manifest = json.loads((path / 'dataset.json').read_text())
    if manifest.get('format_version') != 1:
        raise ValueError('Unsupported dataset version')
    events_name = manifest.get('events_file', 'events.jsonl')
    if events_name not in {'events.jsonl', 'events.jsonl.gz'}:
        raise ValueError('Unsupported events file')
    events_path = path / events_name
    if digest(events_path) != manifest['events_sha256']:
        raise ValueError('Dataset checksum mismatch; refetch or investigate modified data')
    markets = [Market.from_dict(m) for m in manifest['markets']]
    if len({m.condition_id for m in markets}) != len(markets):
        raise ValueError('Duplicate markets in dataset')
    events, seen = [], {}
    known_markets = {m.condition_id: m for m in markets}
    opener = gzip.open if events_path.suffix == '.gz' else open
    with opener(events_path, 'rt', encoding='utf-8') as stream:
        for line in stream:
            event = Event.from_dict(json.loads(line))
            if event.identity in seen:
                if seen[event.identity] != event:
                    raise ValueError(f'Conflicting duplicate event identity: {event.identity}')
                continue
            if event.market not in known_markets:
                raise ValueError('Event references an unknown market')
            if event.token and event.token not in known_markets[event.market].tokens:
                raise ValueError('Event references an unknown outcome token')
            if any(not isinstance(t, int) or isinstance(t, bool) or t < 0 for t in (event.received_us, event.exchange_us)):
                raise ValueError('Normalized timestamps must be nonnegative integer microseconds')
            seen[event.identity] = event
            events.append(event)
    # Sequence breaks ties within an hour; string sorting would put 10 before 2.
    # It never replaces receive time as the replay clock.
    def order(event: Event):
        hour, _, sequence = event.identity.rpartition(':')
        return (event.received_us, event.exchange_us, hour,
                int(sequence) if sequence.isdigit() else -1, event.identity)
    events.sort(key=order)
    return manifest, markets, events


def iter_dataset_markets(path: Path):
    """Spool compressed per-market partitions, then sort only one market in RAM.

    Input is scanned once. Temporary partitions are removed when the generator is
    exhausted/closed; the original dataset is preserved, including its checksum.
    """
    manifest = json.loads((path / 'dataset.json').read_text())
    filename = manifest.get('events_file', 'events.jsonl')
    if manifest.get('format_version') != 1 or filename not in {'events.jsonl', 'events.jsonl.gz'}:
        raise ValueError('Unsupported dataset version or event file')
    if digest(path / filename) != manifest['events_sha256']:
        raise ValueError('Dataset checksum mismatch')
    markets = [Market.from_dict(m) for m in manifest['markets']]
    if not markets or len({m.condition_id for m in markets}) != len(markets):
        raise ValueError('Empty or duplicate markets')
    with tempfile.TemporaryDirectory(prefix='polymarket-replay-') as folder:
        root = Path(folder)
        partitions = {m.condition_id: root / str(i) for i, m in enumerate(markets)}
        with ExitStack() as stack:
            streams = {}
            for key, partition in partitions.items():
                partition.mkdir()
                streams[key] = stack.enter_context(gzip.open(partition / 'events.jsonl.gz', 'wt', encoding='utf-8'))
            opener = gzip.open if filename.endswith('.gz') else open
            source = stack.enter_context(opener(path / filename, 'rt', encoding='utf-8'))
            for line in source:
                key = json.loads(line)['market']
                if key not in streams:
                    raise ValueError('Event references an unknown market')
                streams[key].write(line)
        for market in markets:
            partition = partitions[market.condition_id]
            write_json(partition / 'dataset.json', {**manifest, 'markets': [market.__dict__],
                       'events_file': 'events.jsonl.gz', 'events_sha256': digest(partition / 'events.jsonl.gz')})
            yield load_dataset(partition)
