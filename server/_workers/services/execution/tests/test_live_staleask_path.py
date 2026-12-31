"""The live taker path the stale-ask bot uses, held to its paper model: the cap is the limit in both modes,
one FAK shot, a no-match leaves the row open, Deactivate stops a live post, and a daily stake cap. Crypto
markets answer 'delayed' to taker orders, so the delayed path is the normal one: a fill is priced from its
trades, and an order whose result is not known never frees the row for a second order."""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from polymarket.errors import (RateLimitError, RequestRejectedError, TransportError,
                               UnexpectedResponseError, UserInputError)

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.execution import order_execution_service as oes  # noqa: E402
from _workers.services.execution.order_execution_service import OrderExecutionService  # noqa: E402

LIMIT = 0.59
STALE = {"slippage_cents": 0, "fak_attempts": 1, "daily_stake_cap": True, "own_depth": True}


def _row(**extra):
    return {"id": "o1", "user_id": "u", "strat_id": "s1", "side": "BUY", "token_id": "T", "order_size_usdc": 5.0,
            "market_slug": "btc-updown-5m-x", "current_price_snapshot": LIMIT, "updown_parameters": dict(STALE),
            "expires_at": datetime.now(timezone.utc) + timedelta(minutes=2), **extra}


class _Orders:
    def __init__(self, spent_today=0.0, saves=True, claimable=True):
        self.statuses, self.spent_today, self.saves, self.clob_ids = [], spent_today, saves, []
        self.fees, self.claims, self.releases, self.claimable = [], [], [], claimable

    def update_future_order_status(self, order_id, status, **fields):
        self.statuses.append((order_id, status, fields.get("taking_amount"), fields.get("making_amount")))
        self.clob_ids.append(fields.get("order_id_clob"))
        self.fees.append({k: fields.get(k) for k in ("fee_usdc", "rebate_usdc", "liquidity", "triggered_price")})
        return self.saves

    def claim_live_order(self, order_id):
        self.claims.append(order_id)
        return self.claimable

    paper = False               # the bot's mode in the DB: a paper bot's row is never claimed live

    def claim_live_order_checked(self, order_id, strat_id):
        """As the one statement: no claim for a paper or stopped bot, and the stop inputs of stop_loss_view."""
        view = self.stop_loss_view(strat_id) or {}
        active = view.get("is_active", True)
        claimed = not self.paper and active and self.claim_live_order(order_id)
        return {"claimed": bool(claimed), "live_trading": not self.paper, "is_active": bool(active),
                "stop_loss": view.get("stop_loss"), "strat_pnl": float(view.get("strat_pnl") or 0.0),
                "positions": list(view.get("positions") or [])}

    def release_claimed_order(self, order_id):
        self.releases.append(order_id)
        return True

    def live_stake_since(self, strat_id, utc_day):
        return self.spent_today

    stop_view = None            # the bot's stop_loss_view, None: no stop loss set

    def stop_loss_view(self, strat_id):
        return self.stop_view

    def stop_strategy(self, strat_id):
        self.stopped = getattr(self, "stopped", []) + [strat_id]
        return ["o2", "o3"]

    live_resting = ()           # the rows stop_strategy_with_resting keeps for their live resting bids

    def stop_strategy_with_resting(self, strat_id):
        return {"cancelled": self.stop_strategy(strat_id), "live_resting": list(self.live_resting)}

    @staticmethod
    def _normalize_clob_amount(amount):
        from _services.future_orders_service import FutureOrdersService
        return FutureOrdersService._normalize_clob_amount(amount)


class _Client:
    """Signs nothing: records each create and answers each post from a script. `order_record` is the order
    record (or a list of them, one per read; the last one repeats); an Exception in it raises on that read.
    The order hash of the n-th create is `hashes[n]` (an Exception raises), else "0xo", the answers' id."""

    def __init__(self, answers, order_record=None, trades=None, fee=(0.07, 1.0), hashes=None):
        self.answers, self.creates, self.trades, self.posts = list(answers), [], trades or {}, []
        self.records = order_record if isinstance(order_record, list) else [order_record or {}]
        self.reads, self.fee, self.hashes, self.read_ids = 0, fee, hashes, []

    def fee_terms(self, asset_id):
        return self.fee

    def create_market_order(self, **kwargs):
        self.creates.append(kwargs)
        return {**kwargs, "n": len(self.creates) - 1}

    def order_hash(self, signed):
        order_hash = self.hashes[signed["n"]] if self.hashes else "0xo"
        if isinstance(order_hash, Exception):
            raise order_hash
        return order_hash

    def post_order(self, signed):
        self.posts.append(signed)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get_order(self, order_id):
        self.read_ids.append(order_id)
        record = self.records[min(self.reads, len(self.records) - 1)]
        self.reads += 1
        if isinstance(record, Exception):
            raise record
        return record

    def get_trades(self, params):
        trade = self.trades.get(params["id"])
        if isinstance(trade, Exception):
            raise trade
        return [trade] if trade else []


def _executor(client, orders):
    executor = OrderExecutionService()
    executor.future_orders_service = orders

    async def not_paper(order):
        return False

    async def authenticated(user_id):
        return client

    async def tick(token_id, client, force_refresh=False):
        return 0.01

    executor._order_is_paper = not_paper
    executor._get_authenticated_client = authenticated
    executor._get_tick_size = tick
    return executor


def _no_match_error():
    return RequestRejectedError(status=400, code=None, message="no orders found to match with FAK order")


def test_live_sends_one_fak_capped_at_the_limit_and_a_no_match_leaves_the_row_open():
    client = _Client([_no_match_error(), {"success": True}])
    orders = _Orders()
    executor = _executor(client, orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {"best_bid": 0.55, "best_ask": 0.58}))
    assert len(client.creates) == 1                                 # one shot, as the paper model
    assert client.creates[0]["cap_price"] == LIMIT and client.creates[0]["order_type"] == "FAK"
    assert client.creates[0]["amount"] == 5.0 and client.creates[0]["max_spend"] is None
    assert result["success"] is False and result["no_match"] is True
    assert orders.claims == ["o1"] and orders.statuses == []         # 'executing' for the post, then
    assert orders.releases == ["o1"]                                 # 'started' again: free for a later event


def test_a_200_no_match_answer_is_a_no_match_too():
    answer = {"success": False, "errorMsg": "no orders found to match with FAK order. FAK orders are partially "
                                            "filled or killed if no match is found.", "code": "fak_not_filled"}
    orders = _Orders()
    result = asyncio.run(_executor(_Client([answer]), orders).execute_future_order("o1", _row(), {}))
    assert result["no_match"] is True and orders.statuses == [] and orders.releases == ["o1"]


def test_other_bots_keep_their_retry(monkeypatch):
    """Each killed attempt is logged with its own hash: the ack of a kill carries the attempt's order."""
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))
    client = _Client([_no_match_error(), _no_match_error()], hashes=["0xfirst", "0xsecond"])

    class Api:
        def get_order_book(self, token_id):
            return {"bids": [{"price": "0.55", "size": "10"}], "asks": [{"price": "0.58", "size": "10"}]}

    executor = _executor(client, _Orders())
    executor.polymarket_api = Api()
    row = _row(updown_parameters={"slippage_cents": 0})
    result = asyncio.run(executor.execute_future_order("o1", row, {"best_bid": 0.55, "best_ask": 0.58}))
    assert len(client.creates) == executor.MAX_MARKET_ORDER_RETRIES and result["no_match"] is True
    killed = [(f["attempt"], f["order_hash"]) for e, f in events if e == "ack" and f["status"] == "killed"]
    assert killed == [(1, "0xfirst"), (2, "0xsecond")]


def test_a_live_fill_reports_its_shares_and_spend():
    """No trades to read: the legs are the answer's average price, and the fee comes on top as in paper."""
    answer = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8.474576",
              "makingAmount": "5", "tradeIDs": [], "transactionsHashes": []}
    orders = _Orders()
    result = asyncio.run(_executor(_Client([answer]), orders).execute_future_order("o1", _row(), {}))
    fee = 8.474576 * 0.07 * 0.59 * 0.41
    assert result["success"] and result["shares"] == pytest.approx(8.474576)
    assert result["spent"] == pytest.approx(5 + fee, abs=1e-6) and result["fee"] == pytest.approx(fee, abs=1e-6)
    assert orders.statuses[0][1] == "filled" and orders.fees[0]["fee_usdc"] == pytest.approx(fee, abs=1e-6)


