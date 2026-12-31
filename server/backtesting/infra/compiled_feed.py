"""Compile order-independent stale-ask signals into a sparse replay feed.

The compiler uses the strategy's own Signals and FairMoveDetector. It only removes
Binance updates that cannot request a decision; book and order gates still run in
the simulator at each candidate's original receive time. Callers must retain the
full Binance arrays for the venue hold model and the original update count.
"""
from __future__ import annotations

from dataclasses import dataclass
import heapq
from pathlib import Path

import numpy as np

from ..strategies.staleask.staleask_rules import StaleAsk
from .binance import SYMBOLS, _event
from .data import digest
from .input_cache import read_arrays, write_arrays


SCHEMA = 2
ARRAY_NAMES = ("event_asset", "event_row", "offsets", "candidate_market",
               "candidate_side", "fair", "base", "binance_updates")
LIVE_SOURCES = (
    "server/_workers/services/strategies/lab/signals.py",
    "server/_workers/services/strategies/lab/stale_ask.py",
    "server/_workers/services/strategies/late_favourite/twap_lock.py",
    "server/backtesting/strategies/staleask/staleask_rules.py",
    "server/backtesting/infra/compiled_feed.py",
    "server/backtesting/infra/binance.py",
    "server/backtesting/infra/data.py",
    "server/backtesting/infra/engine.py",
    "server/backtesting/infra/types.py",
)


@dataclass(frozen=True)
class CompiledSignalFeed:
    events: tuple
    binance_updates: int
    references: tuple = ()
    binance_arrays: dict | None = None


def _identity(reader, markets, config, feed, parameters):
    root = Path(__file__).resolve().parents[3]
    # PMData inputs have manifest-verified SHA-256 digests. The raw Binance
    # recorder has no manifest; its source identity includes stat metadata and
    # the salvage manifest hash without rereading gigabytes on each replay.
    raw = [feed.source_identity(asset) for asset in sorted({m.asset for m in markets})]
    return {"kind": "staleask_signals", "schema": SCHEMA,
            "markets": [(m.slug, m.asset, m.start_us, m.end_us) for m in markets],
            "window": (reader.policy.start_us, reader.policy.end_us),
            "reference": {name: value for name, value in sorted(reader.sources.items())
                          if name.startswith("chainlink/")},
            "raw_root": str(feed.root.resolve()), "raw": raw,
            "raw_missing": sorted(set(feed.missing)), "feed_age_us": feed.feed_age_us,
            "inbound_us": config.inbound_us, "underlying_offset_us": config.underlying_offset_us,
            # Some parameters (vol_scale) change the fair value and so the candidates.
            "parameters": sorted(parameters.items()),
            "code": {name: digest(root / name) for name in LIVE_SOURCES}}


def _columns(compiled, markets):
    asset_ids = {asset: i for i, asset in enumerate(sorted({m.asset for m in markets}))}
    market_ids = {m.slug: i for i, m in enumerate(markets)}
    event_asset, event_row, offsets = [], [], [0]
    candidate_market, candidate_side, fair, base = [], [], [], []
    for event in compiled.events:
        event_asset.append(asset_ids[event.asset])
        event_row.append(event.row)
        for slug, side, value, previous in event.compiled_candidates:
            candidate_market.append(market_ids[slug])
            candidate_side.append(0 if side == "U" else 1)
            fair.append(value)
            base.append(np.nan if previous is None else previous)
        offsets.append(len(candidate_market))
    return {"event_asset": np.asarray(event_asset, dtype=np.int8),
            "event_row": np.asarray(event_row, dtype=np.int64),
            "offsets": np.asarray(offsets, dtype=np.int64),
            "candidate_market": np.asarray(candidate_market, dtype=np.int32),
            "candidate_side": np.asarray(candidate_side, dtype=np.int8),
            "fair": np.asarray(fair, dtype=np.float64),
            "base": np.asarray(base, dtype=np.float64),
            "binance_updates": np.asarray([compiled.binance_updates], dtype=np.int64)}


def _valid_columns(columns, markets, arrays):
    """Reject incomplete or damaged signal caches before they reach replay."""
    assets = sorted(arrays)
    expected = sum(len(times) for times, _ in arrays.values())
    event_assets, rows, offsets = (columns[name] for name in ("event_asset", "event_row", "offsets"))
    market_ids, sides, fair, base = (columns[name] for name in
                                     ("candidate_market", "candidate_side", "fair", "base"))
    n_events, n_candidates = len(event_assets), len(market_ids)
    if (columns["binance_updates"].shape != (1,) or int(columns["binance_updates"][0]) != expected
            or len(rows) != n_events or len(offsets) != n_events + 1
            or len(sides) != n_candidates or len(fair) != n_candidates or len(base) != n_candidates
            or int(offsets[0]) != 0 or int(offsets[-1]) != n_candidates
            or n_events > expected or np.any(np.diff(offsets) <= 0)
            or np.any(event_assets < 0) or np.any(event_assets >= len(assets))
            or np.any(market_ids < 0) or np.any(market_ids >= len(markets))
            or np.any((sides != 0) & (sides != 1))
            or np.any(~np.isfinite(fair)) or np.any((fair < 0) | (fair > 1))
            or np.any(~(np.isfinite(base) | np.isnan(base)))):
        return False
    market_assets = [assets.index(m.asset) for m in markets]
    last_row = [-1] * len(assets)
    last_key = None
    for i, (asset_id, row) in enumerate(zip(event_assets, rows)):
        asset_id, row = int(asset_id), int(row)
        times = arrays[assets[asset_id]][0]
        if row <= last_row[asset_id] or row >= len(times):
            return False
        last_row[asset_id] = row
        key = (int(times[row]), f"binance:{SYMBOLS[assets[asset_id]]}", row)
        if last_key is not None and key <= last_key:
            return False
        last_key = key
        if any(market_assets[int(market_ids[j])] != asset_id
               for j in range(int(offsets[i]), int(offsets[i + 1]))):
            return False
    return True


