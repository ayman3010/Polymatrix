"""Canonical live UpDown parameters shared with the backtesting catalogue."""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from backtesting.infra.strategy_catalog import PARAMETERS, normalize_parameters


UPDOWN_ID = "updown"
UPDOWN_V2_ID = "updown-v2"
STALEASK_ID = "staleask"
UPDOWN_IDS = (UPDOWN_ID, UPDOWN_V2_ID)
# Strategy-lab rules with settings (`{coin}_lab_{rule}_{interval}`). Old twin names such as spot10fav keep
# their settings in the name (lab/rules.py LEGACY_RULES) until they are moved to the base rule.
LAB_PARAMETER_IDS = (STALEASK_ID, "spot10", "deepmaker", "spotbid", "trailbid", "microbid", "pairladder",
                     "signalbid")
LAB_ID = "lab"          # every other lab rule: its budget only
# Old twin names keep their settings in the name (lab/rules.py LEGACY_RULES, stale_ask.MARGINS): no settings here.
LAB_TWIN_RULES = frozenset({
    "staleaskm2", "staleaskm1", "staleaskm0", "staleaskp2", "spot10fav", "spot10floor", "spot10scratch",
    "spot10sig", "deepscratch", "deepsig", "spotbidscratch", "trailbid30", "microfav",
})

_LEGACY_REQUEST_KEYS = {
    "monitor_interval",
    "low_bound",
    "high_bound",
    "trigger_price",
    "order_size_usdc",
    "acceleration_horizon_seconds",
    "min_acceleration_cents_per_s2",
}


def parameter_strategy_id(strat_name: Any) -> Optional[str]:
    name = str(strat_name or "").strip().lower()
    if "_crypto_updown_v2_" in name:
        return UPDOWN_V2_ID
    if "_crypto_updown_" in name:
        return UPDOWN_ID
    for strategy_id in LAB_PARAMETER_IDS:
        if f"_lab_{strategy_id}_" in name:
            return strategy_id
    if "_lab_" in name and name.split("_lab_", 1)[1].split("_")[0] not in LAB_TWIN_RULES:
        return LAB_ID
    return None


def parameter_schema(strategy_id: Optional[str]) -> list[dict]:
    return [dict(field) for field in PARAMETERS.get(strategy_id, ())]


def default_parameters(strategy_id: str) -> dict:
    return normalize_parameters(strategy_id, {})


def _decimal(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field} must be numeric") from None
    if not number.is_finite():
        raise ValueError(f"{field} must be finite")
    return number


def _legacy_request_parameters(strategy_id: str, data: Dict[str, Any]) -> dict:
    """Convert legacy dollar-price fields to catalogue cents exactly once."""
    raw: Dict[str, Any] = {}
    mappings = {
        "monitor_interval": "monitoring_seconds",
        "order_size_usdc": "budget_usdc",
        "acceleration_horizon_seconds": "acceleration_horizon_seconds",
        "min_acceleration_cents_per_s2": "min_acceleration_cents_per_s2",
    }
    for source, target in mappings.items():
        if source in data and data[source] not in (None, ""):
            raw[target] = data[source]
    for source, target in (
        ("low_bound", "low_cents"),
        ("high_bound", "high_cents"),
        ("trigger_price", "trigger_cents"),
    ):
        if source in data and data[source] not in (None, ""):
            raw[target] = float(_decimal(data[source], source) * Decimal("100"))
    return normalize_parameters(strategy_id, raw)


def parameters_from_request(strategy_id: str, data: Dict[str, Any]) -> dict:
    if "parameters" in data:
        if any(key in data for key in _LEGACY_REQUEST_KEYS):
            raise ValueError(
                "Use either parameters or legacy flat UpDown fields, not both"
            )
        return normalize_parameters(strategy_id, data.get("parameters"))
    if strategy_id not in UPDOWN_IDS:
        # A flat request (an older client) keeps its clip: order_size_usdc is the budget setting.
        raw = {}
        if data.get("order_size_usdc") not in (None, "") and "budget_usdc" in {f["key"] for f in PARAMETERS[strategy_id]}:
            raw["budget_usdc"] = data["order_size_usdc"]
        return normalize_parameters(strategy_id, raw)
    return _legacy_request_parameters(strategy_id, data)


