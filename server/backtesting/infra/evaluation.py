"""Whole-calendar, market-weighted evaluation; never imported into strategy state."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import math
from bisect import bisect_right

import numpy as np

from .types import DAY, SECOND, ZERO, dec


def block_indices(length, block, rng):
    if length == 0:
        return np.array([], dtype=int)
    # Moving blocks within a fold; never stitch across an independent portfolio reset.
    block = min(block, length)
    starts = rng.integers(0, length - block + 1, size=math.ceil(length / block))
    return np.concatenate([np.arange(s, s + block) for s in starts])[:length]


def paired_interval(fold_differences, *, block=2, replications=10_000, seed=0):
    parts = [np.asarray(x, dtype=float) for x in fold_differences if len(x)]
    if not parts or sum(map(len, parts)) < 2:
        return {"mean": float(np.mean(parts[0])) if parts else None, "ci95": None, "reason": "too_few_days"}
    rng = np.random.default_rng(seed)
    values = np.concatenate(parts)
    draws = np.array([np.concatenate([p[block_indices(len(p), block, rng)] for p in parts]).mean()
                      for _ in range(replications)])
    se = float(draws.std(ddof=1))
    return {"mean": float(values.mean()), "ci95": np.quantile(draws, [.025, .975]).tolist(),
            "block_days": block, "replications": replications, "seed": seed,
            "minimum_detectable_mean_5pct_80power": (1.9599639845 + .8416212336) * se}


def reality_check(fold_panels, *, block=2, replications=10_000, seed=0):
    """Columns must include EVERY tried configuration, rows aligned whole days.

    Returns an unstudentized, centered moving-block White-style reality check
    against cash. Caller must retain failed trials; incomplete history invalidates it.
    """
    parts = [np.asarray(p, dtype=float) for p in fold_panels]
    if not parts or any(p.ndim != 2 or not len(p) or not np.isfinite(p).all() for p in parts):
        raise ValueError("Complete finite daily panels required")
    if len({p.shape[1] for p in parts}) != 1:
        raise ValueError("Same configuration columns required in every fold")
    panel = np.concatenate(parts)
    means = panel.mean(axis=0)
    observed = max(0.0, float(means.max()))
    rng = np.random.default_rng(seed)
    exceed = 0
    for _ in range(replications):
        sample = np.concatenate([p[block_indices(len(p), block, rng)] for p in parts])
        exceed += max(0.0, float((sample.mean(axis=0) - means).max())) >= observed
    return {"p_value": (exceed + 1) / (replications + 1), "configurations": panel.shape[1],
            "days": len(panel), "replications": replications, "block_days": block,
            "requires_complete_trial_panel": True}


def forecast_metrics(forecasts, labels):
    winners = {label.market: int(label.winner_up) for label in labels}
    grouped = defaultdict(list)
    for _, market, tag, probability, midpoint in forecasts:
        if market not in winners:
            continue
        p, y = float(probability), winners[market]
        clipped = min(1 - 1e-4, max(1e-4, p))
        grouped[tag, market].append(((p - y) ** 2, -(y * math.log(clipped) + (1-y) * math.log(1-clipped)),
                                    (float(midpoint) - y) ** 2 if midpoint is not None else None))
    result = {}
    for tag in sorted({t for t, _ in grouped}):
        markets = [v for (t, _), v in grouped.items() if t == tag]
        midpoint_rows = [[r for r in rows if r[2] is not None] for rows in markets]
        paired = [rows for rows in midpoint_rows if rows]
        result[tag] = {"markets": len(markets), "brier": float(np.mean([np.mean([r[0] for r in rows]) for rows in markets])),
                       "log_loss": float(np.mean([np.mean([r[1] for r in rows]) for rows in markets])),
                       "coinflip_brier": .25, "midpoint_paired_markets": len(paired),
                       "delta_brier_vs_midpoint": float(np.mean([np.mean([r[2]-r[0] for r in rows]) for rows in paired])) if paired else None}
    return result


def summarize(result, labels, start_us, end_us, *, bootstrap=True):
    capital = float(result["assumptions"]["initial_cash"])
    first_day = start_us // DAY * DAY
    daily = {d: 0.0 for d in range(first_day, end_us, DAY)}
    daily_upper = daily.copy()
    for row in result["markets"]:
        day = row["start_us"] // DAY * DAY
        daily[day] += float(row["pnl_lower"])
        daily_upper[day] += float(row["pnl_upper"])
    values = np.array(list(daily.values())) / capital
    before = sum(float(r["pnl_before_rebates"]) for r in result["markets"])
    rebate = sum(float(r["rebates"]) for r in result["markets"])
    marked = [capital] + [float(lo) for t, lo, _ in result["equity"] if start_us <= t]
    peaks = np.maximum.accumulate(marked)
    drawdown = float(np.max((peaks - np.array(marked)) / capital))
    downside = float(np.sqrt(np.mean(np.minimum(values, 0) ** 2))) if len(values) else 0
    std = float(values.std(ddof=1)) if len(values) > 1 else 0
    market_values = sorted([float(r["pnl_lower"]) for r in result["markets"]], reverse=True)
    daily_rows = [{"date": datetime.fromtimestamp(t / SECOND, timezone.utc).date().isoformat(),
                   "pnl_lower": daily[t], "pnl_upper": daily_upper[t], "return_lower": daily[t] / capital}
                  for t in daily]
    marks = sorted(result["equity"], key=lambda item: item[0])
    times = [row[0] for row in marks]
    for row, day in zip(daily_rows, daily):
        index = bisect_right(times, min(day + DAY, end_us) - 1) - 1
        row["as_of_equity_lower"] = float(marks[index][1]) if index >= 0 else capital
        row["as_of_equity_upper"] = float(marks[index][2]) if index >= 0 else capital
    quantile = float(np.quantile(values, .05))
    output = {"daily": daily_rows, "calendar_days": len(daily), "pnl_before_rebates": before,
              "recurring_rebates": rebate, "pnl_lower": sum(daily.values()), "pnl_upper": sum(daily_upper.values()),
              "maker_rebates": float(result.get("rebates_by_role", {}).get("maker", 0)),
              "taker_rebates": float(result.get("rebates_by_role", {}).get("taker", 0)),
              "mean_daily_return": float(values.mean()), "median_daily_return": float(np.median(values)),
              "profitable_day_fraction": float(np.mean(values > 0)), "worst_day": min(daily.values()),
              "worst_market": min(market_values) if market_values else 0, "best_five_markets_pnl": sum(market_values[:5]),
              "pnl_without_best_day": sum(daily.values()) - max(daily.values()),
              "max_drawdown_fraction_at_decision_grid": drawdown,
              "unannualized_daily_sharpe": float(values.mean()) / std if std else None,
              "unannualized_daily_sortino": float(values.mean()) / downside if downside else None,
              "daily_return_5pct_quantile": quantile,
              "expected_shortfall_5pct_descriptive": float(values[values <= quantile].mean()),
              "forecast_scores": forecast_metrics(result.get("forecasts", []), labels),
              "turnover_notional": float(result.get("traded_notional", 0)),
              "requested_shares": float(result.get("orders_requested_shares", 0)),
              "filled_shares": float(result.get("orders_filled_shares", 0)),
              "partial_fill_orders": result.get("partial_fill_orders", 0),
              "execution_counts": result["ledger_counts"],
              "break_even_additional_cost_per_day": (before + rebate) / len(daily),
              "markouts": {},
              "intervals": {}, "uncertain_fills": bool(result["uncertain_fill_orders"]),
              "unknown_settlement": any(r["unresolved_shares"] for r in result["markets"]),
              "limits": ["Drawdown sampled at decision ticks and accounting events through run-off; unresolved liquidation depth uses lower/upper marks.",
                         "Intervals are descriptive until the cumulative search is adjusted and a fresh final test is released.",
                         "Unknown fill paths are flagged; reported cashflows are not exhaustive bounds on counterfactual portfolios."]}
    if bootstrap:
        output["intervals"] = {str(b): paired_interval([values], block=b) for b in (1, 2, 3)}
    for horizon in (1, 5, 30):
        scheduled = [r for r in result.get("markouts", []) if r["horizon_s"] == horizon]
        scorable = [r for r in scheduled if r["signed_midpoint_markout"] is not None]
        shares = sum(float(r["size"]) for r in scorable)
        output["markouts"][str(horizon)] = {"scorable": len(scorable), "scheduled": len(scheduled),
            "share_weighted_signed_midpoint_markout": sum(float(r["size"] * r["signed_midpoint_markout"]) for r in scorable) / shares if shares else None}
    return output


def check_metrics(result, orders, signals, fills, labels):
    """Per-market fill, settlement and P&L rows plus totals for a batch run."""
    winners = {l.market: l.winner_up for l in labels}
    by_market = defaultdict(list)
    for fill in fills:
        by_market[fill['market']].append(fill)
    rows = []
    for row in result['markets']:
        slug = row['market']
        fs = by_market[slug]
        quantity = sum((dec(f['size']) for f in fs), ZERO)
        notional = sum((dec(f['size']) * dec(f['price']) for f in fs), ZERO)
        outcomes = {f['outcome'] for f in fs}
        outcome = next(iter(outcomes)) if len(outcomes) == 1 else 'Both' if outcomes else None
        won = (winners[slug] == (outcome == 'Up')) if quantity and slug in winners and outcome != 'Both' else None
        rows.append({**row, 'filled_shares': quantity, 'entry_notional': notional,
                     'entry_cost_with_fees': notional + row['fees'], 'outcome': outcome,
                     'won_resolution': won, 'signal': signals.get(slug),
                     'average_entry_price': notional / quantity if quantity else None})
    entered = [r for r in rows if r['filled_shares']]
    settled = [r for r in entered if r['market'] in winners]
    directional = [r for r in settled if r['outcome'] != 'Both']
    wins = [r for r in settled if r['won_resolution']]
    profitable = [r for r in settled if r['pnl_lower'] > 0]
    losses = [r for r in settled if r['pnl_lower'] < 0]
    pnl = sum((r['pnl_lower'] for r in rows), ZERO)
    cost = sum((r['entry_cost_with_fees'] for r in rows), ZERO)
    quantity = sum((r['filled_shares'] for r in rows), ZERO)
    notional = sum((r['entry_notional'] for r in rows), ZERO)
    loss_total = -sum((r['pnl_lower'] for r in losses), ZERO)
    metrics = {
        'scheduled_markets': len(rows), 'entry_attempts': len(orders), 'filled_markets': len(entered),
        'unfilled_attempts': sum(o.filled == 0 for o in orders.values()),
        'partial_fills': sum(0 < o.filled < o.intent.size for o in orders.values()),
        'resolution_wins': len(wins), 'resolution_losses': len(directional)-len(wins),
        'unresolved_filled_markets': len(entered)-len(settled),
        'win_rate': len(wins)/len(directional) if directional else None,
        'profitable_market_rate': len(profitable)/len(settled) if settled else None,
        'filled_shares': quantity, 'entry_notional': notional, 'entry_cost_with_fees': cost,
        'share_weighted_entry_price': notional/quantity if quantity else None,
        'pnl_net': pnl, 'fees': sum((r['fees'] for r in rows), ZERO),
        'pnl_before_fees': pnl + sum((r['fees'] for r in rows), ZERO),
        'rebates': sum((r['rebates'] for r in rows), ZERO),
        'return_on_entry_cost': pnl/cost if cost else None,
        'net_per_filled_market': pnl/len(entered) if entered else None,
        'net_per_filled_share': pnl/quantity if quantity else None,
        'average_profitable_market': sum((r['pnl_lower'] for r in profitable), ZERO)/len(profitable) if profitable else None,
        'average_losing_market': -loss_total/len(losses) if losses else None,
        'profit_factor': sum((r['pnl_lower'] for r in profitable), ZERO)/loss_total if loss_total else None,
        'statuses': dict(Counter(o.status for o in orders.values())),
        'rejection_reasons': dict(Counter(o.reject_reason for o in orders.values() if o.reject_reason)),
        'by_asset': {asset: {'filled_markets': sum(r['asset'] == asset for r in entered),
                            'wins': sum(r['asset'] == asset for r in wins),
                            'pnl': sum((r['pnl_lower'] for r in rows if r['asset'] == asset), ZERO)}
                     for asset in sorted({r['asset'] for r in rows})},
        'markets': rows,
    }
    return metrics