DELAYED = {"success": True, "orderID": "0xo", "status": "delayed", "takingAmount": "0", "makingAmount": "0",
           "tradeIDs": [], "transactionsHashes": []}


@pytest.fixture
def fast_poll(monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "DELAYED_ORDER_POLL_S", 0.0)
    monkeypatch.setattr(OrderExecutionService, "DELAYED_ORDER_TIMEOUT_S", 0.05)
    monkeypatch.setattr(OrderExecutionService, "UNRESOLVED_ORDER_RECONCILE_S", 0.05)
    monkeypatch.setattr(OrderExecutionService, "UNRESOLVED_ORDER_POLL_S", 0.0)


def _run_with_background(executor, row, price_data=None):
    async def run():
        result = await executor.execute_future_order(row["id"], row, {} if price_data is None else price_data)
        await asyncio.gather(*executor._background_tasks)
        return result
    return asyncio.run(run())


def test_a_delayed_fill_is_priced_from_its_trades(fast_poll):
    """The order record has the matched shares; the cost comes from the maker legs (the cap is only a bound)."""
    record = {"status": "MATCHED", "size_matched": "8.474576", "price": "0.59", "associate_trades": ["t1"]}
    trade = {"id": "t1", "taker_order_id": "0xo", "maker_orders": [
        {"matched_amount": "5", "price": "0.58", "asset_id": "T"},
        {"matched_amount": "3.474576", "price": "0.42", "asset_id": "OTHER"}]}     # complement: 1 - 0.42
    orders = _Orders()
    client = _Client([dict(DELAYED)], record, {"t1": trade})
    result = asyncio.run(_executor(client, orders).execute_future_order("o1", _row(), {}))
    fee = 8.474576 * 0.07 * 0.58 * 0.42
    assert result["success"] and result["shares"] == pytest.approx(8.474576)
    assert result["spent"] == pytest.approx(8.474576 * 0.58 + fee, abs=1e-6)
    assert orders.statuses[0][1] == "filled" and orders.clob_ids[0] == "0xo"
    assert orders.fees[0] == {"fee_usdc": pytest.approx(fee), "rebate_usdc": 0.0, "liquidity": "taker",
                              "triggered_price": pytest.approx(0.58)}


def test_a_delayed_fill_whose_trades_cannot_be_read_is_estimated_at_the_cap(fast_poll):
    record = {"status": "MATCHED", "size_matched": "4", "price": "0.59", "associate_trades": ["t1"]}
    orders = _Orders()
    client = _Client([dict(DELAYED)], record, {"t1": RuntimeError("429")})
    result = asyncio.run(_executor(client, orders).execute_future_order("o1", _row(), {}))
    assert result["success"] and result["shares"] == 4.0 and result["spent"] == pytest.approx(2.427732)
    assert orders.statuses[0][1:] == ("filled", "4.000000", "2.427732")      # 2.36 + 4 x 0.07 x 0.59 x 0.41


def test_a_prefixed_delayed_status_keeps_the_poll_going(fast_poll):
    records = [{"status": "ORDER_STATUS_DELAYED", "size_matched": "0", "price": "0.59"},
               {"status": "ORDER_STATUS_MATCHED", "size_matched": "4", "price": "0.59"}]
    result = asyncio.run(_executor(_Client([dict(DELAYED)], records), _Orders()).execute_future_order(
        "o1", _row(), {}))
    assert result["success"] and result["shares"] == 4.0


def test_a_delayed_answer_that_matched_nothing_is_a_no_match(fast_poll):
    record = {"status": "CANCELED", "size_matched": "0", "price": "0.59"}
    orders = _Orders()
    result = asyncio.run(_executor(_Client([dict(DELAYED)], record), orders).execute_future_order("o1", _row(), {}))
    assert result["no_match"] is True and orders.statuses == [] and orders.releases == ["o1"]


def test_an_unresolved_delayed_order_is_never_a_no_match(fast_poll):
    """Every read fails: the fill is unknown. The row is marked 'executing' with the CLOB id (no second order),
    and the background check leaves the row for a person when it still cannot tell. With no record read, the
    stake stays reserved (the order may have filled), and the stop still counts it."""
    orders = _Orders()
    executor = _executor(_Client([dict(DELAYED)], [RuntimeError("timeout")]), orders)
    result = _run_with_background(executor, _row())
    assert result["success"] is False and result.get("no_match") is None and result["unresolved"] is True
    assert orders.statuses == [("o1", "executing", None, None)] and orders.clob_ids == ["0xo"]
    assert orders.releases == []                                    # never 'started' again: no second order
    assert list(executor._live_stake.values()) == [5.0]
    assert executor._inflight_stake("s1") == 5.0


def test_the_background_check_books_a_late_fill(fast_poll):
    """The answer's poll sees only DELAYED; the background check then reads the match and books the fill."""
    records = [{"status": "DELAYED", "size_matched": "0", "price": "0.59"}] * 3 + [
        {"status": "MATCHED", "size_matched": "4", "price": "0.59"}]
    orders = _Orders()
    executor = _executor(_Client([dict(DELAYED)], records), orders)
    real_poll, polls = executor._poll_order_record, []

    async def poll(client, clob_id, timeout_s, poll_s=None, reads=None):
        polls.append((clob_id, poll_s))
        if len(polls) == 1:                 # the first poll times out on DELAYED
            return await asyncio.get_running_loop().run_in_executor(None, client.get_order, clob_id), False
        return await real_poll(client, clob_id, timeout_s, poll_s, reads=reads)

    executor._poll_order_record = poll
    result = _run_with_background(executor, _row())
    assert result["unresolved"] is True
    assert polls == [("0xo", None), ("0xo", executor.UNRESOLVED_ORDER_POLL_S)]     # the background reads slower
    assert [st for _, st, _, _ in orders.statuses] == ["executing", "filled"]
    assert orders.statuses[1][2:] == ("4.000000", "2.427732")
    assert list(executor._live_stake.values()) == [pytest.approx(2.36)]     # the real notional; the fee is not stake


def _first_poll_times_out(executor):
    """The answer's poll reads one record and is not final; the background check polls for real."""
    real_poll, polls = executor._poll_order_record, []

    async def poll(client, clob_id, timeout_s, poll_s=None, reads=None):
        polls.append(clob_id)
        if len(polls) == 1:
            return await asyncio.get_running_loop().run_in_executor(None, client.get_order, clob_id), False
        return await real_poll(client, clob_id, timeout_s, poll_s, reads=reads)

    executor._poll_order_record = poll


def test_the_background_check_never_cancels_a_matched_order(fast_poll):
    """The check reads MATCHED once, then every read fails: it books the fill from that record (at the cap, as
    the trades cannot be read), and never cancels the row."""
    records = [{"status": "DELAYED", "size_matched": "0", "price": "0.59"},
               {"status": "MATCHED", "size_matched": "4", "price": "0.59", "associate_trades": ["t1"]},
               RuntimeError("429")]
    orders = _Orders()
    executor = _executor(_Client([dict(DELAYED)], records, {"t1": RuntimeError("429")}), orders)
    _first_poll_times_out(executor)
    _run_with_background(executor, _row())
    assert [st for _, st, _, _ in orders.statuses] == ["executing", "filled"]
    assert orders.statuses[1][2:] == ("4.000000", "2.427732")


def test_a_late_no_match_gives_the_stake_back(fast_poll):
    records = [{"status": "DELAYED", "size_matched": "0", "price": "0.59"},
               {"status": "CANCELED", "size_matched": "0", "price": "0.59"}]
    orders = _Orders()
    executor = _executor(_Client([dict(DELAYED)], records), orders)
    _first_poll_times_out(executor)
    _run_with_background(executor, _row())
    assert [st for _, st, _, _ in orders.statuses] == ["executing", "cancelled"]
    assert list(executor._live_stake.values()) == [0.0]


