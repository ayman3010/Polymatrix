"""Recover execution benchmarks from existing local L2 history, without future quotes."""

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone

from _api.bot_execution import number
from _clients.pmdata_service import local_market_parquet, parse_crypto_minute_slug, pmdata_service, quote_from_row

logger = logging.getLogger(__name__)
MAX_QUOTE_AGE_MS = 1000


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def enrich_decisions(decisions):
    """Enrich missing inputs only. Reconstruction is local and has explicit source/age."""
    groups = defaultdict(list)
    for decision in decisions:
        raw = decision.get("execution") or {}
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = {}
        data = dict(raw) if isinstance(raw, dict) else {}
        decision["execution"] = data
        at = decision.get("decided_at")
        if at is None or decision.get("side") not in ("U", "D"):
            continue
        at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
        decision_ms = at.timestamp() * 1000
        data.setdefault("decision_target_at", _iso(decision_ms))
        mid, budget = number(data.get("decision_mid")), number(decision.get("stake_usdc"))
        if data.get("benchmark_shares") is None and mid and budget and budget > 0:
            data["benchmark_shares"] = budget / mid
            data["quantity_basis"] = "cash_budget_at_decision_mid"
        slug = decision.get("market_slug")
        targets = {"decision": decision_ms, "decision_horizon": decision_ms + 30_000}
        data.setdefault("decision_horizon_target_at", _iso(decision_ms + 30_000))
        # The old outcome timestamp is confirmation, not a verified exchange fill time.
        # Do not reconstruct an exact fill quote or effective spread from it.
        observed_ms = number(decision.get("outcome_ms"))
        if data.get("fill_at") is None and decision.get("outcome") == "filled" and observed_ms is not None:
            data["fill_at"] = _iso(observed_ms)
            data["fill_time_source"] = "confirmation_observed"
        origin = data.get("fill_at")
        if origin:
            try:
                origin_ms = datetime.fromisoformat(origin.replace("Z", "+00:00")).timestamp() * 1000
                data.setdefault("post_fill_target_at", _iso(origin_ms + 30_000))
                targets["post_fill"] = origin_ms + 30_000
            except (TypeError, ValueError):
                pass
        groups[slug].append((decision, data, targets))

    for slug, entries in groups.items():
        try:
            market = parse_crypto_minute_slug(slug or "")
            path = local_market_parquet(slug)
            if path is None:
                continue
            targets = sorted({int(t) for _, data, points in entries for prefix, t in points.items()
                              if data.get(f"{prefix}_mid") is None
                              and market["start_us"] / 1000 <= t < market["end_us"] / 1000})
            if not targets:
                continue
            # Return at most one row per requested instant. Do not load/cache an entire
            # market's tens of thousands of book updates for each historical order.
            rows = pmdata_service._fetch_parquet(
                "WITH targets AS (SELECT unnest(?::BIGINT[]) AS target_ms), "
                "quotes AS (SELECT *, epoch_ms(timestamp) AS quote_ms FROM read_parquet(?) "
                "WHERE event_type IN ('book', 'price_change')) "
                "SELECT targets.target_ms, quotes.* FROM targets ASOF LEFT JOIN quotes "
                "ON targets.target_ms >= quotes.quote_ms", [targets, str(path)],
            )
            quotes = {int(row["target_ms"]): quote_from_row(row) for row in rows if row.get("timestamp") is not None}
            for decision, data, points in entries:
                for prefix, target in points.items():
                    row = quotes.get(int(target))
                    if data.get(f"{prefix}_mid") is not None or not row:
                        continue
                    age = target - row["t"]
                    bid, ask = number(row.get("bestBid")), number(row.get("bestAsk"))
                    if not 0 <= age <= MAX_QUOTE_AGE_MS or bid is None or ask is None or not 0 < bid <= ask < 1:
                        continue
                    mid = (bid + ask) / 2
                    data.update({
                        f"{prefix}_mid": mid if decision["side"] == "U" else 1 - mid,
                        f"{prefix}_at": _iso(row["t"]), f"{prefix}_source": "historical_l2_asof",
                        f"{prefix}_quote_age_ms": age,
                    })
                mid, budget = number(data.get("decision_mid")), number(decision.get("stake_usdc"))
                if data.get("benchmark_shares") is None and mid and budget and budget > 0:
                    data["benchmark_shares"] = budget / mid
                    data["quantity_basis"] = "cash_budget_at_decision_mid"
        except (ValueError, LookupError, OSError):
            continue
        except Exception:
            logger.debug("Execution archive unavailable for %s", slug, exc_info=True)
