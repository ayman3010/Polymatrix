"""Bounded V3 extraction through DuckDB HTTP range reads; no Polymarket credentials."""
from __future__ import annotations

import json
import gzip
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

from .archive_inputs import digest, json_default, market_from_gamma, normalize_row, timestamp_us, write_json

ARCHIVE = 'https://archive.pendulumflow.com'
GAMMA = 'https://gamma-api.polymarket.com'
KINDS = ('book', 'price_change', 'best_bid_ask', 'last_trade_price', 'tick_size_change', 'market_resolved')


def fetch_native_btc_v3(destination: Path, end: str, reserve_gb: float = 10):
    """Resume hourly native BTC 5m extracts. Never equate saved with complete books."""
    import fcntl
    import shutil
    from urllib.error import HTTPError
    from urllib.parse import urlencode
    destination.mkdir(parents=True, exist_ok=True)
    lock = (destination / 'acquisition.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    lower = datetime(2026, 8, 18, 6, tzinfo=timezone.utc)
    upper = datetime.fromisoformat(end.replace('Z', '+00:00'))
    progress_path = destination / 'progress.json'
    progress = json.loads(progress_path.read_text()) if progress_path.exists() else {'hours': {}}
    progress.update(start=lower.isoformat(), end_exclusive=upper.isoformat(),
                    scope='BTC 5-minute, both outcomes, all native event types', state='running')

    def persist():
        from collections import Counter
        progress['updated_at'] = datetime.now(timezone.utc).isoformat()
        progress['counts'] = dict(Counter(v['status'] for v in progress['hours'].values()))
        progress['saved_bytes'] = sum(v.get('bytes', 0) for v in progress['hours'].values())
        tmp = progress_path.with_suffix('.tmp')
        write_json(tmp, progress)
        tmp.replace(progress_path)

    hour = lower
    while hour < upper:
        progress['hours'].setdefault(hour.strftime('%Y-%m-%dT%H'), {'status': 'pending'})
        hour += timedelta(hours=1)
    persist()
    con = connection(destination / 'cache', remote=True)
    con.execute("SET memory_limit='1GB'")
    con.execute("SET threads=2")
    con.execute("SET preserve_insertion_order=false")
    con.execute("SET max_temp_directory_size='2GB'")
    metadata_dir = destination / 'metadata'
    metadata_dir.mkdir(exist_ok=True)
    try:
        for key, previous in progress['hours'].items():
            if previous['status'] in ('saved', 'saved_empty'):
                if digest(Path(previous['path'])) != previous['sha256']:
                    raise ValueError(f'Saved checksum mismatch: {key}')
                continue
            if shutil.disk_usage(destination).free < reserve_gb * 1e9:
                progress['state'] = 'storage_reserve_reached'
                break
            hour = datetime.strptime(key, '%Y-%m-%dT%H').replace(tzinfo=timezone.utc)
            target = destination / hour.strftime('%Y-%m-%d/%H')
            target.mkdir(parents=True, exist_ok=True)
            progress['hours'][key] = {'status': 'running'}
            persist()
            try:
                base = f'{ARCHIVE}/v3/' + hour.strftime('%Y-%m-%d/%H')
                source = public_json(base + '/manifest.json')
                filename = source.get('file')
                if filename != key + '.parquet':
                    raise ValueError('Unexpected archive filename')
                write_json(target / 'source_manifest.json', source)
                # Include adjacent market lifecycles; no event-time truncation.
                slugs = [f'btc-updown-5m-{t}' for t in range(int(hour.timestamp())-3600, int(hour.timestamp())+7200, 300)]
                missing = [s for s in slugs if not (metadata_dir / (s+'.json')).exists()]
                if missing:
                    query = urlencode([('limit', '50'), ('closed', 'true')] + [('slug', s) for s in missing])
                    response = public_json(GAMMA + '/markets/keyset?' + query)
                    for market in response.get('markets', []):
                        if market.get('slug') not in missing:
                            raise ValueError('Unexpected Gamma market')
                        write_json(metadata_dir / (market['slug']+'.json'), market)
                markets = [json.loads((metadata_dir/(s+'.json')).read_text()) for s in slugs if (metadata_dir/(s+'.json')).exists()]
                ids = sorted({m['conditionId'].lower() for m in markets})
                if not ids:
                    raise ValueError('No matching Gamma metadata; refusing empty selection')
                write_json(target / 'selection.json', {'condition_ids': ids, 'slugs': slugs,
                    'missing_metadata_slugs': [s for s in slugs if not (metadata_dir/(s+'.json')).exists()]})
                partial = target / 'events.partial.parquet'
                if partial.exists():
                    partial.rename(target / ('events.failed.'+str(datetime.now().timestamp())+'.parquet'))
                url = base + '/' + filename
                parameters = [url] + [bytes.fromhex(i[2:]) for i in ids] + [str(partial)]
                placeholders = ','.join(f'${i}' for i in range(2, len(ids)+2))
                con.execute(f"COPY (SELECT * FROM read_parquet($1, file_row_number=true) WHERE market IN ({placeholders})) TO ${len(parameters)} (FORMAT PARQUET, COMPRESSION ZSTD, COMPRESSION_LEVEL 9)", parameters)
                rows = con.execute('SELECT count(*) FROM read_parquet(?)', [str(partial)]).fetchone()[0]
                observed = con.execute('SELECT DISTINCT market FROM read_parquet(?)', [str(partial)]).fetchall()
                sha = digest(partial)
                final = target / 'events.parquet'
                partial.replace(final)
                record = {'status': 'saved' if rows else 'saved_empty', 'path': str(final),
                    'rows': rows, 'bytes': final.stat().st_size, 'sha256': sha,
                    'absent_condition_ids': sorted(set(ids)-{'0x'+v[0].hex() for v in observed}),
                    'source_url': url, 'upstream_whole_file_verified': False,
                    'book_quality_audited': False, 'reader_sha256': digest(Path(__file__))}
                write_json(target / 'manifest.json', record)
                progress['hours'][key] = record
            except HTTPError as exc:
                progress['hours'][key] = {'status': 'source_missing' if exc.code == 404 else 'failed', 'error': str(exc)}
            except Exception as exc:
                progress['hours'][key] = {'status': 'failed', 'error': f'{type(exc).__name__}: {exc}'}
            persist()
            print(json.dumps({'hour': key, **progress['hours'][key]}), flush=True)
        else:
            progress['state'] = 'pass_finished'
    finally:
        con.close()
        persist()
        lock.close()


def slugs_for_range(start: str, *, symbol: str, minutes: int, count: int) -> list[str]:
    if symbol not in {'btc', 'eth', 'sol', 'xrp'} or minutes not in {5, 15} or not 1 <= count <= 48:
        raise ValueError('Choose a supported symbol, 5/15 minutes, and 1–48 markets')
    start_us = timestamp_us(start, numeric_unit='us')
    interval_us = minutes * 60_000_000
    if start_us % interval_us:
        raise ValueError('Start must align exactly with a market boundary in UTC')
    return [f'{symbol}-updown-{minutes}m-{(start_us + i * interval_us) // 1_000_000}' for i in range(count)]


def public_json(url: str) -> dict:
    request = Request(url, headers={'User-Agent': 'polymarket-profiler-backtest/1.0'})
    with urlopen(request, timeout=45) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError('Unexpectedly large metadata response')
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError('Metadata must be an object')
    return result


def connection(cache: Path, *, remote: bool):
    import duckdb
    cache.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(config={'memory_limit': '512MB', 'threads': '4',
                                'temp_directory': str((cache / 'tmp').resolve()),
                                'extension_directory': str((cache / 'extensions').resolve())})
    con.execute("SET TimeZone = 'UTC'")
    if remote:
        con.execute('INSTALL httpfs')
        con.execute('LOAD httpfs')
        con.execute('SET http_timeout = 60')
        con.execute('SET http_retries = 2')
    return con


def extract(slugs: list[str], destination: Path, *, warmup_minutes: int = 5,
            tail_minutes: int = 2, max_hours: int = 4, max_events: int = 2_000_000,
            cache: Path = Path('server/backtesting/data/cache')) -> dict:
    """Snapshot metadata and cache a small normalized subset of the remote corpus.

    Full upstream SHA checks require downloading the whole hour; selective reads do
    not claim that verification. We hash the exact derived events and retain manifests.
    """
    if destination.exists() or destination.with_name(destination.name + '.partial').exists():
        raise ValueError('Destination already exists (including partial extractions); choose a new directory')
    if not slugs or len(slugs) > 48 or len(set(slugs)) != len(slugs):
        raise ValueError('Provide 1–48 unique market slugs')
    if min(warmup_minutes, tail_minutes) < 0 or not 1 <= max_hours <= 48 or max_events < 1:
        raise ValueError('Invalid extraction limits')
    # Validate user-controlled slugs before constructing any URL.
    import re
    if any(not re.fullmatch(r'(btc|eth|sol|xrp)-updown-(5|15)m-\d+', s) for s in slugs):
        raise ValueError('Only explicit 5m/15m crypto up/down slugs are accepted')
    markets, labels, raw_markets = [], {}, []
    for slug in slugs:
        print(f'Reading market metadata: {slug}', file=sys.stderr, flush=True)
        raw = public_json(f'{GAMMA}/markets/slug/{slug}')
        market, label = market_from_gamma(raw)
        if market.slug != slug:
            raise ValueError('Gamma returned a different market')
        markets.append(market)
        labels[market.condition_id] = label
        raw_markets.append(raw)
    windows = [(m.start_us - warmup_minutes * 60_000_000, m.end_us + tail_minutes * 60_000_000) for m in markets]
    markets_by_condition = {m.condition_id: m for m in markets}
    hours = set()
    for lower, upper in windows:
        hour = datetime.fromtimestamp(lower / 1_000_000, timezone.utc).replace(minute=0, second=0, microsecond=0)
        while hour.timestamp() * 1_000_000 < upper:
            hours.add(hour)
            hour += timedelta(hours=1)
    if len(hours) > max_hours:
        raise ValueError(f'Request needs {len(hours)} archive hours, exceeding --max-hours={max_hours}')
    if min(hours) < datetime(2026, 8, 18, 6, tzinfo=timezone.utc):
        raise ValueError('This reader supports V3 only, from 2026-08-18T06:00Z')
    partial = destination.with_name(destination.name + '.partial')
    partial.mkdir(parents=True)
    (partial / 'sources').mkdir()
    for market, raw in zip(markets, raw_markets):
        write_json(partial / 'sources' / f'{market.slug}.json', raw)
    sources, count, duplicates, seen = [], 0, 0, set()
    con = connection(cache, remote=True)
    try:
        events_path = partial / 'events.jsonl.gz'
        with gzip.open(events_path, 'wt', encoding='utf-8', compresslevel=6) as output:
            for hour in sorted(hours):
                key = hour.strftime('%Y-%m-%d/%H')
                base = f'{ARCHIVE}/v3/{key}'
                print(f'Filtering archive hour {key}; HTTP reads may still transfer substantial data.', file=sys.stderr, flush=True)
                manifest = public_json(base + '/manifest.json')
                filename = manifest.get('file')
                if not isinstance(filename, str) or filename != hour.strftime('%Y-%m-%dT%H.parquet'):
                    raise ValueError('Unexpected archive filename')
                source_file = partial / 'sources' / hour.strftime('%Y-%m-%dT%H.manifest.json')
                write_json(source_file, manifest)
                url = base + '/' + filename
                schema = {row[0]: row[1] for row in con.execute('DESCRIBE SELECT * FROM read_parquet(?)', [url]).fetchall()}
                for field in ['market', 'asset_id', 'event_type', 'sequence', 'timestamp', 'timestamp_received', 'bids', 'asks']:
                    if field not in schema:
                        raise ValueError(f'Archive schema missing {field}')
                if schema['market'] != 'BLOB' or schema['asset_id'] != 'BLOB':
                    raise ValueError('Expected V3 binary identifiers; older schemas require a separate adapter')
                fields = ['timestamp_received', 'timestamp', 'sequence', 'event_type', 'market', 'asset_id',
                          'bids', 'asks', 'price', 'size', 'side', 'best_bid', 'best_ask', 'winning_asset_id', 'new_tick_size']
                if 'source_witness' in schema:
                    fields.append('source_witness')
                # Market columns are physically sorted within each product: keep the BLOB
                # predicates uncast so the Parquet reader can prune matching row groups.
                predicates, parameters = [], [url]
                for market, (lower, upper) in zip(markets, windows):
                    # Keep only the canonical Yes token at the Parquet scan. Resolution
                    # events are tiny and retained for provenance even though Gamma
                    # labels remain the primary settlement source.
                    predicates.append('(market = ? AND timestamp_received >= ? AND timestamp_received < ? AND (asset_id = ? OR event_type = \'market_resolved\'))')
                    parameters.extend([bytes.fromhex(market.condition_id[2:]),
                                       datetime.fromtimestamp(lower / 1_000_000, timezone.utc),
                                       datetime.fromtimestamp(upper / 1_000_000, timezone.utc),
                                       bytes.fromhex(market.yes_token[2:]) if market.yes_token.startswith('0x') else int(market.yes_token).to_bytes(32, 'big')])
                kinds = ','.join('?' for _ in KINDS)
                sql = f'SELECT {",".join(fields)} FROM read_parquet(?) WHERE ({" OR ".join(predicates)}) AND event_type IN ({kinds})'
                cursor = con.execute(sql, [*parameters, *KINDS])
                names = [column[0] for column in cursor.description]
                hour_rows = 0
                while rows := cursor.fetchmany(4096):
                    for row in rows:
                        event = normalize_row(dict(zip(names, row)), key)
                        # Binary markets are stored in the compact canonical form:
                        # keep Yes depth and derive No prices during replay.
                        if event.kind != 'market_resolved' and event.token != markets_by_condition[event.market].yes_token:
                            continue
                        if event.identity in seen:
                            duplicates += 1
                            continue
                        seen.add(event.identity)
                        count += 1
                        hour_rows += 1
                        if count > max_events:
                            raise ValueError('Exceeded --max-events; narrow the market range')
                        output.write(json.dumps(asdict(event), default=json_default, separators=(',', ':')) + '\n')
                sources.append({'hour': key, 'url': url, 'upstream_sha256': manifest.get('sha256'),
                                'manifest_sha256': digest(source_file), 'upstream_full_checksum_verified': False,
                                'schema': schema, 'extracted_rows': hour_rows})
                print(f'Extracted {hour_rows:,} rows from {key}', file=sys.stderr, flush=True)
        if not count:
            raise ValueError('No archive events matched these markets; no usable dataset produced')
        metadata = {'format_version': 1, 'markets': [asdict(m) for m in markets], 'labels': labels,
                    'events_file': events_path.name, 'events_sha256': digest(events_path), 'event_count': count,
                    'duplicates_removed': duplicates,
                    'provenance': {'provider': ARCHIVE, 'corpus': 'v3', 'license': 'CC BY 4.0',
                                   'attribution': 'PendulumFlow — https://archive.pendulumflow.com/',
                                   'retrieved_at': datetime.now(timezone.utc).isoformat(), 'sources': sources,
                                   'market_metadata_files': {m.slug: digest(partial / 'sources' / f'{m.slug}.json') for m in markets},
                                   'warmup_minutes': warmup_minutes, 'tail_minutes': tail_minutes,
                                   'note': 'Selective HTTP Parquet reads. Derived dataset checksummed; full upstream files not downloaded or verified.'}}
        write_json(partial / 'dataset.json', metadata)
        partial.rename(destination)
        return metadata
    finally:
        con.close()