def test_a_delayed_sell_books_its_amounts_the_sell_way():
    """A SELL makes shares and takes USDC; its fill above the floor (the order price) is not an estimate."""
    record = {"status": "MATCHED", "size_matched": "10", "price": "0.40", "associate_trades": ["t1"]}
    trade = {"id": "t1", "taker_order_id": "0xo", "maker_orders": [
        {"matched_amount": "6", "price": "0.45", "asset_id": "T"},
        {"matched_amount": "4", "price": "0.55", "asset_id": "OTHER"}]}      # complement: 1 - 0.55
    executor = _executor(_Client([]), _Orders())
    answer = asyncio.run(executor._resolve_delayed_answer(
        _Client([], record, {"t1": trade}), "o1", "T", dict(DELAYED), side="SELL", polled=(record, True)))
    assert answer["makingAmount"] == "10.000000" and answer["takingAmount"] == "4.326750"    # 4.5 less the fee
    assert answer["feeUsdc"] == pytest.approx(10 * 0.07 * 0.45 * 0.55)
    assert answer["cost_estimated"] is False and executor._live_fill_price("SELL", answer) == pytest.approx(0.45)


def test_unmatched_is_read_back_by_its_hash(fast_poll, monkeypatch):
    """'unmatched': placed, but the delay failed, and the answer has no order id. The order is unresolved under
    its own hash (no second order); one the exchange never shows stays for a person. Its stake stays reserved (no
    record shows what it matched), and it no longer holds the stop headroom: the exchange does not know it."""
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append(event))
    answer = {"success": False, "errorMsg": "Unknown order failure", "code": "unmatched"}
    orders = _Orders()
    client = _Client([answer], {}, hashes=["0xlost"])
    executor = _executor(client, orders)
    result = _run_with_background(executor, _row())
    assert result.get("no_match") is None and result["unresolved"] is True and result["order_id_clob"] == "0xlost"
    assert orders.statuses == [("o1", "executing", None, None)] and orders.clob_ids == ["0xlost"]
    assert set(client.read_ids) == {"0xlost"} and orders.releases == []
    assert list(executor._live_stake.values()) == [5.0]
    assert executor._inflight_stake("s1") == 0.0
    assert "no_fill" not in events and "unresolved" in events


