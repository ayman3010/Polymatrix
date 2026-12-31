#!/usr/bin/env python3
"""Recover missing official terminal outcomes without editing historical streams."""
from __future__ import annotations
import argparse
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import time
import urllib.request
import urllib.error


def official_label(slug):
    url = 'https://gamma-api.polymarket.com/markets/slug/' + slug
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent':'polymarket-profiler'}), timeout=30) as response:
                raw = json.load(response)
            break
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2: raise
            time.sleep(2 ** attempt)
    if raw.get('slug') != slug:
        raise ValueError('Official response slug mismatch')
    if raw.get('closed') is not True or raw.get('umaResolutionStatus') != 'resolved':
        return None
    outcomes, prices = raw.get('outcomes'), raw.get('outcomePrices')
    outcomes = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
    prices = json.loads(prices) if isinstance(prices, str) else prices
    if not isinstance(prices, list) or sorted(prices) != ['0','1'] or not isinstance(outcomes, list) or set(outcomes) != {'Up','Down'}:
        raise ValueError('Ambiguous official binary settlement')
    return dict(slug=slug, closed=True, resolution_status='resolved', prices=prices,
                winner=outcomes[prices.index('1')], source=url,
                retrieved_at=datetime.now(timezone.utc).isoformat(), published_us=None)


def sha256(path):
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def sync(root, start, end, fetch_label=official_label):
    import duckdb
    root = Path(root)
    counts = dict(recovered=0, pending=0, failed=0, skipped=0)
    print(f'Checking settlement labels {start.isoformat()} through {end.isoformat()}.', flush=True)
    with duckdb.connect() as db:
        for manifest in sorted((root/'polymarket/l2').glob('*/*/*/manifest.json')):
            day = manifest.parent.name
            if not start.isoformat() <= day <= end.isoformat(): continue
            asset, frame = manifest.parts[-4:-2]
            output = root/'polymarket/resolutions'/asset/frame/(day+'.json')
            try:
                saved = json.loads(output.read_text()) if output.exists() else {'labels':[], 'checked_files':{}}
                files = json.loads(manifest.read_text())['files']
            except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
                counts['failed'] += 1
                print(f'Resolution recovery failed for {asset}-{frame} {day}: {exc}', flush=True)
                continue
            labels = {r['slug']:r for r in saved['labels']}
            checked = dict(saved.get('checked_files',{}))
            for item in files:
                name = item['name']
                path = manifest.parent/name
                if Path(name).name != name or not name.endswith('.parquet'):
                    raise ValueError('Unexpected market filename')
                slug = path.stem
                try:
                    recorded = item['sha256']
                    if checked.get(slug) == recorded and path.stat().st_size == item['bytes']:
                        counts['skipped'] += 1
                        continue
                    sha = sha256(path)
                    if sha != recorded: raise ValueError('Local market checksum mismatch')
                    rows = db.execute("SELECT winning_outcome FROM read_parquet(?) WHERE event_type = 'market_resolved' AND winning_outcome IS NOT NULL", [str(path)]).fetchall()
                    winners = {str(row[0]).lower() for row in rows}
                    if winners:
                        if not winners <= {'up','down','yes','no'} or len({w in {'up','yes'} for w in winners}) != 1:
                            raise ValueError('Conflicting local settlement labels')
                        if slug in labels and (labels[slug]['winner']=='Up') != (next(iter(winners)) in {'up','yes'}):
                            raise ValueError('Official/local settlement disagreement')
                        checked[slug] = sha
                    else:
                        label = labels.get(slug) or fetch_label(slug)
                        if label is None:
                            counts['pending'] += 1
                            continue
                        labels[slug] = label
                        checked[slug] = sha
                        counts['recovered'] += 1
                except Exception as exc:
                    counts['failed'] += 1
                    print(f'Resolution recovery failed for {slug}: {exc}', flush=True)
            result = {'labels':sorted(labels.values(),key=lambda r:r['slug']), 'checked_files':checked}
            if result != saved:
                output.parent.mkdir(parents=True, exist_ok=True)
                temporary = output.with_suffix('.tmp')
                temporary.write_text(json.dumps(result, indent=2)+'\n')
                temporary.replace(output)
    print('Settlement labels: '+', '.join(f'{k}={v}' for k,v in counts.items()), flush=True)
    return counts


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--start',type=date.fromisoformat,required=True)
    parser.add_argument('--end',type=date.fromisoformat,required=True)
    args=parser.parse_args()
    raise SystemExit(1 if sync(args.root,args.start,args.end)['failed'] else 0)
