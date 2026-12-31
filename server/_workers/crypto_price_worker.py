"""Background worker for streaming Polymarket RTDS crypto prices.

This worker can be run independently in production deployments, for example:

    python server/_workers/crypto_price_worker.py

It connects to the Real-Time Data Socket (RTDS) at
    `wss://ws-live-data.polymarket.com` and subscribes to Chainlink spot and
    Chainlink 30-second/60-second TWAP streams for a fixed set of symbols:

    - solusdt
    - btcusdt
    - ethusdt
    - xrpusdt
    - dogeusdt, bnbusdt, hypeusdt (from 2026-11-14)

Updates are appended as JSON lines to `crypto_price_updates.log`
in the `_workers` directory. This uses a separate websocket endpoint
and a separate log file from the order book monitor worker, so it
does not interfere with existing market data subscriptions.

Each new record includes `stream` (`chainlink_spot` or `chainlink_twap`),
`source` (`chainlink`), `window_seconds` (null for spot, 30 or 60 for TWAP),
the source observation `timestamp`, RTDS publication timestamp, and local
receive timestamp. TWAP values are retained as received, including
`full_accuracy_value` when supplied by RTDS.
"""

import asyncio
import json
import logging
import os
import signal
import sys
from typing import Any, Dict, List, Optional


# Ensure we can import the server package when running as a script
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
SERVER_DIR = os.path.dirname(CURRENT_DIR)
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _core.logging_config import setup_logging  # noqa: E402
from _workers.services.streams.crypto_price_stream_service import (  # noqa: E402
    CryptoPriceStreamService,
)


logger = logging.getLogger(__name__)


class CryptoPriceWorker:
    """Background worker that collects RTDS crypto price data."""

    # Binance symbols to subscribe to via RTDS
    DEFAULT_SYMBOLS: List[str] = ["solusdt", "btcusdt", "ethusdt", "xrpusdt", "dogeusdt", "bnbusdt", "hypeusdt"]

    def __init__(
        self,
        symbols: Optional[List[str]] = None,
        log_file: Optional[str] = None,
    ) -> None:
        """Initialize the crypto price worker.

        Args:
            symbols: Optional list of Binance symbols to stream. If omitted,
                     uses DEFAULT_SYMBOLS.
            log_file: Optional explicit path for the JSONL log file. If
                      omitted, writes to `crypto_price_updates.log` in the
                      `_workers` directory.
        """
        self.symbols: List[str] = [s.lower() for s in (symbols or self.DEFAULT_SYMBOLS)]
        self.log_file = log_file or os.path.join(
            CURRENT_DIR,
            "crypto_price_updates.log",
        )

        self._shutdown_event: asyncio.Event = asyncio.Event()
        self.is_running: bool = False

        self._stream_service = CryptoPriceStreamService(self.symbols, include_binance=False)
        self._stream_service.set_price_update_callback(self._on_price_update)

    def _setup_signal_handlers(self) -> None:
        """Install signal handlers for graceful shutdown."""

        def _handle_signal(sig: int, frame: Any) -> None:  # type: ignore[override]
            logger.info("Received signal %s, initiating crypto worker shutdown", sig)
            self._shutdown_event.set()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    async def _append_to_log(self, record: Dict[str, Any]) -> None:
        """Append a single normalized price update to the JSONL log."""
        loop = asyncio.get_event_loop()

        def _write() -> None:
            os.makedirs(os.path.dirname(self.log_file), exist_ok=True)
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str) + "\n")

        try:
            await loop.run_in_executor(None, _write)
        except Exception as e:
            logger.error("Failed to append crypto price update to log: %s", e, exc_info=True)

    async def _on_price_update(self, data: Dict[str, Any]) -> None:
        """Handle a normalized crypto price update from RTDS."""
        # Keep source/window/timestamps so spot and TWAP observations can be
        # joined later without retaining the large raw RTDS envelope.
        record = {
            "symbol": data.get("symbol"),
            "source_symbol": data.get("source_symbol"),
            "stream": data.get("stream"),
            "source": data.get("source"),
            "topic": data.get("topic"),
            "window_seconds": data.get("window_seconds"),
            "timestamp": data.get("timestamp"),
            "published_timestamp": data.get("published_timestamp"),
            "received_timestamp": data.get("received_timestamp"),
            "value": data.get("value"),
            "full_accuracy_value": data.get("full_accuracy_value"),
        }
        await self._append_to_log(record)

    async def run(self) -> None:
        """Start streaming crypto prices until a shutdown signal is received."""
        if self.is_running:
            logger.warning("CryptoPriceWorker already running")
            return

        self.is_running = True
        self._setup_signal_handlers()

        logger.info(
            "Starting CryptoPriceWorker for symbols: %s. Log file: %s",
            self.symbols,
            self.log_file,
        )

        try:
            await self._stream_service.start()
            # Block until a shutdown signal is received
            await self._shutdown_event.wait()
        except Exception as e:
            logger.error("Error in CryptoPriceWorker main loop: %s", e, exc_info=True)
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        """Gracefully stop the stream service."""
        if not self.is_running:
            return

        logger.info("Shutting down CryptoPriceWorker")
        self.is_running = False
        try:
            await self._stream_service.stop()
        except Exception as e:
            logger.error("Error stopping CryptoPriceStreamService: %s", e, exc_info=True)


async def main() -> None:
    """Main entrypoint for the crypto price worker."""
    # Configure logging (console only; no shared log files with other workers)
    setup_logging(
        log_level=logging.INFO,
        log_to_file=False,
        log_to_console=True,
        worker_log=True,
    )

    worker = CryptoPriceWorker()
    await worker.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as exc:
        logger.error("Fatal error in crypto_price_worker: %s", exc, exc_info=True)
        sys.exit(1)