def test_unmatched_without_the_hash_fails_and_keeps_its_stake(monkeypatch):
    """No hash to read the order back: the row fails as before (never 'started' again: no second order), the stake
    stays, and the stale-ask line says no_fill once."""
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append(event))
    answer = {"success": False, "errorMsg": "Unknown order failure", "code": "unmatched"}
    orders = _Orders()
    executor = _executor(_Client([answer], hashes=[ValueError("no market record")]), orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result.get("no_match") is None and "unresolved" not in result and "rejected" not in result
    assert orders.statuses == [("o1", "failed", None, None)] and orders.releases == []
    assert list(executor._live_stake.values()) == [5.0] and events.count("no_fill") == 1


def test_a_fill_that_cannot_be_saved_keeps_its_stake(monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    executor = _executor(_Client([fill]), _Orders(saves=False))
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and list(executor._live_stake.values()) == [5.0]


def test_a_rejected_order_gives_its_stake_back(monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    rejected = RequestRejectedError(status=400, code=None, message="not enough balance / allowance")
    executor = _executor(_Client([rejected]), _Orders())
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and list(executor._live_stake.values()) == [0.0]


def test_a_gateway_error_keeps_its_stake(monkeypatch):
    """Behind a 5xx the exchange may have taken the order, so the reservation stays; a 4xx gives it back.
    Without the order hash the order cannot be read back, so the row fails as before."""
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    error = RequestRejectedError(status=504, code=None, message="Gateway Timeout")
    orders = _Orders()
    executor = _executor(_Client([error], hashes=[ValueError("no market record")]), orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and "rejected" not in result and "unresolved" not in result
    assert orders.statuses == [("o1", "failed", None, None)]
    assert list(executor._live_stake.values()) == [5.0]


def _timeout():
    """What the SDK raises when the post's answer does not come back in time."""
    error = TransportError("The read operation timed out")
    error.__cause__ = httpx.ReadTimeout("The read operation timed out")
    return error


MATCHED_4 = {"status": "MATCHED", "size_matched": "4", "price": "0.59", "associate_trades": ["t1"]}
TRADE_4 = {"id": "t1", "taker_order_id": "0xlost", "maker_orders": [
    {"matched_amount": "4", "price": "0.59", "asset_id": "T"}]}


@pytest.mark.parametrize("error", [_timeout(), RequestRejectedError(status=504, code=None, message="Gateway Timeout"),
                                   UnexpectedResponseError("Received non-JSON response")])
def test_a_post_with_no_answer_is_read_back_by_its_hash_and_its_fill_booked(fast_poll, error):
    """A timeout, a 5xx or an answer that cannot be read may hide an order the exchange took: the row is
    'executing' under the order's own hash (the CLOB's id, no second order) and the background check books the
    fill it reads there, as paper books it."""
    orders = _Orders()
    client = _Client([error], MATCHED_4, {"t1": TRADE_4}, hashes=["0xlost"])
    executor = _executor(client, orders)
    result = _run_with_background(executor, _row())
    assert result["unresolved"] is True and result["order_id_clob"] == "0xlost"
    assert [st for _, st, _, _ in orders.statuses] == ["executing", "filled"] and orders.clob_ids[0] == "0xlost"
    assert orders.statuses[1][2:] == ("4.000000", "2.427732")
    assert set(client.read_ids) == {"0xlost"} and orders.releases == []
    assert list(executor._live_stake.values()) == [pytest.approx(2.36)]


def test_a_lost_answer_whose_order_matched_nothing_gives_the_stake_back(fast_poll):
    orders = _Orders()
    client = _Client([_timeout()], {"status": "CANCELED", "size_matched": "0", "price": "0.59"}, hashes=["0xlost"])
    executor = _executor(client, orders)
    _run_with_background(executor, _row())
    assert [st for _, st, _, _ in orders.statuses] == ["executing", "cancelled"]
    assert list(executor._live_stake.values()) == [0.0]


def _refused_connect():
    error = TransportError("[Errno 111] Connection refused")
    error.__cause__ = httpx.ConnectError("[Errno 111] Connection refused")
    return error


@pytest.mark.parametrize("error", [RateLimitError("rate limited"), _refused_connect(),
                                   RequestRejectedError(status=400, code=None, message="invalid signature"),
                                   UserInputError("post-only orders are only supported for GTC and GTD")])
def test_a_post_the_exchange_surely_refused_fails_and_gives_the_stake_back(error):
    """A rate limit, a connection that never opened or a 4xx: the exchange has no order, so nothing is read back."""
    orders = _Orders()
    client = _Client([error])
    executor = _executor(client, orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["rejected"] is True and orders.statuses == [("o1", "failed", None, None)]
    assert client.read_ids == [] and list(executor._live_stake.values()) == [0.0]


def test_an_error_before_the_post_sends_nothing_and_gives_the_stake_back():
    """The order could not be made (signing, a market read): nothing was posted, so the stake goes back."""
    class NoOrder(_Client):
        def create_market_order(self, **kwargs):
            raise RequestRejectedError(status=503, code=None, message="market read failed")

    orders = _Orders()
    client = NoOrder([])
    executor = _executor(client, orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["not_sent"] is True and orders.statuses == [("o1", "failed", None, None)]
    assert client.read_ids == [] and list(executor._live_stake.values()) == [0.0]


def test_an_error_after_the_answer_keeps_the_stake_and_is_never_failed(monkeypatch):
    """The answer came with its order id: an error after it (here while pricing the fill) is not a lost answer.
    The order may have filled, so the row is never 'failed': it stays 'executing' with the CLOB id, the stake
    stays, and the background check reads the order by that id (not by a hash)."""
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    orders = _Orders()
    client = _Client([fill])
    executor = _executor(client, orders)

    async def broken(*args, **kwargs):
        raise RuntimeError("pricing failed")

    executor._price_matched_answer = broken
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and result["unresolved"] is True and result["order_id_clob"] == "0xo"
    assert not {"rejected", "not_sent"} & set(result)
    assert orders.statuses == [("o1", "executing", None, None)] and orders.clob_ids == ["0xo"]
    assert "failed" not in [status for _, status, _, _ in orders.statuses]
    assert list(executor._live_stake.values()) == [5.0]


def test_a_retried_order_is_read_back_by_the_hash_of_its_last_attempt(fast_poll):
    """Another bot keeps its retry: the first post matched nothing, the second has no answer. The read-back uses
    the second order's hash, never the first's."""
    class Api:
        def get_order_book(self, token_id):
            return {"bids": [{"price": "0.55", "size": "10"}], "asks": [{"price": "0.58", "size": "10"}]}

    orders = _Orders()
    client = _Client([_no_match_error(), _timeout()], {}, hashes=["0xfirst", "0xsecond"])
    executor = _executor(client, orders)
    executor.polymarket_api = Api()
    result = _run_with_background(executor, _row(updown_parameters={"slippage_cents": 0}),
                                  {"best_bid": 0.55, "best_ask": 0.58})
    assert len(client.creates) == 2 and result["order_id_clob"] == "0xsecond"
    assert set(client.read_ids) == {"0xsecond"}


def test_a_retry_that_fails_before_its_post_sends_nothing():
    """The first post matched nothing and the retry fails on its book read: no order is in flight, so nothing is
    read back and the stake goes back."""
    class Api:
        def get_order_book(self, token_id):
            raise RuntimeError("book read failed")

    orders = _Orders()
    client = _Client([_no_match_error()], {}, hashes=["0xfirst"])
    executor = _executor(client, orders)
    executor.polymarket_api = Api()
    row = _row(updown_parameters={"slippage_cents": 0, "daily_stake_cap": True})
    result = asyncio.run(executor.execute_future_order("o1", row, {"best_bid": 0.55, "best_ask": 0.58}))
    assert len(client.creates) == 1 and result["not_sent"] is True and client.read_ids == []
    assert list(executor._live_stake.values()) == [0.0]


def test_an_answer_whose_id_is_not_the_hash_stops_the_read_back(fast_poll):
    """The first answer shows the CLOB's id is not the local hash: a later lost answer is not read back under a
    wrong id; the row fails and keeps its stake, as before."""
    fill = {"success": True, "orderID": "0xclob", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    orders = _Orders()
    client = _Client([fill, _timeout()], {}, hashes=["0xlocal", "0xlocal2"])
    executor = _executor(client, orders)
    asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert executor._order_hash_trusted is False
    result = asyncio.run(executor.execute_future_order("o2", _row(id="o2"), {}))
    assert not {"unresolved", "rejected", "not_sent"} & set(result)
    assert orders.statuses[-1] == ("o2", "failed", None, None) and client.read_ids == []
    assert list(executor._live_stake.values()) == [pytest.approx(5.0 + 5.0)]      # o1's fill and o2 held


def test_the_ack_logs_the_order_hash_and_whether_it_is_the_clob_id(monkeypatch):
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    asyncio.run(_executor(_Client([fill]), _Orders()).execute_future_order("o1", _row(), {}))
    ack = next(fields for event, fields in events if event == "ack")
    assert ack["order_hash"] == "0xo" and ack["hash_match"] is True


def test_the_expiry_keeps_a_live_order_whose_result_is_not_known(monkeypatch):
    """An 'executing' row stays past its expiry for 10 minutes: a live row claimed before its post (no CLOB id
    until the answer is resolved) or one the background check still reads. A row that may have reached the
    exchange is never deleted: an open one with a CLOB id becomes 'expired', an 'executing' or 'failed' row of a
    bot that is not paper stays for the reconcile."""
    from _workers.services.monitoring import orderbook_monitor_service as oms
    queries = []
    monkeypatch.setattr(oms.database_service, "execute_query", lambda query, *a, **k: queries.append(query))
    oms.OrderBookMonitorService._expire_overdue_orders(None)
    expire, delete = (" ".join(q.split()) for q in queries)
    sent = " ".join(oms._MAY_BE_SENT_SQL.split())
    assert "(order_id IS NOT NULL AND order_id NOT LIKE 'paper-%')" in sent
    assert "(polymarket_order_id IS NOT NULL AND polymarket_order_id NOT LIKE 'paper-%')" in sent
    assert "status IN ('executing', 'failed') AND NOT EXISTS" in sent and "si.live_trading = FALSE" in sent
    assert expire.startswith("UPDATE future_orders SET status = 'expired'") and "DELETE" not in expire
    assert "status IN ('pending', 'loaded', 'started')" in expire and f"AND {sent}" in expire
    assert "expires_at < CURRENT_TIMESTAMP - INTERVAL '3 minutes'" in expire
    # No upper limit: a row found long after its end (the worker was down) is still marked, not deleted.
    assert "INTERVAL '4 minutes 30 seconds'" not in expire
    assert delete.startswith("DELETE FROM future_orders") and "status != 'filled'" in delete
    assert "AND NOT ( status = 'executing' AND updated_at > CURRENT_TIMESTAMP - INTERVAL '10 minutes' )" in delete
    assert delete.endswith(f"AND NOT {sent}")


def test_the_cap_holds_only_the_bots_that_ask_for_it(monkeypatch):
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 1.0)
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    executor = _executor(_Client([fill]), _Orders())
    result = asyncio.run(executor.execute_future_order("o1", _row(updown_parameters={"slippage_cents": 0}), {}))
    assert result["success"] and executor._live_stake == {}


def test_live_stake_since_counts_buys_only(monkeypatch):
    from _services import future_orders_service as fos
    seen = []

    class Db:
        def execute_query(self, query, params, fetch_one=False):
            seen.append(query)
            return {"spent": 7}

    monkeypatch.setattr(fos, "database_service", Db())
    assert fos.FutureOrdersService.live_stake_since(object(), "s1", "2026-10-24") == 7.0
    sql = " ".join(seen[0].split())
    assert "UPPER(COALESCE(fo.side, 'BUY')) = 'BUY'" in sql and "fo.order_id NOT LIKE 'paper-%%'" in sql
    assert "THEN fo.making_amount - COALESCE(fo.fee_usdc, 0)" in sql        # the notional: the fee is not stake
    # A live row in flight ('executing', result not known) keeps its reserved size after a restart.
    assert "ELSE fo.order_size_usdc END" in sql and "fo.status = 'executing'" in sql
    assert "si.live_trading = TRUE" in sql and "COALESCE(fo.triggered_at, fo.updated_at) >= %s" in sql


def test_daily_stake_cap_stops_the_order_that_would_pass_it(monkeypatch):
    """Applies to the stake-capped rows (the stale-ask taker); a SELL is never held."""
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 12.0)
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    client = _Client([dict(fill), _no_match_error(), dict(fill)])
    executor = _executor(client, _Orders(spent_today=2.0))     # 2 USDC already spent today (read once)

    async def run():
        results = []
        for oid in ("o1", "o2", "o3", "o4"):
            results.append(await executor.execute_future_order(oid, _row(id=oid), {}))
        return results

    r1, r2, r3, r4 = asyncio.run(run())
    assert r1["success"] and r2["no_match"]                  # 2 + 5 = 7; the no-match gives its 5 back
    assert r1["fee"] > 0 and r3["success"]                   # 7 + 5 = 12, at the cap (the fee is not stake)
    assert r4 == {"success": False, "error": "daily live stake cap reached", "stake_cap": True}
    assert len(client.creates) == 3                          # the fourth order was not sent
    sell = {"success": True, "orderID": "0xs", "status": "matched", "takingAmount": "5", "makingAmount": "8"}
    client.answers.append(sell)
    r5 = asyncio.run(executor.execute_future_order("o5", _row(id="o5", side="SELL", order_size_usdc=8.0), {}))
    assert r5["success"] and len(client.creates) == 4        # an exit is never held by the cap


def test_deactivated_live_bot_sends_nothing(monkeypatch):
    """The claim's own check refuses a stopped bot's row; the one mode read then names the reason."""
    from _services import future_orders_service as fos
    executor = OrderExecutionService()
    seen = []

    class Db:
        def execute_query(self, query, params, fetch_one=False, **kwargs):
            seen.append(kwargs.get("lane"))
            if "WITH bot AS" in query:          # claim_live_order_checked: nothing claimed
                return {"claimed": False, "bot_found": True, "live_trading": True, "is_active": 0,
                        "stop_loss": None, "strat_pnl": 0, "positions": []}
            return {"live_trading": True, "is_active": 0}

    monkeypatch.setattr(oes, "database_service", Db())
    monkeypatch.setattr(fos, "database_service", Db())
    with pytest.raises(ValueError, match="deactivated"):
        asyncio.run(executor._order_is_paper({"live_trading": True, "strat_id": "s1"}))
    result = asyncio.run(executor.execute_future_order("o1", _row(live_trading=True), {}))
    assert result["success"] is False and "deactivated" in result["error"]
    assert "live" in seen                       # the claim runs on the live lane


def test_paper_fill_caps_at_the_limit_after_the_claim():
    """The claimed DB row has no updown_parameters (lab bots): the in-memory slippage 0 must still cap."""
    executor = OrderExecutionService()
    booked = []

    class Orders:
        def claim_paper_order(self, order_id, require_unexpired=True):
            return {"id": order_id, "updown_parameters": None, "status": "executing"}

    async def handle_success(order_id, order, response, active_orders=None):
        booked.append(response)
        return {"success": True, "shares": float(response["takingAmount"])}

    async def top(token_id, side, price_data):
        return 0.55, 0.58, None

    async def depth(token_id, side):
        return [(0.58, 2.0), (0.59, 2.0), (0.60, 100.0)]

    executor.future_orders_service = Orders()
    executor._handle_successful_execution = handle_success
    executor._paper_top_of_book = top
    executor._paper_depth_levels = depth
    executor._paper_fee_info = lambda token_id, condition_id: (0.07, 1.0)
    order = {**_row(), "live_trading": False, "condition_id": "c"}
    result = asyncio.run(executor._execute_paper_order("o1", order, {"best_bid": 0.55, "best_ask": 0.58}, None))
    assert result["success"] and len(booked) == 1
    assert float(booked[0]["takingAmount"]) == pytest.approx(4.0)       # 0.58 and 0.59 only: 0.60 is above the limit


def _paper_executor(levels):
    executor = OrderExecutionService()
    booked = []

    class Orders:
        def claim_paper_order(self, order_id, require_unexpired=True):
            return {"id": order_id, "updown_parameters": None, "status": "executing"}

        def release_claimed_order(self, order_id):
            return True

    async def handle_success(order_id, order, response, active_orders=None):
        booked.append((order.get("strat_id"), float(response["takingAmount"])))
        return {"success": True}

    async def top(token_id, side, price_data):
        return 0.55, levels[0][0], None

    async def depth(token_id, side):
        return list(levels)

    executor.future_orders_service = Orders()
    executor._handle_successful_execution = handle_success
    executor._paper_top_of_book = top
    executor._paper_depth_levels = depth
    executor._paper_fee_info = lambda token_id, condition_id: (0.07, 1.0)
    return executor, booked


def test_paper_twins_with_own_depth_do_not_take_asks_from_one_another():
    executor, booked = _paper_executor([(0.58, 5.0), (0.59, 2.0)])

    async def run(params):
        for strat in ("a", "b"):
            order = {**_row(strat_id=strat, updown_parameters=dict(params)), "live_trading": False, "condition_id": "c"}
            await executor._execute_paper_order(f"o-{strat}", order, {"best_bid": 0.55, "best_ask": 0.58}, None)

    asyncio.run(run(STALE))
    assert booked == [("a", pytest.approx(7.0)), ("b", pytest.approx(7.0))]         # each sees the full book
    executor, booked = _paper_executor([(0.58, 5.0), (0.59, 2.0)])
    asyncio.run(run({"slippage_cents": 0}))
    assert [strat for strat, _ in booked] == ["a"]                                   # shared: b finds it taken


def test_a_paper_fill_spends_the_sized_stake_not_the_budget_of_the_claimed_row():
    """The claim reads the row from the DB (order_size_usdc = the budget); a stake_usdc the strategy sized wins."""
    executor, booked = _paper_executor([(0.58, 500.0)])

    class Orders:
        def claim_paper_order(self, order_id, require_unexpired=True):
            return {"id": order_id, "updown_parameters": None, "status": "executing", "order_size_usdc": 100.0}

    executor.future_orders_service = Orders()

    async def run(params):
        order = {**_row(updown_parameters=params), "live_trading": False, "condition_id": "c", "order_size_usdc": 2.9}
        await executor._execute_paper_order("o1", order, {"best_bid": 0.55, "best_ask": 0.58}, None)

    asyncio.run(run({**STALE, "stake_usdc": 2.9}))
    asyncio.run(run(dict(STALE)))
    assert [shares for _, shares in booked] == [pytest.approx(2.9 / 0.58), pytest.approx(100.0 / 0.58)]


def test_live_and_paper_twins_book_the_same_fill(fast_poll):
    """One ask of 0.58 under a 0.59 limit: paper walks it, live gets it as a delayed fill with one maker leg. Both
    book the same shares, USDC with the fee, fee, price and PnL."""
    executor, booked = OrderExecutionService(), []

    class Paper:
        def claim_paper_order(self, order_id, require_unexpired=True):
            return {"id": order_id, "updown_parameters": None, "status": "executing"}

    async def handle_success(order_id, order, response, active_orders=None):
        booked.append(response)
        return {"success": True}

    async def top(token_id, side, price_data):
        return 0.55, 0.58, None

    async def depth(token_id, side):
        return [(0.58, 100.0)]

    executor.future_orders_service = Paper()
    executor._handle_successful_execution = handle_success
    executor._paper_top_of_book, executor._paper_depth_levels = top, depth
    executor._fee_info_cache["T"] = (0.07, 1.0)
    order = {**_row(), "live_trading": False, "condition_id": "c"}
    asyncio.run(executor._execute_paper_order("o1", order, {"best_bid": 0.55, "best_ask": 0.58}, None))

    shares = f"{5 / 0.58:.6f}"
    record = {"status": "MATCHED", "size_matched": shares, "price": "0.59", "associate_trades": ["t1"]}
    trade = {"id": "t1", "taker_order_id": "0xo",
             "maker_orders": [{"matched_amount": shares, "price": "0.58", "asset_id": "T"}]}
    live = _executor(_Client([dict(DELAYED)], record, {"t1": trade}, fee=(0.0, 0.0)), _Orders())
    live._fee_info_cache["T"] = (0.07, 1.0)          # the twins read the same market record
    live._handle_successful_execution = handle_success
    asyncio.run(live.execute_future_order("o1", _row(condition_id="c"), {}))

    paper, real = booked
    for key in ("takingAmount", "makingAmount", "fillPrice", "feeUsdc", "rebateUsdc", "liquidity"):
        assert real[key] == pytest.approx(paper[key], abs=1e-6), key
    assert paper["feeUsdc"] == pytest.approx(5 * 0.07 * 0.42)
    pnl = [float(r["takingAmount"]) * 1.0 - float(r["makingAmount"]) for r in booked]
    assert pnl[0] == pytest.approx(pnl[1], abs=1e-6)


@pytest.mark.parametrize("making", ["4.915254", "5.062254"])
def test_a_matched_answer_never_adds_the_fee_twice(making):
    """Whether the answer's USDC holds the fee or not, the fill is booked from its trade legs: notional + one fee."""
    answer = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8.474576",
              "makingAmount": making, "tradeIDs": ["t1"], "transactionsHashes": []}
    trade = {"id": "t1", "taker_order_id": "0xo",
             "maker_orders": [{"matched_amount": "8.474576", "price": "0.58", "asset_id": "T"}]}
    orders = _Orders()
    result = asyncio.run(_executor(_Client([answer], trades={"t1": trade}), orders).execute_future_order(
        "o1", _row(), {}))
    fee = 8.474576 * 0.07 * 0.58 * 0.42
    assert result["spent"] == pytest.approx(8.474576 * 0.58 + fee, abs=1e-6)
    assert orders.fees[0]["fee_usdc"] == pytest.approx(fee) and orders.fees[0]["triggered_price"] == 0.58


def test_fee_terms_are_the_paper_twins_else_the_market_record(fast_poll):
    """The paper terms win when loaded (the same /clob-markets record). Else the SDK's record: a market with no
    fee there books no fee (paper's 0.07 fallback is only for its own unknown terms)."""
    record = {"status": "MATCHED", "size_matched": "4", "price": "0.59", "associate_trades": ["t1"]}
    trade = {"id": "t1", "taker_order_id": "0xo",
             "maker_orders": [{"matched_amount": "4", "price": "0.50", "asset_id": "T"}]}
    for cached, expected in (((0.05, 1.0), 4 * 0.05 * 0.25), (None, 0.0)):
        orders = _Orders()
        executor = _executor(_Client([dict(DELAYED)], record, {"t1": trade}, fee=(0.0, 0.0)), orders)
        if cached:
            executor._fee_info_cache["T"] = cached
        result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
        assert result["fee"] == pytest.approx(expected) and result["spent"] == pytest.approx(2.0 + expected)


def test_a_cold_fee_cache_is_loaded_the_paper_way(fast_poll):
    """Before the SDK record, the paper loader reads the market (a record with no exponent counts 1, as paper);
    and an SDK record with no exponent (the SDK reads 0) also counts 1, so the twins book the same fee."""
    record = {"status": "MATCHED", "size_matched": "4", "price": "0.59", "associate_trades": ["t1"]}
    trade = {"id": "t1", "taker_order_id": "0xo",
             "maker_orders": [{"matched_amount": "4", "price": "0.50", "asset_id": "T"}]}
    loads = []

    async def load(condition_id, executor):
        loads.append(condition_id)
        executor._fee_info_cache["T"] = (0.07, 1.0)

    for paper_loads, expected in ((True, 4 * 0.07 * 0.25), (False, 4 * 0.07 * 0.25)):
        executor = _executor(_Client([dict(DELAYED)], record, {"t1": trade}, fee=(0.07, 0.0)), _Orders())
        executor._load_fee_info = (lambda cid, ex=executor: load(cid, ex)) if paper_loads else (
            lambda cid: asyncio.sleep(0))
        result = asyncio.run(executor.execute_future_order("o1", _row(condition_id="c"), {}))
        assert result["fee"] == pytest.approx(expected)              # never (p(1 - p)) ** 0: 4x the fee
    assert loads == ["c"]


def test_a_stale_ask_line_says_not_sent_for_a_row_that_was_not_claimed():
    from _workers.services.strategies.lab import stale_ask
    record = stale_ask.DelayRecord.__new__(stale_ask.DelayRecord)
    record.record_outcome(1.0, {"success": False, "not_sent": True, "error": "no longer eligible"})
    assert record.outcome == "not_sent"


def test_a_row_that_cannot_be_claimed_is_not_sent(monkeypatch):
    """Another send has the row, or the bot left live trading after its mode was read: no post, stake back
    (also with no price data, where an unknown result would keep the stake)."""
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    client, orders = _Client([{"success": True}]), _Orders(claimable=False)
    executor = _executor(client, orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), None))
    assert result["not_sent"] is True and client.creates == [] and orders.statuses == []
    assert list(executor._live_stake.values()) == [0.0]


def test_the_claim_comes_before_any_write_and_a_missing_client_cancels_only_its_own_row(monkeypatch):
    """No client: the row was claimed first, so the 'cancelled' write is on a row this send owns; an unclaimable
    row is never written at all."""
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    for claimable, statuses in ((True, [("o1", "cancelled", None, None)]), (False, [])):
        orders = _Orders(claimable=claimable)
        executor = _executor(None, orders)
        result = asyncio.run(executor.execute_future_order("o1", _row(), None))
        assert result["not_sent"] is True and orders.claims == ["o1"] and orders.statuses == statuses
        assert list(executor._live_stake.values()) == [0.0]


def test_a_release_that_fails_still_gives_the_stake_back(monkeypatch):
    """The FAK matched nothing; the row stays 'executing' (never sent again) and the stake is free."""
    monkeypatch.setattr(OrderExecutionService, "LIVE_DAILY_STAKE_CAP_USDC", 100.0)
    orders = _Orders()

    def release(order_id):
        raise RuntimeError("db down")

    orders.release_claimed_order = release
    for answer in (_no_match_error(), {"success": False, "code": "fak_not_filled", "errorMsg": "no orders found"}):
        executor = _executor(_Client([answer]), orders)
        result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
        assert result["no_match"] is True and list(executor._live_stake.values()) == [0.0]
    assert orders.statuses == []


def test_the_live_claim_takes_only_an_open_row_of_a_live_bot(monkeypatch):
    from _services import future_orders_service as fos
    seen = []

    class Db:
        def execute_query(self, query, params, fetch_one=False):
            seen.append((" ".join(query.split()), params))
            return {"id": params[0]}

    monkeypatch.setattr(fos, "database_service", Db())
    service = fos.FutureOrdersService.__new__(fos.FutureOrdersService)
    assert service.claim_live_order("o1") is True and service.release_claimed_order("o1") is True
    claim, release = seen[0][0], seen[1][0]
    assert "SET status = 'executing'" in claim and "fo.status = 'started'" in claim and "fo.is_active = 1" in claim
    assert "si.live_trading IS NOT TRUE OR COALESCE(si.is_active, 0) <> 1" in claim
    assert "SET status = 'started'" in release and "status = 'executing'" in release


def test_live_buy_fills_settle_from_the_market_result(monkeypatch):
    """Gamma's result settles paper fills and live BUY fills the same way; the redemption prices stay live only."""
    from _services import future_orders_service as fos
    seen = []

    class Db:
        def execute_query(self, query, params=None, fetch_one=False, fetch_all=False):
            seen.append(" ".join(query.split()))
            return [{"market_slug": "btc-updown-5m-x"}] if fetch_all else None

    class Api:
        def get_market_by_slug(self, slug):
            return {"closed": True, "clobTokenIds": '["T", "N"]', "outcomePrices": '["1", "0"]'}

    monkeypatch.setattr(fos, "database_service", Db())
    service = fos.FutureOrdersService.__new__(fos.FutureOrdersService)
    service.polymarket_api = Api()
    assert service.settle_resolved_orders() == 2
    select, update = seen
    held = ("fo.order_id IS NOT NULL AND UPPER(COALESCE(fo.side, 'BUY')) = 'BUY' AND NOT EXISTS ( SELECT 1 FROM "
            "future_orders AS s WHERE s.user_id = fo.user_id AND s.token_id = fo.token_id AND s.status = 'filled' "
            "AND UPPER(COALESCE(s.side, 'BUY')) = 'SELL' AND s.order_id NOT LIKE 'paper-%%' )")
    assert f"(order_id LIKE 'paper-%%' OR ( {held}))" in select           # a live BUY sold live is not held
    assert f"AND fo.expires_at < CURRENT_TIMESTAMP AND (fo.order_id LIKE 'paper-%%' OR ( {held}))" in update
    assert "fo.pnl IS NULL" in update and "pnl = (fo.taking_amount * price_map.price) - fo.making_amount" in update
    seen.clear()
    service.update_pnl_for_token_prices([("T", 1)])
    assert "AND (fo.order_id IS NULL OR fo.order_id NOT LIKE 'paper-%%')" in seen[0]
    seen.clear()        # a mid price or two prices for one token skip that token only
    assert service.update_pnl_for_token_prices([("X", 0.5), ("T", 1), ("C", 1), ("C", 0), ("C", 1)]) is True
    assert len(seen) == 1 and seen[0].count("(%s, %s)") == 1
    seen.clear()
    assert service.update_pnl_for_token_prices([("X", "0.5")]) is False and seen == []


def test_the_replay_chart_plots_live_and_paper_fills_at_their_fee_free_price():
    from _services.trader_service import TraderService
    service = TraderService.__new__(TraderService)
    service._replay_side = lambda outcome, token_id, market: "Up"
    rows = [{"id": i, "status": "filled", "order_id": oid, "side": "BUY", "taking_amount": "8.620690",
             "making_amount": "5.147000", "triggered_price": "0.58", "token_id": "T",
             "triggered_at": datetime(2026, 10, 24, tzinfo=timezone.utc)}
            for i, oid in ((1, "paper-o1"), (2, "0xlive"))]
    assert [t["price"] for t in service._fills_to_replay_trades(rows, {})] == [0.58, 0.58]


def test_live_fill_price_is_the_fee_free_price():
    executor = OrderExecutionService()
    assert executor._live_fill_price("BUY", {"makingAmount": "5.147", "takingAmount": "8.62069",
                                             "fillPrice": 0.58}) == 0.58
    assert executor._live_fill_price("BUY", {"makingAmount": "5", "takingAmount": "10"}) == 0.5


def test_the_live_send_runs_on_its_own_threads():
    """The claim and the sign-and-post never queue behind the shared pool (paper claims, book reads)."""
    import threading

    threads = []

    class Orders(_Orders):
        def claim_live_order(self, order_id):
            threads.append(threading.current_thread().name)
            return super().claim_live_order(order_id)

    class Client(_Client):
        def post_order(self, signed):
            threads.append(threading.current_thread().name)
            return super().post_order(signed)

    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    result = asyncio.run(_executor(Client([fill]), Orders()).execute_future_order("o1", _row(), {}))
    assert result["success"] and len(threads) == 2
    assert all(name.startswith("live-order") for name in threads)


def test_the_paper_claim_runs_on_its_own_threads():
    """The paper fill reads its book right after the claim: the claim must not queue on the shared pool."""
    import threading

    names = []

    class Orders(_Orders):
        def claim_paper_order(self, order_id):
            names.append(threading.current_thread().name)
            return None

    orders = Orders()
    orders.paper = True
    executor = _executor(_Client([]), orders)

    async def paper(order):
        return True

    executor._order_is_paper = paper
    asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert names and names[0].startswith("paper-order")


@pytest.mark.parametrize("paper", [True, False])
def test_the_claim_marks_where_it_waits(paper, monkeypatch):
    """Thread start and database end marks around the claim, in order, before the loop resumes. A live row's
    mode is known when its claim is back (the claim reads it); paper reads the mode before its claim."""
    class Orders(_Orders):
        def claim_paper_order(self, order_id):
            return None

        def claim_live_order(self, order_id):
            return False

    orders = Orders()
    orders.paper = paper
    executor = _executor(_Client([]), orders)

    async def mode(order):
        return paper

    executor._order_is_paper = mode
    price_data = {}
    asyncio.run(executor.execute_future_order("o1", _row(live_trading=False if paper else None), price_data))
    t = price_data["_timing"]
    assert t["claim_thread_started_at"] <= t["claim_db_done_at"] <= t["execution_claimed_at"]
    if paper:
        assert t["execution_mode_ready_at"] <= t["claim_thread_started_at"]
    else:
        assert t["claim_db_done_at"] <= t["execution_mode_ready_at"]


def test_orders_from_one_price_update_keep_their_own_marks():
    """Two orders triggered by one update hold shallow copies of it: each order's marks stay its own."""
    class Orders(_Orders):
        def claim_paper_order(self, order_id):
            return None

    executor = _executor(_Client([]), Orders())

    async def mode(order):
        return True

    executor._order_is_paper = mode
    update = {"_timing": {"ws_message_parsed_at": 1.0}}
    first, second = dict(update), dict(update)
    asyncio.run(executor.execute_future_order("o1", _row(), first))
    asyncio.run(executor.execute_future_order("o2", _row(), second))
    assert first["_timing"] is not second["_timing"]
    assert first["_timing"]["claim_db_done_at"] < second["_timing"]["claim_thread_started_at"]
    assert update["_timing"] == {"ws_message_parsed_at": 1.0}


def test_a_killed_fak_is_logged_with_its_hash_and_the_exchange_hold(monkeypatch):
    """The exchange answers a kill with no order id, so the log carries the order's own hash and the post time
    (the hold the exchange put on the order), for the check against the exchange's book feed."""
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))
    client = _Client([_no_match_error()])
    result = asyncio.run(_executor(client, _Orders()).execute_future_order(
        "o1", _row(), {"best_bid": 0.55, "best_ask": 0.58}))
    assert result["no_match"] is True
    acks = [f for e, f in events if e == "ack"]
    assert len(acks) == 1 and acks[0]["status"] == "killed" and acks[0]["success"] is False
    assert acks[0]["order_hash"] == "0xo" and acks[0]["http_status"] == 400 and acks[0]["post_ms"] >= 0
    assert "no orders found to match" in acks[0]["error"]
    sends = [f for e, f in events if e == "send"]
    assert sends[0]["strat_id"] == "s1" and acks[0]["strat_id"] == "s1"
    assert acks[0]["send_seq"] == sends[0]["send_seq"] and acks[0]["create_ms"] >= 0
    assert acks[0]["post_recv_us"] >= acks[0]["post_send_us"] > 1.7e15        # wall clock in µs
    ends = [f for e, f in events if e == "no_fill"]
    assert len(ends) == 1 and ends[0]["reason"] == "killed" and ends[0]["send_seq"] == sends[0]["send_seq"]
    assert ends[0]["http_status"] == 400 and ends[0]["order_hash"] == "0xo"
    assert ends[0]["cap_price"] == sends[0]["cap_price"] and "ask_over_cap_c" in ends[0]


