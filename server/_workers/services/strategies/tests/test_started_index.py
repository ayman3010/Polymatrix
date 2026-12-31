"""The started index kept between clock turns gives exactly what a fresh scan of the monitor's index gives."""

import asyncio
import copy
import os
import random
import re
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402
from _workers.services.monitoring.order_controller import OrderController  # noqa: E402
from _workers.services.strategies.resting_maker_strategy import (  # noqa: E402
    StartedIndex,
    started_windows_by_segment,
)
from _workers.services.streams.order_book_state import OrderBookState  # noqa: E402

SEGMENTS = ("_late_favourite_maker_", "_updown_maker_", "_lab_")
NAMES = ["btc_lab_microbid_5m", "eth_lab_staleask_5m", "btc_updown_maker_15m", "btc_late_favourite_maker_5m",
         "btc_crypto_updown_5m", "BTC_LAB_Spot10_15m", None, "simple"]
STATUSES = ["started", "started", "started", "loaded", "executing", "cancelled", None]


def _shape(result):
    """Every level in iteration order, rows by identity."""
    return [(seg, [(key, [(tok, id(row)) for tok, row in rows.items()]) for key, rows in by_key.items()])
            for seg, by_key in result.items()]


def _run(seed, steps=1500):
    rng = random.Random(seed)
    keep = []                                   # every row stays alive, so ids are never reused
    seq = [0]

    def new_row(cond, token=None, oid=None):
        seq[0] += 1
        row = {"id": oid or f"o{seq[0]}", "condition_id": cond, "token_id": token or f"{cond}-{rng.choice('UD')}",
               "status": rng.choice(STATUSES), "strat_name": rng.choice(NAMES), "strat_id": rng.choice("abc"),
               "outcome": rng.choice(["up", "down", "Up", None])}
        keep.append(row)
        return row

    def add(index, row):                        # as the monitor's _add_or_update_active_order
        orders = index.setdefault(row["condition_id"], {}).setdefault(row["token_id"], [])
        for i, existing in enumerate(orders):
            if existing["id"] == row["id"]:
                orders[i] = row
                return
        orders.append(row)

    def remove(index, row, cond=None):          # as _remove_order_from_index / _finalize_filled_order
        cond = cond or row["condition_id"]
        by_token = index.get(cond)
        if not by_token or row["token_id"] not in by_token:
            return
        by_token[row["token_id"]] = [o for o in by_token[row["token_id"]] if o["id"] != row["id"]]
        if not by_token[row["token_id"]]:
            del by_token[row["token_id"]]
        if not by_token:
            del index[cond]

    def rows_of(index):
        return [(c, o) for c, by in index.items() for orders in by.values() for o in orders]

    index = {}
    for _ in range(30):
        add(index, new_row(f"c{rng.randrange(8)}"))
    cache = StartedIndex()
    hits = rebuilt = 0
    last = None
    for _ in range(steps):
        op = rng.random()
        present = rows_of(index)
        if op < 0.30:
            pass                                                    # a quiet turn
        elif op < 0.45 or not present:
            add(index, new_row(f"c{rng.randrange(8)}"))
        elif op < 0.55:                                             # the same order, fresh from the database
            _, old = rng.choice(present)
            row = dict(old, status=rng.choice(STATUSES))
            keep.append(row)
            add(index, row)
        elif op < 0.65:
            cond, row = rng.choice(present)
            remove(index, row, cond)
        elif op < 0.85:                                             # status written in place, flips back too
            _, row = rng.choice(present)
            row["status"] = rng.choice(["started", "loaded", "filled"]) if row["status"] != "started" else "filled"
        elif op < 0.90:                                             # a row moves under another condition key
            cond, row = rng.choice(present)
            remove(index, row, cond)
            other = f"c{rng.randrange(8)}"
            index.setdefault(other, {}).setdefault(row["token_id"], []).append(row)
        elif op < 0.93:                                             # the index is rebuilt (startup sync)
            fresh = {}
            for _, row in present:
                add(fresh, row)
            index = fresh
        elif op < 0.97:                                             # same rows, another order of conditions
            index = {c: index[c] for c in rng.sample(list(index), len(index))}
        else:                                                       # same rows, the last condition renamed
            new = f"c{rng.randrange(8, 12)}"
            if index and new not in index:
                index[new] = index.pop(list(index)[-1])
        got = cache.get(index, SEGMENTS)
        assert _shape(got) == _shape(started_windows_by_segment(index, SEGMENTS))
        if got is last:
            hits += 1
        else:
            rebuilt += 1
        last = got
    return hits, rebuilt


def test_cached_result_matches_a_fresh_scan_under_random_index_changes():
    for seed in range(4):
        hits, rebuilt = _run(seed)
        assert hits > 200 and rebuilt > 500


