"""Service for validating and uploading .joblib model bundles."""

import io
import re
import warnings
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path
from typing import Any

import joblib
import pandas as pd
from _core.database_service import database_service
from _core.object_storage_service import object_storage_service
from _shared.crypto_model_features import FEATURE_FIELDS as CRYPTO_MODEL_FEATURE_FIELDS
from _shared.purged_walk_forward import (
    DEFAULT_TARGET_HORIZON_MS,
    DEFAULT_TEST_SIZE,
    split_train_test_with_embargo,
)


class ModelValidationInputError(ValueError):
    """Raised for malformed request inputs (maps to HTTP 400)."""


class ModelValidationContentError(ValueError):
    """Raised when the file content fails semantic validation (maps to HTTP 422)."""


class ModelValidationService:
    """Handles validation and upload of .joblib model bundle files."""

    REQUIRED_MODEL_BUNDLE_KEYS = {
        "model",
        "feature_columns",
        "target_column",
        "model_name",
        "strategy_name",
        "coin",
        "trained_at_utc",
    }

    FEATURE_FIELDS = CRYPTO_MODEL_FEATURE_FIELDS
    EVALUATION_TEST_SIZE = DEFAULT_TEST_SIZE
    EVALUATION_EMBARGO_MS = DEFAULT_TARGET_HORIZON_MS

    ARTIFACTS_BASE = Path(__file__).parent.parent / "_workers" / "model_artifacts"
    DATASETS_BASE = Path(__file__).parent.parent / "backtesting" / "coin_feature_datasets"

    @staticmethod
    def _normalize_coin_symbol(raw_coin: Any) -> str:
        coin = str(raw_coin or "").strip().lower()
        if not coin:
            return ""
        return coin if coin.endswith("usdt") else f"{coin}usdt"

    @classmethod
    def _infer_dataset_path(cls, bundle: dict, filename: str) -> Path | None:
        stem = filename[: -len(".joblib")] if filename.endswith(".joblib") else filename
        bundle_coin = cls._normalize_coin_symbol(bundle.get("coin"))

        inferred_coin = ""
        match = re.search(r"_crypto_model_([a-z0-9]+)", stem.lower())
        if match:
            inferred_coin = cls._normalize_coin_symbol(match.group(1))

        dataset_coin = bundle_coin or inferred_coin
        if not dataset_coin:
            return None

        dataset_path = cls.DATASETS_BASE / f"{dataset_coin}_5m_features.csv"
        if not dataset_path.exists():
            return None

        return dataset_path

    def _load_bundle(self, file_bytes: bytes) -> dict:
        """Load and validate the basic structure of a joblib bundle.

        Returns the bundle dict.
        Raises ModelValidationContentError on failure.
        """
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                bundle = joblib.load(io.BytesIO(file_bytes))
        except Exception:
            raise ModelValidationContentError("File could not be read as a valid joblib model")

        if not isinstance(bundle, dict):
            raise ModelValidationContentError("Model bundle must be a dictionary")

        return bundle

    @staticmethod
    def _normalize_feature_columns(raw_feature_columns: Any) -> list[str]:
        if not isinstance(raw_feature_columns, Iterable) or isinstance(raw_feature_columns, (str, bytes)):
            raise ModelValidationContentError("Model bundle 'feature_columns' must be a list of column names")

        feature_columns = list(raw_feature_columns)
        if not feature_columns or not all(isinstance(column, str) and column for column in feature_columns):
            raise ModelValidationContentError("Model bundle 'feature_columns' must contain non-empty strings")

        return feature_columns

    def _validate_bundle(self, bundle: dict) -> dict:
        if "feature_columns" not in bundle:
            raise ModelValidationContentError("Model bundle is missing 'feature_columns'")

        feature_columns = self._normalize_feature_columns(bundle["feature_columns"])
        invalid_columns = [column for column in feature_columns if column not in self.FEATURE_FIELDS]

        return {
            "valid": len(invalid_columns) == 0,
            "feature_columns": feature_columns,
            "invalid_columns": invalid_columns,
        }

    @staticmethod
    def _filter_to_last_24_hours(dataset: pd.DataFrame, dataset_name: str) -> pd.DataFrame:
        if "5m_timestamp" not in dataset.columns:
            raise ModelValidationContentError(
                f"Dataset {dataset_name} is missing required column: ['5m_timestamp']"
            )

        timestamps = pd.to_datetime(dataset["5m_timestamp"], unit="ms", errors="coerce", utc=True)
        valid_mask = timestamps.notna()
        if not valid_mask.any():
            raise ModelValidationContentError(
                f"Dataset {dataset_name} has no valid 5m_timestamp values"
            )

        latest_timestamp = timestamps[valid_mask].max()
        window_start = latest_timestamp - timedelta(hours=24)
        recent_mask = valid_mask & (timestamps >= window_start)
        recent_dataset = dataset.loc[recent_mask].copy()
        recent_dataset["5m_timestamp"] = timestamps.loc[recent_mask]
        return recent_dataset

    def _run_accuracy_test(self, bundle: dict, feature_columns: list[str], filename: str) -> dict:
        model = bundle.get("model")
        if model is None or not hasattr(model, "predict"):
            raise ModelValidationContentError("Model bundle is missing a usable 'model'")

        target_column = bundle.get("target_column")
        if not isinstance(target_column, str) or not target_column:
            raise ModelValidationContentError("Model bundle is missing 'target_column'")

        dataset_path = self._infer_dataset_path(bundle, filename)
        if dataset_path is None:
            return {
                "ran": False,
                "accuracy": None,
                "dataset": None,
            }

        dataset = pd.read_csv(dataset_path)
        dataset = self._filter_to_last_24_hours(dataset, dataset_path.name)
        missing_columns = [
            column for column in feature_columns + [target_column] if column not in dataset.columns
        ]
        if missing_columns:
            raise ModelValidationContentError(
                f"Dataset {dataset_path.name} is missing required columns: {missing_columns}"
            )

        test_df = dataset.dropna(subset=feature_columns + [target_column]).copy()
        if test_df.empty:
            raise ModelValidationContentError(
                f"Dataset {dataset_path.name} has no usable rows in the last 24 hours after dropping null feature values"
            )

        try:
            split = split_train_test_with_embargo(
                test_df,
                test_size=self.EVALUATION_TEST_SIZE,
                embargo_ms=self.EVALUATION_EMBARGO_MS,
            )
        except ValueError as exc:
            raise ModelValidationContentError(
                f"Dataset {dataset_path.name} does not have enough usable recent rows for embargoed evaluation: {exc}"
            ) from exc

        test_df = split.test_df

        try:
            predictions = model.predict(test_df[feature_columns])
        except Exception as exc:
            raise ModelValidationContentError(
                f"Model inference failed on dataset {dataset_path.name}: {exc}"
            ) from exc

        accuracy = float((predictions == test_df[target_column]).mean())
        dataset_coin = dataset_path.stem.replace("_5m_features", "")

        return {
            "ran": True,
            "accuracy": accuracy,
            "dataset": {
                "name": dataset_path.name,
                "coin": dataset_coin,
                "rows_evaluated": int(len(test_df)),
            },
        }

    def validate(self, file_bytes: bytes, filename: str) -> dict:
        """Validate a .joblib model bundle's feature columns.

        Args:
            file_bytes: Raw bytes of the uploaded file.
            filename:   Original filename (must end with .joblib).

        Returns:
            A dict with keys ``valid``, ``feature_columns``, and
            ``invalid_columns``.

        Raises:
            ModelValidationInputError:   For bad request input (e.g. wrong extension).
            ModelValidationContentError: For semantic/content failures.
        """
        if not filename.endswith(".joblib"):
            raise ModelValidationInputError("File must be a .joblib file")

        bundle = self._load_bundle(file_bytes)
        validation_result = self._validate_bundle(bundle)

        if validation_result["valid"]:
            validation_result["accuracy_test"] = self._run_accuracy_test(
                bundle,
                validation_result["feature_columns"],
                filename,
            )

        return validation_result

    def upload(self, file_bytes: bytes, filename: str, title: str, description: str, user_id: str) -> dict:
        """Validate and persist a .joblib model bundle as a strategy template.

        Args:
            file_bytes:   Raw bytes of the uploaded file.
            filename:     Original filename (must end with .joblib).
            title:        Display title for the strategy.
            description:  Description of the strategy.
            user_id:      ID of the authenticated user.

        Returns:
            A dict representing the newly created strategy row.

        Raises:
            ModelValidationInputError:   For bad request input (e.g. wrong extension, empty name).
            ModelValidationContentError: For semantic/content failures in the bundle.
        """
        if not filename.endswith(".joblib"):
            raise ModelValidationInputError("File must be a .joblib file")

        strat_name = filename[: -len(".joblib")]
        if not strat_name:
            raise ModelValidationInputError("File name is invalid")

        bundle = self._load_bundle(file_bytes)

        missing_keys = self.REQUIRED_MODEL_BUNDLE_KEYS - set(bundle.keys())
        if missing_keys:
            raise ModelValidationContentError(
                f"Model bundle is missing required keys: {', '.join(sorted(missing_keys))}"
            )

        artifact_storage_key = None
        if object_storage_service.is_configured():
            artifact_storage_key = object_storage_service.build_artifact_key(filename)
            object_storage_service.upload_bytes(
                file_bytes,
                artifact_storage_key,
                content_type="application/octet-stream",
            )
        else:
            self.ARTIFACTS_BASE.mkdir(parents=True, exist_ok=True)
            artifact_path = self.ARTIFACTS_BASE / filename
            artifact_path.write_bytes(file_bytes)

        database_service.execute_query(
            """
            INSERT INTO strategy (strat_name, user_id, title, description, artifact_storage_key)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (strat_name, user_id, title, description, artifact_storage_key),
        )

        row = database_service.execute_query(
            """
            SELECT strat_id, strat_name, user_id, title, description,
                   artifact_storage_key,
                   default_low_bound, default_high_bound,
                   default_monitor_interval, default_trigger_price,
                   default_order_size_usdc
            FROM strategy WHERE strat_name = %s
            """,
            (strat_name,),
            fetch_one=True,
        )

        return dict(row)


model_validation_service = ModelValidationService()
