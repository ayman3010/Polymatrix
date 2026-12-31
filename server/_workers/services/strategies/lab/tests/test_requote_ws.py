"""Re-quotes after the order-path fixes (2026-11-18): a live cancel that the user WebSocket confirms with its final
matched size frees the side at once (no LIVE_VERIFY_S read); without it the side waits for the REST verify read as
before. A feed update that comes while a step is busy runs right after it (the latest one only), live and twin
alike. The twin waits the cancel confirm leg of the fill model before its replacement."""
import asyncio
from types import SimpleNamespace

import pytest

from _core.trading import fill_model
from _workers.services.strategies.lab_strategy import LabStrategy
from _workers.services.strategies.resting_maker_strategy import Placement


class _Exec:
    def __init__(self, final: bool, matched: float = 0.0):
        self.final, self.matched = final, matched
        self.cancels, self.reads = [], []

    async def cancel_resting_order(self, row, key):
        self.cancels.append(key)
        return self.matched

    def cancel_confirmed(self, key):
        return True

    def cancel_final(self, key):
        return self.final

    async def resting_order_matched(self, row, key):
        self.reads.append(key)
        return self.matched

    def matched_read_ok(self, key):
        return True


def _window(live=True):
    return SimpleNamespace(state={}, clock=100.0, rows={"U": {"id": "u1", "market_slug": "m"}, "D": {}},
                           rule="signalbid", live=live)


def _placement(key="0xK"):
    return Placement(tok="U", key=key, price=0.45, shares=5.0)


def _strat():
    strat = LabStrategy(None)
    return strat


def test_a_ws_final_cancel_frees_the_side_at_once():
    strat, window, executor = _strat(), _window(), _Exec(final=True)
    asyncio.run(strat._live_cancel(window, "U", _placement(), executor))
    assert "U" not in (window.state.get("verify") or {}) and "U" not in (window.state.get("stuck") or {})


def test_without_the_ws_final_the_side_waits_for_the_rest_verify_read():
    strat, window, executor = _strat(), _window(), _Exec(final=False)
    placement = _placement()
    asyncio.run(strat._live_cancel(window, "U", placement, executor))
    assert window.state["verify"]["U"] == (placement, 100.0)
    window.clock = 100.2                                 # before LIVE_VERIFY_S: still blocked, no read
    asyncio.run(strat._verify_cancels(window, executor))
    assert "U" in window.state["verify"] and executor.reads == []
    window.clock = 100.0 + strat.LIVE_VERIFY_S
    asyncio.run(strat._verify_cancels(window, executor))
    assert "U" not in window.state["verify"] and executor.reads == ["0xK"]


def test_a_ws_final_cancel_with_a_fill_keeps_the_matched_shares():
    strat, window, executor = _strat(), _window(), _Exec(final=True, matched=2.0)
    placement = _placement()
    asyncio.run(strat._live_cancel(window, "U", placement, executor))
    assert placement.filled == 2.0 and "U" not in (window.state.get("verify") or {})


def _fast_window(strat):
    window = SimpleNamespace(maker=SimpleNamespace(fast=True, feed="binance"), coin="btc", done=False, busy=False,
                             live=False, rule="signalbid", begin=0.0, stop=1e12, state={}, clock=0.0)
    strat._windows = {("s1", "c"): window}
    return window


def test_feed_updates_while_a_step_is_busy_run_once_right_after_it(monkeypatch):
    strat = _strat()
    strat.monitor_service = SimpleNamespace(resting_order_executor=object())
    window = _fast_window(strat)
    steps = []
    gate = {}

    async def step(w, action, executor):
        steps.append((action, w.state.get("feed_step"), w.state.get("step_coalesced", False)))
        w.state.pop("feed_step", None)
        w.state.pop("step_coalesced", None)
        if len(steps) == 1:
            await gate["release"].wait()            # the first step waits (its cancel or post on its way)

    monkeypatch.setattr(strat, "_step", step)

    async def run():
        gate["release"] = asyncio.Event()
        strat._fast_steps("btc", "binance", {"received_timestamp": 1000.0})
        await asyncio.sleep(0)
        assert window.busy
        for rcv in (1001.0, 1002.0, 1003.0):        # 3 updates while busy: only the latest is kept
            strat._fast_steps("btc", "binance", {"received_timestamp": rcv})
        assert window.state["feed_pending"] == 1.003
        gate["release"].set()
        for _ in range(20):
            await asyncio.sleep(0)
        return list(steps)

    steps = asyncio.run(run())
    assert steps == [("tick", 1.0, False), ("tick", 1.003, True)]
    assert not window.busy and "feed_pending" not in window.state


def test_the_twin_waits_the_cancel_confirm_leg_before_its_replacement(monkeypatch):
    strat = _strat()
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(LabStrategy, "PAPER_ORDER_DELAYS", True)
    monkeypatch.setattr("asyncio.sleep", sleep)
    asyncio.run(strat._paper_confirm_leg())
    assert slept == [pytest.approx(fill_model.CANCEL_CONFIRM_LEG_MS / 1000.0)]
    assert fill_model.VERSION == "fm-2026-11-18"


def test_a_ws_final_from_another_cancel_brings_its_matched_shares():
    """A stop sweep settled the bid with the WS final size (3 shares) while the strategy's own cancel read 0."""
    strat, window, executor = _strat(), _window(), _Exec(final=True, matched=0.0)
    executor.final_matched = lambda key: 3.0
    placement = _placement()
    asyncio.run(strat._live_cancel(window, "U", placement, executor))
    assert placement.filled == 3.0
