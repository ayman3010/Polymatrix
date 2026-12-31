"""Shared test setup for the server tests."""
import sys

import pytest


@pytest.fixture(autouse=True)
def _no_markout_wait(monkeypatch):
    """Fills log book markouts 1 to 60 s later in a background task; a test that waits for every task would wait
    the full minute. No markouts in tests (a test of the markouts sets its own horizons)."""
    module = sys.modules.get("_workers.services.execution.order_execution_service")
    if module is not None:
        monkeypatch.setattr(module.OrderExecutionService, "MARKOUT_HORIZONS_S", ())


@pytest.fixture(autouse=True)
def _sdk_posts_orders(monkeypatch):
    """Tests stub the SDK's HTTP client (httpx.MockTransport); the native order sender would go around the stub.
    Clients made in tests post through the SDK (the native sender's own tests set it on a client)."""
    module = sys.modules.get("_clients.clob_trading_client")
    if module is None:
        try:
            import _clients.clob_trading_client as module
        except Exception:
            return
    monkeypatch.setattr(module, "NATIVE_ORDER_SENDER", False)