def test_a_kill_logs_how_far_the_ask_moved_past_the_cap(monkeypatch):
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))
    executor = _executor(_Client([_no_match_error()]), _Orders())

    class Top:
        def top(self, token_id):
            return 0.60, 0.63

    executor._order_books = Top()
    asyncio.run(executor.execute_future_order("o1", _row(), {"best_bid": 0.55, "best_ask": 0.58}))
    end = [f for e, f in events if e == "no_fill"][0]
    assert end["book_ask"] == 0.63 and end["ask_over_cap_c"] == pytest.approx((0.63 - end["cap_price"]) * 100)


def test_every_live_send_has_its_own_number_and_a_failure_is_logged(monkeypatch):
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **fields: events.append((event, fields)))
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    executor = _executor(_Client([dict(fill), RuntimeError("boom after the answer")]), _Orders())
    asyncio.run(executor.execute_future_order("o1", _row(), {}))
    asyncio.run(executor.execute_future_order("o1", _row(), {}))
    seqs = [f["send_seq"] for e, f in events if e == "send"]
    assert len(seqs) == 2 and seqs[0] != seqs[1]
    assert [f["send_seq"] for e, f in events if e == "fill"] == [seqs[0]]       # the fill pairs with its send
    errors = [f for e, f in events if e == "error"]
    assert len(errors) == 1 and errors[0]["error_type"] == "RuntimeError" and errors[0]["send_seq"] == seqs[1]


