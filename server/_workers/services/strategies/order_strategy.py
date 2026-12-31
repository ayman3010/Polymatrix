from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from _clients.market_assets import outcome_asset_ids
from _services.future_orders_service import future_orders_service

if TYPE_CHECKING:
    from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService

logger = logging.getLogger(__name__)


class OrderStrategy(ABC):
    """Abstract strategy for trigger evaluation and loaded promotion."""

    # False when check_trigger_condition never fires: the monitor then skips these rows on price updates.
    TRIGGERS_ON_PRICE = True
    # True when record_price_update keeps only the quote (not the row): it then hears each update once.
    RECORDS_QUOTE_ONLY = False

    MARKET_TYPE_MINUTES: Dict[str, int] = {
        "5m": 5,
        "15m": 15,
        "1h": 60,
        "4h": 240,
    }

    MARKET_TYPE_SLUG_MAP: Dict[str, str] = {
        "5min": "5m",
        "15min": "15m",
        "1hour": "1h",
        "4hour": "4h",
    }

    # Hourly markets have name slugs in New York time ('bitcoin-up-or-down-october-11-2026-7am-et', the hour
    # that starts the window). 5m, 15m and 4h markets have ticker slugs ('btc-updown-15m-<start>').
    HOURLY_SLUG_COINS: Dict[str, str] = {
        "btc": "bitcoin", "eth": "ethereum", "sol": "solana", "xrp": "xrp",
        "bnb": "bnb", "doge": "dogecoin", "hype": "hyperliquid",
    }
    _ET = ZoneInfo("America/New_York")
    _MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
               "october", "november", "december")

    def __init__(self, monitor_service: Optional[OrderBookMonitorService]):
        self.monitor_service = monitor_service
        self.polymarket_api = future_orders_service.polymarket_api

    @abstractmethod
    def check_trigger_condition(
        self,
        order: Dict[str, Any],
        current_price: float,
        price_data_for_order: Dict[str, Any],
    ) -> bool:
        """Check whether an order's configured trigger condition has fired."""

    @abstractmethod
    async def promote_loaded_order(
        self,
        order: Dict[str, Any],
        price_data: Dict[str, Any],
    ) -> None:
        """Decide whether to promote (start) or cancel a loaded order."""

    @classmethod
    def _is_market_interval(cls, token: str) -> bool:
        mapped = cls.MARKET_TYPE_SLUG_MAP.get(token.lower(), token.lower())
        return mapped in cls.MARKET_TYPE_MINUTES

    @staticmethod
    def _slug_coin(token: str) -> str:
        """Polymarket slugs use `btc`, not the `btcusdt` symbol stored on strategies."""
        coin = token.lower().strip()
        if coin.endswith("usdt"):
            coin = coin[:-4]
        return coin

    @classmethod
    def _coin_from_strategy_name(cls, strat_name: str) -> Optional[str]:
        segment = getattr(cls, "STRAT_NAME_SEGMENT", None)
        if not isinstance(segment, str) or not segment:
            return None
        name = strat_name.lower()
        idx = name.find(segment.lower())
        if idx == -1:
            return None
        prefix = name[:idx].strip("_")
        suffix = name[idx + len(segment) :].strip("_")
        prefix_token = prefix.split("_")[-1] if prefix else ""
        suffix_token = suffix.split("_")[0] if suffix else ""
        # Catalogue names are `{coin}_crypto_updown_{interval}`.
        # Older names are `{interval}_crypto_updown_{coin}`.
        if prefix_token and not cls._is_market_interval(prefix_token):
            raw = prefix_token
        elif suffix_token and not cls._is_market_interval(suffix_token):
            raw = suffix_token
        else:
            return None
        coin = cls._slug_coin(raw)
        return coin or None

    def extract_coin_type(self, strat_name: str) -> str:
        coin = self._coin_from_strategy_name(strat_name)
        if not coin:
            raise ValueError(f"Unable to extract coin from strategy name: {strat_name}")
        return coin

    @classmethod
    def _extract_market_type(cls, strat_name: str) -> str:
        """Return the market interval (e.g. '5m', '15m', '1h', '4h')."""
        found = None
        for part in strat_name.lower().split("_"):
            mapped = cls.MARKET_TYPE_SLUG_MAP.get(part, part)
            if mapped in cls.MARKET_TYPE_MINUTES:
                found = mapped
        if found:
            return found
        raw = strat_name.split("_")[0].lower()
        return cls.MARKET_TYPE_SLUG_MAP.get(raw, raw)

    @classmethod
    def _market_type_to_minutes(cls, market_type: str) -> int:
        return cls.MARKET_TYPE_MINUTES.get(market_type, 5)

    @classmethod
    def next_timestamp_mark(cls, dt: datetime, duration_minutes: int = 5) -> datetime:
        if duration_minutes <= 0:
            raise ValueError("duration_minutes must be positive")

        dt_utc = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        if duration_minutes == 240:
            # 4h markets start at midnight New York time and every 4 hours after it: 00:00 UTC in summer time,
            # 01:00 UTC in winter time.
            day = dt_utc.astimezone(cls._ET).date()
            starts = (datetime(d.year, d.month, d.day, h, tzinfo=cls._ET).astimezone(timezone.utc)
                      for d in (day, day + timedelta(days=1)) for h in range(0, 24, 4))
            return next(start for start in starts if start > dt_utc)
        start_of_day = dt_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        elapsed_minutes = int((dt_utc - start_of_day).total_seconds() // 60)
        next_multiple_minutes = ((elapsed_minutes // duration_minutes) + 1) * duration_minutes
        return start_of_day + timedelta(minutes=next_multiple_minutes)

    def define_market_props(
        self,
        last_order_expires_at: Optional[datetime],
        strat_name: str,
    ) -> tuple[str, str, int, datetime, int]:
        coin_type = self.extract_coin_type(strat_name)
        market_type = self._extract_market_type(strat_name)
        market_duration = self._market_type_to_minutes(market_type)

        if last_order_expires_at is not None:
            start_dt = max(self.next_timestamp_mark(datetime.now(timezone.utc), market_duration), (
                last_order_expires_at.astimezone(timezone.utc)
                if last_order_expires_at.tzinfo
                else last_order_expires_at.replace(tzinfo=timezone.utc)
            ))
        else:
            start_dt = self.next_timestamp_mark(datetime.now(timezone.utc), market_duration)

        start_ts = int(start_dt.timestamp())
        if market_type == "1h" and coin_type in self.HOURLY_SLUG_COINS:
            market_slug = self.hourly_slug(coin_type, start_dt)
        else:
            market_slug = f"{coin_type}-updown-{market_type}-{start_ts}"
        market_expires_at = start_dt + timedelta(minutes=market_duration)
        return market_slug, coin_type, market_duration, market_expires_at, start_ts

    @classmethod
    def hourly_slug(cls, coin_type: str, start_dt: datetime) -> str:
        et = start_dt.astimezone(cls._ET)
        hour = f"{et.hour % 12 or 12}{'am' if et.hour < 12 else 'pm'}"
        return f"{cls.HOURLY_SLUG_COINS[coin_type]}-up-or-down-{cls._MONTHS[et.month - 1]}-{et.day}-{et.year}-{hour}-et"

    def define_market_tokens(self, market_slug: str) -> Optional[tuple[str, str]]:
        try:
            market = self.polymarket_api.get_market_by_slug(market_slug)
        except Exception as exc:
            logger.warning("Unable to resolve market for slug %s: %s", market_slug, exc)
            return None

        clob_token_ids = outcome_asset_ids(market)
        if len(clob_token_ids) < 2:
            logger.warning("Market %s does not contain two token ids", market_slug)
            return None
        yes_token = clob_token_ids[0]
        no_token = clob_token_ids[1]
        return yes_token, no_token

    def generate_strategy_orders(self, strategy_row: Dict[str, Any]) -> None:
        pass

    def post_order_execution_strategy_specifics(
        self,
        order_id: str,
        order: Dict[str, Any],
        active_orders: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None,
    ) -> None:
        pass

 
