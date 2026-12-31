"""PaperRestingOrders queue options: join fraction and cancels ahead (used by the backtest replay)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from _workers.services.execution.paper_resting_orders import PaperRestingOrders  # noqa: E402


class _Book:
    def __init__(self, size):
        self.size = size

    def bid_depth(self, token_id, price):
        return self.size

    @staticmethod
    def pair(token_id):
        return "P"


def _sell(book, size):
    book.on_trade({"asset_id": "T", "side": "SELL", "price": "0.40", "size": str(size)})


def _run(cancels, fraction=1.0):
    level = _Book(100.0)
    book = PaperRestingOrders(order_books=level, cancels_ahead=cancels, ahead_fraction=fraction)
    book.place("k", "T", 0.40, 10.0)
    level.size = 50.0                 # 50 of the 100 ahead cancel
    book.refresh_levels()
    _sell(book, 55)
    return book.matched("k")


def test_defaults_ignore_level_drops():
    assert _run(False) == 0.0


def test_cancels_ahead_move_the_order_up_pro_rata():
    assert _run(True) == 5.0
    assert _run(True, 0.5) == 10.0    # 50 ahead, half cancel: 25 ahead, 55 print


def test_a_drop_the_prints_explain_is_not_also_cancels():
    level = _Book(100.0)
    book = PaperRestingOrders(order_books=level, cancels_ahead=True)
    book.place("k", "T", 0.40, 10.0)
    _sell(book, 30)                   # 70 ahead
    level.size = 70.0
    book.refresh_levels()
    _sell(book, 75)
    assert book.matched("k") == 5.0
