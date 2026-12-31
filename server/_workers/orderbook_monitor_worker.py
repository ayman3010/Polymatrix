"""Background worker for running the order book monitor service.

This worker can be run independently for production deployments:
    python server/workers/orderbook_monitor_worker.py

Or set RUN_WORKER=false when starting Flask to disable the in-app worker.
"""

import os
import sys

# Add parent directory to path so we can import services
current_dir = os.path.dirname(os.path.abspath(__file__))
server_dir = os.path.dirname(current_dir)
if server_dir not in sys.path:
    sys.path.insert(0, server_dir)

import asyncio
import gc
import logging
import signal
from typing import Optional
from _workers.services.execution.order_execution_service import order_execution_service
from _workers.services.monitoring.orderbook_monitor_service import OrderBookMonitorService
from _workers.services.monitoring.perf_probe import perf_probe
from _workers.services.streams.crypto_price_stream_service import CryptoPriceStreamService
from _core.database_service import database_service
from _core.service_container import container
from _core.logging_config import setup_logging


logger = logging.getLogger(__name__)


class OrderBookMonitorWorker:
    """Background worker that runs the order book monitor service."""
    REDEMPTION_INTERVAL_SECONDS = 300
    STRATEGY_TABLE_POLL_INTERVAL_SECONDS = 300
    REDEMPTION_MAX_CONCURRENCY = 4
    # hypeusdt from 2026-11-14: Binance spot and Chainlink HYPE/USD for the thin-coin maker probe (lab/thin_maker.py).
    DEFAULT_CRYPTO_SYMBOLS = ["btcusdt","ethusdt","solusdt","xrpusdt","bnbusdt","dogeusdt","hypeusdt"]
    # Futures-only symbols on a socket of their own: XAUUSDT is the fair-value feed of the gold maker probe
    # (lab/gold_maker.py, strategy-lab/mechanism_gold_maker.md).
    PERP_EXTRA_SYMBOLS = ("xauusdt",)

    def __init__(self):
        """Initialize the worker."""
        self.monitor = OrderBookMonitorService()
        # Coinbase and Binance perp trades too: the other spot feeds of the lab rules with the feed setting.
        self.crypto_price_stream = CryptoPriceStreamService(self.DEFAULT_CRYPTO_SYMBOLS, coinbase_direct=True,
                                                            perp_direct=True,
                                                            perp_extra_symbols=self.PERP_EXTRA_SYMBOLS)
        # Use container singleton so redeem path gets the same instance as FutureOrdersService
        # (set_future_orders_service is only wired on container.polymarket_api).
        self.polymarket_api = container.polymarket_api
        self.is_running = False
        self._shutdown_event = asyncio.Event()
        self._redemption_task: Optional[asyncio.Task] = None
        self._strategy_table_task: Optional[asyncio.Task] = None
        self._clob_keep_warm_task: Optional[asyncio.Task] = None
        self._perf_probe_task: Optional[asyncio.Task] = None
    
    def _setup_signal_handlers(self):
        """Setup signal handlers for graceful shutdown."""
        def signal_handler(sig, frame):
            self._shutdown_event.set()
        
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
    
    def _setup_execution_callback(self):
        """Setup callback for order execution when triggers are met."""
        order_execution_service.set_strategy_manager(self.monitor.strategy_manager)

        async def execute_order(order_id: str, order_data: dict, price_data: Optional[dict] = None):
            """Callback to execute order when triggered."""
            result = await order_execution_service.execute_future_order(
                order_id,
                order_data,
                price_data,
                active_orders=self.monitor.active_orders,
            )
            if not result.get("success"):
                logger.error(f"Order {order_id} execution failed: {result.get('error')}")
                return result

            # DB was updated (filled status, trigger reduction). active_orders was updated
            # in place by the execution service, so no refresh_orders() needed.
            return result

        async def warm_subscription_metadata(token_id: str, order_data: dict):
            """Warm execution metadata when the first token gets subscribed."""
            await order_execution_service.preload_market_metadata(
                token_id,
                order_data.get("user_id"),
                order_data.get("condition_id"),
            )

        self.monitor.set_order_execution_callback(execute_order)
        self.monitor.set_subscription_warmup_callback(warm_subscription_metadata)
        self.monitor.market_prefetch_callback = order_execution_service.prefetch_market_fees
        self.monitor.live_order_warmup_callback = order_execution_service.warm_live_order_path
        # A restart while a live order was in flight: its row is read again by its CLOB id or order hash.
        self.monitor.startup_reconcile_callback = order_execution_service.reconcile_live_rows_at_startup
        # The keep-warm runs while any live row is open (not only after a new market), for the 4 h and daily bots.
        order_execution_service.set_live_pairs_source(self._live_order_pairs)
        self.crypto_price_stream.set_feature_update_callback(self.monitor.update_crypto_features)
        self.crypto_price_stream.set_price_update_callback(self.monitor.update_crypto_price)

        # Resting limit orders: paper ones join the real queue and fill from the market stream's trades.
        self.monitor.resting_order_executor = order_execution_service
        order_execution_service.set_order_books(self.monitor.websocket_service.order_books)
        self.monitor.websocket_service.set_trade_callback(order_execution_service.record_market_trade)

    def _live_order_pairs(self):
        """(condition id, user id) of the rows the monitor holds that are not paper (the monitor's own rule)."""
        return {
            (str(order.get("condition_id")), order.get("user_id"))
            for by_token in list(self.monitor.active_orders.values())
            for orders in list(by_token.values())
            for order in orders
            if order.get("live_trading") is not False and order.get("user_id") and order.get("condition_id")
        }

    async def _redeem_for_user(self, user_id: str, semaphore: asyncio.Semaphore):
        """Redeem positions for one user without blocking the event loop."""
        async with semaphore:
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    None,
                    self.polymarket_api.redeem_all_positions,
                    user_id
                )
                if result.get("errors"):
                    logger.warning(
                        f"Redemption failed for user {user_id}: {result.get('errors', [])}"
                    )
            except Exception as e:
                logger.error(f"Error redeeming for user {user_id}: {e}")
    
    async def _redemption_loop(self):
        """Redeem positions every 5 minutes for users with active orders."""
        while self.is_running:
            try:
                # Get monitored user_ids (async database call)
                try:
                    users = await asyncio.get_event_loop().run_in_executor(
                        None,
                        lambda: database_service.execute_query(
                            # A live fill settled from the market result has its PnL but can still hold
                            # winnings to redeem: its user stays in the loop for a week after the settlement.
                            """SELECT DISTINCT user_id
                               FROM future_orders
                               WHERE pnl IS NULL
                                  OR (status = 'filled' AND order_id NOT LIKE 'paper-%'
                                      AND COALESCE(settled_at, triggered_at)
                                          > CURRENT_TIMESTAMP - INTERVAL '7 days')""",
                            fetch_all=True
                        )
                    )
                    user_ids = [u.get("user_id") for u in users if u.get("user_id")]
                except Exception as e:
                    logger.error(f"Error getting monitored users: {e}")
                    continue
                
                if not user_ids:
                    await asyncio.sleep(self.REDEMPTION_INTERVAL_SECONDS)
                    continue
                
                # Redeem concurrently so one slow user does not stall the whole pass.
                semaphore = asyncio.Semaphore(self.REDEMPTION_MAX_CONCURRENCY)
                redemption_tasks = [
                    asyncio.create_task(self._redeem_for_user(user_id, semaphore))
                    for user_id in user_ids
                ]
                await asyncio.gather(*redemption_tasks)

                if not self.is_running:
                    break
                await asyncio.sleep(self.REDEMPTION_INTERVAL_SECONDS)
            
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in redemption loop: {e}")
                await asyncio.sleep(60)  # Wait before retrying

    async def _strategy_table_loop(self):
        """Every 5 minutes: read `strategy_instance` rows and resolve OrderStrategy instances."""
        while self.is_running:
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None,
                    self.monitor.strategy_manager.poll_strategy_table,
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in strategy table poll: {e}", exc_info=True)
                await asyncio.sleep(60)
                continue

            if not self.is_running:
                break
            await asyncio.sleep(self.STRATEGY_TABLE_POLL_INTERVAL_SECONDS)
    
    async def run(self):
        """Run the worker."""
        self.is_running = True
        self._setup_signal_handlers()
        self._setup_execution_callback()
        order_execution_service.start_latency_tracking()
        
        try:
            await self.monitor.start()
            await self.crypto_price_stream.start()
            
            # Start redemption loop (runs every 5 minutes)
            self._redemption_task = asyncio.create_task(self._redemption_loop())
            self._strategy_table_task = asyncio.create_task(self._strategy_table_loop())
            self._clob_keep_warm_task = asyncio.create_task(order_execution_service.keep_clob_connection_warm())
            self._perf_probe_task = asyncio.create_task(perf_probe.run(order_execution_service.clob_server_time))

            # The startup objects (modules, clients, loaded rows) live for the whole process: keep them out of
            # the collector, whose full passes over them held the loop for 40-60 ms.
            gc.collect()
            gc.freeze()
            
            # Wait for shutdown signal
            await self._shutdown_event.wait()
            
        except Exception as e:
            logger.error(f"Error in order book monitor worker: {e}", exc_info=True)
        finally:
            await self.shutdown()
    
    async def shutdown(self):
        """Shutdown the worker gracefully."""
        if not self.is_running:
            return
        
        self.is_running = False

        # First the live orders in flight and their checks (10 s at most), while the monitor still runs: no new
        # live order goes out from here on.
        try:
            await order_execution_service.drain()
        except Exception as e:
            logger.error("Error waiting for live orders at shutdown: %s", e, exc_info=True)

        try:
            await order_execution_service.stop_latency_tracking()
        except Exception as e:
            logger.error("Error stopping passive fill timing: %s", type(e).__name__)
        
        try:
            await self.monitor.stop()
        except Exception as e:
            logger.error(f"Error stopping monitor: {e}", exc_info=True)

        try:
            await self.crypto_price_stream.stop()
        except Exception as e:
            logger.error(f"Error stopping crypto price stream: {e}", exc_info=True)
        
        # Cancel redemption task
        if self._redemption_task:
            self._redemption_task.cancel()
            try:
                await self._redemption_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"Error stopping redemption task: {e}", exc_info=True)

        if self._clob_keep_warm_task:
            self._clob_keep_warm_task.cancel()

        if self._perf_probe_task:
            self._perf_probe_task.cancel()

        if self._strategy_table_task:
            self._strategy_table_task.cancel()
            try:
                await self._strategy_table_task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"Error stopping strategy table task: {e}", exc_info=True)


async def main():
    """Main entry point for the worker."""
    # Configure logging (log file writing disabled)
    setup_logging(
        log_level=logging.INFO,
        log_to_file=False,  # Log file writing disabled
        log_to_console=True,
        worker_log=True
    )
    
    worker = OrderBookMonitorWorker()
    await worker.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)
