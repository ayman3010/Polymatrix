"""Every paper taker fill pays the Polymarket taker fee, rate x p x (1 - p) per share."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402

LEVELS = {"BUY": [(0.60, 3.0), (0.62, 100.0)], "SELL": [(0.40, 3.0), (0.38, 100.0)]}


def _fill(side, fee_info=(0.07, 1.0)):
    executor = OrderExecutionService()
    booked = []

    async def handle_success(order_id, order, response, active_orders=None):
        booked.append(response)
        return {"success": True}

    async def top(token_id, side, price_data):
        return LEVELS["SELL"][0][0], LEVELS["BUY"][0][0], None

    async def depth(token_id, side):
        return LEVELS[side]

    executor._handle_successful_execution = handle_success
    executor._paper_top_of_book = top
    executor._paper_depth_levels = depth
    executor._compute_market_price_cap = lambda **kw: 0.99 if kw["side"] == "BUY" else 0.01
    executor._paper_fee_info = lambda token_id, condition_id: fee_info
    order = {"side": side, "token_id": "T", "order_size_usdc": 5.0, "condition_id": "c",
             "expires_at": datetime.now(timezone.utc) + timedelta(minutes=5)}
    asyncio.run(executor._fill_claimed_paper_order("o1", order, None, None))
    assert len(booked) == 1
    return booked[0]


def _expected_fee(side):
    remaining, fee = 5.0, 0.0
    for price, size in LEVELS[side]:
        q = min(size, remaining / price)
        fee += q * 0.07 * price * (1 - price)
        remaining -= q * price
        if remaining <= 1e-9:
            break
    return fee


def test_paper_taker_buy_and_sell_both_pay_the_fee():
    for side in ("BUY", "SELL"):
        response = _fill(side)
        assert response["liquidity"] == "taker"
        assert response["feeUsdc"] > 0, side
        assert abs(response["feeUsdc"] - _expected_fee(side)) < 1e-9, side
        notional = 5.0
        making = float(response["makingAmount"])
        assert abs(making - (notional + response["feeUsdc"] if side == "BUY" else notional - response["feeUsdc"])) < 1e-5


def test_missing_fee_info_never_caches_a_zero_fee():
    executor = OrderExecutionService()

    class Clob:
        def __init__(self, info):
            self.info = info

        def get_clob_market_info(self, condition_id):
            return self.info

    for info in ({"t": [{"t": "A"}]}, {"fd": {"r": 0}, "t": [{"t": "A"}]}):
        executor._public_clob = Clob(info)
        asyncio.run(executor._load_fee_info("c"))
        assert "A" not in executor._fee_info_cache
        assert executor._last_fee_info in (None, executor.PAPER_FEE_FALLBACK)
        assert executor._paper_fee_info("A", None) == executor.PAPER_FEE_FALLBACK

    executor._public_clob = Clob({"fd": {"r": 0.07}, "t": [{"t": "B"}]})
    asyncio.run(executor._load_fee_info("c2"))
    assert executor._fee_info_cache["B"] == (0.07, 1.0)      # a missing exponent means the published exponent 1
