"""Market service for market discovery and filtering operations."""

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional
from _clients.polymarket_api_service import PolymarketAPIService
from _services.market_service import MarketService


class EventService:
    """Service for event discovery, filtering, and extraction operations."""
    
    def __init__(self, polymarket_api: PolymarketAPIService, market_service: MarketService):
        self.polymarket_api = polymarket_api
        self.market_service = market_service
        # Market state tracking
        self.keywords: List[str] = ["What price will Bitcoin hit", "What price will Ethereum hit", "Fed Decision", " Iran "]
        
        # Caching for events
        self._events_cache: List[Dict[str, Any]] = []
        self._events_cache_time: float = 0
        self._cache_ttl = 300  # 5 minutes for events list
        
        # Cache for individual event details (markets change fast, so shorter TTL)
        self._event_details_cache: Dict[str, Dict[str, Any]] = {}
        self._event_details_cache_time: Dict[str, float] = {}
        self._event_details_cache_ttl = 60  # 1 minute for event details as requested

    def fetch_events(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Fetch events using parallel keyword searches with caching."""
        now = time.time()
        
        # Return cached events if still valid
        if not force_refresh and self._events_cache:
            if now - self._events_cache_time < self._cache_ttl:
                return self._events_cache
        
        # Fetch all keywords in parallel
        interest_events: List[Dict[str, Any]] = []
        
        with ThreadPoolExecutor(max_workers=len(self.keywords)) as executor:
            future_to_keyword = {
                executor.submit(self.polymarket_api.get_events_by_keyword, keyword): keyword
                for keyword in self.keywords
            }
            
            for future in as_completed(future_to_keyword):
                keyword = future_to_keyword[future]
                try:
                    events = future.result()
                    interest_events.extend(events)
                except Exception as e:
                    print(f"Warning: Failed to fetch events for keyword '{keyword}': {e}")
                    continue
        
        # Deduplicate events by ID or slug
        seen_ids = set()
        unique_events = []
        for event in interest_events:
            event_id = event.get("id") or event.get("slug")
            if event_id and event_id not in seen_ids:
                seen_ids.add(event_id)
                unique_events.append(event)
        
        # Update cache
        self._events_cache = unique_events
        self._events_cache_time = now
        
        return unique_events
    
    def get_event_markets(self, event_slug: str, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Get markets associated with a specific event with caching."""
        now = time.time()
        
        # Check cache (1 minute TTL as markets change fast)
        if not force_refresh and event_slug in self._event_details_cache:
            if now - self._event_details_cache_time.get(event_slug, 0) < self._event_details_cache_ttl:
                cached_event = self._event_details_cache[event_slug]
                return cached_event.get("markets", [])
        
        # Fetch fresh event details
        event_markets = self.polymarket_api.get_event_by_slug(event_slug=event_slug)
        markets = event_markets.get("markets", [])
        
        # Update cache
        self._event_details_cache[event_slug] = event_markets
        self._event_details_cache_time[event_slug] = now
        
        return markets

    def _calculate_prediction(self, market: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Helper method for parallel execution."""
        try:
            return self.market_service.calculate_one_touch_option_price(market=market)
        except Exception as e:
            market_id = market.get("id", "unknown")
            print(f"Warning: Failed to calculate prediction for market {market_id}: {e}")
            return None

    def get_bs_predictions(self, event_slug: str) -> Dict[str, Any]:
        """Get Black-Scholes predictions for markets under a specific event."""
        if not event_slug.__contains__("what-price-will-"):
            return {}
        
        try:
            markets = self.get_event_markets(event_slug=event_slug)
        except Exception as e:
            print(f"[EventService] Failed to fetch event markets for {event_slug}: {e}")
            return {}

        bs_predictions = {}
        
        # Process markets in parallel (adjust max_workers based on API rate limits)
        # Using 5 workers to balance speed with API rate limits
        with ThreadPoolExecutor(max_workers=5) as executor:
            # Submit all tasks
            future_to_market = {
                executor.submit(self._calculate_prediction, market): market
                for market in markets
            }
            
            # Collect results as they complete
            for future in as_completed(future_to_market):
                market = future_to_market[future]
                market_id = market.get("id")
                try:
                    bs_prediction = future.result()
                    if bs_prediction:
                        bs_predictions[market_id] = bs_prediction
                except Exception as e:
                    print(f"Warning: Failed to get result for market {market_id}: {e}")
                    continue
        
        return bs_predictions

