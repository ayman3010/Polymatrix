"""Pricing service for digital and exotic options calculations."""

import math
import numpy as np
from typing import Literal


def _norm_cdf(x: np.ndarray) -> np.ndarray:
    """Standard normal CDF via math.erf — no scipy dependency."""
    x = np.asarray(x, dtype=float)
    return 0.5 * (1.0 + np.vectorize(math.erf)(x / math.sqrt(2.0)))


def _norm_pdf(x: np.ndarray) -> np.ndarray:
    """Standard normal PDF — no scipy dependency."""
    x = np.asarray(x, dtype=float)
    return np.exp(-0.5 * x ** 2) / math.sqrt(2.0 * math.pi)


class PricingService:
    """Service for calculating various option prices and implied volatilities."""

    @staticmethod
    def _calculate_d2(
        S: float | np.ndarray,
        K: float | np.ndarray,
        T: float | np.ndarray,
        r: float,
        sigma: float | np.ndarray
    ) -> np.ndarray:
        """
        Calculate d2 term used in Black-Scholes digital option pricing.

        Args:
            S: Current spot price(s)
            K: Strike price(s)
            T: Time to maturity (years)
            r: Risk-free interest rate
            sigma: Volatility

        Returns:
            d2 value(s)

        Raises:
            ValueError: If inputs are invalid (negative or zero values)
        """
        S = np.asarray(S, dtype=float)
        K = np.asarray(K, dtype=float)
        T = np.asarray(T, dtype=float)
        sigma = np.asarray(sigma, dtype=float)

        if np.any(S <= 0) or np.any(K <= 0):
            raise ValueError("S and K must be > 0")
        if np.any(T <= 0):
            raise ValueError("T must be > 0")
        if np.any(sigma <= 0):
            raise ValueError("sigma must be > 0")

        return (np.log(S / K) + (r - 0.5 * sigma**2) * T) / (sigma * np.sqrt(T))

    @staticmethod
    def digital_option_price(
        S: float | np.ndarray,
        K: float | np.ndarray,
        T: float | np.ndarray,
        r: float,
        sigma: float | np.ndarray,
        option_type: Literal["call", "put"] = "call"
    ) -> float | np.ndarray:
        """
        Calculate cash-or-nothing digital option price using Black-Scholes.

        Args:
            S: Current spot price(s)
            K: Strike price(s)
            T: Time to maturity (years)
            r: Risk-free interest rate
            sigma: Volatility
            option_type: "call" or "put"

        Returns:
            Digital option price(s)

        Raises:
            ValueError: If option_type is invalid
        """
        d2 = PricingService._calculate_d2(S, K, T, r, sigma)
        discount_factor = np.exp(-r * T)
        option_type_lower = option_type.lower()

        if option_type_lower == "call":
            return discount_factor * _norm_cdf(d2)
        elif option_type_lower == "put":
            return discount_factor * _norm_cdf(-d2)
        else:
            raise ValueError("option_type must be 'call' or 'put'")

    @staticmethod
    def digital_option_vega(
        S: float | np.ndarray,
        K: float | np.ndarray,
        T: float | np.ndarray,
        r: float,
        sigma: float | np.ndarray,
        option_type: Literal["call", "put"] = "call",
        per_vol_point: bool = False
    ) -> float | np.ndarray:
        """
        Calculate vega (sensitivity to volatility) for digital option.

        Args:
            S: Current spot price(s)
            K: Strike price(s)
            T: Time to maturity (years)
            r: Risk-free interest rate
            sigma: Volatility
            option_type: "call" or "put"
            per_vol_point: If True, return vega per 1% vol change

        Returns:
            Vega value(s)

        Raises:
            ValueError: If option_type is invalid
        """
        d2 = PricingService._calculate_d2(S, K, T, r, sigma)
        discount_factor = np.exp(-r * T)

        base = discount_factor * _norm_pdf(d2) * (np.sqrt(T) / sigma)
        option_type_lower = option_type.lower()

        if option_type_lower == "call":
            vega = -base
        elif option_type_lower == "put":
            vega = +base
        else:
            raise ValueError("option_type must be 'call' or 'put'")

        return vega * (0.01 if per_vol_point else 1.0)

    @staticmethod
    def digital_implied_volatility(
        S: float,
        K: float,
        T: float,
        r: float,
        market_price: float,
        option_type: Literal["call", "put"] = "call",
        initial_guess: float = 0.3,
        max_iter: int = 100,
        tolerance: float = 1e-8,
        sigma_min: float = 1e-6,
        sigma_max: float = 5.0,
        vega_eps: float = 1e-12,
        damping: float = 1.0
    ) -> float:
        """
        Calculate implied volatility for a digital option using damped Newton-Raphson.

        Args:
            S: Current spot price
            K: Strike price
            T: Time to maturity (years)
            r: Risk-free interest rate
            market_price: Observed market price
            option_type: "call" or "put"
            initial_guess: Starting volatility guess
            max_iter: Maximum iterations
            tolerance: Convergence tolerance
            sigma_min: Minimum volatility bound
            sigma_max: Maximum volatility bound
            vega_eps: Minimum vega threshold
            damping: Damping factor for Newton steps

        Returns:
            Implied volatility, or np.nan if convergence fails
        """
        option_type_lower = option_type.lower()
        discount_factor = float(np.exp(-r * T))

        # Arbitrage bounds: price must be in [0, e^{-rT}]
        if not (0.0 <= market_price <= discount_factor):
            return np.nan

        sigma = float(np.clip(initial_guess, sigma_min, sigma_max))

        for _ in range(max_iter):
            price = float(PricingService.digital_option_price(
                S, K, T, r, sigma, option_type_lower
            ))
            diff = price - market_price

            if abs(diff) < tolerance:
                return sigma

            vega = float(PricingService.digital_option_vega(
                S, K, T, r, sigma, option_type_lower
            ))

            if abs(vega) < vega_eps:
                return np.nan

            step = diff / vega
            sigma_new = sigma - damping * step

            # Enforce bounds
            if not (sigma_min <= sigma_new <= sigma_max):
                damping *= 0.5
                if damping < 1e-6:
                    return np.nan
                continue

            # Check if step improved the solution
            price_new = float(PricingService.digital_option_price(
                S, K, T, r, sigma_new, option_type_lower
            ))
            if abs(price_new - market_price) > abs(diff):
                damping *= 0.5
                if damping < 1e-6:
                    return np.nan
                continue

            sigma = sigma_new

        return np.nan

    @staticmethod
    def price_one_touch(
        S: float,
        B: float,
        T: float,
        r: float,
        sigma: float,
        option_type: Literal["C", "P", "call", "put"]
    ) -> float:
        """
        Calculate American One-Touch option price (cash-at-hit).

        A one-touch option pays out immediately when the barrier is touched.
        - Up-and-Touch (Call): Pays if price rises to barrier B
        - Down-and-Touch (Put): Pays if price falls to barrier B

        Args:
            S: Current asset price
            B: Barrier level
            T: Time to maturity (years)
            r: Risk-free interest rate
            sigma: Volatility
            option_type: 'C'/'call' for Up-and-Touch, 'P'/'put' for Down-and-Touch

        Returns:
            Theoretical price (payout of 1 unit)

        Raises:
            ValueError: If option_type is invalid

        Reference:
            Rubinstein, M., & Reiner, E. (1991). "Breaking Down the Barriers"
        """
        option_type_upper = option_type.upper()

        # Normalize option type
        if option_type_upper in ("CALL", "C"):
            option_type_upper = "C"
        elif option_type_upper in ("PUT", "P"):
            option_type_upper = "P"
        else:
            raise ValueError("option_type must be 'C' (Call/Up) or 'P' (Put/Down)")

        # Immediate payoff checks
        if option_type_upper == "C" and S >= B:
            return 1.0
        if option_type_upper == "P" and S <= B:
            return 1.0

        if T <= 0:
            return 0.0

        # Black-Scholes drift and diffusion coefficients
        mu = r - (sigma**2) / 2
        alpha = mu / (sigma**2)
        beta = np.sqrt(mu**2 + 2 * r * (sigma**2)) / (sigma**2)

        # Direction indicator: +1 for up, -1 for down
        phi = 1 if option_type_upper == "C" else -1

        # Calculate d-terms for barrier option formula
        sqrt_T = np.sqrt(T)
        log_ratio = np.log(S / B)

        d1 = (phi * log_ratio - beta * (sigma**2) * T) / (sigma * sqrt_T)
        d2 = (phi * log_ratio + beta * (sigma**2) * T) / (sigma * sqrt_T)

        # First passage time pricing formula
        term1 = (B / S)**(alpha + beta) * _norm_cdf(d1)
        term2 = (B / S)**(alpha - beta) * _norm_cdf(d2)

        return float(term1 + term2)


# Legacy function wrappers for backwards compatibility
def _d2(S, K, T, r, sigma):
    """Legacy wrapper for _calculate_d2."""
    return PricingService._calculate_d2(S, K, T, r, sigma)


def digital_option_price(S, K, T, r, sigma, option_type="call"):
    """Legacy wrapper for digital_option_price."""
    return PricingService.digital_option_price(S, K, T, r, sigma, option_type)


def digital_option_vega(S, K, T, r, sigma, option_type="call", per_vol_point=False):
    """Legacy wrapper for digital_option_vega."""
    return PricingService.digital_option_vega(S, K, T, r, sigma, option_type, per_vol_point)


def digital_implied_volatility(S, K, T, r, market_price, option_type="call", **kwargs):
    """Legacy wrapper for digital_implied_volatility."""
    return PricingService.digital_implied_volatility(S, K, T, r, market_price, option_type, **kwargs)


def price_one_touch(S, B, T, r, sigma, option_type):
    """Legacy wrapper for price_one_touch."""
    return PricingService.price_one_touch(S, B, T, r, sigma, option_type)
