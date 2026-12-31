"""Stats for one bot, from its filled orders (the Analysis tab of the Bots page).

A sample for return stats is one settled market: net P&L in that market (fees and rebates
included) / USDC deployed in it, as in edge_test. Per-fill views (price buckets, entry time,
maker/taker) use the fills themselves.
"""

import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from statistics import fmean, median, stdev

from _services.edge_test import daily_vol, edge_test

_SERIES = re.compile(r"^([a-z]+)-(?:updown|up-or-down)-(\w+?)-\d+$")
PRICE_BUCKET = 0.05
ENTRY_BUCKETS = [(0, 10), (10, 30), (30, 60), (60, 120), (120, 300), (300, 900), (900, None)]
RETURN_BINS = 24


def _num(value):
    return None if value is None else float(value)


def _utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value):
    value = _utc(value)
    return value.isoformat() if value else None


def series_of(slug: str | None) -> str:
    """'btc-updown-5m-1729800000' -> 'btc 5m'."""
    match = _SERIES.match(slug or "")
    return f"{match.group(1)} {match.group(2)}" if match else "other"


def _fee(row) -> float:
    """Fee (> 0) or rebate (< 0) in USDC; the adjustment column of the bot P&L query."""
    return float(row.get("adjustment") or 0)


def _group(fills, key):
    """P&L, cost, win rate and ROI per group of settled fills."""
    groups = defaultdict(list)
    for fill in fills:
        groups[key(fill)].append(fill)
    out = []
    for name, rows in groups.items():
        pnl = sum(r["pnl"] for r in rows)
        cost = sum(r["cost"] for r in rows)
        wins = sum(1 for r in rows if r["pnl"] > 0)
        out.append({
            "key": name,
            "fills": len(rows),
            "wins": wins,
            "win_rate": wins / len(rows),
            "avg_price": fmean(r["price"] for r in rows if r["price"] is not None)
            if any(r["price"] is not None for r in rows) else None,
            "pnl": pnl,
            "cost": cost,
            "roi": pnl / cost if cost else None,
        })
    return out


def _streaks(results):
    """Longest win and loss streaks, and the current streak (> 0 wins, < 0 losses)."""
    best_win = best_loss = run = 0
    for won in results:
        if won:
            run = run + 1 if run > 0 else 1
            best_win = max(best_win, run)
        else:
            run = run - 1 if run < 0 else -1
            best_loss = max(best_loss, -run)
    return best_win, best_loss, run


def _moments(values):
    n = len(values)
    if n < 3:
        return None, None
    mean = fmean(values)
    sd = stdev(values)
    if sd == 0:
        return None, None
    skew = fmean((v - mean) ** 3 for v in values) / sd ** 3
    kurt = fmean((v - mean) ** 4 for v in values) / sd ** 4 - 3
    return skew, kurt


def _histogram(values, bins=RETURN_BINS):
    if not values:
        return []
    lo, hi = min(values), max(values)
    if lo == hi:
        return [{"from": lo, "to": hi, "count": len(values)}]
    width = (hi - lo) / bins
    counts = [0] * bins
    for v in values:
        counts[min(int((v - lo) / width), bins - 1)] += 1
    return [{"from": lo + i * width, "to": lo + (i + 1) * width, "count": c} for i, c in enumerate(counts)]


