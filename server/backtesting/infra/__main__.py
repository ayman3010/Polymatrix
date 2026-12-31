import argparse
import json
from pathlib import Path

from .config import Config
from .data import Dataset, PMDataReader, market_from_slug, prepare, scheduled_markets
from .policy import DevelopmentPolicy, folds
from .runner import run
from .types import utc_us


def main():
    parser = argparse.ArgumentParser(description="Offline strategy-research infrastructure (development only)")
    commands = parser.add_subparsers(dest="command", required=True)
    normal = commands.add_parser("prepare", help="Normalize explicit PMData markets, keeping labels separate")
    normal.add_argument("--root", type=Path, default=Path("server/backtesting/data/pmdata"))
    universe = normal.add_mutually_exclusive_group(required=True)
    universe.add_argument("--market", action="append", help="Repeat for each explicit market, including missing files")
    universe.add_argument("--series", action="append", help="Enumerate every scheduled market, e.g. btc:5m; repeat across assets")
    normal.add_argument("--start", required=True, help="Inclusive ISO timestamp with UTC offset")
    normal.add_argument("--end", required=True, help="Exclusive ISO timestamp with UTC offset")
    normal.add_argument("--initial-tick", default="0.01")
    normal.add_argument("--min-size", default="5", help="Declared initial simulation assumption")
    normal.add_argument("--recovered-labels", type=Path)
    normal.add_argument("--venue-policy", choices=["halt_envelopes", "book_only"], default="halt_envelopes")
    normal.add_argument("--output", type=Path, required=True)
    normal.add_argument("--min-free-gb", type=float, default=10)
    simulate = commands.add_parser("run", help="Run no-trade infrastructure checks or a registered Strategy factory")
    simulate.add_argument("--dataset", type=Path, required=True)
    simulate.add_argument("--output", type=Path, required=True)
    simulate.add_argument("--config", type=Path)
    simulate.add_argument("--strategy", help="module:factory; factory(FitData, parameters) returns a fresh Strategy")
    simulate.add_argument("--registration", type=Path)
    simulate.add_argument("--registry", type=Path, default=Path("server/backtesting/results/research_trials.sqlite3"))
    simulate.add_argument("--fold", choices=[f.name for f in folds()])
    simulate.add_argument("--suite", action="store_true", help="Run the fixed execution-assumption suite")
    args = parser.parse_args()
    if args.command == "prepare":
        policy = DevelopmentPolicy(utc_us(args.start), utc_us(args.end))
        settings = dict(tick=args.initial_tick, min_size=args.min_size)
        markets = (scheduled_markets(policy, args.series, **settings) if args.series else
                   [market_from_slug(slug, **settings) for slug in args.market])
        result = prepare(PMDataReader(args.root, markets, policy, venue_policy=args.venue_policy), args.output,
                         args.recovered_labels, min_free_bytes=int(args.min_free_gb * 1024**3))
        print(json.dumps({"events": result["events"], "missing_files": result["missing_files"]}))
    else:
        config = Config.from_dict(json.loads(args.config.read_text())) if args.config else Config()
        result = run(Dataset(args.dataset), args.output, config, factory_spec=args.strategy,
                     registration=json.loads(args.registration.read_text()) if args.registration else None,
                     registry_path=args.registry if args.strategy else None,
                     fold=next((f for f in folds() if f.name == args.fold), None), suite=args.suite)
        print(json.dumps(result))


if __name__ == "__main__":
    main()
