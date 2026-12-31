"""The backtest Broker caps a sweep by the print size (shared fill model, _core/trading/fill_model.print_step)."""
from decimal import Decimal
from types import SimpleNamespace

from backtesting.infra.config import Config
from backtesting.infra.execution import Broker


def _broker():
    market = SimpleNamespace(slug="m", start_us=0, end_us=10**12)
    book = SimpleNamespace(valid=True, receipt_us=1_000)
    broker = Broker([market], {"m": book}, Config(), record=lambda *a, **k: None, notify=lambda *a: None)
    fills, done = [], []

    def fill(order, quantity, price, now, *, maker):
        fills.append(quantity)
        order.remaining -= quantity

    broker.fill = fill
    broker.finish = lambda order, now, reason, detail=None: done.append(reason)
    order = SimpleNamespace(id="o", status="resting", arrival_us=0, remaining=Decimal("5"),
                            intent=SimpleNamespace(market="m", side="BUY", limit=Decimal("0.40")))
    broker.orders["o"], broker.resting["o"] = order, order
    return broker, order, fills, done


def _sell(price, size):
    return SimpleNamespace(market="m", side="SELL", price=Decimal(price), size=Decimal(size), exchange_us=2_000)


def test_a_sweep_smaller_than_the_order_fills_only_the_print_size():
    broker, order, fills, done = _broker()
    broker.trade(_sell("0.39", "2"), now=2_000)
    assert fills == [Decimal("2")] and order.remaining == Decimal("3") and done == []
    broker.trade(_sell("0.38", "9"), now=2_100)
    assert fills == [Decimal("2"), Decimal("3")] and order.remaining == 0 and done == ["filled"]
