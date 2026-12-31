"""A clock step that finishes in its eager start keeps no task reference; steps run in the same order as before."""

import asyncio
import os
import random
import sys

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies import resting_maker_strategy as rms  # noqa: E402
from _workers.services.strategies.resting_maker_strategy import MakerWindow, RestingMakerStrategy  # noqa: E402


async def _old_on_clock(self, now, started=None):
    """RestingMakerStrategy.on_clock before the change: every step task kept with a done callback."""
    for key, rows in started.items():
        window = self._windows.get(key)
        if window is None:
            if key in self._finished:
                continue
            window = self._new_window(rows)
            if window is None:
                continue
            self._windows[key] = window
        if window.busy or window.done:
            continue
        window.clock = now
        action = window.due(now)
        if action is None:
            continue
        window.busy = True
        task = rms._start_now(self._run(window, action))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
    for key in [k for k, w in self._windows.items() if w.end < now - 60 and not w.busy]:
        del self._windows[key]
        self._finished.add(key)
    if self._finished:
        self._finished.intersection_update(started)


class _Window(MakerWindow):
    def due(self, now):
        return "tick"


class _Probe(RestingMakerStrategy):
    """Steps that wait `waits[(key, turn)]` loop passes (0: done in the eager start); some raise."""

    def __init__(self, log, waits, old):
        super().__init__(None)
        self.log, self.waits, self.old = log, waits, old

    def _new_window(self, rows):
        return _Window(start=0, end=10 ** 9, coin="btc", rows=rows)

    def _executor(self):
        return object()

    async def on_clock(self, now, started=None):
        if self.old:
            return await _old_on_clock(self, now, started)
        return await super().on_clock(now, started)

    async def _step(self, window, action, executor):
        key, turn = window.rows["key"], int(window.clock)
        self.log.append(("start", key, turn))
        waits = self.waits.get((key, turn), 0)
        for _ in range(waits % 4):
            await asyncio.sleep(0)
        if waits >= 4:
            raise RuntimeError("step failed")
        self.log.append(("end", key, turn))


def _run(seed, old):
    rng = random.Random(seed)
    keys = [("s", f"c{i}") for i in range(6)]
    waits = {(k, t): rng.choice([0, 0, 0, 1, 2, 3, 4]) for k in keys for t in range(60)}
    log = []

    async def run():
        loop = asyncio.get_running_loop()
        strat = _Probe(log, waits, old)
        held = []
        for turn in range(60):
            for i in range(rng.randrange(3)):
                loop.call_soon(log.append, ("cb", turn, i))
            started = {k: {"key": k} for k in keys if rng.random() < 0.8}
            await strat.on_clock(float(turn), started)
            held.append(len(strat._tasks))
            log.append(("turn", turn, sorted(k for k, w in strat._windows.items() if w.busy)))
            for _ in range(rng.randrange(3)):
                await asyncio.sleep(0)
        for _ in range(5):
            await asyncio.sleep(0)
        return held, len(strat._tasks)

    held, left = asyncio.run(run())
    return log, held, left


def test_steps_run_in_the_same_order_with_and_without_kept_finished_tasks():
    for seed in range(5):
        old_log, old_held, old_left = _run(seed, old=True)
        new_log, new_held, new_left = _run(seed, old=False)
        assert new_log == old_log
        assert old_left == new_left == 0
        # Only steps still waiting are held now; the old code also held each finished one until its callback.
        assert all(n <= o for n, o in zip(new_held, old_held))


@pytest.mark.skipif(sys.version_info < (3, 12), reason="steps start eagerly from Python 3.12")
def test_a_waiting_step_is_held_until_it_ends():
    log = []

    async def run():
        strat = _Probe(log, {(("s", "c"), 1): 2}, old=False)
        await strat.on_clock(0.0, {("s", "c"): {"key": ("s", "c")}})
        assert not strat._tasks                       # finished in its eager start
        await strat.on_clock(1.0, {("s", "c"): {"key": ("s", "c")}})
        assert len(strat._tasks) == 1 and strat._windows[("s", "c")].busy
        for _ in range(4):
            await asyncio.sleep(0)
        assert not strat._tasks and not strat._windows[("s", "c")].busy

    asyncio.run(run())
    assert log == [("start", ("s", "c"), 0), ("end", ("s", "c"), 0), ("start", ("s", "c"), 1),
                   ("end", ("s", "c"), 1)]
