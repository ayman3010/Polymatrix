"""Market service for market discovery and filtering operations."""

import json
import re
import time
import requests
from datetime import datetime
from typing import Any, Dict, List, Optional
from _clients.market_assets import outcome_asset_ids
from _clients.polymarket_api_service import PolymarketAPIService
from _services.pricing_service import PricingService
from _clients.binance_api_service import BinanceAPIService


class MarketService:
    """Service for market discovery, filtering, and extraction operations."""
    
    def __init__(self, polymarket_api: PolymarketAPIService):
        self.polymarket_api = polymarket_api
        # Market state tracking
        self.open_markets: List[Dict[str, Any]] = []
        self.interest_markets: Dict[str, Dict[str, Any]] = {}
        self.asset_ids: Dict[str, Dict[str, Any]] = {}
        
        # Reuse service instance instead of creating new one each time
        self.binance_service = BinanceAPIService()
        
        # Cache for spot prices (expires after 60 seconds)
        self._spot_price_cache: Dict[str, float] = {}
        self._spot_price_cache_time: Dict[str, float] = {}
        self._cache_ttl = 60  # seconds
        
        # Cache for volatility and risk-free rate
        self._volatility_cache: Dict[str, float] = {}
        self._rfr_cache: Dict[str, float] = {}

    def fetch_open_markets(self) -> None:
        """Fetch all open markets using CLOB API."""
        next_cursor = None
        page_count = 0
        total_count = 0

        while True:
            page_count += 1
            if next_cursor:
                resp = self.polymarket_api.get_markets(next_cursor=next_cursor)
            else:
                resp = self.polymarket_api.get_markets()

            markets = resp.get("data", [])
            open_markets = [m for m in markets if m.get("active") is True]
            self.open_markets.extend(open_markets)
            total_count += len(open_markets)

            next_cursor = resp.get("next_cursor")
            if not next_cursor or str(next_cursor).strip() in {"", "LTE="}:
                break

    def filter_markets_by_keywords(self, keywords: List[str]) -> None:
        """Filter markets by keywords in tags, question, or description."""
        for market in self.open_markets:
            tags = [t.lower() for t in market.get("tags") or []]
            question = market.get("question", "").lower()
            description = market.get("description", "").lower()
            for keyword in keywords:
                kw = keyword.lower()
                if kw in tags or kw in question or kw in description:
                    self.interest_markets[market["condition_id"]] = market

    def extract_tokens(self) -> None:
        """Extract token details from filtered markets."""
        for market in self.interest_markets.values():
            question = market.get("question", "")
            for token in market.get("tokens", []):
                token_id = token.get("token_id")
                if token_id:
                    self.asset_ids[token_id] = {
                        "outcome": token.get("outcome"),
                        "price": token.get("price"),
                        "winner": token.get("winner"),
                        "question": question,
                        "market_slug": market.get("market_slug"),
                        "condition_id": market.get("condition_id"),
                    }
    
    def get_tokens_from_market(self, market_slug: str) -> List[str]:
        """Outcome asset ids of a market by slug (token ids, or position ids on a Protocol V2 market)."""
        market_details = self.polymarket_api.get_market_by_slug(market_slug=market_slug)
        return outcome_asset_ids(market_details or {})
    
    def _get_cached_spot_price(self, symbol: str) -> float:
        """Get spot price with caching to avoid redundant API calls."""
        now = time.time()
        if symbol in self._spot_price_cache:
            if now - self._spot_price_cache_time[symbol] < self._cache_ttl:
                return self._spot_price_cache[symbol]
        
        price = self.binance_service.get_spot_price(symbol)
        self._spot_price_cache[symbol] = price
        self._spot_price_cache_time[symbol] = now
        return price
    
    def _get_option_mark_data_cached(
        self,
        underlying: str,
        expiry: str,
        strike: str,
        option_type: str,
        spot_price: float  # Accept pre-fetched spot price to avoid redundant call
    ) -> Dict[str, Any]:
        """Get option mark data without redundant spot price call."""
        symbol = f"{underlying}-{expiry}-{strike}-{option_type}"
        url = f"{self.binance_service.BASE_URL_OPTIONS}/mark"
        
        response = requests.get(
            url,
            params={"symbol": symbol},
            timeout=self.binance_service.DEFAULT_TIMEOUT
        )
        response.raise_for_status()
        data = response.json()[0]
        
        time_to_expiry = self.binance_service._calculate_year_fraction(expiry)
        
        return {
            "symbol": symbol,
            "spot": spot_price,  # Use passed value instead of fetching again
            "strike": float(strike),
            "T": time_to_expiry,
            "iv": float(data["markIV"]),
            "r": float(data["riskFreeInterest"]),
        }
    
    def calculate_one_touch_option_price(
        self,
        market: Dict[str, Any],
        *,
        underlying_symbol: str = "BTCUSDT",
        risk_free_rate: Optional[float] = None,
        use_realized_vol: bool = False,
        vol_lookback_hours: int = 168
    ) -> Dict[str, Any]:
        """
        Calculate one-touch option pricing for a Polymarket barrier market.

        This method analyzes markets like "Will Bitcoin reach $150k in January?"
        which are essentially one-touch barrier options that pay if the price
        touches a specific barrier level during the time period.

        Args:
            market: Market object from Polymarket API (see
                docs/examples/polymarket_market_response.json)
            underlying_symbol: Binance symbol for spot price (default: BTCUSDT)
            risk_free_rate: Custom risk-free rate (if None, fetches from Binance options)
            use_realized_vol: If True, use historical realized vol instead of implied vol
            vol_lookback_hours: Hours to look back for realized vol calculation

        Returns:
            Dictionary containing:
                - spot_price: Current underlying price
                - barrier_level: Extracted barrier price from market question
                - time_to_expiry: Years until market resolution
                - volatility: Implied or realized volatility used
                - risk_free_rate: Risk-free rate used
                - theoretical_touch_price: Probability of touching barrier
                - theoretical_no_touch_price: Probability of not touching
                - market_yes_price: Current market price for YES
                - market_no_price: Current market price for NO
                - edge_yes: Difference between theoretical and market (YES)
                - edge_no: Difference between theoretical and market (NO)

        Raises:
            ValueError: If barrier level cannot be extracted from question
        """
        # 1. Extract barrier level from market question
        barrier = self._extract_barrier_from_question(market.get("question", ""))
        underlying_symbol = self._extract_underlying_symbol(market.get("question", ""))
        if underlying_symbol is None:
            raise ValueError(f"Could not extract underlying symbol from question: {market.get('question')}")
        if barrier is None:
            raise ValueError(f"Could not extract barrier from question: {market.get('question')}")

        # 2. Determine option type (up-and-touch or down-and-touch)
        # Use cached spot price to avoid redundant API calls
        spot_price = self._get_cached_spot_price(underlying_symbol)
        option_type = "C" if barrier > spot_price else "P"

        # 3. Calculate time to expiry
        end_date_str = market.get("endDate")
        if not end_date_str:
            raise ValueError("Market missing endDate field")

        end_date = datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
        now = datetime.utcnow().replace(tzinfo=end_date.tzinfo)
        time_to_expiry = max((end_date - now).total_seconds() / (365 * 24 * 3600), 0)

        if time_to_expiry <= 0:
            # Market expired - return simple payoff
            if option_type == "C":
                payout = 1.0 if spot_price >= barrier else 0.0
            else:
                payout = 1.0 if spot_price <= barrier else 0.0

            return {
                "spot_price": spot_price,
                "barrier_level": barrier,
                "time_to_expiry": 0,
                "volatility": 0,
                "risk_free_rate": 0,
                "theoretical_touch_price": payout,
                "theoretical_no_touch_price": 1 - payout,
                "market_yes_price": None,
                "market_no_price": None,
                "edge_yes": None,
                "edge_no": None,
                "status": "expired"
            }

        # Use implied volatility from Binance options (if available)
        # Create cache key for volatility and RFR
        expiry = self._get_nearest_binance_expiry(end_date)
        cache_key = f"{underlying_symbol}_{expiry}_{int(barrier)}_{option_type}"
        
        if cache_key in self._volatility_cache:
            # Use cached volatility and RFR
            volatility = self._volatility_cache[cache_key]
            rfr = self._rfr_cache.get(cache_key, risk_free_rate if risk_free_rate is not None else 0.05)
        else:
            try:
                # Try to get IV from a representative option
                # Extract strike near current price
                strike = int(round(spot_price / 10000) * 10000)  # Round to nearest 10k

                # Use cached method that doesn't redundantly fetch spot price
                option_data = self._get_option_mark_data_cached(
                    underlying=underlying_symbol[0:3],
                    expiry=expiry,
                    strike=str(int(barrier)),
                    option_type=option_type,
                    spot_price=spot_price  # Pass already-fetched price
                )
                volatility = option_data["iv"]
                print(f"Fetched IV from Binance options: {volatility} for strike {int(barrier)}, expiry {expiry}")
                rfr = option_data["r"]
                
                # Cache the results
                self._volatility_cache[cache_key] = volatility
                self._rfr_cache[cache_key] = rfr
            except Exception:
                # Fallback to realized vol if options data unavailable
                print("Warning: Could not fetch Binance option data, falling back to realized vol.")
                # Cache realized volatility too
                vol_cache_key = f"{underlying_symbol}_realized_{vol_lookback_hours}"
                if vol_cache_key in self._volatility_cache:
                    volatility = self._volatility_cache[vol_cache_key]
                else:
                    volatility = self.binance_service.calculate_realized_volatility(
                        underlying_symbol,
                        interval="1h",
                        limit=vol_lookback_hours
                    )
                    self._volatility_cache[vol_cache_key] = volatility
                rfr = risk_free_rate if risk_free_rate is not None else 0.05

        # 5. Calculate one-touch option theoretical price
        theoretical_touch = PricingService.price_one_touch(
            S=spot_price,
            B=barrier,
            T=time_to_expiry,
            r=rfr,
            sigma=volatility,
            option_type=option_type
        )
        theoretical_no_touch = 1 - theoretical_touch

        # 6. Compare with market prices
        outcome_prices = market.get("outcomePrices", "[]")
        if isinstance(outcome_prices, str):
            try:
                outcome_prices = json.loads(outcome_prices)
            except Exception:
                outcome_prices = []

        # Ensure outcome_prices is a list and contains numbers
        try:
            market_yes_price = float(outcome_prices[0]) if len(outcome_prices) > 0 else None
            market_no_price = float(outcome_prices[1]) if len(outcome_prices) > 1 else None
        except (ValueError, TypeError, IndexError):
            market_yes_price = None
            market_no_price = None

        edge_yes = (theoretical_touch - market_yes_price) if market_yes_price is not None else None
        edge_no = (theoretical_no_touch - market_no_price) if market_no_price is not None else None

        return {
            "spot_price": spot_price,
            "barrier_level": barrier,
            "time_to_expiry": time_to_expiry,
            "volatility": volatility,
            "risk_free_rate": rfr,
            "theoretical_touch_price": theoretical_touch,
            "theoretical_no_touch_price": theoretical_no_touch,
            "market_yes_price": market_yes_price,
            "market_no_price": market_no_price,
            "edge_yes": edge_yes,
            "edge_no": edge_no,
            "option_type": "up-and-touch" if option_type == "C" else "down-and-touch",
            "status": "active"
        }

    @staticmethod
    def _extract_barrier_from_question(question: str) -> Optional[float]:
        """
        Extract barrier price level from market question.

        Examples:
            "Will Bitcoin reach $150,000 in January?" -> 150000
            "Will BTC hit 100k by year end?" -> 100000
            "Bitcoin to 200000 before March?" -> 200000

        Args:
            question: Market question string

        Returns:
            Barrier price as float, or None if not found
        """
        # Pattern 1: $XXX,XXX or $XXX.XXX format
        pattern1 = r'\$(\d{1,3}(?:[,\.]\d{3})+)'
        match = re.search(pattern1, question)
        if match:
            price_str = match.group(1).replace(',', '').replace('.', '')
            return float(price_str)

        # Pattern 2: $XXXXX format (no separators)
        pattern2 = r'\$(\d{4,})'
        match = re.search(pattern2, question)
        if match:
            return float(match.group(1))

        # Pattern 3: XXXk or XXX,XXXk format
        pattern3 = r'(\d{1,3}(?:[,\.]\d{3})*)[kK]'
        match = re.search(pattern3, question)
        if match:
            price_str = match.group(1).replace(',', '').replace('.', '')
            return float(price_str) * 1000

        # Pattern 4: Plain number followed by price-related keywords
        pattern4 = r'(?:reach|hit|touch|to)\s+(\d{4,})'
        match = re.search(pattern4, question, re.IGNORECASE)
        if match:
            return float(match.group(1))

        return None

    @staticmethod
    def _get_nearest_binance_expiry(target_date: datetime) -> str:
        """
        Get nearest Binance option expiry date in YYMMDD format.

        Binance options typically expire on Fridays. This method finds
        the closest Friday to the target date (either previous or next).

        Args:
            target_date: Target expiry datetime

        Returns:
            Expiry string in YYMMDD format
        """
        from datetime import timedelta
        
        # Find days until next Friday
        days_until_friday = (4 - target_date.weekday()) % 7
        if days_until_friday == 0:
            days_until_friday = 7  # Next Friday if today is Friday
        
        next_friday = target_date + timedelta(days=days_until_friday)
        
        # Find previous Friday
        days_since_friday = (target_date.weekday() - 4) % 7
        if days_since_friday == 0:
            days_since_friday = 7  # Previous Friday if today is Friday
        
        previous_friday = target_date - timedelta(days=days_since_friday)

        print(f"Next Friday: {next_friday}, Previous Friday: {previous_friday}")
        
        # Return the closest Friday
        if abs((next_friday - target_date).days) <= abs((target_date - previous_friday).days):
            print("Choosing next Friday as expiry.")
            return next_friday.strftime("%y%m%d")
        else:
            return previous_friday.strftime("%y%m%d")

    @staticmethod
    def _extract_underlying_symbol(question: str) -> Optional[str]:
        """
        Extract underlying symbol from market question.
        just look if it is ethereum or bitcoin
        """
        if "ethereum" in question.lower():
            return "ETHUSDT"
        elif "bitcoin" in question.lower():
            return "BTCUSDT"
        return None
