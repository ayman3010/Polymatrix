from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import joblib
import pandas as pd

from _core.database_service import database_service
from _core.object_storage_service import object_storage_service
from _workers.services.common.order_utils import OrderUtils
from _workers.services.strategies.order_strategy import OrderStrategy
from _services.future_orders_service import future_orders_service

logger = logging.getLogger(__name__)


class CryptoModelStrategy(OrderStrategy):
    """ML-based strategy for crypto up/down markets across multiple durations."""

    STRAT_NAME_SEGMENT = "_crypto_model_"
    ARTIFACT_DIR = Path(__file__).resolve().parents[2] / "model_artifacts"
    DEFAULT_THRESHOLD = 0.5

    def __init__(self, monitor_service: Any):
        super().__init__(monitor_service)
        self._artifact_dir = self.ARTIFACT_DIR
        self._default_threshold = self.DEFAULT_THRESHOLD
        self._model_registry: Dict[str, Dict[str, Any]] = {}
        self._load_model_registry()

    def check_trigger_condition(
        self,
        order: Dict[str, Any],
        current_price: float,
        price_data_for_order: Dict[str, Any],
    ) -> bool:
        # order_id = order.get("id")
        # trigger_price = 0.52
        # trigger_condition = order.get("trigger_condition", "above")

        # if price_data_for_order.get("spread", 0) >= 0.1:
        #     return False

        # epsilon = self.monitor_service.TRIGGER_PRICE_EPSILON
        # if trigger_condition == "above":
        #     return current_price + epsilon >= trigger_price
        # if trigger_condition == "below":
        #     return current_price <= trigger_price + epsilon

        # logger.warning(
        #     "Unknown trigger_condition: %s for order %s",
        #     trigger_condition,
        #     order_id,
        # )
        # return False

        return False

    def _load_model_registry(self) -> None:
        self._model_registry = {}
        self._artifact_dir.mkdir(parents=True, exist_ok=True)

        self._preload_bucket_artifacts()

        for artifact_path in sorted(self._artifact_dir.glob("*.joblib")):
            strategy_name = artifact_path.stem.lower()
            bundle = self._load_artifact_bundle(artifact_path)
            if bundle is None:
                continue
            self._model_registry[strategy_name] = bundle

        logger.info(
            "Loaded %d crypto model artifacts from %s",
            len(self._model_registry),
            self._artifact_dir,
        )

    def _preload_bucket_artifacts(self) -> None:
        if not object_storage_service.is_configured():
            return

        try:
            rows = database_service.execute_query(
                """
                SELECT strat_name, artifact_storage_key
                FROM (
                    SELECT
                        strat_name,
                        artifact_storage_key,
                        ROW_NUMBER() OVER (
                            PARTITION BY strat_name
                            ORDER BY default_create_dt DESC
                        ) AS row_num
                    FROM strategy
                    WHERE strat_name LIKE %s
                      AND artifact_storage_key IS NOT NULL
                ) ranked
                WHERE row_num = 1
                """,
                (f"%{self.STRAT_NAME_SEGMENT}%",),
                fetch_all=True,
            ) or []
        except Exception as exc:
            logger.error("Failed to query crypto model artifacts from strategy table: %s", exc)
            return

        for row in rows:
            strategy_name = str(row.get("strat_name") or "").strip().lower()
            artifact_storage_key = str(row.get("artifact_storage_key") or "").strip()
            if not strategy_name or not artifact_storage_key:
                continue

            artifact_path = self._artifact_dir / f"{strategy_name}.joblib"
            try:
                object_storage_service.download_to_path(artifact_storage_key, artifact_path)
            except Exception as exc:
                logger.error(
                    "Failed to preload crypto model artifact for strat_name=%s from key=%s: %s",
                    strategy_name,
                    artifact_storage_key,
                    exc,
                )
                continue

    def _load_bundle_for_strategy_name(
        self,
        strategy_name: str,
        user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        artifact_path = self._artifact_dir / f"{strategy_name}.joblib"
        if not artifact_path.exists() and not self._ensure_local_artifact(strategy_name, user_id):
            return None

        bundle = self._load_artifact_bundle(artifact_path)
        if bundle is None:
            return None

        self._model_registry[strategy_name] = bundle
        logger.info(
            "Loaded crypto model artifact on demand for strat_name=%s from %s",
            strategy_name,
            artifact_path,
        )
        return bundle

    def _resolve_artifact_storage_key(
        self,
        strategy_name: str,
        user_id: Optional[str],
    ) -> Optional[str]:
        row = database_service.execute_query(
            """
            SELECT artifact_storage_key
            FROM strategy
            WHERE strat_name = %s
              AND (user_id = %s OR user_id IS NULL)
            ORDER BY
                CASE WHEN user_id = %s THEN 0 ELSE 1 END,
                default_create_dt DESC
            LIMIT 1
            """,
            (strategy_name, user_id, user_id),
            fetch_one=True,
        )
        if not row:
            return None
        return row.get("artifact_storage_key")

    def _ensure_local_artifact(self, strategy_name: str, user_id: Optional[str] = None) -> bool:
        if not object_storage_service.is_configured():
            return False

        artifact_storage_key = self._resolve_artifact_storage_key(strategy_name, user_id)
        if not artifact_storage_key:
            logger.warning(
                "No artifact_storage_key found for strat_name=%s user_id=%s",
                strategy_name,
                user_id,
            )
            return False

        artifact_path = self._artifact_dir / f"{strategy_name}.joblib"
        try:
            object_storage_service.download_to_path(artifact_storage_key, artifact_path)
        except Exception as exc:
            logger.error(
                "Failed to cache crypto model artifact for strat_name=%s from key=%s: %s",
                strategy_name,
                artifact_storage_key,
                exc,
            )
            return False

        logger.info(
            "Downloaded crypto model artifact for strat_name=%s to %s",
            strategy_name,
            artifact_path,
        )
        return True

    def _load_artifact_bundle(self, artifact_path: Path) -> Optional[Dict[str, Any]]:
        try:
            bundle = joblib.load(artifact_path)
        except Exception as exc:
            logger.error("Failed to load crypto model artifact %s: %s", artifact_path, exc)
            return None

        if not isinstance(bundle, dict):
            logger.error("Crypto model artifact %s is not a dict bundle", artifact_path)
            return None

        required_keys = {"model", "feature_columns", "model_name"}
        missing_keys = sorted(required_keys - set(bundle))
        if missing_keys:
            logger.error(
                "Crypto model artifact %s is missing required keys: %s",
                artifact_path,
                missing_keys,
            )
            return None

        feature_columns = bundle.get("feature_columns")
        if not isinstance(feature_columns, list) or not feature_columns or not all(
            isinstance(column, str) and column for column in feature_columns
        ):
            logger.error(
                "Crypto model artifact %s has invalid feature_columns",
                artifact_path,
            )
            return None

        model = bundle.get("model")
        if not hasattr(model, "predict_proba"):
            logger.error(
                "Crypto model artifact %s model does not implement predict_proba",
                artifact_path,
            )
            return None

        normalized = dict(bundle)
        normalized["feature_columns"] = feature_columns
        normalized["artifact_path"] = str(artifact_path)
        return normalized

    @classmethod
    def supports_order(cls, order: Dict[str, Any]) -> bool:
        strat_name = str(order.get("strat_name") or "").strip().lower()
        return cls.STRAT_NAME_SEGMENT in strat_name

    @classmethod
    def _strategy_name_from_order(cls, order: Dict[str, Any]) -> Optional[str]:
        strat_name = str(order.get("strat_name") or "").strip().lower()
        return strat_name or None

    @staticmethod
    def _normalize_outcome(order: Dict[str, Any]) -> Optional[int]:
        raw = str(order.get("outcome") or "").strip().lower()
        if raw in {"yes", "up"}:
            return 1
        if raw in {"no", "down"}:
            return 0
        return None

    def _build_feature_frame(
        self,
        coin: str,
        feature_columns: list[str],
    ) -> Optional[pd.DataFrame]:
        snapshot = self.monitor_service.crypto_features_by_symbol.get(coin)
        if not snapshot:
            logger.warning("No crypto feature snapshot available for coin=%s", coin)
            return None

        missing_columns = [column for column in feature_columns if column not in snapshot]
        if missing_columns:
            logger.warning(
                "Snapshot for coin=%s is missing required model features: %s",
                coin,
                missing_columns,
            )
            return None

        null_columns = [
            column for column in feature_columns if snapshot.get(column) is None
        ]
        if null_columns:
            logger.warning(
                "Snapshot for coin=%s has null model features: %s",
                coin,
                null_columns,
            )
            return None

        row = {column: snapshot[column] for column in feature_columns}
        return pd.DataFrame([row], columns=feature_columns)

    @staticmethod
    def _predict_prob_up(model: Any, feature_frame: pd.DataFrame) -> Optional[float]:
        try:
            probabilities = model.predict_proba(feature_frame)
        except Exception as exc:
            logger.error("Crypto model predict_proba failed: %s", exc, exc_info=True)
            return None

        if len(probabilities) != 1:
            logger.error("Crypto model returned unexpected batch size: %s", len(probabilities))
            return None

        row = probabilities[0]
        try:
            if len(row) != 2:
                logger.error("Crypto model returned %s probabilities, expected 2", len(row))
                return None
            return float(row[1])
        except (TypeError, ValueError, IndexError) as exc:
            logger.error("Crypto model probability output is invalid: %s", exc)
            return None

    def _should_start_order(self, order: Dict[str, Any]) -> bool:
        strategy_name = self._strategy_name_from_order(order)
        if not strategy_name:
            logger.warning("Order %s has invalid strat_name=%r", order.get("id"), order.get("strat_name"))
            return False

        bundle = self._model_registry.get(strategy_name)
        if bundle is None:
            bundle = self._load_bundle_for_strategy_name(strategy_name, order.get("user_id"))
        if bundle is None:
            logger.warning("No crypto model artifact loaded for strat_name=%s", strategy_name)
            return False


        coin = self._coin_from_strategy_name(strategy_name)
        if not coin:
            logger.warning(
                "Crypto model artifact for strat_name=%s does not define a coin",
                strategy_name,
            )
            return False

        expected_class = self._normalize_outcome(order)
        if expected_class is None:
            logger.warning(
                "Order %s has unsupported outcome=%r for crypto model strategy",
                order.get("id"),
                order.get("outcome"),
            )
            return False

        feature_frame = self._build_feature_frame(coin, bundle["feature_columns"])
        if feature_frame is None:
            return False

        prob_up = self._predict_prob_up(bundle["model"], feature_frame)
        if prob_up is None:
            return False

        selected_probability = prob_up if expected_class == 1 else 1.0 - prob_up
        threshold = self._default_threshold

        logger.info(
            "Crypto model decision order=%s strat_name=%s coin=%s model=%s expected_class=%s prob_up=%s selected_prob=%s threshold=%s",
            order.get("id"),
            strategy_name,
            coin,
            bundle.get("model_name"),
            expected_class,
            f"{prob_up:.4f}",
            f"{selected_probability:.4f}",
            f"{threshold:.4f}",
        )
        return selected_probability >= threshold

    def _mark_started(self, order: Dict[str, Any], relevant_price: float) -> bool:
        order_id = order.get("id")
        if not self.monitor_service._mark_order_as_started(order_id, float(relevant_price)):
            return False
        order["status"] = "started"
        order["current_price_snapshot"] = float(relevant_price)
        if self.monitor_service._loaded_orders_count > 0:
            self.monitor_service._loaded_orders_count -= 1
        return True

    def _cancel_loaded_order(self, order: Dict[str, Any]) -> bool:
        order_id = order.get("id")
        if not self.monitor_service._cancel_order_if_loaded(order_id):
            return False
        self.monitor_service._remove_order_from_index(order_id, order)
        if self.monitor_service._loaded_orders_count > 0:
            self.monitor_service._loaded_orders_count -= 1
        return True

    async def promote_loaded_order(
        self,
        order: Dict[str, Any],
        price_data: Dict[str, Any],
    ) -> None:
        expires_at = order.get("expires_at")
        monitor_interval = order.get("monitor_interval")
        expires_at_utc = (
            self.monitor_service._as_utc(expires_at) if expires_at is not None else None
        )
        now_utc = datetime.now(timezone.utc)

        if not OrderUtils.monitor_window_started(
            expires_at_utc=expires_at_utc,
            monitor_interval=monitor_interval,
            now_utc=now_utc,
        ):
            return

        price_data_for_order = OrderUtils.get_price_by_token(
            price_data, order.get("token_id")
        )
        relevant_price = OrderUtils.get_price_by_side(price_data_for_order, order)
        if relevant_price is None:
            return

        if self._should_start_order(order):
            self._mark_started(order, float(relevant_price))
            return

        self._cancel_loaded_order(order)
    
    def generate_strategy_orders(self, strategy_row: Dict[str, Any]) -> None:
        user_id = strategy_row.get("user_id")
        strat_id = strategy_row.get("strat_instance_id")
        strat_name = str(strategy_row.get("strat_name") or "").strip().lower()
        expires_at = strategy_row.get("expire_dt")
        interval = strategy_row.get("monitor_interval")
        order_size_usdc = float(strategy_row.get("order_size_usdc") or 1.0)
        last_order_expires_at = strategy_row.get("last_order_expires_at")

        market_slug, _, _, market_expires_at, _ = self.define_market_props(
            last_order_expires_at,
            strat_name,
        )
        token_pair = self.define_market_tokens(market_slug)
        if token_pair is None:
            return
        yes_token, no_token = token_pair

        if expires_at and expires_at < market_expires_at:
            return

        future_orders_service.create_future_order(
            outcome="up",
            user_id=user_id,
            token_id=yes_token,
            side="BUY",
            order_size_usdc=order_size_usdc,
            market_slug=market_slug,
            expires_at=market_expires_at,
            monitor_interval=interval,
            strat_name=strat_name,
            strat_id=strat_id,
        )
        future_orders_service.create_future_order(
            outcome="down",
            user_id=user_id,
            token_id=no_token,
            side="BUY",
            order_size_usdc=order_size_usdc,
            market_slug=market_slug,
            expires_at=market_expires_at,
            monitor_interval=interval,
            strat_name=strat_name,
            strat_id=strat_id,
        )

        logger.info(
            "Generated strategy orders for market %s for user %s with strat_name %s",
            market_slug,
            user_id,
            strat_name,
        )