class _Books:
    """bids: token -> best bid (one deep level) or a list of (price, size) levels, best first."""
    def __init__(self, bids):
        self.bids = bids

    def levels(self, token_id, side):
        assert side == "SELL"
        bid = self.bids.get(token_id)
        if bid is None:
            return None
        return bid if isinstance(bid, list) else [(bid, 1e9)]


def _stop_view(stop_loss, settled, positions, is_active=True):
    return {"stop_loss": stop_loss, "strat_pnl": settled, "positions": positions, "is_active": is_active}


def test_the_stop_loss_counts_open_positions_at_the_bid_and_stops_the_bot_at_once(monkeypatch):
    """Settled -30 and two open buys of 10 shares for 5 USDC, bid 0.10: open -8, total -38. Stop 40: trades;
    stop 35: the bot stops before the post, its made rows are cancelled, the stop is logged."""
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **row: events.append((event, mode, row)))
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    positions = [{"token_id": "A", "shares": 10.0, "cost": 5.0}, {"token_id": "B", "shares": 10.0, "cost": 5.0}]
    orders = _Orders()
    client = _Client([dict(fill)])
    executor = _executor(client, orders)
    executor._order_books = _Books({"A": 0.10, "B": 0.10})

    orders.stop_view = _stop_view(40.0, -30.0, positions)
    assert asyncio.run(executor.execute_future_order("o1", _row(), {}))["success"]
    assert len(client.creates) == 1 and not getattr(orders, "stopped", [])

    orders.stop_view = _stop_view(35.0, -30.0, positions)
    result = asyncio.run(executor.execute_future_order("o2", _row(id="o2"), {}))
    assert result["success"] is False and result["stop_loss"] and result["error"] == "stop loss reached"
    assert result["total_pnl"] == -38.0 and result["settled_pnl"] == -30.0 and result["open_pnl"] == -8.0
    assert result["cancelled_rows"] == 2 and result["unmarked_positions"] == 0
    assert orders.stopped == ["s1"] and len(client.posts) == 1            # nothing more was sent
    assert orders.releases == ["o2"]                    # the claimed row is given back, the signed order dropped
    stop = [row for event, mode, row in events if event == "stop_loss"]
    assert len(stop) == 1 and stop[0]["total_pnl"] == -38.0 and stop[0]["stop_loss"] == 35.0


