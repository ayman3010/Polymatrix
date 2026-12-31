"""The strategy clock's wait between turns starts every turn at the same moment as the wait_for(Event.wait()) it
replaced: random wakes, slow callbacks and turns of random length, run on a loop with simulated time."""

import asyncio
import os
import random
import selectors
import sys
import types

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.monitoring import orderbook_monitor_service as oms  # noqa: E402
from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService  # noqa: E402


async def _old_clock_loop(self) -> None:
    """OrderBookMonitorService._clock_loop before the change."""
    while self.is_running:
        turn_started = oms.time.monotonic()
        if self._clock_wake is not None:
            self._clock_wake.clear()
        try:
            self.websocket_service.drain()
            await self.strategy_manager.on_clock(oms.time.time())
        except asyncio.CancelledError:
            break
        except Exception:
            pass
        if self._clock_wake is None:
            await asyncio.sleep(self.CLOCK_INTERVAL_SECONDS)
            continue
        try:
            await asyncio.wait_for(self._clock_wake.wait(), timeout=self.CLOCK_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue
        gap = self._clock_min_gap_s - (oms.time.monotonic() - turn_started)
        if gap > 0:
            await asyncio.sleep(gap)


def _old_wake_clock(self) -> None:
    if self._clock_wake is not None:
        self._clock_wake.set()


class _Selector(selectors.SelectSelector):
    """Never blocks: a wait moves the simulated time to the next timer instead."""

    loop = None

    def select(self, timeout=None):
        if timeout:
            self.loop.now += timeout
        return []


class _SimLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        selector = _Selector()
        super().__init__(selector)
        selector.loop = self
        self.now = 1_000.0

    def time(self):
        return self.now


def _simulate(seed, old, monkeypatch, on_events=True, min_gap=0.02):
    rng = random.Random(seed)
    loop = _SimLoop()
    monkeypatch.setattr(oms, "time", types.SimpleNamespace(monotonic=loop.time, time=loop.time))
    monitor = OrderBookMonitorService()
    monitor.websocket_service.drain = lambda: None
    monitor._clock_min_gap_s = min_gap
    if old:
        monitor._clock_loop = types.MethodType(_old_clock_loop, monitor)
        monitor._wake_clock = types.MethodType(_old_wake_clock, monitor)
    log = []

    async def on_clock(now):
        log.append(("turn", now))
        draws = [rng.random() for _ in range(5)]
        loop.now += draws[0] * 0.03                     # the turn's own CPU time, up to 30 ms
        if draws[1] < 0.2:
            monitor._wake_clock()                       # a step wakes the next turn
        if draws[4] < 0.5:                              # work the turn hands to the loop
            loop.call_soon(log.append, ("soon", now))
        if draws[2] < 0.2:
            await asyncio.sleep(0)
        elif draws[2] < 0.3:
            await asyncio.sleep(draws[3] * 0.01)

    def wake(tag):
        log.append(("wake", tag, loop.now))
        monitor._wake_clock()

    def slow(d):
        loop.now += d                                   # a callback that holds the loop

    monitor.strategy_manager.on_clock = on_clock

    async def main():
        monitor.is_running = True
        if on_events:
            monitor._clock_wake = asyncio.Event()
        task = asyncio.ensure_future(monitor._clock_loop())
        t = loop.now
        rate = rng.choice((40.0, 8.0))
        for i in range(400):
            t += rng.expovariate(rate)
            loop.call_at(t, wake, i)
            r = rng.random()
            if r < 0.1:
                loop.call_at(t + rng.uniform(0, 0.05), slow, rng.uniform(0.0, 0.15))
            elif r < 0.1 + 1.2 / rate:                  # the wake falls due inside a long callback
                loop.call_at(t - 0.0005, slow, 0.12)
            if rng.random() < 0.3:
                loop.call_at(t + rng.uniform(0, 0.01), wake, -i)
        await asyncio.sleep(t - loop.now + 0.5)
        monitor.is_running = False
        await task
        return monitor

    try:
        loop.run_until_complete(main())
    finally:
        loop.close()
    return log


def test_turns_start_at_the_same_simulated_times_as_with_wait_for(monkeypatch):
    # A gap above the 100 ms wait too: a wake and the timeout in one loop pass then give different turns.
    for seed, min_gap in [(s, 0.02) for s in range(5)] + [(s, 0.15) for s in range(5, 9)]:
        old = _simulate(seed, True, monkeypatch, min_gap=min_gap)
        new = _simulate(seed, False, monkeypatch, min_gap=min_gap)
        assert new == old
        assert sum(1 for e in new if e[0] == "turn") > (150 if min_gap < 0.1 else 40)


def test_without_clock_events_the_turn_keeps_its_100ms_sleep(monkeypatch):
    old = _simulate(1, True, monkeypatch, on_events=False)
    new = _simulate(1, False, monkeypatch, on_events=False)
    assert new == old
    turns = [e[1] for e in new if e[0] == "turn"]
    assert all(b - a >= 0.1 for a, b in zip(turns, turns[1:]))


def test_stop_cancels_a_waiting_clock(monkeypatch):
    loop = _SimLoop()
    monkeypatch.setattr(oms, "time", types.SimpleNamespace(monotonic=loop.time, time=loop.time))
    monitor = OrderBookMonitorService()
    monitor.websocket_service.drain = lambda: None

    async def on_clock(now):
        pass

    monitor.strategy_manager.on_clock = on_clock

    async def main():
        monitor.is_running = True
        monitor._clock_wake = asyncio.Event()
        task = asyncio.ensure_future(monitor._clock_loop())
        await asyncio.sleep(0.05)
        if sys.version_info >= (3, 12):                     # before 3.12 the clock waits through wait_for
            assert monitor._clock_waiter is not None and not monitor._clock_waiter.done()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return task

    try:
        task = loop.run_until_complete(main())
    finally:
        loop.close()
    assert task.cancelled() and monitor._clock_waiter is None
