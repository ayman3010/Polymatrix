"""subcentfav (Nov 13, strategy-lab/mechanism_subcent_favourite.md): a bid 0.1c over a 99c+ favourite in the last minute."""
import asyncio

from _workers.services.execution.order_execution_service import OrderExecutionService
from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab_strategy import EXACT_PRICE_RULES, LIVE_MAKER_RULES

S, E = 10_000, 10_300


def _view(now, up_bid, up_ask, state=None, filled=None):
    return rules.View(signals=None, coin="btc", start=S, end=E, now=now, up_bid=up_bid, up_ask=up_ask,
                      state={} if state is None else state,
                      filled={"U": 0.0, "D": 0.0} if filled is None else filled)


def test_bids_one_tenth_cent_over_an_up_favourite_at_the_first_decision_time():
    st = {}
    assert rules._subcentfav(_view(E - 60, 0.99, 0.995, st)) == {"U": (0.991, 5.04)}
    # The bid is held: the touch moving (our own bid at 0.991 is now the best bid) changes nothing.
    assert rules._subcentfav(_view(E - 30, 0.991, 0.995, st)) == {"U": (0.991, 5.04)}
    assert rules._subcentfav(_view(E - 10, 0.995, 0.997, st)) == {"U": (0.991, 5.04)}


def test_bids_on_the_down_favourite_from_the_up_ask():
    assert rules._subcentfav(_view(E - 60, 0.004, 0.009, {})) == {"D": (0.992, 5.04)}


def test_no_bid_before_the_last_minute_or_under_99c():
    assert rules._subcentfav(_view(E - 61, 0.99, 0.995, {})) == {}
    assert rules._subcentfav(_view(E - 60, 0.98, 0.99, {})) == {}
    assert rules._subcentfav(_view(E - 60, 0.50, 0.51, {})) == {}


def test_a_failed_decision_waits_for_the_next_decision_time():
    st = {}
    assert rules._subcentfav(_view(E - 60, 0.98, 0.99, st)) == {}
    assert rules._subcentfav(_view(E - 45, 0.99, 0.995, st)) == {}        # between decision times: no bid
    assert rules._subcentfav(_view(E - 30, 0.99, 0.995, st)) == {"U": (0.991, 5.04)}


def test_a_late_first_turn_decides_once_for_the_missed_times():
    st = {}
    assert rules._subcentfav(_view(E - 25, 0.98, 0.99, st)) == {}         # covers 60 and 30
    assert rules._subcentfav(_view(E - 20, 0.99, 0.995, st)) == {}
    assert rules._subcentfav(_view(E - 10, 0.99, 0.995, st)) == {"U": (0.991, 5.04)}


def test_no_bid_at_the_ask_or_over_99_8c():
    assert rules._subcentfav(_view(E - 60, 0.99, 0.991, {})) == {}        # post-only: would cross
    assert rules._subcentfav(_view(E - 60, 0.998, 0.999, {})) == {}       # 99.9c is over the cap


def test_a_filled_bid_quotes_no_more():
    st = {}
    rules._subcentfav(_view(E - 60, 0.99, 0.995, st))
    assert rules._subcentfav(_view(E - 30, 0.99, 0.995, st, filled={"U": 5.04, "D": 0.0})) == {"U": (0.991, 0.0)}


def test_the_rule_is_registered_live_with_exact_prices():
    maker = rules.MAKER_RULES["subcentfav"]
    assert maker.begin(S, E) == E - 60 and maker.stop(S, E) == E - 1
    # The rows outlive the end by more than the live close wait, so a late cancel confirmation still books the fill.
    from _workers.services.strategies.lab_strategy import LabStrategy
    assert maker.after_close_s > (E - 1 - E) + LabStrategy.LIVE_CLOSE_WAIT_S
    assert LabStrategy._after_close_s("btc_lab_subcentfav_5m") == maker.after_close_s
    assert "subcentfav" in LIVE_MAKER_RULES and "subcentfav" in EXACT_PRICE_RULES
    assert rules.resolve("subcentfav")[2] is maker


class _Client:
    def __init__(self):
        self.prices = []

    def place_post_only_buy(self, *, asset_id, price, size, expiration):
        self.prices.append(price)
        return {"success": True, "orderID": "0xkey"}


def _place(price, tick_size, exact):
    executor = OrderExecutionService()
    client = _Client()

    async def not_paper(order):
        return False

    async def authenticated(user_id):
        return client

    async def tick(token_id, client, force_refresh=False):
        return tick_size

    executor._order_is_paper = not_paper
    executor._get_authenticated_client = authenticated
    executor._get_tick_size = tick
    executor._log_order_event = lambda *args, **kwargs: None
    order = {"id": "o1", "user_id": "u", "token_id": "T", "expires_at": None}
    if exact:
        key = asyncio.run(executor.place_resting_order(order, price, 5.04, exact_price=True))
    else:
        key = asyncio.run(executor.place_resting_order(order, price, 5.04))
    return key, client.prices


def test_exact_price_refuses_a_sub_cent_bid_when_the_tick_is_one_cent():
    assert _place(0.991, 0.01, exact=True) == (None, [])
    assert _place(0.991, 0.01, exact=False) == ("0xkey", [0.99])          # the old path rounds down
    assert _place(0.991, 0.001, exact=True) == ("0xkey", [0.991])
