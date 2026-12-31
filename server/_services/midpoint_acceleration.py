"""Constant-cost rolling midpoint velocity and acceleration estimate."""
from __future__ import annotations

from collections import deque
from decimal import Decimal
from typing import Deque, Optional, Tuple


class RollingMidpointAcceleration:
    """Fit a quadratic to every distinct-timestamp midpoint in one horizon."""

    def __init__(self, horizon_seconds):
        self.horizon = Decimal(str(horizon_seconds))
        self.samples: Deque[Tuple[Decimal, Decimal]] = deque()
        self.origin: Optional[Decimal] = None
        self._x = [Decimal(0)] * 5
        self._xy = [Decimal(0)] * 3

    def clear(self) -> None:
        self.samples.clear()
        self.origin = None
        self._x = [Decimal(0)] * 5
        self._xy = [Decimal(0)] * 3

    def __len__(self) -> int:
        return len(self.samples)

    def __getitem__(self, index):
        return self.samples[index]

    def _adjust(self, timestamp: Decimal, value: Decimal, sign: int) -> None:
        x = timestamp - self.origin
        power = Decimal(1)
        delta = Decimal(sign)
        for degree in range(5):
            self._x[degree] += delta * power
            if degree < 3:
                self._xy[degree] += delta * power * value
            power *= x

    def record(self, timestamp, value) -> None:
        timestamp, value = Decimal(str(timestamp)), Decimal(str(value))
        if self.samples and timestamp < self.samples[-1][0]:
            self.clear()
        if self.origin is None:
            self.origin = timestamp
        if self.samples and timestamp == self.samples[-1][0]:
            old_timestamp, old_value = self.samples.pop()
            self._adjust(old_timestamp, old_value, -1)
        self.samples.append((timestamp, value))
        self._adjust(timestamp, value, 1)

        boundary = timestamp - self.horizon
        # Retain one causal anchor at or before the boundary. All later ticks
        # remain in the regression, so update cost stays constant on dense feeds.
        while len(self.samples) >= 2 and self.samples[1][0] <= boundary:
            old_timestamp, old_value = self.samples.popleft()
            self._adjust(old_timestamp, old_value, -1)

    @staticmethod
    def _solve(matrix):
        size = len(matrix)
        for column in range(size):
            pivot = max(range(column, size), key=lambda row: abs(matrix[row][column]))
            if not matrix[pivot][column]:
                return None
            matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
            scale = matrix[column][column]
            matrix[column] = [value / scale for value in matrix[column]]
            for row in range(size):
                if row == column:
                    continue
                scale = matrix[row][column]
                if scale:
                    matrix[row] = [left - scale * right
                                   for left, right in zip(matrix[row], matrix[column])]
        return tuple(row[-1] for row in matrix)

    def movement(self, timestamp):
        """Return endpoint velocity and acceleration in cents/s and cents/s²."""
        timestamp = Decimal(str(timestamp))
        if not self.samples or self.samples[-1][0] != timestamp:
            return None
        boundary = timestamp - self.horizon
        anchor_time, anchor_value = self.samples[0]
        if anchor_time > boundary or len(self.samples) < 3:
            return None

        sums_x, sums_xy = self._x.copy(), self._xy.copy()
        if anchor_time < boundary:
            anchor_x = anchor_time - self.origin
            boundary_x = boundary - self.origin
            old_power = new_power = Decimal(1)
            for degree in range(5):
                sums_x[degree] += new_power - old_power
                if degree < 3:
                    sums_xy[degree] += (new_power - old_power) * anchor_value
                old_power *= anchor_x
                new_power *= boundary_x

        coefficients = self._solve([
            [sums_x[0], sums_x[1], sums_x[2], sums_xy[0]],
            [sums_x[1], sums_x[2], sums_x[3], sums_xy[1]],
            [sums_x[2], sums_x[3], sums_x[4], sums_xy[2]],
        ])
        if coefficients is None:
            return None
        _, linear, quadratic = coefficients
        endpoint_x = timestamp - self.origin
        velocity = linear + Decimal(2) * quadratic * endpoint_x
        acceleration = Decimal(2) * quadratic
        # Decimal division is finite precision; normalize numerical dust so a
        # mathematically flat path still satisfies the existing zero threshold.
        if abs(velocity) < Decimal("1e-18"):
            velocity = Decimal(0)
        if abs(acceleration) < Decimal("1e-18"):
            acceleration = Decimal(0)
        return velocity, acceleration
