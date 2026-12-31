"""The pyarrow quote reader gives the same rows, values, types and order as the DuckDB query it replaced."""
import random
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.backtesting.infra import data as D  # noqa: E402
from server.backtesting.infra.types import SECOND  # noqa: E402


def _file(tmp_path, slug, start_us, seed):
    rng = random.Random(seed)
    rows = []
    t = start_us - 90 * SECOND
    for i in range(400):
        t += rng.choice([0, 0, 1000, 250_000, 2 * SECOND])          # equal receipt times happen
        kind = rng.choices(["price_change", "book", "tick_size_change", "last_trade_price"], [80, 8, 2, 10])[0]
        book = kind == "book"
        rows.append({
            "market_slug": slug if rng.random() > 0.002 else None,
            "timestamp": t - rng.randint(0, 50_000),
            "local_timestamp": t if rng.random() > 0.01 else None,
            "event_type": kind,
            "ask_prices": [0.5 + k / 100 for k in range(3)] if book else None,
            "ask_sizes": [10.0, 20.0, 30.0] if book else None,
            "bid_prices": [0.49 - k / 100 for k in range(3)] if book else None,
            "bid_sizes": [5.0, 6.0, 7.0] if book else None,
            "best_ask": 0.51 if kind == "price_change" else None,
            "best_bid": 0.49 if kind == "price_change" else None,
            "pc_price": 0.5 if kind == "price_change" else None,
            "pc_size": float(i) if kind == "price_change" else None,
            "pc_side": rng.choice(["BUY", "SELL"]) if kind == "price_change" else None,
            "new_tick_size": "0.001" if kind == "tick_size_change" else None,
            "winning_outcome": None,
        })
    head = rows[:40]
    rng.shuffle(head)                                                 # rows not in receipt order
    rows[:40] = head
    schema = pa.schema([("market_slug", pa.large_string()), ("timestamp", pa.timestamp("us")),
                        ("local_timestamp", pa.timestamp("us")), ("event_type", pa.large_string()),
                        ("ask_prices", pa.large_list(pa.float64())), ("ask_sizes", pa.large_list(pa.float64())),
                        ("bid_prices", pa.large_list(pa.float64())), ("bid_sizes", pa.large_list(pa.float64())),
                        ("best_ask", pa.float64()), ("best_bid", pa.float64()), ("pc_price", pa.float64()),
                        ("pc_size", pa.float64()), ("pc_side", pa.large_string()),
                        ("new_tick_size", pa.large_string()), ("winning_outcome", pa.large_string())])
    path = tmp_path / f"{slug}.parquet"
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return path


def test_quote_table_matches_the_duckdb_cursor(tmp_path):
    reader = D.PMDataReader.__new__(D.PMDataReader)
    for seed in range(6):
        market = D.market_from_slug(f"btc-updown-5m-{1792454400 + 300 * seed}")
        path = _file(tmp_path, market.slug, market.start_us, seed)
        for inbound in (0, 6000, 2 * SECOND, 60 * SECOND, 600 * SECOND):
            lower, upper = market.start_us - inbound, market.end_us
            with reader._quote_cursor([(market, path, lower, upper)]) as (cursor, _):
                old = cursor.to_arrow_table().combine_chunks()
            new = D.PMDataReader._quote_table(market, path, lower, upper)
            assert new.num_rows == old.num_rows
            for name in new.column_names:
                assert old[name].cast(new[name].type).equals(new[name]), (seed, inbound, name)
