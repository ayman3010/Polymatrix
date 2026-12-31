"""WebSocket service for connecting to Polymarket market data channels."""

from __future__ import annotations
import asyncio
import functools
import json
import logging
import os
import re
import time
import urllib.request
from urllib.parse import urlsplit
from typing import Any, Callable, Container, Dict, List, Optional, Set
import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException
from _workers.services.streams.market_socket import MarketSocket, MarketSocketRejected
from _workers.services.streams.order_book_state import OrderBookState
from _workers.services.monitoring.perf_probe import perf_probe


logger = logging.getLogger(__name__)

# Most of the market channel (about 95% of 800+ frames a second) is single `price_change` events that only
# move book levels; they are applied from the text, without building the JSON.
_PRICE_CHANGE_TAG = '"event_type":"price_change"'
_PRICE_CHANGE_ENTRY = re.compile(r'"asset_id":"([^"]*)","price":"([^"]*)","size":"([^"]*)","side":"([^"]*)"')
_TRADE_TAG = '"last_trade_price"'


class _MarketConnection:
    """One connection to the market channel and the assets it carries.

    The server closes a connection with 1013 "slow consumer: send buffer full" when a burst of its data does not fit
    the server's send buffer, also when this side reads at once: in a one-hour probe on the box (Oct 16), a bare
    reader with the monitor's assets was closed as often as the monitor, with an empty receive queue, and the close
    rate grew with the data rate of the connection. So the assets go over a few connections: a close stops the data
    of fewer markets, and a burst of one market does not hold the data of the others behind it.

    A connection does not apply data of the assets that another connection carries (`foreign`). One connection
    delivers its data in order, but two do not: an asset that moves (a market switches its subscribed token, or a
    token is subscribed again) can land on another connection, and the old one can still deliver older data for it
    (a price_change carries both tokens of a market) after the new connection's book snapshot.
    """

    def __init__(self, index: int) -> None:
        self.index = index
        self.assets: Set[str] = set()
        self.foreign: Set[str] = set()      # subscribed assets that other connections carry
        self.websocket: Any = None
        self.is_connected = False
        self.reconnect_delay = 0.0          # before the next attempt
        self.retry_at = 0.0                 # monotonic time of the next allowed attempt
        self.opened_at = 0.0
        self.listen_task: Optional[asyncio.Task] = None
        self.loop_task: Optional[asyncio.Task] = None
        self.wake: Optional[asyncio.Event] = None   # set when an idle connection gets assets
        self.handler: Optional[Callable[[List[Any]], None]] = None   # reads of this connection (None: the books)


