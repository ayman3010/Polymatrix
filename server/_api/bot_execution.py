"""Execution measures for sent bot orders; unknown benchmarks stay unknown."""

import json
import math


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def execution(event, decision=None, fill=None):
    raw = (decision or {}).get("execution") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    out = {key: raw.get(key) for key in (
        "decision_mid", "decision_at", "decision_target_at", "decision_horizon_mid", "decision_horizon_at",
        "decision_horizon_target_at", "benchmark_shares", "quantity_basis", "fill_mid", "fill_at",
        "fill_time_source", "post_fill_mid", "post_fill_at", "post_fill_target_at",
        "decision_source", "decision_horizon_source", "fill_quote_source", "post_fill_source",
        "decision_quote_age_ms", "decision_horizon_quote_age_ms", "post_fill_quote_age_ms",
    )}
    for key in ("decision_mid", "decision_horizon_mid", "benchmark_shares", "fill_mid", "post_fill_mid"):
        out[key] = number(out[key])
    for key in ("decision_mid", "decision_horizon_mid", "fill_mid", "post_fill_mid"):
        if out[key] is not None and not 0 < out[key] < 1:
            out[key] = None
    q = number(event.get("shares")) if event["kind"] == "trade" else None
    if q is None and (decision or {}).get("outcome") == "filled":
        q = number((decision or {}).get("fill_shares"))
    if event.get("reason") in ("no_match", "ask_gone", "expired"):
        q = 0.0
    if q is None:
        q = number(raw.get("filled_shares"))
    price = number(raw.get("fill_price"))
    fee = number(fill.get("net_fees")) if fill and fill.get("fees_known") else number(raw.get("net_fees"))
    if q == 0:
        fee = 0.0
    if price is None and fill:
        price = number(fill.get("triggered_price"))
        if (price is None or price <= 0) and q and fee is not None:
            spent = number(fill.get("making_amount"))
            price = (spent - fee) / q if spent is not None else None
    if price is not None and not 0 < price < 1:
        price = None
    target, mid, later = out["benchmark_shares"], out["decision_mid"], out["decision_horizon_mid"]
    if target is not None and target <= 0:
        target = out["benchmark_shares"] = None
    residual = target - q if target is not None and q is not None else None
    slip = 0.0 if q == 0 else q * (price - mid) if None not in (q, price, mid) else None
    missed = residual * (later - mid) if None not in (residual, later, mid) else None
    markout = (out["post_fill_mid"] - price) * 100 if q and None not in (out["post_fill_mid"], price) else None
    out.update({
        "filled_shares": q, "residual_shares": residual, "fill_price": price, "net_fees": fee,
        "slippage_c": (price - mid) * 100 if q and None not in (price, mid) else None,
        "filled_slippage": slip, "missed_cost": missed,
        "shortfall": slip + missed + fee if None not in (slip, missed, fee) else None,
        "effective_spread_c": 200 * (price - out["fill_mid"]) if q and None not in (price, out["fill_mid"]) else None,
        "markout_c": markout, "realized_spread_c": -2 * markout if markout is not None else None,
    })
    out["missing"] = [label for key, label in (
        ("decision_mid", "Decision midpoint"), ("benchmark_shares", "Frozen benchmark shares"),
        ("filled_shares", "Confirmed fill quantity"), ("decision_horizon_mid", "Decision +30s midpoint"),
        ("net_fees", "Known net fees"),
    ) if out[key] is None]
    if q:
        if price is None:
            out["missing"].append("Fill price")
        if out["post_fill_mid"] is None:
            out["missing"].append("30s post-fill/confirmation midpoint")
    return out


def summarize(events, include_modes=True):
    rows = [e["execution"] for e in events]
    fees = [r for r in rows if r["net_fees"] is not None]
    shares = [r for r in rows if r["benchmark_shares"] is not None and r["filled_shares"] is not None]
    slip = [r for r in rows if r["filled_shares"] and r["filled_slippage"] is not None]
    residual = [r for r in rows if r["missed_cost"] is not None]
    misses = [r for r in residual if r["residual_shares"] > 0]
    shortfall = [r for r in rows if r["shortfall"] is not None]
    markouts = [r for r in rows if r["markout_c"] is not None and r["filled_shares"]]

    def summed(items, key):
        return sum(r[key] for r in items) if items else None

    target, filled = summed(shares, "benchmark_shares"), sum(min(r["filled_shares"], r["benchmark_shares"]) for r in shares)
    slip_shares, markout_shares = summed(slip, "filled_shares"), summed(markouts, "filled_shares")
    out = {
        "horizon_s": 30, "sent_orders": len(events),
        "with_fill": sum(1 for r in rows if r["filled_shares"] is not None and r["filled_shares"] > 0),
        "benchmark_orders": len(shares), "benchmark_shares": target,
        "filled_benchmark_shares": filled if shares else None,
        "benchmark_fill_rate": filled / target if target else None,
        "fee_orders": len(fees), "net_fees": summed(fees, "net_fees"),
        "slippage_orders": len(slip), "slippage_shares": slip_shares,
        "filled_slippage": summed(slip, "filled_slippage"),
        "avg_slippage_c": summed(slip, "filled_slippage") / slip_shares * 100 if slip_shares else None,
        "missed_orders": len(misses), "missed_cost": summed(residual, "missed_cost"),
        "avg_missed_cost": summed(misses, "missed_cost") / len(misses) if misses else None,
        "shortfall_orders": len(shortfall), "shortfall": summed(shortfall, "shortfall"),
        "avg_shortfall": summed(shortfall, "shortfall") / len(shortfall) if shortfall else None,
        "markout_orders": len(markouts), "markout_shares": markout_shares,
        "markout_c": sum(r["markout_c"] * r["filled_shares"] for r in markouts) / markout_shares if markout_shares else None,
    }
    if include_modes:
        out["by_mode"] = [{"mode": mode, **summarize([e for e in events if (e.get("mode") or "unknown") == mode], False)}
                          for mode in sorted({e.get("mode") or "unknown" for e in events})]
    return out