def test_other_segments_are_a_rebuild():
    index = {"c": {"t": [{"id": "1", "status": "started", "strat_name": "btc_lab_x_5m", "strat_id": "s",
                          "outcome": "up"}]}}
    cache = StartedIndex()
    a = cache.get(index, ("_lab_",))
    assert cache.get(index, ("_lab_",)) is a
    b = cache.get(index, ("_lab_", "_updown_maker_"))
    assert b is not a and set(b) == {"_lab_", "_updown_maker_"}


def test_no_code_writes_the_fields_the_index_reads_on_a_row():
    """The cache keys on row identity and status only: strat_name, outcome, strat_id, condition_id and
    token_id must never be written on a row in place."""
    fields = "strat_name|outcome|strat_id|condition_id|token_id"
    patterns = [
        re.compile(r"\[\s*[\"'](%s)[\"']\s*\]\s*(=(?!=)|\+=)" % fields),
        re.compile(r"\.(setdefault|pop)\(\s*[\"'](%s)[\"']" % fields),
        re.compile(r"\bdel\s+\w+(\.\w+)*\[\s*[\"'](%s)[\"']" % fields),
    ]
    found = []
    for top in ("_workers", "_services", "_core"):
        for root, _, files in os.walk(os.path.join(SERVER_DIR, top)):
            if os.sep + "tests" in root:
                continue
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as fh:
                    for no, line in enumerate(fh, 1):
                        if any(p.search(line) for p in patterns):
                            found.append(f"{path}:{no}: {line.strip()}")
    assert found == []


def _controller_setup():
    end = 1_700_000_400
    books = OrderBookState()

    def row(oid, name, cond, outcome, token, status="started"):
        return {"id": oid, "outcome": outcome, "token_id": token, "condition_id": cond, "status": status,
                "strat_id": name, "strat_name": name, "order_size_usdc": 5.0, "live_trading": False,
                "market_slug": "btc-updown-5m-1700000100", "expires_at": datetime.fromtimestamp(end, timezone.utc)}

    index = {}
    for i, name in enumerate(["btc_lab_staleask_5m", "btc_updown_maker_5m", "btc_late_favourite_maker_5m",
                              "btc_lab_hourend_1h", "btc_crypto_updown_5m"]):
        cond = f"c{i % 2}"
        for outcome, token in (("up", f"{cond}U"), ("down", f"{cond}D")):
            index.setdefault(cond, {}).setdefault(token, []).append(row(f"{i}{outcome}", name, cond, outcome, token))
    executor = OrderExecutionService()
    executor.set_order_books(books)
    for cond in ("c0", "c1"):
        books.apply({"event_type": "book", "asset_id": f"{cond}U", "bids": [{"price": "0.45", "size": "50"}],
                     "asks": [{"price": "0.47", "size": "50"}]})

    async def handle_triggered(order, price, price_data):
        pass

    monitor = SimpleNamespace(active_orders=index, websocket_service=SimpleNamespace(order_books=books),
                              resting_order_executor=executor, _as_utc=lambda dt: dt, _loaded_orders_count=0,
                              _handle_triggered_order=handle_triggered)
    return OrderController(monitor), monitor, end


def test_controller_turns_leave_the_shared_result_unchanged():
    controller, monitor, end = _controller_setup()
    seen = []
    controller._started_index = SimpleNamespace(get=lambda orders, segments: seen.append(segments) or
                                                cache.get(orders, segments))
    cache = StartedIndex()

    async def run():
        for k in range(6):
            before = cache.get(monitor.active_orders, controller._clock_plan()[0])
            frozen, rows = copy.deepcopy(_shape(before)), [list(map(id, r.values())) for b in before.values()
                                                           for r in b.values()]
            await controller.on_clock(end - 200 + k)
            assert _shape(before) == frozen
            assert [list(map(id, r.values())) for b in before.values() for r in b.values()] == rows
            if k == 3:                                          # a row leaves: the next turn rebuilds
                del monitor.active_orders["c0"]["c0U"][0]
        return seen

    seen = asyncio.run(run())
    assert seen == [("_late_favourite_maker_", "_updown_maker_", "_lab_")] * 6


def test_clock_plan_follows_the_registry():
    controller, _, _ = _controller_setup()
    segments, ticks = controller._clock_plan()
    assert segments == ("_late_favourite_maker_", "_updown_maker_", "_lab_")
    assert [s for s, _ in ticks] == [controller._late_favourite_maker_strategy, controller._updown_maker_strategy,
                                     controller._lab_strategy]
    assert controller._clock_plan() == (segments, ticks)
    controller._strategy_registry["lab"] = controller._updown_maker_strategy
    segments, ticks = controller._clock_plan()
    assert segments == ("_late_favourite_maker_", "_updown_maker_", "_updown_maker_")
    assert [s for s, _ in ticks][-1] is controller._updown_maker_strategy
