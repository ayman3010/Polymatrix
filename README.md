# Polymatrix

Polymatrix is a research platform for Polymarket. It combines a React interface and Flask API with a Python engine that replays order books and models whether a bid would fill before cancellation.

## Explore the research

[Testing a five-second market-making signal](docs/research/markouts.md) walks through a forward test across 1,116 Bitcoin markets. The [queue model](server/backtesting/research/ml-maker-protect/queue_model.py) and [paper-trading comparison](server/backtesting/research/ml-maker-protect/phase5_paper_check.py) show how I evaluated the trading rule.

This source edition includes the web app, market data clients, execution and simulation code, selected research and tests. Private trading records, raw market data, deployment configuration, mobile packaging and most exploratory studies are excluded. Reproducing the empirical results requires separate data.

## Local development

Use Python 3.11 or newer and Node.js 20 or newer. Start in the project root.

~~~sh
git config core.hooksPath .githooks
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r server/requirements.txt
npm ci
~~~

Use [.env.example](.env.example) as a list of optional environment settings. Supply values through your local environment. Account features require a separate PostgreSQL database, a JWT secret and a base64-encoded 32-byte encryption key. Set SCORECARD_WALLET for wallet reconciliation and POLYGON_RPC_URL to use your own Polygon endpoint. Use test data and keep trading credentials unset for offline research.

Run the interface with `npm run dev:full`. Vite listens on 127.0.0.1 port 5173 and proxies API calls to Flask on port 5001. Run `npm run build` to compile the frontend.

## Offline checks

~~~sh
python -m pip install pytest
PYTHONPATH=server:. python -m pytest -q tests/test_calibrate_maker_fills.py tests/test_maker_probe_report.py tests/test_live_trading_default.py server/_services/tests/test_scorecard.py server/_services/tests/test_resolve_wallet.py server/backtesting/research/common/test_fill_model.py
python3 scripts/check_secrets.py
~~~

The commit hook checks the Git index for sensitive files and common credential formats. Review staged changes manually as well. This software includes live execution code. The offline tests do not require funded accounts.

## License

MIT
