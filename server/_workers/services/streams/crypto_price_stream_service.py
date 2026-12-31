"""WebSocket service for streaming Polymarket RTDS crypto prices."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from _shared.crypto_model_features import FEATURE_FIELDS as CRYPTO_MODEL_FEATURE_FIELDS
from _workers.services.streams.feature_builder import FeatureBuilder

logger = logging.getLogger(__name__)


PriceCallback = Callable[[Dict[str, Any]], Awaitable[None]] | Callable[[Dict[str, Any]], None]
FeatureCallback = Callable[[str, Dict[str, Any]], Awaitable[None]] | Callable[[str, Dict[str, Any]], None]

class CryptoPriceStreamService:
    """Service for streaming crypto prices from Polymarket RTDS."""

    WS_URL = "wss://ws-live-data.polymarket.com"
    SPOT_TOPIC = "crypto_prices"
    CHAINLINK_SPOT_TOPIC = "crypto_prices_chainlink"
    TWAP_TOPIC_30 = "crypto_prices_twap_thirty"
    TWAP_TOPIC_60 = "crypto_prices_twap_sixty"
    TWAP_TOPICS = {TWAP_TOPIC_30: 30, TWAP_TOPIC_60: 60}
    BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"
    # Direct Binance trades. RTDS relays Binance about once a second; this stream sends every trade.
    BINANCE_WS_URL = "wss://stream.binance.com:9443/stream?streams="
    BINANCE_DIRECT_ENV = "BINANCE_DIRECT_FEED"
    BINANCE_MIN_INTERVAL_ENV = "BINANCE_DIRECT_MIN_INTERVAL_MS"
    # Direct Coinbase trades, a second spot feed for the rules with the feed setting (stream `coinbase_spot`;
    # the other strategies read stream `spot` only). Coinbase lists no BNB or HYPE.
    COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"
    COINBASE_TOPIC = "coinbase_matches"
    COINBASE_PRODUCTS = {"btcusdt": "BTC-USD", "ethusdt": "ETH-USD", "solusdt": "SOL-USD", "xrpusdt": "XRP-USD",
                         "dogeusdt": "DOGE-USD"}
    # Direct Binance USD-M perp trades (stream `perp_spot`): the futures trade stream, market trades only (X MARKET,
    # no insurance-fund or ADL fills), as the signal strength study's perp feature. Binance moved the futures
    # aggTrade stream to the /market route (2026-11-01: the old /stream URL connects and sends nothing).
    PERP_WS_URL = "wss://fstream.binance.com/public/stream?streams="
    PERP_TOPIC = "binance_perp_trades"
    FEATURE_TICK_MS = 1000
    SUPPORTED_SYMBOLS = ("solusdt", "btcusdt", "ethusdt", "xrpusdt","dogeusdt", "bnbusdt","hypeusdt")
    FEATURE_FIELDS = CRYPTO_MODEL_FEATURE_FIELDS

    # Docs recommend sending PING messages every 5 seconds
    PING_INTERVAL_SECONDS = 5
    # RTDS normally emits several updates per second. Force a fresh socket if
    # the process is alive but no update has been received for this long.
    STALE_DATA_TIMEOUT_SECONDS = 30

    # Simple exponential backoff for reconnects
    RECONNECT_DELAY_INITIAL = 1
    RECONNECT_DELAY_MAX = 60
    RECONNECT_DELAY_MULTIPLIER = 2

    def __init__(
        self,
        symbols: Optional[Sequence[str]] = None,
        *,
        include_binance: bool = True,
        binance_direct: Optional[bool] = None,
        coinbase_direct: bool = False,
        perp_direct: bool = False,
        perp_extra_symbols: Sequence[str] = (),
    ) -> None:
        """Initialize the RTDS crypto price stream service.

        `binance_direct` (default: env BINANCE_DIRECT_FEED=1) takes Binance spot from Binance's own trade
        stream instead of the RTDS relay. Updates keep the RTDS shape (topic `crypto_prices`, stream `spot`).
        `coinbase_direct` adds Coinbase's trade stream in the same shape (topic `coinbase_matches`, stream
        `coinbase_spot`). `perp_direct` adds Binance's USD-M perp aggTrade stream (topic `binance_perp_trades`,
        stream `perp_spot`). `perp_extra_symbols` (with `perp_direct`) are futures-only symbols (xauusdt: the gold
        maker probe, lab/gold_maker.py) on a socket of their own, so a fault there never stops the crypto perp feed.
        That socket forwards every trade, also at the same price: the feed age of the rule is the age of the last
        trade, not of the last price change.
        """
        configured_symbols = symbols or self.SUPPORTED_SYMBOLS
        self.symbols: List[str] = [s.lower() for s in configured_symbols]
        self.include_binance = include_binance
        if binance_direct is None:
            binance_direct = os.getenv(self.BINANCE_DIRECT_ENV, "").strip().lower() in ("1", "true", "yes")
        self.binance_direct = bool(binance_direct and include_binance)
        # BINANCE_DIRECT_MIN_INTERVAL_MS > 0: at most one update per symbol per interval; the first price change
        # after a quiet spell goes out at once, and a burst sends its latest price at the end. The default 0
        # sends every price change at once: a 50 ms hold made 1 tick in 10 wait 25 ms or more and saved no CPU.
        self._binance_min_interval_s = max(float(os.getenv(self.BINANCE_MIN_INTERVAL_ENV, "0")), 0.0) / 1000.0
        self._binance_task: Optional[asyncio.Task] = None
        self._binance_sent: Dict[str, float] = {}                    # symbol -> last price forwarded
        self._binance_hold: Dict[str, asyncio.TimerHandle] = {}      # symbol -> end of its current hold
        self._binance_pending: Dict[str, Dict[str, Any]] = {}        # symbol -> latest trade held back
        self._binance_tasks: set = set()
        self.coinbase_direct = bool(coinbase_direct)
        self._coinbase_task: Optional[asyncio.Task] = None
        self._coinbase_sent: Dict[str, float] = {}                   # symbol -> last price forwarded
        self.perp_direct = bool(perp_direct)
        self._perp_task: Optional[asyncio.Task] = None
        self._perp_sent: Dict[str, float] = {}
        self.perp_extra_symbols: List[str] = [s.lower() for s in perp_extra_symbols if s.lower() not in self.symbols]
        self._perp_extra_task: Optional[asyncio.Task] = None
        self._feature_tick_ms: Dict[str, int] = {}

        self.websocket: Optional[Any] = None
        self.is_running: bool = False
        self._listen_task: Optional[asyncio.Task] = None
        self._ping_task: Optional[asyncio.Task] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        self._last_update_monotonic: Optional[float] = None
        self._reconnect_delay: int = self.RECONNECT_DELAY_INITIAL
        self._price_update_callback: Optional[PriceCallback] = None
        self._feature_update_callback: Optional[FeatureCallback] = None
        self._feature_builder = FeatureBuilder(self.symbols)

    @property
    def _rtds_binance(self) -> bool:
        """True when Binance spot comes from the RTDS relay."""
        return self.include_binance and not self.binance_direct

    def set_price_update_callback(self, callback: PriceCallback) -> None:
        """Register a callback invoked for each normalized crypto price update."""
        self._price_update_callback = callback

    def set_feature_update_callback(self, callback: FeatureCallback) -> None:
        """Register a callback invoked for each updated symbol feature snapshot."""
        self._feature_update_callback = callback

    def get_feature_snapshots(self) -> Dict[str, Dict[str, Any]]:
        """Return a shallow copy of the current model-facing feature snapshots."""
        return self._feature_builder.get_feature_snapshots()

    @classmethod
    def _feature_symbol(cls, symbol: str) -> str:
        return FeatureBuilder.feature_symbol(symbol)

    def _canonical_symbol(self, symbol: str) -> str:
        """Map RTDS symbols (for example btc/usd) to configured symbols (btcusdt)."""
        normalized = symbol.strip().lower()
        for configured in self.symbols:
            if normalized == configured:
                return configured
            if configured.endswith("usdt") and normalized == f"{configured[:-4]}/usd":
                return configured
            if normalized.endswith("/usd") and configured == f"{normalized[:-4]}usdt":
                return configured
        return normalized

    @classmethod
    def _empty_feature_snapshot(cls, symbol: str) -> Dict[str, Any]:
        return FeatureBuilder.empty_feature_snapshot(symbol)

    async def _invoke_price_callback(self, payload: Dict[str, Any]) -> None:
        """Invoke the raw price callback if one is registered."""
        if not self._price_update_callback:
            return

        try:
            if asyncio.iscoroutinefunction(self._price_update_callback):
                await self._price_update_callback(payload)  # type: ignore[arg-type]
            else:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None,
                    self._price_update_callback,  # type: ignore[arg-type]
                    payload,
                )
        except Exception as e:
            logger.error("Error in RTDS price update callback: %s", e, exc_info=True)

    async def _invoke_feature_callback(self, symbol: str, snapshot: Dict[str, Any]) -> None:
        """Invoke the feature callback if one is registered."""
        if not self._feature_update_callback:
            return

        try:
            if asyncio.iscoroutinefunction(self._feature_update_callback):
                await self._feature_update_callback(symbol, snapshot)  # type: ignore[arg-type]
            else:
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None,
                    self._feature_update_callback,  # type: ignore[arg-type]
                    symbol,
                    snapshot,
                )
        except Exception as e:
            logger.error("Error in RTDS feature update callback: %s", e, exc_info=True)

    async def _connect(self) -> bool:
        """Establish a websocket connection to RTDS."""
        try:
            import websockets

            logger.info("Connecting to Polymarket RTDS websocket: %s", self.WS_URL)
            self.websocket = await websockets.connect(
                self.WS_URL,
                ping_interval=None,
                ping_timeout=None,
            )
            self._reconnect_delay = self.RECONNECT_DELAY_INITIAL
            await self._send_subscribe()
            self._last_update_monotonic = time.monotonic()
            return True
        except Exception as e:
            logger.error("Failed to connect to RTDS websocket: %s", e, exc_info=True)
            self.websocket = None
            return False

    async def _send_subscribe(self) -> None:
        """Send subscription message for crypto prices."""
        if not self.websocket:
            return

        message: Dict[str, Any] = {
            "action": "subscribe",
            "subscriptions": [
                {
                    "topic": self.SPOT_TOPIC,
                    "type": "update",
                },
                {"topic": self.CHAINLINK_SPOT_TOPIC, "type": "*"},
                {
                    "topic": self.TWAP_TOPIC_30,
                    "type": "update",
                },
                {
                    "topic": self.TWAP_TOPIC_60,
                    "type": "update",
                },
            ],
        }

        try:
            if not self._rtds_binance:
                message["subscriptions"] = [s for s in message["subscriptions"] if s["topic"] != self.SPOT_TOPIC]
            payload = json.dumps(message)
            await self.websocket.send(payload)
        except Exception as e:
            logger.error("Failed to send RTDS subscription: %s", e, exc_info=True)

    async def _send_unsubscribe(self) -> None:
        """Best-effort unsubscribe before closing connection."""
        if not self.websocket:
            return

        message: Dict[str, Any] = {
            "action": "unsubscribe",
            "subscriptions": [
                {
                    "topic": self.SPOT_TOPIC,
                    "type": "update",
                },
                {"topic": self.CHAINLINK_SPOT_TOPIC, "type": "*"},
                {
                    "topic": self.TWAP_TOPIC_30,
                    "type": "update",
                },
                {
                    "topic": self.TWAP_TOPIC_60,
                    "type": "update",
                },
            ],
        }
        try:
            if not self._rtds_binance:
                message["subscriptions"] = [s for s in message["subscriptions"] if s["topic"] != self.SPOT_TOPIC]
            await self.websocket.send(json.dumps(message))
        except Exception:
            logger.debug("RTDS unsubscribe failed; continuing shutdown", exc_info=True)

    async def _ping_loop(self) -> None:
        """Send periodic PING messages to keep the connection alive."""
        try:
            from websockets.exceptions import ConnectionClosed, WebSocketException
        except Exception:
            ConnectionClosed = WebSocketException = Exception

        while self.is_running:
            try:
                if self.websocket is not None:
                    await self.websocket.send("PING")
            except (ConnectionClosed, WebSocketException, OSError) as e:
                logger.warning("RTDS ping error, marking connection closed: %s", e)
                self.websocket = None
            except Exception as e:
                logger.error("Unexpected RTDS ping error: %s", e, exc_info=True)

            await asyncio.sleep(self.PING_INTERVAL_SECONDS)

    def _fetch_binance_klines(self, symbol: str) -> List[Dict[str, Any]]:
        """Fetch recent 1-minute Binance klines for bootstrap history."""
        import requests

        response = requests.get(
            self.BINANCE_KLINES_URL,
            params={
                "symbol": symbol.upper(),
                "interval": "1m",
                "limit": 20,
            },
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        rows: List[Dict[str, Any]] = []
        for entry in payload:
            if len(entry) < 7:
                continue
            rows.append(
                {
                    "symbol": symbol,
                    "timestamp": int(entry[6]),
                    "value": float(entry[4]),
                }
            )
        return rows

    async def _bootstrap_symbol(self, symbol: str) -> None:
        """Seed one symbol from Binance so feature state is available immediately."""
        loop = asyncio.get_event_loop()
        try:
            rows = await loop.run_in_executor(None, self._fetch_binance_klines, symbol)
        except Exception as e:
            logger.warning("Failed to bootstrap %s from Binance: %s", symbol, e)
            feature_symbol = self._feature_symbol(symbol)
            self._feature_builder.set_empty_snapshot(symbol)
            await self._invoke_feature_callback(
                feature_symbol,
                dict(self._feature_builder.get_feature_snapshots()[feature_symbol]),
            )
            return

        for row in rows:
            self._feature_builder.ingest_tick(symbol, int(row["timestamp"]), float(row["value"]))

        feature_symbol = self._feature_symbol(symbol)
        snapshot = self._feature_builder.build_snapshot(symbol)
        await self._invoke_feature_callback(feature_symbol, dict(snapshot))

    async def _bootstrap_history(self) -> None:
        """Bootstrap all configured symbols from Binance."""
        if not self.include_binance:
            return
        tasks = [self._bootstrap_symbol(symbol) for symbol in self.symbols]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _process_normalized_update(self, normalized: Dict[str, Any]) -> None:
        """Feed a normalized price update into rolling state and callbacks."""
        symbol = str(normalized.get("symbol", "")).lower()
        if not symbol:
            return

        try:
            timestamp_ms = int(normalized["timestamp"])
            value = float(normalized["value"])
        except (KeyError, TypeError, ValueError):
            logger.warning("Ignoring malformed crypto price update: %s", normalized)
            return

        await self._invoke_price_callback(normalized)
        # Keep the existing model's Binance input separate from Chainlink feeds.
        if normalized.get("topic") == self.SPOT_TOPIC:
            if self.binance_direct:
                # The model's features come from about one tick a second (the RTDS cadence), and a
                # snapshot rebuild costs milliseconds: give it the first trade of each second only.
                last_ms = self._feature_tick_ms.get(symbol)
                if last_ms is not None and timestamp_ms - last_ms < self.FEATURE_TICK_MS:
                    return
                self._feature_tick_ms[symbol] = timestamp_ms
            self._feature_builder.ingest_tick(symbol, timestamp_ms, value)
            feature_symbol = self._feature_symbol(symbol)
            snapshot = self._feature_builder.build_snapshot(symbol)
            await self._invoke_feature_callback(feature_symbol, dict(snapshot))

    async def _handle_message(self, message: Dict[str, Any]) -> None:
        """Process a single parsed RTDS message."""
        topic = message.get("topic")
        if topic == self.SPOT_TOPIC and not self._rtds_binance:
            return
        if topic not in (self.SPOT_TOPIC, self.CHAINLINK_SPOT_TOPIC) and topic not in self.TWAP_TOPICS:
            return

        if message.get("type") != "update":

            return

        payload = message.get("payload") or {}
        source_symbol = str(payload.get("symbol", "")).lower()
        symbol = self._canonical_symbol(source_symbol)
        if self.symbols and symbol not in self.symbols:
            return

        is_twap = topic in self.TWAP_TOPICS
        window_seconds = self.TWAP_TOPICS.get(topic)
        if is_twap:
            window_seconds = payload.get("window_s", payload.get("windowSeconds", window_seconds))
            try:
                window_seconds = int(window_seconds)
            except (TypeError, ValueError):
                window_seconds = self.TWAP_TOPICS[topic]

        normalized = {
            "symbol": symbol,
            "source_symbol": source_symbol,
            "stream": "chainlink_twap" if is_twap else (
                "chainlink_spot" if topic == self.CHAINLINK_SPOT_TOPIC else "spot"
            ),
            "source": "binance" if topic == self.SPOT_TOPIC else "chainlink",
            "topic": topic,
            "window_seconds": window_seconds,
            "timestamp": payload.get("timestamp"),
            "value": payload.get("value"),
            "full_accuracy_value": payload.get("full_accuracy_value"),
            "published_timestamp": message.get("timestamp"),
            "received_timestamp": int(time.time() * 1000),
            "received_perf": time.perf_counter(),
            "raw": message,
        }
        # Only RTDS updates count for the RTDS stale check (direct Binance trades do not).
        self._last_update_monotonic = time.monotonic()
        await self._process_normalized_update(normalized)

    async def _listen(self) -> None:
        """Listen for RTDS messages and dispatch price updates."""
        try:
            from websockets.exceptions import ConnectionClosed
        except Exception:
            ConnectionClosed = Exception

        while self.is_running:
            if not self.websocket:
                return

            try:
                raw = await self.websocket.recv()
            except ConnectionClosed as e:
                logger.warning("RTDS websocket closed: %s", e)
                self.websocket = None
                return
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error receiving RTDS message: %s", e, exc_info=True)
                self.websocket = None
                return

            if not raw or not str(raw).strip():
                continue

            logger.debug("Received raw RTDS message: %s", raw)

            try:
                message = json.loads(raw)
            except json.JSONDecodeError as e:
                logger.warning(
                    "Failed to decode RTDS message: %s. Preview: %s",
                    e,
                    raw[:200] if isinstance(raw, str) and len(raw) > 200 else raw,
                )
                continue
            except Exception as e:
                logger.error("Unexpected error parsing RTDS message: %s", e, exc_info=True)
                continue

            try:
                if isinstance(message, dict):
                    await self._handle_message(message)
                elif isinstance(message, list):
                    for item in message:
                        if isinstance(item, dict):
                            await self._handle_message(item)
            except Exception as e:
                # A malformed event must not kill the listener task and leave
                # the worker running without recording data.
                logger.error("Error processing RTDS message: %s", e, exc_info=True)

    # --- direct Binance trades ------------------------------------------

    def _binance_stream_url(self) -> str:
        return self.BINANCE_WS_URL + "/".join(f"{s}@aggTrade" for s in self.symbols)

    def _normalize_binance_trade(self, data: Dict[str, Any], received_ms: int,
                                 symbols: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
        """An aggTrade event in the shape of an RTDS `crypto_prices` update (`symbols`: the accepted symbols,
        default the configured ones)."""
        symbol = str(data.get("s", "")).lower()
        if symbol not in (self.symbols if symbols is None else symbols):
            return None
        try:
            value = float(data["p"])
            trade_ms = int(data["T"])
        except (KeyError, TypeError, ValueError):
            return None
        return {
            "symbol": symbol,
            "source_symbol": symbol,
            "stream": "spot",
            "source": "binance",
            "topic": self.SPOT_TOPIC,
            "window_seconds": None,
            "timestamp": trade_ms,
            "value": value,
            "full_accuracy_value": data.get("p"),
            "published_timestamp": data.get("E"),
            "received_timestamp": received_ms,
            "raw": data,
        }

    async def _on_binance_trade(self, normalized: Dict[str, Any]) -> None:
        """Forward a trade at a new price at once; during a hold, keep only the latest for its end."""
        symbol = normalized["symbol"]
        if symbol in self._binance_hold:
            self._binance_pending[symbol] = normalized
            return
        if self._binance_sent.get(symbol) == normalized["value"]:
            return
        await self._send_binance_update(normalized)

    async def _send_binance_update(self, normalized: Dict[str, Any]) -> None:
        symbol = normalized["symbol"]
        self._binance_sent[symbol] = normalized["value"]
        if self._binance_min_interval_s > 0:
            self._binance_hold[symbol] = asyncio.get_running_loop().call_later(
                self._binance_min_interval_s, self._end_binance_hold, symbol
            )
        await self._process_normalized_update(normalized)

    def _end_binance_hold(self, symbol: str) -> None:
        """Send the latest trade held back during the hold, if its price is new."""
        self._binance_hold.pop(symbol, None)
        pending = self._binance_pending.pop(symbol, None)
        if pending is None or not self.is_running or self._binance_sent.get(symbol) == pending["value"]:
            return
        task = asyncio.get_running_loop().create_task(self._send_binance_update(pending))
        self._binance_tasks.add(task)
        task.add_done_callback(self._binance_tasks.discard)

    async def _binance_loop(self) -> None:
        """Keep one combined aggTrade socket open; reconnect with backoff, or when it goes quiet."""
        import websockets

        delay = self.RECONNECT_DELAY_INITIAL
        url = self._binance_stream_url()
        while self.is_running:
            try:
                logger.info("Connecting to Binance trade stream: %s", url)
                async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_queue=None) as ws:
                    delay = self.RECONNECT_DELAY_INITIAL
                    while self.is_running:
                        raw = await asyncio.wait_for(ws.recv(), timeout=self.STALE_DATA_TIMEOUT_SECONDS)
                        received_ms = int(time.time() * 1000)
                        received_perf = time.perf_counter()
                        try:
                            message = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        data = message.get("data", message) if isinstance(message, dict) else None
                        if not isinstance(data, dict):
                            continue
                        normalized = self._normalize_binance_trade(data, received_ms)
                        if normalized is not None:
                            normalized["received_perf"] = received_perf
                            await self._on_binance_trade(normalized)
            except asyncio.CancelledError:
                break
            except asyncio.TimeoutError:
                logger.warning("No Binance trades for %ss; reconnecting", self.STALE_DATA_TIMEOUT_SECONDS)
            except Exception as e:
                logger.warning("Binance trade stream error: %s; reconnecting in %ss", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * self.RECONNECT_DELAY_MULTIPLIER, self.RECONNECT_DELAY_MAX)

    # --- direct Coinbase trades -----------------------------------------

    def _coinbase_symbols(self) -> Dict[str, str]:
        """Coinbase product -> our symbol, for the symbols Coinbase lists."""
        return {self.COINBASE_PRODUCTS[s]: s for s in self.symbols if s in self.COINBASE_PRODUCTS}

    def _normalize_coinbase_trade(self, data: Dict[str, Any], received_ms: int,
                                  products: Dict[str, str]) -> Optional[Dict[str, Any]]:
        """A `match` message in the shape of an RTDS `crypto_prices` update (stream `coinbase_spot`)."""
        if data.get("type") != "match":            # "last_match" is the trade before the subscribe: old
            return None
        symbol = products.get(str(data.get("product_id", "")))
        if symbol is None:
            return None
        try:
            value = float(data["price"])
            trade_ms = int(datetime.fromisoformat(str(data["time"]).replace("Z", "+00:00")).timestamp() * 1000)
        except (KeyError, TypeError, ValueError):
            return None
        return {
            "symbol": symbol,
            "source_symbol": data.get("product_id"),
            "stream": "coinbase_spot",
            "source": "coinbase",
            "topic": self.COINBASE_TOPIC,
            "window_seconds": None,
            "timestamp": trade_ms,
            "value": value,
            "full_accuracy_value": data.get("price"),
            "published_timestamp": trade_ms,
            "received_timestamp": received_ms,
            "raw": data,
        }

    async def _coinbase_loop(self) -> None:
        """Keep one Coinbase matches socket open; reconnect with backoff, or when it goes quiet (the heartbeat
        channel sends each second, so a quiet socket is dead)."""
        import websockets

        products = self._coinbase_symbols()
        if not products:
            return
        subscribe = json.dumps({"type": "subscribe", "product_ids": sorted(products),
                                "channels": ["matches", "heartbeat"]})
        delay = self.RECONNECT_DELAY_INITIAL
        while self.is_running:
            try:
                logger.info("Connecting to Coinbase trade stream: %s", sorted(products))
                async with websockets.connect(self.COINBASE_WS_URL, ping_interval=20, ping_timeout=20,
                                              max_queue=None) as ws:
                    await ws.send(subscribe)
                    delay = self.RECONNECT_DELAY_INITIAL
                    while self.is_running:
                        raw = await asyncio.wait_for(ws.recv(), timeout=self.STALE_DATA_TIMEOUT_SECONDS)
                        received_ms = int(time.time() * 1000)
                        received_perf = time.perf_counter()
                        try:
                            data = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(data, dict):
                            continue
                        if data.get("type") == "error":
                            raise ConnectionError(f"Coinbase: {data.get('message')} {data.get('reason', '')}")
                        normalized = self._normalize_coinbase_trade(data, received_ms, products)
                        if normalized is None or self._coinbase_sent.get(normalized["symbol"]) == normalized["value"]:
                            continue
                        self._coinbase_sent[normalized["symbol"]] = normalized["value"]
                        normalized["received_perf"] = received_perf
                        await self._process_normalized_update(normalized)
            except asyncio.CancelledError:
                break
            except asyncio.TimeoutError:
                logger.warning("No Coinbase messages for %ss; reconnecting", self.STALE_DATA_TIMEOUT_SECONDS)
            except Exception as e:
                logger.warning("Coinbase trade stream error: %s; reconnecting in %ss", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * self.RECONNECT_DELAY_MULTIPLIER, self.RECONNECT_DELAY_MAX)

    # --- direct Binance perp trades -------------------------------------

    def _normalize_perp_trade(self, data: Dict[str, Any], received_ms: int,
                              symbols: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
        """A futures market trade in the shape of an RTDS `crypto_prices` update (stream `perp_spot`)."""
        normalized = self._normalize_binance_trade(data, received_ms, symbols)
        if normalized is None or data.get("e") != "trade" or data.get("X") != "MARKET":
            return None
        return {**normalized, "stream": "perp_spot", "source": "binance_perp", "topic": self.PERP_TOPIC}

    # A futures-only symbol can trade less than once a second when its market is closed (gold on a weekend): its
    # socket reconnects only after this long with no trade (the pings find a dead connection sooner).
    PERP_EXTRA_QUIET_S = 120

    async def _perp_loop(self, symbols: Optional[Sequence[str]] = None, every_trade: bool = False) -> None:
        """Keep one combined futures trade socket open; reconnect with backoff, or when it goes quiet.

        Default: the configured symbols, a trade at the last forwarded price is dropped. `symbols` with
        `every_trade` (the futures-only symbols): every trade is forwarded."""
        import websockets

        delay = self.RECONNECT_DELAY_INITIAL
        accepted = list(self.symbols if symbols is None else symbols)
        quiet_s = self.PERP_EXTRA_QUIET_S if every_trade else self.STALE_DATA_TIMEOUT_SECONDS
        url = self.PERP_WS_URL + "/".join(f"{s}@trade" for s in accepted)
        while self.is_running:
            try:
                logger.info("Connecting to Binance perp trade stream: %s", url)
                async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_queue=None) as ws:
                    delay = self.RECONNECT_DELAY_INITIAL
                    while self.is_running:
                        raw = await asyncio.wait_for(ws.recv(), timeout=quiet_s)
                        received_ms = int(time.time() * 1000)
                        received_perf = time.perf_counter()
                        try:
                            message = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        data = message.get("data", message) if isinstance(message, dict) else None
                        if not isinstance(data, dict):
                            continue
                        normalized = self._normalize_perp_trade(data, received_ms, accepted)
                        if normalized is None:
                            continue
                        if not every_trade:
                            if self._perp_sent.get(normalized["symbol"]) == normalized["value"]:
                                continue
                            self._perp_sent[normalized["symbol"]] = normalized["value"]
                        normalized["received_perf"] = received_perf
                        await self._process_normalized_update(normalized)
            except asyncio.CancelledError:
                break
            except asyncio.TimeoutError:
                logger.warning("No Binance perp trades for %ss on %s; reconnecting", quiet_s, accepted)
            except Exception as e:
                logger.warning("Binance perp trade stream error: %s; reconnecting in %ss", e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * self.RECONNECT_DELAY_MULTIPLIER, self.RECONNECT_DELAY_MAX)

    async def _reconnect_loop(self) -> None:
        """Reconnect with exponential backoff when the websocket is closed."""
        while self.is_running:
            if self.websocket is None:
                success = await self._connect()
                if not success:
                    await asyncio.sleep(self._reconnect_delay)
                    self._reconnect_delay = min(
                        self._reconnect_delay * self.RECONNECT_DELAY_MULTIPLIER,
                        self.RECONNECT_DELAY_MAX,
                    )
                if success and (not self._listen_task or self._listen_task.done()):
                    self._listen_task = asyncio.create_task(self._listen())
            elif not self._listen_task or self._listen_task.done():
                # The socket can remain open while the receive task has died.
                # Drop it so the next iteration creates a clean connection.
                logger.warning("RTDS listener stopped unexpectedly; reconnecting")
                self.websocket = None
            elif (
                self._last_update_monotonic is not None
                and time.monotonic() - self._last_update_monotonic > self.STALE_DATA_TIMEOUT_SECONDS
            ):
                logger.warning(
                    "No RTDS updates received for %.1fs; forcing reconnect",
                    time.monotonic() - self._last_update_monotonic,
                )
                try:
                    await self.websocket.close()
                except Exception:
                    logger.debug("Error closing stale RTDS websocket", exc_info=True)
                self.websocket = None
            await asyncio.sleep(1)

    async def start(self) -> None:
        """Start the RTDS crypto price streaming service."""
        if self.is_running:
            logger.warning("CryptoPriceStreamService already running")
            return

        self.is_running = True
        await self._bootstrap_history()
        connected = await self._connect()
        if connected:
            self._listen_task = asyncio.create_task(self._listen())
        self._ping_task = asyncio.create_task(self._ping_loop())
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())
        if self.binance_direct:
            self._binance_task = asyncio.create_task(self._binance_loop())
        if self.coinbase_direct:
            self._coinbase_task = asyncio.create_task(self._coinbase_loop())
        if self.perp_direct:
            self._perp_task = asyncio.create_task(self._perp_loop())
            if self.perp_extra_symbols:
                self._perp_extra_task = asyncio.create_task(
                    self._perp_loop(self.perp_extra_symbols, every_trade=True))

    async def stop(self) -> None:
        """Stop the RTDS service and close the websocket."""
        if not self.is_running:
            return

        self.is_running = False

        for handle in self._binance_hold.values():
            handle.cancel()
        self._binance_hold.clear()
        self._binance_pending.clear()
        for task in list(self._binance_tasks):
            task.cancel()

        tasks = (self._listen_task, self._ping_task, self._reconnect_task, self._binance_task, self._coinbase_task,
                 self._perp_task, self._perp_extra_task)
        for task in tasks:
            if task:
                task.cancel()

        for task in tasks:
            if not task:
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug("Error waiting for RTDS task shutdown: %s", e, exc_info=True)

        if self.websocket:
            try:
                await self._send_unsubscribe()
            except Exception:
                logger.debug("RTDS unsubscribe during stop failed", exc_info=True)

            try:
                await self.websocket.close()
            except Exception as e:
                logger.debug("Error closing RTDS websocket: %s", e, exc_info=True)
            finally:
                self.websocket = None