def test_an_open_position_without_a_book_counts_at_its_cost():
    """No book for the token (the market is over but not settled, or a cold stream): unknown is not lost."""
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    orders = _Orders()
    orders.stop_view = _stop_view(50.0, -48.0, [{"token_id": "A", "shares": 10.0, "cost": 5.0}])
    executor = _executor(_Client([dict(fill)]), orders)
    executor._order_books = _Books({})
    assert asyncio.run(executor.execute_future_order("o1", _row(), {}))["success"]     # total -48 > -50
    orders.stop_view = _stop_view(50.0, -50.0, [{"token_id": "A", "shares": 10.0, "cost": 5.0}])
    result = asyncio.run(executor.execute_future_order("o2", _row(id="o2"), {}))
    assert result["stop_loss"] and result["unmarked_positions"] == 1 and result["open_pnl"] == 0.0


def test_a_bot_without_a_stop_loss_is_never_stopped_and_a_paper_bot_stops_too(monkeypatch):
    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    orders = _Orders()
    orders.stop_view = _stop_view(None, -500.0, [])
    executor = _executor(_Client([dict(fill)]), orders)
    assert asyncio.run(executor.execute_future_order("o1", _row(), {}))["success"]

    paper_calls = []

    async def paper(order_id, order, price_data, active_orders):
        paper_calls.append(order_id)
        return {"success": True}

    async def is_paper(order):
        return True

    executor._order_is_paper = is_paper
    executor._execute_paper_order = paper
    orders.stop_view = _stop_view(50.0, -50.0, [])
    result = asyncio.run(executor.execute_future_order("o2", _row(id="o2"), {}))
    assert result["stop_loss"] and paper_calls == [] and orders.stopped == ["s1"]