def _restore(columns, markets, feed, arrays):
    assets = sorted({m.asset for m in markets})
    events = []
    offsets = columns["offsets"]
    for i, (asset_id, row) in enumerate(zip(columns["event_asset"], columns["event_row"])):
        asset = assets[int(asset_id)]
        times, prices = arrays[asset]
        row = int(row)
        exchange = int(times[row])
        event = _event(exchange + feed.feed_age_us, exchange,
                       f"binance:{SYMBOLS[asset]}", row, asset, float(prices[row]))
        candidates = []
        for j in range(int(offsets[i]), int(offsets[i + 1])):
            previous = float(columns["base"][j])
            candidates.append((markets[int(columns["candidate_market"][j])].slug,
                               "U" if columns["candidate_side"][j] == 0 else "D",
                               float(columns["fair"][j]),
                               None if np.isnan(previous) else previous))
        object.__setattr__(event, "compiled_candidates", tuple(candidates))
        events.append(event)
    return CompiledSignalFeed(tuple(events), int(columns["binance_updates"][0]))


def prepare_feed(reader, markets, policy, config, feed, parameters=None):
    """Read Chainlink references and prepare a source-validated sparse feed.

    Repeated runs with the same strategy parameters reuse the detector candidates.
    The caller still merges ``references`` with ``events`` in Event.key order,
    and supplies the full Binance arrays to the hold model.
    """
    if config.buffer_us:
        raise ValueError("Compiled feed requires unbuffered replay")
    if (feed.start_us, feed.end_us) != (policy.start_us, policy.end_us):
        raise ValueError("Feed and replay windows differ")
    if set(feed.assets) != {market.asset for market in markets}:
        raise ValueError("Feed and market assets differ")
    reader.record_reference_prices()
    feed.record_files()
    parameters = dict(parameters or {})
    identity = _identity(reader, markets, config, feed, parameters)
    references = tuple(reader.reference_events())
    raw_arrays = {asset: feed.load(asset) for asset in sorted({m.asset for m in markets})}
    expected_updates = sum(len(times) for times, _ in raw_arrays.values())
    columns = read_arrays(identity, ARRAY_NAMES)
    if columns is None or not _valid_columns(columns, markets, raw_arrays):
        compiled = compile_signal_feed(markets, references, feed.events(),
                                       inbound_us=config.inbound_us,
                                       underlying_offset_us=config.underlying_offset_us,
                                       parameters=parameters)
        if compiled.binance_updates != expected_updates:
            raise ValueError("Compiled feed omitted Binance updates")
        write_arrays(identity, _columns(compiled, markets))
    else:
        compiled = _restore(columns, markets, feed, raw_arrays)
    if _identity(reader, markets, config, feed, parameters) != identity:
        raise ValueError("Compiled feed source changed while preparing replay")
    arrays = {asset: (times + feed.feed_age_us, prices)
              for asset, (times, prices) in raw_arrays.items()}
    return CompiledSignalFeed(compiled.events, compiled.binance_updates, references, arrays)


def compile_signal_feed(markets, reference_events, binance_events, *, inbound_us,
                        underlying_offset_us=0, parameters=None):
    """Return exact detector candidates for an unbuffered stale-ask replay.

    ``reference_events`` and ``binance_events`` are independently ordered by
    Event.key. Chainlink events reach the strategy after the collector offset and
    inbound delay. Binance events reach it at their receive time. At a shared
    time the venue's Binance batch precedes scheduled Chainlink delivery, matching
    Simulator.iter_run. Order state does not affect this compilation; the
    strategy parameters (vol_scale) can, so the detector gets the run's parameters.
    """
    strategy = StaleAsk(markets, **(parameters or {}))
    references = ((event.receipt_us + underlying_offset_us + inbound_us, 1,
                   event.source, event.row, event) for event in reference_events)
    binance = ((event.receipt_us, 0, event.source, event.row, event)
               for event in binance_events)
    timeline = heapq.merge(binance, references, key=lambda item: item[:4])
    signals = []
    for now, priority, _, _, event in timeline:
        wanted = strategy.observe_feed(event, now)
        if priority or not wanted:
            continue
        candidates = []
        for slug in wanted:
            # _detect just appended this event's candidate. The detector state is
            # independent of _decide, so consume it here and replay it later.
            side, fair_up, base_up, _ = strategy.windows[slug].candidates.pop()
            candidates.append((slug, side, fair_up, base_up))
        object.__setattr__(event, "compiled_candidates", tuple(candidates))
        signals.append(event)
    return CompiledSignalFeed(tuple(signals), strategy.events)
