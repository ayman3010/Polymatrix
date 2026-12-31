from __future__ import annotations

from typing import Any

import pandas as pd


MONEYNESS_VOL_EPSILON = 1e-6

MODEL_FEATURE_COLUMNS = (
    "strike_price",
    "previous_strike_price",
    "last_5min_vol",
    "last_1min_vol",
    "last_30s_vol",
    "last_150s_vol",
    "last_5min_return",
    "last_1min_return",
    "last_30s_return",
    "last_150s_return",
    "prev_5min_max_price",
    "prev_5min_min_price",
    "prev_5min_max_return",
    "prev_5min_min_return",
    "moneyness",
    "moneyness_pct",
    "abs_moneyness",
    "moneyness_vol_scaled",
    "time_to_expiry_sec",
)

FEATURE_FIELDS = (
    "coin",
    "5m_timestamp",
    "current_price",
    "current_ts",
    "end_ts",
    *MODEL_FEATURE_COLUMNS,
)


def add_derived_market_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Add shared model features derived from current/strike price and expiry."""
    engineered = frame.copy()

    if {"current_price", "strike_price"} <= set(engineered.columns):
        engineered["moneyness"] = engineered["current_price"] - engineered["strike_price"]
        current_price = engineered["current_price"].replace(0, pd.NA)
        engineered["moneyness_pct"] = engineered["moneyness"] / current_price
        engineered["abs_moneyness"] = engineered["moneyness"].abs()
    else:
        engineered["moneyness"] = pd.NA
        engineered["moneyness_pct"] = pd.NA
        engineered["abs_moneyness"] = pd.NA

    if {"moneyness", "last_5min_vol"} <= set(engineered.columns):
        engineered["moneyness_vol_scaled"] = engineered["moneyness"] / (
            engineered["last_5min_vol"] + MONEYNESS_VOL_EPSILON
        )
    else:
        engineered["moneyness_vol_scaled"] = pd.NA

    if {"end_ts", "current_ts"} <= set(engineered.columns):
        engineered["time_to_expiry_sec"] = (
            engineered["end_ts"] - engineered["current_ts"]
        ) / 1000.0
    else:
        engineered["time_to_expiry_sec"] = pd.NA

    return engineered


def add_snapshot_market_features(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Add shared derived features to a live snapshot."""
    enriched = dict(snapshot)
    current_price = enriched.get("current_price")
    strike_price = enriched.get("strike_price")
    last_5min_vol = enriched.get("last_5min_vol")
    current_ts = enriched.get("current_ts")
    end_ts = enriched.get("end_ts")

    if current_price is None or strike_price is None:
        enriched["moneyness"] = None
        enriched["moneyness_pct"] = None
        enriched["abs_moneyness"] = None
    else:
        moneyness = float(current_price) - float(strike_price)
        enriched["moneyness"] = moneyness
        enriched["moneyness_pct"] = (
            moneyness / float(current_price) if float(current_price) != 0 else None
        )
        enriched["abs_moneyness"] = abs(moneyness)

    if enriched.get("moneyness") is None or last_5min_vol is None:
        enriched["moneyness_vol_scaled"] = None
    else:
        enriched["moneyness_vol_scaled"] = float(enriched["moneyness"]) / (
            float(last_5min_vol) + MONEYNESS_VOL_EPSILON
        )

    if current_ts is None or end_ts is None:
        enriched["time_to_expiry_sec"] = None
    else:
        enriched["time_to_expiry_sec"] = max((int(end_ts) - int(current_ts)) / 1000.0, 0.0)

    return enriched
