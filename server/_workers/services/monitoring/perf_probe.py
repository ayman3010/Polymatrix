"""Loop pauses and CLOB round trips of the order-book monitor, for the Performance tab of the Bots page.

`run()` wakes once per second and records how late it woke (a loop pause: the time the event loop was busy with
other work). Every pause of 1 s or more is caught; a shorter one is caught when a wake falls inside it. Once per
minute it times a light CLOB request (`GET /time`, no order) in the executor. Live order posts add their own
send-to-answer time with `record_order`. At each 5-minute boundary one JSON line goes to the probe log (env
PERF_PROBE_PATH); `deploy/box/perf_collector.py` reads it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

BUCKET_S = 300
TICK_S = 1.0
CLOB_CHECK_EVERY_S = 60.0
PAUSE_MS = 50.0               # a wake this late or later counts as a pause

LOG_PATH_ENV = "PERF_PROBE_PATH"
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
DEFAULT_LOG_PATH = os.path.join(_REPO_ROOT, "perf_probe.jsonl")


def _pct(xs: List[float], q: float) -> Optional[float]:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)


def _summary(xs: List[float]) -> Dict[str, Any]:
    return {"n": len(xs), "p50": _pct(xs, 0.5), "p90": _pct(xs, 0.9), "max": round(max(xs), 1) if xs else None,
            "values": [round(x, 1) for x in xs[:200]]}


class PerfProbe:
    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or os.getenv(LOG_PATH_ENV) or DEFAULT_LOG_PATH
        self._check_task: Optional[asyncio.Future] = None
        self._reset()

    def _reset(self) -> None:
        self._lags: List[float] = []
        self._orders: List[float] = []
        self._clob: List[float] = []
        self._data: List[float] = []
        self._exec_wait: List[float] = []

    def record_order(self, ms: float) -> None:
        """Send-to-answer time of one live order post."""
        self._orders.append(ms)

    DATA_SAMPLES_MAX = 50000

    def record_data_lag(self, ms: float) -> None:
        """Market-data loop lag of one book update: its queue put to the start of its monitor callback."""
        if len(self._data) < self.DATA_SAMPLES_MAX:
            self._data.append(ms)

    def record_exec_wait(self, ms: float) -> None:
        """Wait of one book-triggered order in the execution queue (enqueue to its worker start)."""
        if len(self._exec_wait) < self.DATA_SAMPLES_MAX:
            self._exec_wait.append(ms)

    @staticmethod
    def _lag_summary(xs: List[float]) -> Dict[str, Any]:
        if not xs:
            return {"n": 0, "p50": None, "p90": None, "p99": None, "max": None}
        xs = sorted(xs)

        def q(p: float) -> float:
            return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3)

        return {"n": len(xs), "p50": q(0.5), "p90": q(0.9), "p99": q(0.99), "max": round(xs[-1], 3)}

    def take(self, bucket_end: float) -> Dict[str, Any]:
        """The summary of the bucket ending at `bucket_end`; starts a new bucket."""
        lags = self._lags
        line = {
            "end": int(bucket_end),
            "loop_lag_ms": {
                "n": len(lags),
                "p50": _pct(lags, 0.5),
                "p99": _pct(lags, 0.99),
                "max": round(max(lags), 1) if lags else None,
                "pauses": sum(1 for x in lags if x >= PAUSE_MS),
            },
            "order_ms": _summary(self._orders),
            "clob_check_ms": _summary(self._clob),
            "data_lag_ms": self._lag_summary(self._data),
            "exec_queue_ms": self._lag_summary(self._exec_wait),
        }
        self._reset()
        return line

    def _write(self, line: Dict[str, Any]) -> None:
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line, separators=(",", ":")) + "\n")
        except OSError as e:
            logger.warning("Perf probe log %s not written: %s", self.path, e)

    async def _clob_check(self, request: Callable[[], Any]) -> None:
        started = time.perf_counter()
        try:
            await asyncio.get_running_loop().run_in_executor(None, request)
        except Exception as e:
            logger.debug("Perf probe CLOB check failed: %s", e)
            return
        self._clob.append((time.perf_counter() - started) * 1000)

    async def run(self, clob_request: Optional[Callable[[], Any]] = None) -> None:
        loop = asyncio.get_running_loop()
        bucket = time.time() // BUCKET_S
        next_check = loop.time()
        due = loop.time() + TICK_S
        while True:
            await asyncio.sleep(max(0.0, due - loop.time()))
            now = loop.time()
            self._lags.append(max(0.0, (now - due) * 1000))
            due = max(due + TICK_S, now + 0.5 * TICK_S)
            current = time.time() // BUCKET_S
            if current != bucket:
                await asyncio.to_thread(self._write, self.take(current * BUCKET_S))
                bucket = current
            if clob_request is not None and now >= next_check:
                next_check = now + CLOB_CHECK_EVERY_S
                self._check_task = asyncio.ensure_future(self._clob_check(clob_request))


perf_probe = PerfProbe()
