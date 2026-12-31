"""Compiled, causal replay of a PMData book at sparse observation times.

The ordinary Event replay remains the reference implementation. This adapter
keeps the same book state, but consumes compact rows in a compiled loop and
materializes Decimal levels only when a strategy or broker observes them.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path

import numpy as np

from .input_cache import load_arrays, save_arrays
from .state import Book, CHANGES_KEPT_US
from .types import SECOND


_PREPARED_NAMES = ("price_values", "prices", "reported_bids", "reported_asks", "ticks",
                   "snapshot_bids", "snapshot_asks", "delta_receipts", "checkpoint_limits",
                   "checkpoint_state", "checkpoint_bid_present", "checkpoint_ask_present",
                   "checkpoint_bids", "checkpoint_asks", "checkpoint_bid_since",
                   "checkpoint_ask_since")


def _code_digest():
    hasher = hashlib.sha256()
    for path in (Path(__file__), Path(__file__).with_name("state.py")):
        hasher.update(path.read_bytes())
    return hasher.hexdigest()


def _advance(receipts, kinds, sides, prices, sizes, reported_bids, reported_asks, ticks,
             bid_offsets, ask_offsets, snapshot_bids, snapshot_bid_sizes,
             snapshot_asks, snapshot_ask_sizes, price_values, limit, stamp_offset,
             state, bid_present, ask_present, bid_sizes, ask_sizes, bid_since, ask_since):
    """Apply complete receipt-time groups through ``limit`` (inclusive)."""
    n = len(receipts)
    count = len(price_values)
    while state[0] < n and receipts[state[0]] <= limit:
        group_time = receipts[state[0]]
        stamp = group_time + stamp_offset
        while state[0] < n and receipts[state[0]] == group_time:
            i = state[0]
            kind = kinds[i]
            if kind == 0:  # delta
                state[1] = group_time
                if state[2]:
                    side = sides[i]
                    p = prices[i]
                    if side > 1 or p < 0 or np.isnan(sizes[i]):
                        raise ValueError("Malformed level delta")
                    present = bid_present if side == 0 else ask_present
                    levels = bid_sizes if side == 0 else ask_sizes
                    since = bid_since if side == 0 else ask_since
                    size = sizes[i]
                    inside = 0 < price_values[p] < 1
                    if present[p] and (not inside or levels[p] <= 0):
                        state[5] -= 1
                    if size == 0:
                        present[p] = False
                        levels[p] = 0
                        since[p] = -1
                        best_slot = 6 if side == 0 else 7
                        if p == state[best_slot]:
                            best = -1
                            if side == 0:
                                for k in range(count - 1, -1, -1):
                                    if present[k]:
                                        best = k
                                        break
                            else:
                                for k in range(count):
                                    if present[k]:
                                        best = k
                                        break
                            state[best_slot] = best
                    else:
                        if not present[p] or levels[p] <= 0:
                            since[p] = stamp
                        present[p] = True
                        levels[p] = size
                        if not inside or size < 0:
                            state[5] += 1
                        best_slot = 6 if side == 0 else 7
                        if state[best_slot] < 0 or (p > state[best_slot] if side == 0 else p < state[best_slot]):
                            state[best_slot] = p
                    state[8] = reported_bids[i]
                    state[9] = reported_asks[i]
            elif kind == 1:  # snapshot
                state[1] = group_time
                bid_present[:] = False
                ask_present[:] = False
                bid_sizes[:] = 0
                ask_sizes[:] = 0
                for j in range(bid_offsets[i], bid_offsets[i + 1]):
                    p = snapshot_bids[j]
                    if bid_present[p]:
                        raise ValueError("Invalid snapshot arrays")
                    bid_present[p] = True
                    bid_sizes[p] = snapshot_bid_sizes[j]
                for j in range(ask_offsets[i], ask_offsets[i + 1]):
                    p = snapshot_asks[j]
                    if ask_present[p]:
                        raise ValueError("Invalid snapshot arrays")
                    ask_present[p] = True
                    ask_sizes[p] = snapshot_ask_sizes[j]
                state[5] = 0
                state[6] = -1
                state[7] = -1
                for p in range(count):
                    if bid_present[p]:
                        if bid_sizes[p] > 0:
                            if bid_since[p] < 0:
                                bid_since[p] = stamp
                        else:
                            bid_since[p] = -1
                        if not 0 < price_values[p] < 1 or bid_sizes[p] <= 0:
                            state[5] += 1
                        state[6] = p
                    else:
                        bid_since[p] = -1
                    if ask_present[p]:
                        if ask_sizes[p] > 0:
                            if ask_since[p] < 0:
                                ask_since[p] = stamp
                        else:
                            ask_since[p] = -1
                        if not 0 < price_values[p] < 1 or ask_sizes[p] <= 0:
                            state[5] += 1
                        if state[7] < 0:
                            state[7] = p
                    else:
                        ask_since[p] = -1
                state[2] = 1
                state[8] = -1
                state[9] = -1
            elif kind == 2:  # tick
                p = ticks[i]
                if p < 0 or not 0 < price_values[p] < 1:
                    raise ValueError("Invalid tick change")
                state[10] = p
            state[0] += 1
        # Book.validate() runs once after a complete receive-time observation.
        if state[2]:
            if state[5]:
                state[3] = 0
                state[4] = 1
                state[2] = 0
            elif state[6] < 0 or state[7] < 0:
                state[3] = 0
                state[4] = 2
            elif state[6] >= state[7]:
                state[3] = 0
                state[4] = 3
            elif (state[8] >= 0 and state[6] != state[8]) or (state[9] >= 0 and state[7] != state[9]):
                state[3] = 0
                state[4] = 4
            else:
                state[3] = 1
                state[4] = 5


_compiled_advance = None


def _run_advance(*args, python=False):
    global _compiled_advance
    if python:
        return _advance(*args)
    if _compiled_advance is None:
        try:
            from numba import njit
        except ImportError:     # same function, only slower
            _compiled_advance = _advance
        else:
            _compiled_advance = njit(cache=True)(_advance)
    return _compiled_advance(*args)


class LazyBook:
    """Two independently advanced venue/client books over one immutable row set."""

    def __init__(self, rows, tick, *, python_tails=False, observation_key=None):
        self.python_tails = python_tails
        self._loaded = True
        self.receipts = np.require(rows["receipt_us"], dtype=np.int64, requirements=["A"])
        self.kinds = np.asarray(rows["kind"], dtype=np.int8)
        self.sides = np.asarray(rows["side"], dtype=np.int8)
        self.bid_offsets = np.asarray(rows["bid_offsets"], dtype=np.int64)
        self.ask_offsets = np.asarray(rows["ask_offsets"], dtype=np.int64)
        cache_key = None
        source = rows["receipt_us"]
        blob_path = getattr(rows, 'cache_blob', None)
        if blob_path is None and isinstance(source, np.memmap):
            blob_path = source.filename
        if blob_path is not None:
            blob = Path(blob_path)
            stat = blob.stat()
            cache_key = {"schema": 1, "source_blob": str(blob), "source_bytes": stat.st_size,
                         "source_mtime_ns": stat.st_mtime_ns,
                         "receipt_count": len(source), "tick": str(tick),
                         "code_sha256": _code_digest()}
        self.cache_key = observation_key if observation_key is not None else cache_key
        prepared = load_arrays("prepared_book", cache_key, _PREPARED_NAMES) if cache_key else None
        if prepared is not None and not self._valid_prepared(prepared):
            prepared = None
        if prepared is None:
            flat = [np.asarray(rows[key], dtype=np.float64) for key in
                    ("price", "best_bid", "best_ask", "tick", "bid_prices", "ask_prices")]
            values = np.concatenate([*flat, np.array([float(tick)])])
            finite = np.isfinite(values)
            prices = values[finite]
            grid = np.rint(prices * 10_000)
            # Direct indexing is valid only if it reproduces every source float.
            if (np.all((grid >= 0) & (grid <= 10_000))
                    and np.array_equal(prices, grid / 10_000)):
                grid = grid.astype(np.int64)
                present = np.flatnonzero(np.bincount(grid, minlength=10_001))
                self.price_values = present / 10_000
                lookup = np.full(10_001, -1, np.int32)
                lookup[present] = np.arange(len(present), dtype=np.int32)
                encoded = lookup[grid]
            else:
                self.price_values, encoded = np.unique(prices, return_inverse=True)
            codes = np.full(len(values), -1, np.int32)
            codes[finite] = encoded
            (self.prices, self.reported_bids, self.reported_asks, self.ticks,
             self.snapshot_bids, self.snapshot_asks, _) = np.split(codes, np.cumsum([len(v) for v in flat]))
        else:
            (self.price_values, self.prices, self.reported_bids, self.reported_asks,
             self.ticks, self.snapshot_bids, self.snapshot_asks) = (
                np.asarray(prepared[name]) for name in _PREPARED_NAMES[:7])
        # Keep a single compiled signature for fresh and mapped inputs.
        for array in (self.price_values, self.prices, self.reported_bids, self.reported_asks,
                      self.ticks, self.snapshot_bids, self.snapshot_asks):
            array.setflags(write=False)
        self.decimals = tuple(Decimal(str(float(value))) for value in self.price_values)
        self.sizes = np.asarray(rows["size"], dtype=np.float64)
        self.snapshot_bid_sizes = np.asarray(rows["bid_sizes"], dtype=np.float64)
        self.snapshot_ask_sizes = np.asarray(rows["ask_sizes"], dtype=np.float64)
        self.delta_receipts = (self.receipts[self.kinds == 0] if prepared is None
                               else np.asarray(prepared["delta_receipts"]))
        self.initial_tick_id = int(np.searchsorted(self.price_values, float(tick)))
        for array in (self.receipts, self.kinds, self.sides, self.bid_offsets, self.ask_offsets,
                      self.sizes, self.snapshot_bid_sizes, self.snapshot_ask_sizes):
            array.setflags(write=False)
        self.stamped_changes = {0: self.delta_receipts}
        self.copies = {}
        self.checkpoints = (self._build_checkpoints() if prepared is None and cache_key else
                            {name: prepared[name] for name in _PREPARED_NAMES[8:]}
                            if prepared is not None else None)
        if prepared is None and cache_key:
            payload = {name: getattr(self, name) for name in _PREPARED_NAMES[:8]}
            payload.update(self.checkpoints)
            try:
                save_arrays("prepared_book", cache_key, payload)
            except OSError:
                pass
        self.observations = {}
        self.observations_dirty = False
        self.last_limit = {}
        self.last_offset = {}
        self.last_top_only = {}
        if self.cache_key:
            saved = self._load_observations(self.cache_key)
            if saved is not None:
                self.observations = saved[0]

    @staticmethod
    def _load_observations(key):
        cached = load_arrays("book_observations", key, ("json", "receipts", "delta_receipts"))
        if cached is None:
            return None
        try:
            observations = json.loads(cached["json"].tobytes())
            if not isinstance(observations, dict) or not all(
                    isinstance(name, str) and isinstance(record, dict)
                    and {"bids", "asks", "changes", "receipt_us", "anchored", "valid",
                         "reason", "invalid_levels", "best_bid", "best_ask",
                         "expected_bid", "expected_ask", "tick"} <= record.keys()
                    and isinstance(record["changes"], list) and len(record["changes"]) == 2
                    and isinstance(record["bids"], list) and isinstance(record["asks"], list)
                    for name, record in observations.items()):
                return None
            receipts, deltas = cached["receipts"], cached["delta_receipts"]
            if receipts.dtype != np.int64 or deltas.dtype != np.int64 or receipts.ndim != 1 or deltas.ndim != 1:
                return None
            return observations, receipts, deltas
        except (ValueError, UnicodeDecodeError, TypeError):
            return None

    @classmethod
    def from_source(cls, loader, tick, source_identity, *, python_tails=False):
        """Use source-verified saved observations, loading quote rows on the first miss."""
        if source_identity is None:
            return None
        key = {"schema": 2, "source": source_identity, "tick": str(tick),
               "code_sha256": _code_digest()}
        saved = cls._load_observations(key)
        if saved is None:
            rows = loader()
            return cls(rows, tick, python_tails=python_tails, observation_key=key) if rows is not None else None
        self = cls.__new__(cls)
        self.cache_key = key
        self._loader = loader
        self._tick = tick
        self._loaded = False
        self.python_tails = python_tails
        self.observations = saved[0] if saved is not None else {}
        self.receipts = saved[1] if saved is not None else None
        self.delta_receipts = saved[2] if saved is not None else None
        self.stamped_changes = {0: self.delta_receipts} if saved is not None else {}
        self.observations_dirty = False
        self.last_limit = {}
        self.last_offset = {}
        self.last_top_only = {}
        return self

    def _ensure_loaded(self):
        if self._loaded:
            return
        rows = self._loader()
        if rows is None:
            raise FileNotFoundError("Verified market book disappeared before replay")
        observations, last_limit, last_offset, last_top_only = (
            self.observations, self.last_limit, self.last_offset, self.last_top_only)
        key, tick, python_tails = self.cache_key, self._tick, self.python_tails
        self.__init__(rows, tick, python_tails=python_tails, observation_key=key)
        self.observations.update(observations)
        self.last_limit = last_limit
        self.last_offset = last_offset
        self.last_top_only = last_top_only
        # Cached hits leave the compiled cursor untouched. Recreate each cursor
        # at its last observed time before continuing with a new query.
        for name, limit in last_limit.items():
            current = self._copy(name)
            offset = last_offset[name]
            self._restore_checkpoint(current, limit, offset)
            state = current[0]
            if state[0] < len(self.receipts) and self.receipts[state[0]] <= limit:
                _run_advance(self.receipts, self.kinds, self.sides, self.prices, self.sizes,
                             self.reported_bids, self.reported_asks, self.ticks,
                             self.bid_offsets, self.ask_offsets, self.snapshot_bids, self.snapshot_bid_sizes,
                             self.snapshot_asks, self.snapshot_ask_sizes, self.price_values,
                             limit, offset, *current,
                             python=self.python_tails and self.checkpoints is not None)
        self._loader = None

    def _valid_prepared(self, prepared):
        count = len(self.receipts)
        levels = len(prepared["price_values"])
        checkpoints = len(prepared["checkpoint_limits"])
        return (all(len(prepared[name]) == count for name in
                    ("prices", "reported_bids", "reported_asks", "ticks"))
                and len(prepared["snapshot_bids"]) == int(self.bid_offsets[-1])
                and len(prepared["snapshot_asks"]) == int(self.ask_offsets[-1])
                and prepared["checkpoint_state"].shape == (checkpoints, 11)
                and all(prepared[name].shape == (checkpoints, levels) for name in
                        ("checkpoint_bid_present", "checkpoint_ask_present", "checkpoint_bids",
                         "checkpoint_asks", "checkpoint_bid_since", "checkpoint_ask_since")))

    def _copy(self, name):
        found = self.copies.get(name)
        if found is None:
            n = len(self.price_values)
            # Cursor, receipt, anchored, valid, reason, invalid-level count,
            # best bid/ask, reported bid/ask, and tick (prices are universe indices).
            state = np.array([0, -1, 0, 0, 0, 0, -1, -1, -1, -1, self.initial_tick_id], dtype=np.int64)
            found = (state, np.zeros(n, np.bool_), np.zeros(n, np.bool_),
                     np.zeros(n), np.zeros(n), np.full(n, -1, np.int64), np.full(n, -1, np.int64))
            self.copies[name] = found
        return found

    def _build_checkpoints(self):
        """Save complete receipt groups at quarter-second boundaries."""
        ends = np.r_[np.flatnonzero(self.receipts[1:] // (SECOND // 4) != self.receipts[:-1] // (SECOND // 4)),
                     len(self.receipts) - 1] if len(self.receipts) else np.empty(0, np.int64)
        limits = self.receipts[ends]
        names = ("checkpoint_state", "checkpoint_bid_present", "checkpoint_ask_present",
                 "checkpoint_bids", "checkpoint_asks", "checkpoint_bid_since", "checkpoint_ask_since")
        current = self._copy("checkpoint")
        result = {"checkpoint_limits": limits}
        for name, array in zip(names, current):
            result[name] = np.empty((len(limits), len(array)), dtype=array.dtype)
        for i, limit in enumerate(limits):
            _run_advance(self.receipts, self.kinds, self.sides, self.prices, self.sizes,
                     self.reported_bids, self.reported_asks, self.ticks,
                     self.bid_offsets, self.ask_offsets, self.snapshot_bids, self.snapshot_bid_sizes,
                     self.snapshot_asks, self.snapshot_ask_sizes, self.price_values,
                     limit, 0, *current)
            for name, array in zip(names, current):
                result[name][i] = array
        self.copies.pop("checkpoint")
        return result

    def _restore_checkpoint(self, current, limit, stamp_offset):
        if self.checkpoints is None or not len(self.checkpoints["checkpoint_limits"]):
            return
        index = int(np.searchsorted(self.checkpoints["checkpoint_limits"], limit, side="right")) - 1
        if index < 0 or self.checkpoints["checkpoint_state"][index, 0] <= current[0][0]:
            return
        for array, name in zip(current, ("checkpoint_state", "checkpoint_bid_present",
                                         "checkpoint_ask_present", "checkpoint_bids", "checkpoint_asks",
                                         "checkpoint_bid_since", "checkpoint_ask_since")):
            array[:] = self.checkpoints[name][index]
        if stamp_offset:
            for since in current[-2:]:
                since[since >= 0] += stamp_offset

    def _changes_view(self, stamp_offset, lo, hi):
        if stamp_offset not in self.stamped_changes:
            self.stamped_changes[stamp_offset] = self.delta_receipts + stamp_offset
        return self.stamped_changes[stamp_offset][lo:hi]

    @staticmethod
    def _observation_key(name, limit, stamp_offset, top_only):
        return json.dumps((name, int(limit), int(stamp_offset), bool(top_only)), separators=(",", ":"))

    def _restore_observation(self, book, record, stamp_offset):
        def levels(saved):
            prices = {Decimal(price): Decimal(size) for price, size, _ in saved}
            since = {Decimal(price): age for price, _, age in saved if age is not None}
            return prices, since

        bids, bid_since = levels(record["bids"])
        asks, ask_since = levels(record["asks"])
        scalar = {}
        for name in ("best_bid", "best_ask", "expected_bid", "expected_ask", "tick"):
            value = record[name]
            scalar[name] = Decimal(value) if value is not None else None
        for name in ("receipt_us", "anchored", "valid", "reason", "invalid_levels"):
            scalar[name] = record[name]
        lo, hi = record["changes"]
        changes = self._changes_view(stamp_offset, lo, hi) if self.delta_receipts.size else []
        book.bids, book.bid_since = bids, bid_since
        book.asks, book.ask_since = asks, ask_since
        book.changes = changes
        book.__dict__.update(scalar)

    @staticmethod
    def _snapshot_observation(book, lo, hi):
        def levels(prices, since):
            return [[str(price), str(size), since.get(price)] for price, size in prices.items()]

        record = {"bids": levels(book.bids, book.bid_since),
                  "asks": levels(book.asks, book.ask_since),
                  "changes": [lo, hi], "receipt_us": book.receipt_us,
                  "anchored": book.anchored, "valid": book.valid,
                  "reason": book.reason, "invalid_levels": book.invalid_levels}
        for name in ("best_bid", "best_ask", "expected_bid", "expected_ask", "tick"):
            value = getattr(book, name)
            record[name] = str(value) if value is not None else None
        return record

    def save_observations(self):
        """Publish source-derived queried book states once the market has closed."""
        if not self.cache_key or not self.observations_dirty:
            return
        try:
            # Preserve observations another replay may have published meanwhile.
            latest = self._load_observations(self.cache_key)
            merged = latest[0] if latest is not None else {}
            merged.update(self.observations)
            payload = np.frombuffer(json.dumps(merged, separators=(",", ":")).encode(), dtype=np.uint8)
            save_arrays("book_observations", self.cache_key,
                        {"json": payload, "receipts": self.receipts,
                         "delta_receipts": self.delta_receipts})
        except (OSError, ValueError, UnicodeDecodeError):
            return
        self.observations = merged
        self.observations_dirty = False

    def advance(self, name, limit, book: Book, *, stamp_offset=0, top_only=False):
        key = self._observation_key(name, limit, stamp_offset, top_only)
        changed_depth_without_rows = (
            name in self.last_top_only and top_only != self.last_top_only[name]
            and self.receipts is not None
            and np.searchsorted(self.receipts, limit, side="right")
            == np.searchsorted(self.receipts, self.last_limit[name], side="right"))
        if self.cache_key and limit >= self.last_limit.get(name, -1) and not changed_depth_without_rows:
            record = self.observations.get(key)
            if record is not None:
                try:
                    lo, hi = record["changes"]
                    if not 0 <= lo <= hi <= len(self.delta_receipts):
                        raise ValueError("Invalid saved change range")
                    self._restore_observation(book, record, stamp_offset)
                except (KeyError, TypeError, ValueError, InvalidOperation, IndexError):
                    self.observations.pop(key, None)
                else:
                    self.last_limit[name] = limit
                    self.last_offset[name] = stamp_offset
                    self.last_top_only[name] = top_only
                    return
        self._ensure_loaded()
        current = self._copy(name)
        state, bid_present, ask_present, bids, asks, bid_since, ask_since = current
        previous = state[0]
        self._restore_checkpoint(current, limit, stamp_offset)
        if state[0] < len(self.receipts) and self.receipts[state[0]] <= limit:
            _run_advance(self.receipts, self.kinds, self.sides, self.prices, self.sizes,
                 self.reported_bids, self.reported_asks, self.ticks,
                 self.bid_offsets, self.ask_offsets, self.snapshot_bids, self.snapshot_bid_sizes,
                 self.snapshot_asks, self.snapshot_ask_sizes, self.price_values,
                     limit, stamp_offset, state, bid_present, ask_present, bids, asks, bid_since, ask_since,
                     python=self.python_tails and self.checkpoints is not None)
        if limit >= self.last_limit.get(name, -1):
            self.last_limit[name] = limit
            self.last_offset[name] = stamp_offset
        if previous == state[0]:
            return
        self.last_top_only[name] = top_only
        dec = self.decimals
        bid_indices = ([state[6]] if state[6] >= 0 else ()) if top_only else np.flatnonzero(bid_present)
        ask_indices = ([state[7]] if state[7] >= 0 else ()) if top_only else np.flatnonzero(ask_present)
        book.bids = {dec[p]: Decimal(str(bids[p])) for p in bid_indices}
        book.asks = {dec[p]: Decimal(str(asks[p])) for p in ask_indices}
        book.bid_since = {dec[p]: int(bid_since[p]) for p in bid_indices if bid_since[p] >= 0}
        book.ask_since = {dec[p]: int(ask_since[p]) for p in ask_indices if ask_since[p] >= 0}
        book.receipt_us = int(state[1])
        book.anchored = bool(state[2])
        book.valid = bool(state[3])
        book.reason = ("no_snapshot", "invalid_level", "one_sided", "crossed", "bbo_mismatch", "")[state[4]]
        book.invalid_levels = int(state[5])
        book.best_bid = dec[state[6]] if state[6] >= 0 else None
        book.best_ask = dec[state[7]] if state[7] >= 0 else None
        book.expected_bid = dec[state[8]] if state[8] >= 0 else None
        book.expected_ask = dec[state[9]] if state[9] >= 0 else None
        book.tick = dec[state[10]]
        lo = hi = 0
        if self.delta_receipts.size:
            last = int(state[0])
            end = last
            # Changes are stamped on the client receive clock, but Book.changes
            # retains up to two seconds plus the same periodic trimming margin.
            latest = int(self.receipts[end - 1]) + stamp_offset if end else limit + stamp_offset
            lo = bisect_left(self.delta_receipts, latest - 2 * CHANGES_KEPT_US - stamp_offset)
            hi = bisect_right(self.delta_receipts, latest - stamp_offset)
            # This materialized book is observed rather than mutated by feed
            # events; a view avoids copying thousands of timestamps per query.
            book.changes = self._changes_view(stamp_offset, lo, hi)
        if self.cache_key:
            self.observations[key] = self._snapshot_observation(book, lo, hi)
            self.observations_dirty = True

    def recent_receipts(self, now, window_us):
        if self.receipts is None:
            self._ensure_loaded()
        lo = bisect_left(self.receipts, now - window_us)
        hi = bisect_right(self.receipts, now)
        return self.receipts[lo:hi]
