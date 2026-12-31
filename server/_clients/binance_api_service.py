"""Binance API service for fetching cryptocurrency market data and option pricing."""

import math
from datetime import datetime
from typing import Dict, Any

import requests
import numpy as np


def _norm_cdf(x: float) -> float:
    """Standard normal CDF via math.erf — no scipy dependency."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


class BinanceAPIService:
    """Service for interacting with Binance API endpoints for spot and options data."""

    BASE_URL_SPOT = "https://api.binance.com/api/v3"
    BASE_URL_OPTIONS = "https://eapi.binance.com/eapi/v1"
    DEFAULT_TIMEOUT = 10

    def __init__(self):
        """Initialize Binance API service."""
        pass

    def get_spot_price(self, symbol: str = "BTCUSDT") -> float:
        """
        Get current spot price for a trading pair.
        """
        # Try Binance first
        try:
            url = f"{self.BASE_URL_SPOT}/ticker/price"
            response = requests.get(
                url,
                params={"symbol": symbol},
                timeout=self.DEFAULT_TIMEOUT
            )
            response.raise_for_status()
            return float(response.json()["price"])
        except Exception as e:
            # If it's a 451 or any other connection error in production
            print(f"[BinanceAPIService] Binance spot price failed for {symbol}: {e}. Trying fallback...")
            return self._get_spot_price_coingecko(symbol)

    def _get_spot_price_coingecko(self, symbol: str) -> float:
        """Fallback to CoinGecko API for spot price when Binance is blocked."""
        # Map Binance symbols to CoinGecko IDs
        symbol_map = {
            "BTCUSDT": "bitcoin",
            "ETHUSDT": "ethereum",
            "BNBUSDT": "binancecoin",
            "SOLUSDT": "solana",
        }
        coin_id = symbol_map.get(symbol, "bitcoin")
        
        try:
            url = f"https://api.coingecko.com/api/v3/simple/price"
            response = requests.get(
                url,
                params={"ids": coin_id, "vs_currencies": "usd"},
                timeout=self.DEFAULT_TIMEOUT
            )
            response.raise_for_status()
            data = response.json()
            return float(data[coin_id]["usd"])
        except Exception as e:
            print(f"CoinGecko fallback also failed: {e}")
            # Last resort: return a reasonable default for BTC
            if "BTC" in symbol:
                return 95000.0  # Approximate BTC price
            elif "ETH" in symbol:
                return 3500.0
            return 0.0

    def get_klines(self, symbol: str, interval: str, limit: int) -> list:
        """
        Get kline/candlestick data for a symbol.

        Args:
            symbol: Trading pair symbol
            interval: Kline interval (1m, 5m, 15m, 1h, 4h, 1d)
            limit: Number of klines to fetch

        Returns:
            List of kline data

        Raises:
            requests.HTTPError: If API request fails
        """
        try:
            url = f"{self.BASE_URL_SPOT}/klines"
            params = {
                "symbol": symbol,
                "interval": interval,
                "limit": limit
            }
            response = requests.get(url, params=params, timeout=self.DEFAULT_TIMEOUT)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.HTTPError as e:
            if e.response.status_code == 451:
                # Return empty list - caller should handle gracefully
                print(f"Binance klines blocked (451), returning empty data")
                return []
            raise

    def calculate_realized_volatility(
        self,
        symbol: str,
        interval: str = "1h",
        limit: int = 168
    ) -> float:
        """
        Calculate realized volatility from historical price data.

        Args:
            symbol: Trading pair symbol
            interval: Kline interval for calculation
            limit: Number of periods to analyze

        Returns:
            Annualized realized volatility
        """
        data = self.get_klines(symbol, interval, limit)
        
        # If no data (e.g., Binance blocked), return a reasonable default volatility
        if not data or len(data) < 2:
            print("No kline data available, using default volatility of 0.65")
            return 0.65  # Reasonable BTC volatility estimate
        
        closes = np.array([float(kline[4]) for kline in data])
        log_returns = np.diff(np.log(closes))

        # Annualization factors based on interval
        annualization_factors = {
            "1m": 525600,   # minutes per year
            "5m": 105120,
            "15m": 35040,
            "1h": 8760,     # hours per year
            "4h": 2190,
            "1d": 365       # days per year
        }

        annualization = annualization_factors.get(interval, 365)
        return float(np.std(log_returns) * math.sqrt(annualization))

    def get_option_mark_data(
        self,
        underlying: str,
        expiry: str,
        strike: str,
        option_type: str
    ) -> Dict[str, Any]:
        """
        Get option mark price and implied volatility data.
        """
        symbol = f"{underlying}-{expiry}-{strike}-{option_type}"
        print("Fetching option data for symbol:", symbol)
        url = f"{self.BASE_URL_OPTIONS}/mark"

        try:
            response = requests.get(
                url,
                params={"symbol": symbol},
                timeout=self.DEFAULT_TIMEOUT
            )
            response.raise_for_status()
            data = response.json()[0]
            print("Received option data:", data, flush=True)

            # Get spot price
            spot_symbol = f"{underlying}USDT"
            spot = self.get_spot_price(spot_symbol)

            # Calculate time to expiry
            time_to_expiry = self._calculate_year_fraction(expiry)

            return {
                "symbol": symbol,
                "spot": spot,
                "strike": float(strike),
                "T": time_to_expiry,
                "iv": float(data["markIV"]),
                "r": float(data["riskFreeInterest"]),
            }
        except Exception as e:
            print(f"[BinanceAPIService] Binance options mark failed for {symbol}: {e}. Raising for fallback.")
            raise Exception(f"Binance options API error: {e}")

    @staticmethod
    def _calculate_year_fraction(expiry_yymmdd: str) -> float:
        """
        Calculate year fraction from expiry date to now.

        Args:
            expiry_yymmdd: Expiry date in YYMMDD format

        Returns:
            Time to expiry in years (fraction)
        """
        expiry_date = datetime.strptime(expiry_yymmdd, "%y%m%d")
        now = datetime.utcnow()
        seconds_to_expiry = max((expiry_date - now).total_seconds(), 0)
        return seconds_to_expiry / (365 * 24 * 3600)

    @staticmethod
    def calculate_digital_option_prices(
        S: float,
        K: float,
        T: float,
        r: float,
        sigma: float
    ) -> tuple[float, float]:
        """
        Calculate cash-or-nothing digital option prices.

        Args:
            S: Current spot price
            K: Strike price
            T: Time to expiry (years)
            r: Risk-free rate
            sigma: Volatility

        Returns:
            Tuple of (digital_call_price, digital_put_price)
        """
        if T <= 0 or sigma <= 0:
            return 0.0, 0.0

        d2 = (math.log(S / K) + (r - 0.5 * sigma**2) * T) / (sigma * math.sqrt(T))
        discount_factor = math.exp(-r * T)

        digital_call = discount_factor * _norm_cdf(d2)
        digital_put = discount_factor * _norm_cdf(-d2)

        return digital_call, digital_put