def internal_fields(parameters: dict) -> dict:
    """Map canonical cents/USDC values to legacy runtime columns."""
    return {
        "monitor_interval": int(parameters["monitoring_seconds"]),
        "low_bound": float(Decimal(str(parameters["low_cents"])) / Decimal("100")),
        "high_bound": float(Decimal(str(parameters["high_cents"])) / Decimal("100")),
        "trigger_price": float(
            Decimal(str(parameters["trigger_cents"])) / Decimal("100")
        ),
        "order_size_usdc": float(parameters["budget_usdc"]),
        "acceleration_horizon_seconds": parameters.get(
            "acceleration_horizon_seconds"
        ),
        "min_acceleration_cents_per_s2": parameters.get(
            "min_acceleration_cents_per_s2"
        ),
    }


def parse_snapshot(value: Any) -> Optional[dict]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return None
        return dict(parsed) if isinstance(parsed, dict) else None
    return None


def parameters_for_row(row: Dict[str, Any]) -> Optional[dict]:
    """Return saved canonical settings, or the actual legacy runtime settings."""
    strategy_id = parameter_strategy_id(row.get("strat_name"))
    if strategy_id is None:
        return None
    snapshot = parse_snapshot(row.get("updown_parameters"))
    if snapshot is not None:
        return snapshot

    defaults = normalize_parameters(strategy_id, {})
    if strategy_id not in UPDOWN_IDS:
        if "budget_usdc" in defaults and row.get("order_size_usdc") is not None:
            defaults["budget_usdc"] = float(row["order_size_usdc"])
        return defaults
    legacy_values = {
        "monitoring_seconds": row.get("monitor_interval"),
        "low_cents": (
            float(_decimal(row["low_bound"], "low_bound") * Decimal("100"))
            if row.get("low_bound") is not None
            else 0
        ),
        "high_cents": (
            float(_decimal(row["high_bound"], "high_bound") * Decimal("100"))
            if row.get("high_bound") is not None
            else 100
        ),
        "trigger_cents": (
            float(_decimal(row["trigger_price"], "trigger_price") * Decimal("100"))
            if row.get("trigger_price") is not None
            else None
        ),
        "budget_usdc": (
            float(row.get("order_size_usdc"))
            if row.get("order_size_usdc") is not None
            else 1
        ),
        "acceleration_horizon_seconds": row.get(
            "acceleration_horizon_seconds"
        ),
        "min_acceleration_cents_per_s2": (
            float(row.get("min_acceleration_cents_per_s2"))
            if row.get("min_acceleration_cents_per_s2") is not None
            else None
        ),
    }
    for key, value in legacy_values.items():
        if key in defaults:
            defaults[key] = value

    if strategy_id == UPDOWN_V2_ID:
        if defaults["acceleration_horizon_seconds"] is None:
            defaults["acceleration_horizon_seconds"] = 6
        if defaults["min_acceleration_cents_per_s2"] is None:
            defaults["min_acceleration_cents_per_s2"] = 0

    # These were fixed runtime constants before canonical snapshots existed.
    defaults["reversal_enabled"] = 1
    defaults["reversal_multiplier"] = 0.9 if strategy_id == UPDOWN_V2_ID else 0.78
    defaults["reversal_floor_cents"] = 70
    defaults["reversal_budget_multiplier"] = 1
    defaults["max_spread_cents"] = 5
    # Legacy execution used a dynamic cap rather than a fixed cent allowance.
    defaults["slippage_cents"] = None
    return defaults


def snapshot_json(parameters: dict) -> str:
    return json.dumps(parameters, separators=(",", ":"), sort_keys=True)
