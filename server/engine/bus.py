"""In-process event bus. Handlers run in subscribe order; an exception in one handler is counted and logged, and the
other handlers still run. A handler that returns a coroutine is scheduled as a task on the running loop."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger(__name__)

# Event kinds (docs/engine_plan.md section 2).
MARKET_OPEN = "market_open"
MARKET_CLOSE = "market_close"
BOOK = "book"
BINANCE_TRADE = "binance_trade"
FEED_LOST = "feed_lost"
ORDER_UPDATE = "order_update"
FILL = "fill"
PAUSE = "pause"
ANY = "*"


@dataclass(frozen=True)
class Event:
    kind: str
    data: dict = field(default_factory=dict)
    t: float = field(default_factory=time.time)


class Bus:
    def __init__(self) -> None:
        self._subs: dict[str, list[Callable[[Event], Any]]] = defaultdict(list)
        self.errors = 0
        self.tasks: set[asyncio.Task] = set()

    def subscribe(self, kind: str, fn: Callable[[Event], Any]) -> None:
        self._subs[kind].append(fn)

    def publish(self, event: Event) -> int:
        """Deliver to the handlers of `event.kind`, then to the ANY handlers. Returns the number of handlers run."""
        n = 0
        for fn in (*self._subs.get(event.kind, ()), *self._subs.get(ANY, ())):
            n += 1
            try:
                out = fn(event)
                if asyncio.iscoroutine(out):
                    task = asyncio.get_running_loop().create_task(out)
                    self.tasks.add(task)
                    task.add_done_callback(self._done)
            except Exception:
                self.errors += 1
                log.exception("bus handler failed for %s", event.kind)
        return n

    def _done(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.errors += 1
            log.error("bus task failed: %r", task.exception())
