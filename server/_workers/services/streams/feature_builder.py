"""Rolling crypto feature construction for stream consumers."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Sequence

from _shared.crypto_model_features import (
    FEATURE_FIELDS as CRYPTO_MODEL_FEATURE_FIELDS,
    add_snapshot_market_features,
)


@dataclass
class SymbolState:
    """Rolling tick state for one symbol."""

    ticks: Deque[Dict[str, float]] = field(default_factory=deque)


class FeatureBuilder:
    """Build rolling crypto feature snapshots from normalized ticks."""

    MAX_HISTORY_MS = 15 * 60 * 1000
    WINDOW_SECONDS = (30, 60, 150, 300)
    FEATURE_FIELDS = CRYPTO_MODEL_FEATURE_FIELDS

    def __init__(self, symbols: Sequence[str]) -> None:
        self._symbol_states: Dict[str, SymbolState] = {
            symbol: SymbolState() for symbol in symbols
        }
        self._feature_snapshots: Dict[str, Dict[str, Any]] = {
            self.feature_symbol(symbol): self.empty_feature_snapshot(symbol)
            for symbol in symbols
        }

    def get_feature_snapshots(self) -> Dict[str, Dict[str, Any]]:
        return {
            symbol: dict(snapshot)
            for symbol, snapshot in self._feature_snapshots.items()
        }

    @classmethod
    def feature_symbol(cls, symbol: str) -> str:
        normalized = str(symbol or "").lower()
        return normalized.removesuffix("usdt")

    @classmethod
    def empty_feature_snapshot(cls, symbol: str) -> Dict[str, Any]:
        snapshot = {field: None for field in cls.FEATURE_FIELDS}
        snapshot["coin"] = cls.feature_symbol(symbol)
        return snapshot

    def set_empty_snapshot(self, symbol: str) -> Dict[str, Any]:
        feature_symbol = self.feature_symbol(symbol)
        snapshot = self.empty_feature_snapshot(symbol)
        self._feature_snapshots[feature_symbol] = snapshot
        return snapshot

    def ingest_tick(self, symbol: str, timestamp_ms: int, value: float) -> None:
        """Add one normalized tick into rolling state."""
        if symbol not in self._symbol_states:
            self._symbol_states[symbol] = SymbolState()
            self._feature_snapshots[self.feature_symbol(symbol)] = self.empty_feature_snapshot(symbol)

        ticks = self._symbol_states[symbol].ticks
        if ticks and ticks[-1]["timestamp"] == timestamp_ms:
            previous_value = float(ticks[-2]["value"]) if len(ticks) >= 2 else None
            ticks[-1]["value"] = value
            ticks[-1]["log_return"] = (
                math.log(value / previous_value)
                if previous_value and previous_value > 0 and value > 0
                else None
            )
        else:
            previous_value = float(ticks[-1]["value"]) if ticks else None
            log_return = (
                math.log(value / previous_value)
                if previous_value and previous_value > 0 and value > 0
                else None
            )
            ticks.append(
                {
                    "timestamp": int(timestamp_ms),
                    "value": float(value),
                    "log_return": log_return,
                }
            )

        self._trim_symbol_history(symbol, timestamp_ms)

    def build_snapshot(self, symbol: str) -> Dict[str, Any]:
        """Build the model-facing feature snapshot for one symbol."""
        ticks = self._symbol_states[symbol].ticks
        snapshot = self.empty_feature_snapshot(symbol)
        if not ticks:
            return snapshot

        current_ts_ms = int(ticks[-1]["timestamp"])
        current_price = float(ticks[-1]["value"])
        latest_closed_boundary_ms = (current_ts_ms // 300_000) * 300_000
        end_ts_ms = latest_closed_boundary_ms + 300_000

        strike_price = self._latest_price_at_or_before(ticks, latest_closed_boundary_ms)
        previous_strike_price = self._latest_price_at_or_before(
            ticks,
            latest_closed_boundary_ms - 300_000,
        )

        snapshot["5m_timestamp"] = latest_closed_boundary_ms
        snapshot["current_price"] = current_price
        snapshot["current_ts"] = current_ts_ms
        snapshot["end_ts"] = end_ts_ms
        snapshot["strike_price"] = strike_price
        snapshot["previous_strike_price"] = previous_strike_price

        for window_seconds in self.WINDOW_SECONDS:
            if window_seconds == 300:
                label = "5min"
            elif window_seconds == 60:
                label = "1min"
            else:
                label = f"{window_seconds}s"
            window_ms = window_seconds * 1000
            start_price = self._latest_price_at_or_before(ticks, current_ts_ms - window_ms)
            snapshot[f"last_{label}_return"] = self._safe_return(current_price, start_price)
            snapshot[f"last_{label}_vol"] = self._stddev(
                self._window_returns(ticks, current_ts_ms - window_ms, current_ts_ms)
            )

        window_prices = self._window_prices(ticks, current_ts_ms - 300_000, current_ts_ms)
        prev_5min_max_price = max(window_prices) if window_prices else None
        prev_5min_min_price = min(window_prices) if window_prices else None
        snapshot["prev_5min_max_price"] = prev_5min_max_price
        snapshot["prev_5min_min_price"] = prev_5min_min_price
        snapshot["prev_5min_max_return"] = self._safe_return(prev_5min_max_price, strike_price)
        snapshot["prev_5min_min_return"] = self._safe_return(prev_5min_min_price, strike_price)
        snapshot = add_snapshot_market_features(snapshot)

        feature_symbol = self.feature_symbol(symbol)
        self._feature_snapshots[feature_symbol] = snapshot
        return snapshot

    def _trim_symbol_history(self, symbol: str, current_ts_ms: int) -> None:
        """Trim buffered tick history to a bounded recent window."""
        cutoff = current_ts_ms - self.MAX_HISTORY_MS
        ticks = self._symbol_states[symbol].ticks
        while ticks and ticks[0]["timestamp"] < cutoff:
            ticks.popleft()

    @staticmethod
    def _latest_price_at_or_before(ticks: Deque[Dict[str, float]], target_ms: int) -> Optional[float]:
        price: Optional[float] = None
        for tick in ticks:
            if tick["timestamp"] <= target_ms:
                price = float(tick["value"])
            else:
                break
        return price

    @staticmethod
    def _window_prices(
        ticks: Deque[Dict[str, float]],
        start_ms: int,
        end_ms: int,
    ) -> List[float]:
        return [
            float(tick["value"])
            for tick in ticks
            if start_ms <= tick["timestamp"] <= end_ms
        ]

    @staticmethod
    def _window_returns(
        ticks: Deque[Dict[str, float]],
        start_ms: int,
        end_ms: int,
    ) -> List[float]:
        return [
            float(tick["log_return"])
            for tick in ticks
            if start_ms <= tick["timestamp"] <= end_ms and tick.get("log_return") is not None
        ]

    @staticmethod
    def _stddev(values: List[float]) -> Optional[float]:
        if not values:
            return None
        mean = sum(values) / len(values)
        variance = sum((value - mean) ** 2 for value in values) / len(values)
        return math.sqrt(variance)

    @staticmethod
    def _safe_return(current_price: Optional[float], start_price: Optional[float]) -> Optional[float]:
        if current_price is None or start_price is None or start_price == 0:
            return None
        return (current_price / start_price) - 1.0
