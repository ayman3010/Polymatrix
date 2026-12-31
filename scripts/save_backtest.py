#!/usr/bin/env python3
"""Run a backtest into the app's simulation store and print the link that opens it.

The run goes into server/backtesting/results/web_jobs, the same store as the Simulate page, so
the link opens with the results loaded. If the same run (same strategy, interval, settings, data
and engine) is already saved, the saved run is reused and nothing runs again.

    python3 scripts/save_backtest.py --strategy staleask --series btc:5m \
        --start 2026-10-20T00:00:00Z --end 2026-10-21T00:00:00Z \
        [--parameters '{"edge": 0.03}'] [--execution '{"taker_delay_ms": 50}']

Prints progress to stderr and one JSON line to stdout: id, status, url and the key summary numbers.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.backtesting.infra.backtest_jobs import BacktestingService  # noqa: E402

KEYS = ('scheduled_markets', 'filled_markets', 'entry_attempts', 'win_rate', 'pnl_net', 'fees',
        'net_per_filled_market', 'settled_market_drawdown', 'elapsed_seconds')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--strategy', required=True)
    parser.add_argument('--series', required=True, help='btc:5m, eth:5m, sol:5m, btc:15m, all:5m or all:15m')
    parser.add_argument('--start', required=True, help='UTC start, for example 2026-10-20T00:00:00Z')
    parser.add_argument('--end', required=True, help='UTC end (exclusive)')
    parser.add_argument('--parameters', type=json.loads, default=None, help='strategy parameters as JSON')
    parser.add_argument('--execution', type=json.loads, default=None, help='execution settings as JSON')
    parser.add_argument('--book-policy', default='book_first')
    parser.add_argument('--base-url', default='http://localhost:5173')
    parser.add_argument('--prefer-recorder', action='store_true',
                        help='read our recorder data (recorder_pmdata) even where PMData has the market; for checks')
    args = parser.parse_args()
    if args.prefer_recorder:
        os.environ['PMDATA_PREFER'] = 'recorder'  # inherited by the run subprocess

    service = BacktestingService(start_worker=False, recover=False)
    job = service.submit_batch(args.strategy, args.start, args.end, args.series, args.parameters,
                               args.book_policy, None, args.execution)
    identifier = job['id']
    url = f'{args.base_url}/replay/simulate?simulation={identifier}'
    print(f'run {identifier}: {url}', file=sys.stderr)
    if job['status'] == 'queued' and not service.queue.empty():
        # This process created the job: run it here, in the same worker the app uses.
        service.queue.get_nowait()
        worker = threading.Thread(target=service._execute, args=(identifier,), daemon=True)
        worker.start()
    else:
        worker = None
    # A reused job may still be running in the app; wait for its end either way.
    last = None
    while True:
        job = service.get(identifier)
        if job['status'] not in {'queued', 'running'} and (worker is None or not worker.is_alive()):
            break
        progress = job.get('progress') or {}
        line = f"{job['status']}: {progress.get('stage', '')} {progress.get('completed_markets', 0)}/{progress.get('total_markets', '?')} markets"
        if line != last:
            print(line, file=sys.stderr)
            last = line
        time.sleep(2)
    out = {'id': identifier, 'status': job['status'], 'url': url}
    if job['status'] == 'completed':
        summary = service.result(identifier)['summary']
        out['summary'] = {k: summary.get(k) for k in KEYS}
    else:
        out['error'] = job.get('error')
    print(json.dumps(out, default=str))
    return 0 if job['status'] == 'completed' else 1


if __name__ == '__main__':
    sys.exit(main())