def analyze(rows: list[dict], trials: int) -> dict:
    """rows: the bot's filled orders with pnl, making_amount, taking_amount, triggered_price,
    adjustment, liquidity, outcome, market_slug, expires_at, triggered_at, settled_at, order_id."""
    fills = []
    for row in rows:
        cost = _num(row.get("making_amount")) or 0.0
        shares = _num(row.get("taking_amount"))
        price = _num(row.get("triggered_price"))
        if (price is None or price <= 0) and shares:
            price = cost / shares
        expires = _utc(row.get("expires_at"))
        entered = _utc(row.get("triggered_at"))
        fills.append({
            "slug": row.get("market_slug") or "",
            "series": series_of(row.get("market_slug")),
            "outcome": (row.get("outcome") or "").lower() or "?",
            "liquidity": row.get("liquidity") or "unknown",
            "live": not str(row.get("order_id") or "").startswith("paper-"),
            "cost": cost,
            "shares": shares,
            "price": price,
            "fee": _fee(row),
            "pnl": _num(row.get("pnl")),
            "expires": expires,
            "settled": _utc(row.get("settled_at")) or expires,
            "before_end_s": (expires - entered).total_seconds() if expires and entered else None,
        })
    settled = [f for f in fills if f["pnl"] is not None]
    open_fills = [f for f in fills if f["pnl"] is None]

    # Markets: every fill settled, ordered by settlement.
    by_market = defaultdict(list)
    for fill in fills:
        by_market[fill["slug"]].append(fill)
    markets = []
    for slug, group in by_market.items():
        if any(f["pnl"] is None for f in group):
            continue
        cost = sum(f["cost"] for f in group)
        pnl = sum(f["pnl"] for f in group)
        markets.append({
            "slug": slug,
            "series": group[0]["series"],
            "settled": max((f["settled"] for f in group if f["settled"]), default=None),
            "cost": cost,
            "pnl": pnl,
            "ret": pnl / cost if cost > 0 else None,
            "fills": len(group),
        })
    markets.sort(key=lambda m: m["settled"] or datetime.min.replace(tzinfo=timezone.utc))
    returns = [m["ret"] for m in markets if m["ret"] is not None]
    test = edge_test(returns, trials)

    # Equity curve and drawdown per settled market.
    curve, peak, cum, max_dd, dd_start, max_dd_len, cur_len = [], 0.0, 0.0, 0.0, None, 0, 0
    for m in markets:
        cum += m["pnl"]
        peak = max(peak, cum)
        dd = cum - peak
        cur_len = cur_len + 1 if dd < 0 else 0
        max_dd_len = max(max_dd_len, cur_len)
        max_dd = min(max_dd, dd)
        curve.append({"at": _iso(m["settled"]), "pnl": round(cum, 6), "drawdown": round(dd, 6)})

    wins = [m["pnl"] for m in markets if m["pnl"] > 0]
    losses = [m["pnl"] for m in markets if m["pnl"] <= 0]
    best_win, best_loss, current = _streaks([m["pnl"] > 0 for m in markets])
    total_cost = sum(f["cost"] for f in settled)
    total_pnl = sum(f["pnl"] for f in settled)
    fees = sum(max(f["fee"], 0) for f in settled)
    rebates = sum(max(-f["fee"], 0) for f in settled)
    mean = test["mean"]
    sd = test["sd"]
    downside = [r for r in returns if r < 0]
    downside_sd = math.sqrt(fmean(r * r for r in downside)) if downside else None
    skew, kurt = _moments(returns)
    ordered = sorted(returns)
    var_idx = int(0.05 * len(ordered))
    first = markets[0]["settled"] if markets else None
    last = markets[-1]["settled"] if markets else None
    days = max((last - first).total_seconds() / 86400, 1 / 24) if first and last else None
    prices = [f["price"] for f in settled if f["price"] is not None]
    vol = daily_vol([(m["settled"], m["pnl"], m["cost"]) for m in markets])

    summary = {
        "fills": len(fills),
        "settled_fills": len(settled),
        "open_fills": len(open_fills),
        "open_cost": sum(f["cost"] for f in open_fills),
        "markets": len(markets),
        "live_fills": sum(1 for f in fills if f["live"]),
        "pnl": total_pnl,
        "cost": total_cost,
        "roi": total_pnl / total_cost if total_cost else None,
        "fees": fees,
        "rebates": rebates,
        "pnl_before_fees": total_pnl + fees - rebates,
        "win_rate": len(wins) / len(markets) if markets else None,
        "fill_win_rate": sum(1 for f in settled if f["pnl"] > 0) / len(settled) if settled else None,
        "avg_win": fmean(wins) if wins else None,
        "avg_loss": fmean(losses) if losses else None,
        "largest_win": max(wins) if wins else None,
        "largest_loss": min(losses) if losses else None,
        "payoff_ratio": (fmean(wins) / -fmean(losses)) if wins and losses and fmean(losses) < 0 else None,
        "profit_factor": (sum(wins) / -sum(losses)) if wins and losses and sum(losses) < 0 else None,
        "expectancy": total_pnl / len(markets) if markets else None,
        "avg_cost_per_market": total_cost / len(markets) if markets else None,
        "avg_price": fmean(prices) if prices else None,
        "median_price": median(prices) if prices else None,
        # Buying at p: the win rate that breaks even before fees is the size-weighted price.
        "breakeven_win_rate": (sum(f["price"] * f["cost"] for f in settled if f["price"] is not None)
                               / sum(f["cost"] for f in settled if f["price"] is not None))
        if any(f["price"] is not None and f["cost"] for f in settled) else None,
        "edge_per_dollar": mean,
        "sd_per_dollar": sd,
        "t": test["t"],
        "deflated_t": test["deflated_t"],
        "deflated_p": test["deflated_p"],
        "n_needed": test["n_needed"],
        "trials": trials,
        **vol,
        # Daily vol scaled to a year (365 trading days: the markets run every day).
        "annual_vol": vol["daily_vol"] * math.sqrt(365) if vol["daily_vol"] is not None else None,
        "sharpe_per_market": mean / sd if mean is not None and sd else None,
        "sortino_per_market": mean / downside_sd if mean is not None and downside_sd else None,
        "skew": skew,
        "excess_kurtosis": kurt,
        "var_95": ordered[var_idx] if len(ordered) >= 20 else None,
        "cvar_95": fmean(ordered[: var_idx + 1]) if len(ordered) >= 20 else None,
        # Kelly fraction of bankroll per market for a small edge: mean / variance.
        "kelly": mean / sd ** 2 if mean is not None and sd else None,
        "max_drawdown": max_dd,
        "max_drawdown_markets": max_dd_len,
        "recovery_factor": total_pnl / -max_dd if max_dd < 0 else None,
        "longest_win_streak": best_win,
        "longest_loss_streak": best_loss,
        "current_streak": current,
        "first_settled": _iso(first),
        "last_settled": _iso(last),
        "days": days,
        "markets_per_day": len(markets) / days if days else None,
        "pnl_per_day": total_pnl / days if days else None,
        "cost_per_day": total_cost / days if days else None,
        "avg_seconds_before_end": fmean(f["before_end_s"] for f in settled if f["before_end_s"] is not None)
        if any(f["before_end_s"] is not None for f in settled) else None,
    }

    def price_bucket(f):
        if f["price"] is None:
            return None
        return round(min(int(f["price"] / PRICE_BUCKET), int(1 / PRICE_BUCKET) - 1) * PRICE_BUCKET, 2)

    by_price = sorted((g for g in _group([f for f in settled if f["price"] is not None], price_bucket)),
                      key=lambda g: g["key"])
    for g in by_price:
        g["label"] = f"{g['key'] * 100:.0f}-{(g['key'] + PRICE_BUCKET) * 100:.0f}¢"

    def entry_bucket(f):
        s = f["before_end_s"]
        if s is None:
            return "unknown"
        for lo, hi in ENTRY_BUCKETS:
            if hi is None or s < hi:
                return f"{lo}s+" if hi is None else f"{lo}-{hi}s"
        return "unknown"

    order = {f"{lo}-{hi}s" if hi else f"{lo}s+": i for i, (lo, hi) in enumerate(ENTRY_BUCKETS)}
    by_entry = sorted(_group(settled, entry_bucket), key=lambda g: order.get(g["key"], 99))

    by_hour = {h: {"key": h, "pnl": 0.0, "cost": 0.0, "markets": 0, "wins": 0} for h in range(24)}
    by_weekday = {d: {"key": d, "pnl": 0.0, "cost": 0.0, "markets": 0, "wins": 0} for d in range(7)}
    by_day = defaultdict(lambda: {"pnl": 0.0, "cost": 0.0, "markets": 0, "wins": 0})
    for m in markets:
        if not m["settled"]:
            continue
        for bucket in (by_hour[m["settled"].hour], by_weekday[m["settled"].weekday()],
                       by_day[m["settled"].date().isoformat()]):
            bucket["pnl"] += m["pnl"]
            bucket["cost"] += m["cost"]
            bucket["markets"] += 1
            bucket["wins"] += m["pnl"] > 0
    daily = [{"day": day, **v} for day, v in sorted(by_day.items())]
    running = 0.0
    for d in daily:
        running += d["pnl"]
        d["cum_pnl"] = running

    return {
        "summary": summary,
        "equity": curve,
        "daily": daily,
        "by_hour": list(by_hour.values()),
        "by_weekday": list(by_weekday.values()),
        "by_price": by_price,
        "by_entry": by_entry,
        "by_outcome": sorted(_group(settled, lambda f: f["outcome"]), key=lambda g: g["key"]),
        "by_liquidity": sorted(_group(settled, lambda f: f["liquidity"]), key=lambda g: g["key"]),
        "by_series": sorted(_group(settled, lambda f: f["series"]), key=lambda g: -g["cost"]),
        "by_mode": sorted(_group(settled, lambda f: "live" if f["live"] else "paper"), key=lambda g: g["key"]),
        "return_hist": _histogram([r * 100 for r in returns]),
        "recent_markets": [
            {"slug": m["slug"], "settled": _iso(m["settled"]), "pnl": m["pnl"], "cost": m["cost"],
             "ret": m["ret"], "fills": m["fills"]}
            for m in markets[-60:]
        ],
    }
