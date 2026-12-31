import os
import sys
from datetime import datetime, timedelta, timezone

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies import crypto_updown_strategy  # noqa: E402
from _workers.services.strategies.crypto_updown_strategy import CryptoUpDownStrategy  # noqa: E402


def _generate(monkeypatch, name, last_order_expires_at, monitor_interval):
    created = []
    monkeypatch.setattr(crypto_updown_strategy.future_orders_service, "create_future_order",
                        lambda **kw: created.append((kw["outcome"], kw["market_slug"])))
    strat = CryptoUpDownStrategy(None)
    strat.define_market_tokens = lambda slug: ("UP", "DN")
    strat.generate_strategy_orders({
        "user_id": "u1", "strat_instance_id": "s1", "strat_name": name, "monitor_interval": monitor_interval,
        "order_size_usdc": 5, "last_order_expires_at": last_order_expires_at,
    })
    return created


def _mark(minutes, ahead):
    """The first `minutes` boundary at least `ahead` from now."""
    t = datetime.now(timezone.utc) + ahead
    return t.replace(second=0, microsecond=0) + timedelta(minutes=-(t.minute % minutes) + minutes)


def test_a_15m_bot_queues_the_next_window(monkeypatch):
    created = _generate(monkeypatch, "btcusdt_crypto_updown_15m", _mark(15, timedelta(0)), 900)
    assert [outcome for outcome, _ in created] == ["up", "down"]


def test_a_15m_bot_stops_queueing_far_ahead(monkeypatch):
    assert _generate(monkeypatch, "btcusdt_crypto_updown_15m", _mark(15, timedelta(hours=3)), 900) == []


def test_a_5m_bot_keeps_its_queue(monkeypatch):
    # The steady queue of a 5m bot reaches about 15 minutes ahead; the limit does not change it.
    created = _generate(monkeypatch, "btcusdt_crypto_updown_5m", _mark(5, timedelta(minutes=20)), 300)
    assert [outcome for outcome, _ in created] == ["up", "down"]


def test_rows_that_load_early_get_a_longer_limit():
    assert CryptoUpDownStrategy.queue_ahead_s(300, 5) == 1800
    assert CryptoUpDownStrategy.queue_ahead_s(1200, 15) == 1800      # loads 360 s before the start
    assert CryptoUpDownStrategy.queue_ahead_s(3600, 15) == 3120      # loads 2760 s before the start
    assert CryptoUpDownStrategy.queue_ahead_s(None, 60) == 1800
