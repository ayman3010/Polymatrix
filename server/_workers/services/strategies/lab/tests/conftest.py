"""Lab tests run with no paper order delay (lab/maker_delays.py, the paper FAK delay); a test that needs it sets it on."""
import pytest

from _workers.services.execution.order_execution_service import OrderExecutionService
from _workers.services.strategies.lab_strategy import LabStrategy


@pytest.fixture(autouse=True)
def _no_paper_order_delays(monkeypatch):
    monkeypatch.setattr(LabStrategy, "PAPER_ORDER_DELAYS", False)
    monkeypatch.setattr(OrderExecutionService, "PAPER_FAK_DELAY", False)
