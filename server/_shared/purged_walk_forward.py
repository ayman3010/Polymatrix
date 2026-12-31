from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterator

import numpy as np
import pandas as pd
from sklearn.model_selection import BaseCrossValidator
from sklearn.utils.validation import _num_samples


DEFAULT_TARGET_HORIZON_MS = 300_000
DEFAULT_TEST_SIZE = 0.2
TIMESTAMP_COLUMN = "5m_timestamp"


def infer_sampling_interval_ms(
    frame: pd.DataFrame,
    timestamp_col: str = TIMESTAMP_COLUMN,
) -> int:
    """Infer dataset cadence from strictly positive timestamp deltas."""
    if timestamp_col not in frame.columns:
        raise KeyError(f"Frame is missing required timestamp column: {timestamp_col}")

    timestamps = frame[timestamp_col].astype("int64").to_numpy()
    if len(timestamps) < 2:
        raise ValueError("Need at least two rows to infer dataset cadence")

    deltas = np.diff(timestamps)
    positive_deltas = deltas[deltas > 0]
    if positive_deltas.size == 0:
        raise ValueError("Could not infer cadence because timestamps never increase")

    return int(np.median(positive_deltas))


def infer_embargo_rows(
    frame: pd.DataFrame,
    embargo_ms: int = DEFAULT_TARGET_HORIZON_MS,
    timestamp_col: str = TIMESTAMP_COLUMN,
) -> int:
    cadence_ms = infer_sampling_interval_ms(frame, timestamp_col=timestamp_col)
    return max(1, math.ceil(embargo_ms / cadence_ms))


@dataclass(frozen=True)
class EmbargoedSplit:
    train_df: pd.DataFrame
    test_df: pd.DataFrame
    embargo_rows: int
    cadence_ms: int
    split_index: int
    train_end_index: int


def split_train_test_with_embargo(
    frame: pd.DataFrame,
    *,
    test_size: float = DEFAULT_TEST_SIZE,
    embargo_ms: int = DEFAULT_TARGET_HORIZON_MS,
    timestamp_col: str = TIMESTAMP_COLUMN,
) -> EmbargoedSplit:
    """Split a time-ordered frame into train/test blocks with an embargo gap."""
    if frame.empty:
        raise ValueError("Cannot split an empty frame")
    if not 0 < test_size < 1:
        raise ValueError(f"test_size must be between 0 and 1, got {test_size}")

    ordered = frame.sort_values(timestamp_col).reset_index(drop=True)
    cadence_ms = infer_sampling_interval_ms(ordered, timestamp_col=timestamp_col)
    embargo_rows = infer_embargo_rows(
        ordered,
        embargo_ms=embargo_ms,
        timestamp_col=timestamp_col,
    )

    split_index = int(len(ordered) * (1 - test_size))
    split_index = max(1, min(split_index, len(ordered) - 1))
    train_end_index = split_index - embargo_rows
    if train_end_index <= 0:
        raise ValueError(
            "Not enough rows to create an embargoed train/test split. "
            f"rows={len(ordered)} split_index={split_index} embargo_rows={embargo_rows}"
        )

    train_df = ordered.iloc[:train_end_index].copy()
    test_df = ordered.iloc[split_index:].copy()
    if test_df.empty:
        raise ValueError("Embargoed split left no test rows")

    return EmbargoedSplit(
        train_df=train_df,
        test_df=test_df,
        embargo_rows=embargo_rows,
        cadence_ms=cadence_ms,
        split_index=split_index,
        train_end_index=train_end_index,
    )


def build_non_overlapping_benchmark_frame(
    frame: pd.DataFrame,
    *,
    horizon_ms: int = DEFAULT_TARGET_HORIZON_MS,
    timestamp_col: str = TIMESTAMP_COLUMN,
) -> pd.DataFrame:
    """Thin a frame to 5-minute-spaced rows for a lower-autocorrelation benchmark."""
    if frame.empty:
        return frame.copy()

    ordered = frame.sort_values(timestamp_col).reset_index(drop=True)
    timestamps = ordered[timestamp_col].astype("int64")
    boundary_mask = (timestamps % horizon_ms) == 0
    if boundary_mask.any():
        return ordered.loc[boundary_mask].reset_index(drop=True)

    step_rows = max(1, math.ceil(horizon_ms / infer_sampling_interval_ms(ordered, timestamp_col)))
    return ordered.iloc[::step_rows].reset_index(drop=True)


class PurgedWalkForwardSplit(BaseCrossValidator):
    """Expanding-window CV with an embargo gap before each validation fold."""

    def __init__(
        self,
        *,
        n_splits: int = 5,
        embargo_rows: int = 1,
        test_size: int | None = None,
        max_train_size: int | None = None,
    ) -> None:
        if n_splits < 2:
            raise ValueError(f"n_splits must be at least 2, got {n_splits}")
        if embargo_rows < 0:
            raise ValueError(f"embargo_rows must be >= 0, got {embargo_rows}")
        if test_size is not None and test_size <= 0:
            raise ValueError(f"test_size must be positive, got {test_size}")

        self.n_splits = n_splits
        self.embargo_rows = embargo_rows
        self.test_size = test_size
        self.max_train_size = max_train_size

    def get_n_splits(self, X=None, y=None, groups=None) -> int:
        return self.n_splits

    def split(self, X, y=None, groups=None) -> Iterator[tuple[np.ndarray, np.ndarray]]:
        n_samples = _num_samples(X)
        if self.n_splits + 1 > n_samples:
            raise ValueError(
                f"Cannot have number of folds={self.n_splits + 1} greater than number of samples={n_samples}"
            )

        test_size = self.test_size or n_samples // (self.n_splits + 1)
        if test_size == 0:
            raise ValueError(
                f"Too few samples={n_samples} for n_splits={self.n_splits}; computed test_size=0"
            )

        indices = np.arange(n_samples)
        test_starts = range(n_samples - self.n_splits * test_size, n_samples, test_size)

        for test_start in test_starts:
            train_end = test_start - self.embargo_rows
            if train_end <= 0:
                raise ValueError(
                    "Not enough rows for purged walk-forward CV with the current embargo. "
                    f"n_samples={n_samples} test_start={test_start} embargo_rows={self.embargo_rows}"
                )

            train_start = 0
            if self.max_train_size is not None and train_end > self.max_train_size:
                train_start = train_end - self.max_train_size

            yield indices[train_start:train_end], indices[test_start : test_start + test_size]