def test_a_stopped_bot_whose_rows_the_monitor_still_holds_is_refused_without_a_second_stop(monkeypatch):
    events = []
    monkeypatch.setattr(oes.order_event_log, "emit", lambda event, mode, **row: events.append(event))
    orders = _Orders()
    orders.stop_view = _stop_view(50.0, -60.0, [], is_active=False)
    executor = _executor(_Client([]), orders)
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result == {"success": False, "not_sent": True, "error": "Strategy s1 is deactivated: order not sent"}
    assert not getattr(orders, "stopped", []) and "stop_loss" not in events


def test_a_position_is_walked_down_the_bids_not_priced_by_a_dust_bid():
    """10 shares, cost 5: a 1-share bid at 0.99 over 100 shares at 0.30 values them at 0.99 + 9 x 0.30 = 3.69,
    not 9.90; shares past the book take the last bid reached."""
    executor = OrderExecutionService()
    executor._order_books = _Books({"A": [(0.99, 1.0), (0.30, 100.0)], "B": [(0.40, 4.0)]})
    assert executor._mark_position({"token_id": "A", "shares": 10.0, "cost": 5.0}) == (pytest.approx(3.69), True)
    assert executor._mark_position({"token_id": "B", "shares": 10.0, "cost": 5.0}) == (pytest.approx(4.0), True)
    assert executor._mark_position({"token_id": "C", "shares": 10.0, "cost": 5.0}) == (5.0, False)


def test_a_failed_stop_loss_check_sends_nothing():
    """With money at stake an order whose guard cannot run does not go out: the claim statement fails (no claim),
    or the check on its data fails (the claim is given back)."""
    class Broken(_Orders):
        def stop_loss_view(self, strat_id):
            raise RuntimeError("db down")

    fill = {"success": True, "orderID": "0xo", "status": "matched", "takingAmount": "8", "makingAmount": "5"}
    client = _Client([dict(fill)])
    result = asyncio.run(_executor(client, Broken()).execute_future_order("o1", _row(), {}))
    assert result["success"] is False and result["not_sent"] and client.posts == []

    orders = _Orders()
    orders.stop_view = _stop_view(50.0, -46.0, [{"token_id": "A", "shares": 10.0, "cost": 5.0}])   # near: marked
    executor = _executor(client, orders)

    def broken_mark(position):
        raise RuntimeError("book read failed")

    executor._mark_position = broken_mark
    result = asyncio.run(executor.execute_future_order("o1", _row(), {}))
    assert result["success"] is False and result["not_sent"] and "stop loss check failed" in result["error"]
    assert client.posts == [] and orders.releases == ["o1"]


def test_a_resting_order_is_held_by_the_stop_too(monkeypatch):
    orders = _Orders()
    orders.stop_view = _stop_view(50.0, -50.0, [])
    executor = _executor(_Client([]), orders)
    placed = []
    executor._paper_resting = type("R", (), {"place": lambda self, *a: placed.append(a)})()

    async def is_paper(order):
        return True

    executor._order_is_paper = is_paper
    assert asyncio.run(executor.place_resting_order(_row(), 0.40, 10.0)) is None
    assert placed == [] and orders.stopped == ["s1"]


def test_stop_loss_view_and_stop_strategy_read_and_write_the_bot_rows(monkeypatch):
    from _services import future_orders_service as fos

    class Db:
        def __init__(self):
            self.queries = []

        def execute_query(self, query, params=None, fetch_one=False, fetch_all=False):
            self.queries.append((" ".join(query.split()), params))
            if "RETURNING id" in query or "WITH stopped AS" in query:
                return [{"id": "r1"}, {"id": "r2"}]
            if "FROM strategy_instance" in query:
                return {"stop_loss": 50, "strat_pnl": None, "is_active": 1}
            if "FROM future_orders" in query:
                return [{"token_id": "A", "taking_amount": 12.82, "making_amount": 5.0}]
            return None

    db = Db()
    monkeypatch.setattr(fos, "database_service", db)
    view = fos.FutureOrdersService().stop_loss_view("s1")
    assert view == {"stop_loss": 50.0, "strat_pnl": 0.0, "is_active": True,
                    "positions": [{"token_id": "A", "shares": 12.82, "cost": 5.0, "ends_at": None}]}
    open_rows = db.queries[1][0]
    assert "pnl IS NULL" in open_rows and "status = 'filled'" in open_rows and "= 'BUY'" in open_rows
    assert "NOT EXISTS" in open_rows               # a BUY already exited by a live SELL is not open
    from _services import bot_twins
    monkeypatch.setattr(bot_twins, "pair_ids", lambda strat_id, user_id=None, create=True: [strat_id])
    assert fos.FutureOrdersService().stop_strategy("s1") == ["r1", "r2"]
    stop = db.queries[2][0]
    assert "UPDATE strategy_instance SET is_active = 0 WHERE strat_instance_id IN (%s)" in stop
    assert "status IN ('pending', 'loaded', 'started')" in stop and db.queries[2][1] == ("s1", "s1", "s1")
    assert "bot_twin_events" not in stop           # a bot with no twin logs no paired action
    db.queries.clear()
    monkeypatch.setattr(db, "execute_query", lambda q, p=None, **k: (db.queries.append(q),
                                                                     {"stop_loss": None, "strat_pnl": -3,
                                                                      "is_active": 1})[1])
    assert fos.FutureOrdersService().stop_loss_view("s1")["positions"] == [] and len(db.queries) == 1
