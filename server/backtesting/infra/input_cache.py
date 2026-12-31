"""Memory-mapped columnar inputs for repeated, source-verified local replays."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from time import monotonic

import numpy as np


CACHE_ROOT = Path(__file__).resolve().parents[1] / "data" / "cache" / "replay_inputs"
MAX_CACHE_BYTES = 2 * 1024 ** 3
# The per-market book arrays take about 5.5 GB per coin and day, more than the Mac disk can hold. Without
# them a btc:5m day runs in about 28 s (8 s when they are cached, 42 s while they are written), so they are
# written only with BACKTEST_BOOK_CACHE=1. The small inputs (Binance, Chainlink, labels, signals) are kept.
BOOK_KINDS = {"pm_quote", "prepared_book", "book_observations"}
BOOK_CACHE = os.environ.get("BACKTEST_BOOK_CACHE") == "1"
_last_trim = float('-inf')


class MappedArrays(dict):
    def __init__(self, blob):
        super().__init__()
        self.cache_blob = blob


def _trim_cache():
    """Bound disposable inputs across code versions and replay windows."""
    global _last_trim
    now = monotonic()
    if now - _last_trim < 30:
        return
    _last_trim = now
    try:
        traces = list(CACHE_ROOT.glob('*/*.json.gz'))
        blobs = list(CACHE_ROOT.glob('*/*.bin')) + traces
        total = sum(path.stat().st_size for path in blobs)
        if total <= MAX_CACHE_BYTES:
            return
        # Queried states can serve long replays without the much larger raw
        # columns/checkpoints. Evict those rebuildable intermediates first.
        indexes = sorted([*CACHE_ROOT.glob('*/*.json'), *traces],
                         key=lambda path: (path.parent.name == 'book_observations', path.stat().st_mtime))
        for index in indexes:
            if index.suffix == '.gz':
                total -= index.stat().st_size
                index.unlink(missing_ok=True)
                if total <= MAX_CACHE_BYTES:
                    break
                continue
            metadata = json.loads(index.read_text())
            if Path(metadata['blob']).name != metadata['blob']:
                continue
            blob = index.parent / metadata['blob']
            size = blob.stat().st_size
            index.unlink(missing_ok=True)
            blob.unlink(missing_ok=True)
            total -= size
            if total <= MAX_CACHE_BYTES:
                break
    except (OSError, ValueError, KeyError, TypeError):
        pass  # Eviction must not prevent a source-checked replay.


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _path(identity):
    key = hashlib.sha256(_json(identity).encode()).hexdigest()
    return CACHE_ROOT / identity["kind"] / key


def read_arrays(identity, expected_names=None):
    """Map complete cache entries read-only, rebuilding absent or damaged entries."""
    _trim_cache()
    base = _path(identity)
    try:
        metadata = json.loads(base.with_suffix(".json").read_text())
        if _json(metadata["identity"]) != _json(identity):
            return None
        if expected_names is not None and set(metadata["arrays"]) != set(expected_names):
            return None
        if Path(metadata['blob']).name != metadata['blob']:
            return None
        blob = base.parent / metadata["blob"]
        if blob.stat().st_size != metadata["bytes"]:
            return None
        backing = np.memmap(blob, dtype=np.uint8, mode='r') if metadata['bytes'] else b''
        arrays = MappedArrays(blob)
        for name in (expected_names if expected_names is not None else metadata["arrays"]):
            info = metadata["arrays"][name]
            dtype, shape = np.dtype(info["dtype"]), tuple(info["shape"])
            length = dtype.itemsize * int(np.prod(shape))
            if dtype.hasobject or info["offset"] < 0 or info["offset"] + length > metadata["bytes"]:
                return None
            arrays[name] = np.ndarray(shape, dtype=dtype, buffer=backing, offset=info['offset'])
        return arrays
    except (FileNotFoundError, OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def write_arrays(identity, arrays):
    """Publish one immutable blob, then atomically switch its small index."""
    if identity["kind"] in BOOK_KINDS and not BOOK_CACHE:
        return
    _trim_cache()
    base = _path(identity)
    base.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{base.name}-", suffix=".bin", dir=base.parent)
    published = False
    index = None
    try:
        layout = {}
        with os.fdopen(descriptor, "wb") as stream:
            for name in sorted(arrays):
                array = np.ascontiguousarray(arrays[name])
                if array.dtype.hasobject:
                    raise ValueError("Object arrays cannot be cached")
                padding = -stream.tell() % 64
                if padding:
                    stream.write(b'\0' * padding)
                offset = stream.tell()
                if array.size:
                    stream.write(memoryview(array).cast("B"))
                layout[name] = {"dtype": array.dtype.str, "shape": list(array.shape), "offset": offset}
            stream.flush()
            os.fsync(stream.fileno())
            size = stream.tell()
        index_fd, index = tempfile.mkstemp(prefix=f".{base.name}-", suffix=".json.tmp", dir=base.parent)
        with os.fdopen(index_fd, "w") as stream:
            stream.write(_json({"identity": identity, "blob": Path(temporary).name,
                                "bytes": size, "arrays": layout}))
            stream.flush()
            os.fsync(stream.fileno())
        old_blob = None
        try:
            old_name = json.loads(base.with_suffix('.json').read_text())['blob']
            if Path(old_name).name == old_name:
                old_blob = base.parent / old_name
        except (OSError, ValueError, KeyError, TypeError):
            pass
        os.replace(index, base.with_suffix(".json"))
        published = True
        if old_blob is not None and old_blob != Path(temporary):
            try:
                old_blob.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        if index is not None and Path(index).exists():
            Path(index).unlink()
        if not published:
            Path(temporary).unlink(missing_ok=True)


def load_arrays(namespace, key, expected_names=None):
    """Shared cache interface for other replay inputs."""
    return read_arrays({**key, "kind": namespace}, expected_names)


def save_arrays(namespace, key, arrays):
    write_arrays({**key, "kind": namespace}, arrays)