class PolymarketDataStreamService:
    """Service for WebSocket connections to Polymarket market data channels."""
    
    WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
    RECONNECT_DELAY_INITIAL = 1  # seconds, after a failed attempt
    RECONNECT_DELAY_MAX = 60  # seconds
    RECONNECT_DELAY_MULTIPLIER = 2
    # A connection the server ends after this long was healthy, and the next one opens at once. After a shorter one
    # the wait grows from RECONNECT_DELAY_SHORT, so a server that ends each new connection at once is not hammered.
    HEALTHY_CONNECTION_SECONDS = 10
    RECONNECT_DELAY_SHORT = 0.25  # seconds
    RECONNECT_DELAY_SHORT_MAX = 5  # seconds
    # A connection that dies without a close frame is found within PING_INTERVAL + PING_TIMEOUT: 5 to 10 s, not 10 to 40 s (the
    # 10-28 05:31 1011 close left a frozen book for 14 s).
    PING_INTERVAL = 5  # seconds
    PING_TIMEOUT = 5  # seconds
    # The channel closes a quiet connection that sends no text "PING" (1008 "no ping received").
    TEXT_PING_INTERVAL = 10  # seconds
    PRICE_UPDATE_QUEUE_MAXSIZE = 256
    WEBSOCKET_MAX_QUEUE = 16
    # PM_MARKET_SOCKET=websockets reads the channel through the websockets library instead of MarketSocket.
    MARKET_SOCKET_ENV = "PM_MARKET_SOCKET"
    # After each socket read, wait this long before the next one, so a burst of frames comes in one read.
    READ_COALESCE_ENV = "PM_READ_COALESCE_MS"
    READ_COALESCE_MS_DEFAULT = 0.0
    # The subscribed assets are spread over at most this many connections (1: one connection, as before).
    MARKET_CONNECTIONS_ENV = "PM_MARKET_CONNECTIONS"
    MARKET_CONNECTIONS_DEFAULT = 4
    
    def __init__(self):
        """Initialize the WebSocket service."""
        self.subscribed_asset_ids: Set[str] = set()
        self.is_running = False
        self.price_update_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None
        self._price_update_queue: Optional[asyncio.Queue] = None
        self._queue_processor_task: Optional[asyncio.Task] = None
        self._batch_size = 10  # Process up to 10 queued price updates per batch
        self._backlog_warned_at = 0.0
        # Depth and trades for strategies that rest orders; best_bid_ask still drives price updates.
        self.order_books = OrderBookState()
        self.trade_callback: Optional[Callable[[Dict[str, Any]], None]] = None
        self._lean_socket = os.getenv(self.MARKET_SOCKET_ENV, "").strip().lower() != "websockets"
        self._read_coalesce_s = max(
            float(os.getenv(self.READ_COALESCE_ENV, str(self.READ_COALESCE_MS_DEFAULT)) or 0.0), 0.0
        ) / 1000.0
        try:
            count = int(os.getenv(self.MARKET_CONNECTIONS_ENV, "") or self.MARKET_CONNECTIONS_DEFAULT)
        except ValueError:
            count = self.MARKET_CONNECTIONS_DEFAULT
        self._connections = [_MarketConnection(i) for i in range(max(1, count))]
        self._connection_of: Dict[str, _MarketConnection] = {}
        # The channel sends `last_trade_price` only for the subscribed token, and the monitor subscribes one token per
        # market. A trade on the other token is a separate match (a Down seller hits a Down bid; a Down buyer mints
        # with an Up bid), so the paper resting orders need those prints too. This connection subscribes the paired
        # tokens and forwards their prints only: their books and price updates are dropped.
        self._prints = _MarketConnection(len(self._connections))
        self._prints.handler = self._handle_print_messages
        self.print_asset_ids: Set[str] = set()

    @property
    def websocket(self) -> Any:
        """The first connection's socket."""
        return self._connections[0].websocket

    @property
    def is_connected(self) -> bool:
        """True while at least one market connection is open."""
        return any(c.is_connected for c in self._connections)

    def market_open(self, token_id: str) -> bool:
        """True while the connection that carries this token's market (either token of the pair) is open.

        A close is per connection: `is_connected` stays True while any of the others is open, so a strategy
        that must not act on a dead book asks for its own market."""
        for asset in (str(token_id), self.order_books.pair(token_id) or ""):
            conn = self._connection_of.get(asset)
            if conn is not None:
                return conn.is_connected
        return self.is_connected

    @staticmethod
    def _mark_timing(price_data: Dict[str, Any], key: str) -> None:
        """Attach a monotonic timestamp to price_data for latency analysis."""
        timing = price_data.setdefault("_timing", {})
        timing[key] = time.perf_counter()
        
    def set_price_update_callback(self, callback: Callable[[str, Dict[str, Any]], None]):
        """Set callback function to be called when price updates are received.

        Args:
            callback: Function that takes (condition_id, price_data) as arguments.
                      condition_id is the market/condition ID; price_data includes asset_id, best_bid, best_ask, etc.
        """
        self.price_update_callback = callback

    def set_trade_callback(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        """Set a synchronous callback for each `last_trade_price` event (asset_id, side, price, size)."""
        self.trade_callback = callback

    def _apply_book_event(self, message: Dict[str, Any], skip: Container[str] = ()) -> None:
        """Keep order books current and forward trades; data of assets in `skip` is not used."""
        try:
            trade = self.order_books.apply(message, skip)
        except (KeyError, TypeError, ValueError) as e:
            logger.debug(f"Skipping malformed book event: {e}")
            return
        if trade is None or self.trade_callback is None:
            return
        if self.subscribed_asset_ids and trade["asset_id"] not in self.subscribed_asset_ids:
            return
        if trade["asset_id"] in skip:
            return
        try:
            self.trade_callback(trade)
        except Exception as e:
            logger.error(f"Error in trade callback: {e}", exc_info=True)
    
    def _apply_price_change_text(self, text: Any, skip: Container[str] = ()) -> bool:
        """Apply a frame that holds one `price_change` event to the books; False (nothing applied) for any
        other frame, or one whose entries are not in the usual key order, which then takes the JSON path."""
        if not isinstance(text, str) or not text.startswith("{") or _PRICE_CHANGE_TAG not in text:
            return False
        entries = _PRICE_CHANGE_ENTRY.findall(text)
        if not entries or len(entries) != text.count('"asset_id"') or text.count('"event_type"') != 1:
            return False
        try:
            self.order_books.apply_changes(entries, skip)
        except ValueError:
            return False
        return True

    def _use_market_socket(self) -> bool:
        """MarketSocket has no proxy support, so a configured proxy keeps the websockets library."""
        if not self._lean_socket:
            return False
        # The same rule the websockets library uses to pick a proxy.
        uri = urlsplit(self.WS_URL)
        secure = uri.scheme == "wss"
        if urllib.request.proxy_bypass(f"{uri.hostname}:{uri.port or (443 if secure else 80)}"):
            return True
        proxies = urllib.request.getproxies()
        schemes = ("wss", "socks", "https") if secure else ("ws", "socks", "https", "http")
        return not any(proxies.get(scheme) is not None for scheme in schemes)

    async def connect(self) -> bool:
        """Open every connection that carries assets (the first connection when none does).

        Returns:
            True if all of them opened, False otherwise
        """
        targets = [c for c in self._connections if c.assets] or self._connections[:1]
        results = await asyncio.gather(*(self._open(c) for c in targets))
        return all(results)

    async def _open(self, conn: _MarketConnection) -> bool:
        """Open one connection and start reading it; after a failure, wait longer before the next try."""
        if await self._connect(conn):
            conn.listen_task = asyncio.create_task(self._listen(conn))
            return True
        conn.reconnect_delay = min(
            max(conn.reconnect_delay * self.RECONNECT_DELAY_MULTIPLIER, self.RECONNECT_DELAY_INITIAL),
            self.RECONNECT_DELAY_MAX,
        )
        conn.retry_at = time.monotonic() + conn.reconnect_delay
        return False

    async def _connect(self, conn: _MarketConnection) -> bool:
        try:
            if self._use_market_socket():
                try:
                    conn.websocket = await MarketSocket.open(
                        self.WS_URL,
                        conn.handler or functools.partial(self._handle_messages, skip=conn.foreign),
                        coalesce_s=self._read_coalesce_s,
                        ping_interval=self.PING_INTERVAL,
                        ping_timeout=self.PING_TIMEOUT,
                        text_ping_interval=self.TEXT_PING_INTERVAL,
                    )
                except MarketSocketRejected as e:
                    if e.busy:
                        raise  # the server is busy or limits connections: try again later, the same way
                    # The server answered, but not as this client expects: keep to the websockets library.
                    logger.warning(f"Lean market socket refused ({e}); using the websockets library")
                    self._lean_socket = False
                    return await self._connect(conn)
            else:
                conn.websocket = await websockets.connect(
                    self.WS_URL,
                    ping_interval=self.PING_INTERVAL,
                    ping_timeout=self.PING_TIMEOUT,
                    max_queue=self.WEBSOCKET_MAX_QUEUE,
                )
            conn.is_connected = True
            conn.opened_at = time.monotonic()
            logger.info("Market connection %d: successfully connected to Polymarket WebSocket", conn.index)

            # Resubscribe to the assets of this connection
            if conn.assets:
                await self._subscribe(conn, list(conn.assets))

            return True
        except Exception as e:
            logger.error(f"Market connection {conn.index}: failed to connect to WebSocket: {e}")
            conn.is_connected = False
            return False

    async def disconnect(self):
        """Disconnect from the WebSocket server."""
        self.is_running = False

        # Cancel queue processor task
        if self._queue_processor_task:
            self._queue_processor_task.cancel()
            try:
                await self._queue_processor_task
            except asyncio.CancelledError:
                pass

        for conn in (*self._connections, self._prints):
            for task in (conn.listen_task, conn.loop_task):
                if task:
                    task.cancel()
        for conn in (*self._connections, self._prints):
            if conn.websocket:
                try:
                    await conn.websocket.close()
                except Exception as e:
                    logger.error(f"Error closing WebSocket: {e}")
                finally:
                    conn.websocket = None
                    conn.is_connected = False
        logger.info("Disconnected from Polymarket WebSocket")

    async def _subscribe(self, conn: _MarketConnection, asset_ids: List[str]) -> bool:
        """Subscribe to market data for given asset IDs on one connection.

        Args:
            conn: The connection that carries these assets
            asset_ids: List of token IDs to subscribe to

        Returns:
            True if the subscription was sent, False otherwise
        """
        if not conn.is_connected or not conn.websocket:
            logger.warning("Cannot subscribe: WebSocket not connected")
            return False

        try:
            subscription_message = {
                "assets_ids": asset_ids,
                "operation": "subscribe",
                "custom_feature_enabled": True
            }

            subscription_json = json.dumps(subscription_message)
            logger.info(
                "Market connection %d: sending websocket subscription for %d assets. Assets: %s",
                conn.index,
                len(asset_ids),
                asset_ids,
            )
            await conn.websocket.send(subscription_json)
            return True
        except Exception as e:
            logger.error(f"Failed to subscribe to assets: {e}")
            return False

    async def _unsubscribe(self, conn: _MarketConnection, asset_ids: List[str]) -> bool:
        """Unsubscribe from market data for given asset IDs on one connection."""
        if not conn.is_connected or not conn.websocket:
            logger.warning("Cannot unsubscribe: WebSocket not connected")
            return False

        try:
            unsubscribe_message = {
                "assets_ids": asset_ids,
                "operation": "unsubscribe",
                "custom_feature_enabled": True
            }

            unsubscribe_json = json.dumps(unsubscribe_message)
            await conn.websocket.send(unsubscribe_json)
            return True
        except Exception as e:
            logger.error(f"Failed to unsubscribe from assets: {e}")
            return False

    def _place(self, asset_id: str) -> _MarketConnection:
        """Put a new asset on the connection with the fewest assets; the two tokens of a market share one.

        A connection that waits after failed attempts is used only when every connection waits."""
        pair = self.order_books.pair(asset_id)
        conn = self._connection_of.get(pair) if pair else None
        if conn is None:
            now = time.monotonic()
            conn = min(self._connections, key=lambda c: (not c.is_connected and c.retry_at > now, len(c.assets)))
        conn.assets.add(asset_id)
        self._connection_of[asset_id] = conn
        for other in self._connections:
            if other is not conn:
                other.foreign.add(asset_id)
        return conn

    async def subscribe(self, asset_ids: List[str]) -> bool:
        """Subscribe to market data for given asset IDs.

        Args:
            asset_ids: List of token IDs to subscribe to

        Returns:
            True if successful, False if a connection was not open (it subscribes them when it opens)
        """
        normalized_asset_ids = [str(aid) for aid in asset_ids if aid is not None]

        # Filter out already subscribed assets
        new_asset_ids = [aid for aid in dict.fromkeys(normalized_asset_ids) if aid not in self.subscribed_asset_ids]

        if not new_asset_ids:
            logger.debug(f"All {len(asset_ids)} assets already subscribed")
            return True

        # Treat this set as desired local state, then attempt remote sync.
        self.subscribed_asset_ids.update(new_asset_ids)
        by_connection: Dict[_MarketConnection, List[str]] = {}
        for aid in new_asset_ids:
            by_connection.setdefault(self._place(aid), []).append(aid)

        ok = True
        for conn, ids in by_connection.items():
            if conn.is_connected:
                ok = await self._subscribe(conn, ids) and ok
            else:
                # Store for later subscription when connected
                ok = False
                if conn.wake is not None:
                    conn.wake.set()
        return ok

    async def unsubscribe(self, asset_ids: List[str]) -> bool:
        """Unsubscribe from market data for given asset IDs.

        Args:
            asset_ids: List of token IDs to unsubscribe from

        Returns:
            True if unsubscription successful
        """
        normalized_asset_ids = [str(aid) for aid in asset_ids if aid is not None]
        if not normalized_asset_ids:
            return True

        existing_asset_ids = [aid for aid in dict.fromkeys(normalized_asset_ids) if aid in self.subscribed_asset_ids]
        if not existing_asset_ids:
            return True

        # Keep local desired state authoritative for filtering.
        self.subscribed_asset_ids.difference_update(existing_asset_ids)
        self.order_books.discard(existing_asset_ids)
        by_connection: Dict[_MarketConnection, List[str]] = {}
        for aid in existing_asset_ids:
            conn = self._connection_of.pop(aid, None)
            if conn is not None:
                conn.assets.discard(aid)
                by_connection.setdefault(conn, []).append(aid)
            for other in self._connections:
                other.foreign.discard(aid)

        ok = True
        for conn, ids in by_connection.items():
            if conn.is_connected:
                ok = await self._unsubscribe(conn, ids) and ok
        return ok
    

    def _handle_best_bid_ask(self, message: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Handle 'best_bid_ask' event type - best bid/ask price change.
        
        Args:
            message: Parsed JSON message from WebSocket
            
        Returns:
            List with single price data dictionary
        """
        asset_id = message.get("asset_id")
        if not asset_id:
            logger.debug("Best bid/ask event missing asset_id")
            return []
        asset_id = str(asset_id)
        
        best_bid = float(message.get("best_bid", 0)) if message.get("best_bid") else None
        best_ask = float(message.get("best_ask", 0)) if message.get("best_ask") else None
        spread = float(message.get("spread", 0)) if message.get("spread") else None
        
        # logger.debug(f"Best bid/ask - asset_id: {asset_id}, best_bid: {best_bid}, best_ask: {best_ask}, spread: {spread}")
        
        return [{
            "asset_id": asset_id,
            "event_type": "best_bid_ask",
            "timestamp": message.get("timestamp"),
            "market": message.get("market"),
            "best_bid": best_bid,
            "best_ask": best_ask,
            "spread": spread,
        }]
    
    def _handle_market_resolved(self, message: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Handle 'market_resolved' event type - market resolved.
        
        Args:
            message: Parsed JSON message from WebSocket
            
        Returns:
            Empty list (informational event, not a price update)
        """
        market_id = message.get("market")
        market_slug = message.get("slug")
        question = message.get("question")
        winning_asset_id = message.get("winning_asset_id")
        winning_outcome = message.get("winning_outcome")
        
        logger.debug(f"Market resolved - market: {market_id}, slug: {market_slug}, question: {question}, winning: {winning_outcome} (asset: {winning_asset_id})")
        
        # Return empty list as this is informational, not a price update
        return []
    
    def _parse_message(self, message: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Parse WebSocket message and extract price information.
        
        Routes to appropriate handler method based on event_type.
        
        Args:
            message: Parsed JSON message from WebSocket
            
        Returns:
            List of dictionaries with parsed price data (empty list if not a price update)
        """
        event_type = message.get("event_type") or message.get("type")
        if not event_type:
            # Fallback inference for feeds that omit event_type.
            # Keep this limited to best_bid_ask until other event logic is enabled.
            if message.get("asset_id") and (
                "best_bid" in message or "best_ask" in message
            ):
                event_type = "best_bid_ask"
        
        if not event_type:
            logger.debug("Message missing event_type, skipping")
            return []
        
        # Route to appropriate handler
        handlers = {
            "best_bid_ask": self._handle_best_bid_ask,
            "market_resolved": self._handle_market_resolved,
        }
        
        handler = handlers.get(event_type)
        if handler:
            try:
                return handler(message)
            except Exception as e:
                logger.error(f"Error handling {event_type} event: {e}")
                return []
        else:
            return []

    def _extract_messages(self, payload: Any) -> List[Dict[str, Any]]:
        """Flatten websocket payloads into a list of event dictionaries."""
        extracted: List[Dict[str, Any]] = []
        stack: List[Any] = [payload]

        while stack:
            current = stack.pop()

            if isinstance(current, list):
                stack.extend(reversed(current))
                continue

            if not isinstance(current, dict):
                continue

            extracted.append(current)

            # Some websocket payloads wrap events in nested keys.
            for key in ("events", "messages", "data", "payload"):
                nested = current.get(key)
                if isinstance(nested, (dict, list)):
                    stack.append(nested)

        return extracted
    
    async def _process_price_update_queue(self):
        """Background task: hand each price update to the callback as soon as it arrives.

        Updates that queued while the callback ran go out together, up to `_batch_size`;
        nothing waits for more updates to arrive.
        """
        while self.is_running:
            batch = []
            try:
                batch.append(await self._price_update_queue.get())
                while len(batch) < self._batch_size:
                    try:
                        batch.append(self._price_update_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                await self._process_batch(batch)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in price update queue processor: {e}", exc_info=True)
                await asyncio.sleep(0.1)  # Brief pause before retrying

    async def _process_batch(self, batch: List[tuple]):
        """Process a batch of price updates.

        Args:
            batch: List of (condition_id, price_data) tuples
        """
        if not batch or not self.price_update_callback:
            return

        try:
            for condition_id, price_data in batch:
                try:
                    self._mark_timing(price_data, "ws_callback_started_at")
                    timing = price_data.get("_timing") or {}
                    if "ws_queue_put_at" in timing:
                        perf_probe.record_data_lag(
                            (timing["ws_callback_started_at"] - timing["ws_queue_put_at"]) * 1000.0)
                    if asyncio.iscoroutinefunction(self.price_update_callback):
                        await self.price_update_callback(condition_id, price_data)
                    else:
                        loop = asyncio.get_event_loop()
                        await loop.run_in_executor(
                            None,
                            self.price_update_callback,
                            condition_id,
                            price_data,
                        )
                except Exception as e:
                    logger.error(
                        f"Error in price update callback for condition {condition_id}: {e}",
                        exc_info=True,
                    )
        except Exception as e:
            logger.error(f"Error processing price update batch: {e}", exc_info=True)
    
    def drain(self) -> None:
        """Take in market data that has arrived but is not read yet (it waits between coalesced reads)."""
        for conn in self._connections:
            socket = conn.websocket
            if isinstance(socket, MarketSocket):
                socket.drain()

    def _handle_messages(self, messages: List[Any], skip: Container[str] = ()) -> None:
        """Handle the messages of one socket read, in order (MarketSocket calls this); data of assets in `skip`
        (another connection carries them) is not used.

        Runs of plain `price_change` frames are applied to the books together, with one regex pass."""
        run: List[str] = []
        for message_str in messages:
            if (
                isinstance(message_str, str)
                and message_str.startswith("{")
                and _PRICE_CHANGE_TAG in message_str
                and message_str.count('"event_type"') == 1
            ):
                run.append(message_str)
                continue
            if run:
                self._apply_price_change_run(run, skip)
                run = []
            try:
                self._handle_message(message_str, skip)
            except Exception as e:
                logger.error(f"Error handling WebSocket message: {e}", exc_info=True)
        if run:
            self._apply_price_change_run(run, skip)

    def _handle_print_messages(self, messages: List[Any]) -> None:
        """The prints connection: forward the `last_trade_price` events of the print assets to the trade callback;
        every other frame (books, price changes of the paired token) is dropped unread."""
        callback = self.trade_callback
        if callback is None:
            return
        for message_str in messages:
            if not isinstance(message_str, str) or _TRADE_TAG not in message_str:
                continue
            try:
                events = self._extract_messages(json.loads(message_str))
            except (TypeError, ValueError):
                continue
            for event in events:
                if not isinstance(event, dict) or event.get("event_type") != "last_trade_price":
                    continue
                asset_id = str(event.get("asset_id"))
                if asset_id not in self.print_asset_ids:
                    continue
                try:
                    trade = {"asset_id": asset_id, "side": str(event.get("side", "")).upper(),
                             "price": float(event["price"]), "size": float(event.get("size") or 0.0)}
                    self.order_books.note_trade(trade)
                    callback(trade)
                except (KeyError, TypeError, ValueError):
                    continue
                except Exception as e:
                    logger.error(f"Error in trade callback: {e}", exc_info=True)

    async def set_print_assets(self, asset_ids: Set[str]) -> None:
        """Make the prints connection carry exactly these tokens (the paired tokens of the subscribed markets)."""
        wanted = {str(a) for a in asset_ids if a is not None} - self.subscribed_asset_ids
        conn = self._prints
        added, removed = wanted - self.print_asset_ids, self.print_asset_ids - wanted
        self.print_asset_ids = wanted
        conn.assets = set(wanted)
        if conn.is_connected:
            if removed:
                await self._unsubscribe(conn, sorted(removed))
            if added:
                await self._subscribe(conn, sorted(added))
        elif added and conn.wake is not None:
            conn.wake.set()

    def _apply_price_change_run(self, texts: List[str], skip: Container[str] = ()) -> None:
        """Apply consecutive single-event `price_change` frames in order; any doubt sends each frame down the
        one-frame path instead."""
        joined = "\n".join(texts)
        entries = _PRICE_CHANGE_ENTRY.findall(joined)
        if entries and len(entries) == joined.count('"asset_id"'):
            try:
                self.order_books.apply_changes(entries, skip)
                return
            except ValueError:
                pass
        for text in texts:
            try:
                self._handle_message(text, skip)
            except Exception as e:
                logger.error(f"Error handling WebSocket message: {e}", exc_info=True)

    def _handle_message(self, message_str: Any, skip: Container[str] = ()) -> None:
        """Apply one market-channel message to the books and queue its price updates."""
        if message_str and self._apply_price_change_text(message_str, skip):
            return
        # Skip empty messages
        if not message_str or not message_str.strip():
            logger.debug("Received empty message, skipping")
            return

        # Parse JSON message
        try:
            message = json.loads(message_str)
        except json.JSONDecodeError as e:
            logger.warning(f"Message: {message_str}")
            logger.warning(f"Failed to parse JSON message: {e}. Message preview: {message_str[:200] if len(message_str) > 200 else message_str}")
            return
        except Exception as e:
            logger.error(f"Unexpected error parsing message: {e}. Message preview: {message_str[:200] if len(message_str) > 200 else message_str}")
            return

        messages_to_process = self._extract_messages(message)
        if not messages_to_process:
            logger.debug(f"Unexpected message type: {type(message)}")
            return

        # Process each message
        all_price_updates = []
        for msg in messages_to_process:
            if not isinstance(msg, dict):
                logger.debug(f"Skipping non-dict message: {type(msg)}")
                continue

            self._apply_book_event(msg, skip)

            # Parse and handle price updates (can return multiple updates for price_change events)
            price_updates = self._parse_message(msg)
            all_price_updates.extend(price_updates)

        # Queue price updates keyed by condition_id (market) for batching
        if all_price_updates and self._price_update_queue is not None:
            for price_data in all_price_updates:
                self._mark_timing(price_data, "ws_message_parsed_at")
                asset_id = str(price_data.get("asset_id", ""))
                if self.subscribed_asset_ids and asset_id not in self.subscribed_asset_ids:
                    logger.debug(f"Ignoring update for unsubscribed asset: {asset_id}")
                    continue
                if asset_id in skip:
                    continue
                condition_id = price_data.get("market") or asset_id
                condition_id = str(condition_id) if condition_id else asset_id
                self._mark_timing(price_data, "ws_queue_put_at")
                self._price_update_queue.put_nowait((condition_id, price_data))
            backlog = self._price_update_queue.qsize()
            if backlog > self.PRICE_UPDATE_QUEUE_MAXSIZE and time.monotonic() - self._backlog_warned_at > 60:
                self._backlog_warned_at = time.monotonic()
                logger.warning(f"{backlog} price updates are waiting for the monitor")

    async def _listen(self, conn: _MarketConnection):
        """Listen for incoming WebSocket messages on one connection until it ends."""
        socket = conn.websocket
        if isinstance(socket, MarketSocket):
            try:
                await socket.wait_closed()
            except asyncio.CancelledError:
                return
            if conn.websocket is socket:
                logger.warning(
                    f"Market connection {conn.index}: WebSocket connection closed (code {socket.close_code}"
                    f"{': ' + socket.close_reason if socket.close_reason else ''})"
                )
                conn.is_connected = False
            return
        while self.is_running and conn.is_connected:
            try:
                if not socket:
                    logger.warning("WebSocket is None, breaking listen loop")
                    break

                message_str = await socket.recv()
                if message_str == "PONG":
                    continue
                if conn.handler is not None:
                    conn.handler([message_str])
                else:
                    self._handle_message(message_str, conn.foreign)
            except ConnectionClosed as e:
                logger.warning(f"Market connection {conn.index}: WebSocket connection closed ({e})")
                conn.is_connected = False
                break
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error receiving WebSocket message: {e}", exc_info=True)
                await asyncio.sleep(1)  # Brief pause before retrying
        conn.is_connected = False

    async def _connection_loop(self, conn: _MarketConnection):
        """Keep one connection open while it carries assets.

        After a healthy connection ends, the next one opens at once: the old fixed 1 s wait left the books without
        data for about 78 s an hour at 70 server closes an hour.
        """
        while self.is_running:
            if conn.listen_task is not None and not conn.listen_task.done():
                # Connected: wake when the listener ends (the connection closed).
                await asyncio.wait({conn.listen_task})
                if time.monotonic() - conn.opened_at >= self.HEALTHY_CONNECTION_SECONDS:
                    conn.reconnect_delay = 0.0
                else:
                    conn.reconnect_delay = min(
                        max(conn.reconnect_delay * self.RECONNECT_DELAY_MULTIPLIER, self.RECONNECT_DELAY_SHORT),
                        self.RECONNECT_DELAY_SHORT_MAX,
                    )
                conn.retry_at = time.monotonic() + conn.reconnect_delay
                continue
            conn.is_connected = False
            if not conn.assets:
                conn.wake.clear()
                await conn.wake.wait()
                continue
            # Wait out what is left of the delay: time spent idle counts, so a connection that gets an asset
            # long after its last failure opens at once.
            wait = conn.retry_at - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
                if not conn.assets:
                    continue
            await self._open(conn)

    async def start(self):
        """Start the WebSocket service."""
        if self.is_running:
            logger.warning("WebSocket service already running")
            return
        
        self.is_running = True
        
        # Initialize price update queue
        # Unbounded: the reader never waits for the monitor (a held socket gets closed by the server).
        self._price_update_queue = asyncio.Queue()
        
        # Start queue processor task
        self._queue_processor_task = asyncio.create_task(self._process_price_update_queue())
        
        # Initial connections, then one loop per connection keeps it open
        for conn in (*self._connections, self._prints):
            conn.wake = asyncio.Event()
        await self.connect()
        for conn in (*self._connections, self._prints):
            conn.loop_task = asyncio.create_task(self._connection_loop(conn))
    
    async def stop(self):
        """Stop the WebSocket service."""
        await self.disconnect()
    

    def get_subscribed_assets(self) -> Set[str]:
        """Get set of currently subscribed asset IDs.
        
        Returns:
            Set of asset IDs
        """
        return self.subscribed_asset_ids.copy()
    
    def is_subscribed(self, asset_id: str) -> bool:
        """Check if an asset ID is subscribed.
        
        Args:
            asset_id: Token ID to check
            
        Returns:
            True if subscribed, False otherwise
        """
        return asset_id in self.subscribed_asset_ids
