"""Bots page trades and misses: with retry_at_fair, a first order that bought nothing stays a miss when its retry
fills, and the fill rate counts first orders only."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

from _api.bot_trades_api import build  # noqa: E402


def decision(attempt, reason, outcome, ms):
    return {"row_id": "r1", "decided_at": None, "side": "U", "market_slug": "btc-updown-5m-1", "mode": "live",
            "status": "sent", "outcome": outcome, "reason": reason, "fair": 0.6, "limit_price": 0.57 if attempt == 1 else 0.6,
            "ask": 0.55, "seconds_left": 100.0, "l_ms": 110.0, "hold_ms": None, "ask_age_ms": 1500.0,
            "book_events": 300, "stake_usdc": 5.0, "fill_shares": None, "fill_spent": None, "sim_shares": 0,
            "sim_avg_price": None, "post_ms": ms, "outcome_ms": ms + 300, "fill_ms": None, "attempt": attempt,
            "execution": None}


def test_the_first_miss_stays_and_the_retry_is_its_own_trade():
    fill = {"id": "r1", "making_amount": 5.0, "taking_amount": 8.4, "triggered_price": 0.595, "triggered_at": None,
            "created_at": None, "market_slug": "btc-updown-5m-1", "outcome": "up", "order_id": "0xabc", "pnl": 3.4,
            "liquidity": "taker", "net_fees": None, "fees_known": False}
    decisions = [decision(2, None, "filled", 2000.0), decision(1, "no_match", "no_match", 1000.0)]
    counts = [{"reason": "no_match", "attempt": 1, "n": 1}, {"reason": None, "attempt": 2, "n": 1}]
    out = build([fill], [], decisions, counts, True, "all", None)
    s = out["summary"]
    assert (s["sent"], s["sent_filled"], s["fill_rate"]) == (1, 0, 0.0)
    assert (s["retries"], s["retries_filled"], s["misses"]) == (1, 1, 1)
    kinds = sorted((e["kind"], e.get("attempt"), e["reason"]) for e in out["events"])
    assert kinds == [("miss", 1, "no_match"), ("trade", 2, None)]
