"""Append-only log of every order step, paper and live, for the fill-model calibration.

One JSON line per event in `<dir>/YYYY-MM-DD.jsonl` (UTC day of the event). Each line has `ts_us` (wall clock, µs),
`event` and `mode` ("paper" or "live"), plus the fields of that step:

  decision   a bot asked to trade: trigger book, signal ages in ms (from the price update's _timing marks)
  send, ack  a live order went to the CLOB and came back: cap or limit price, create and post times in ms
  post_timing  each completed or failed POST call: signing, executor queue, HTTP stage timings and stream coverage
  fill_notice  first authenticated positive fill notice, timed against POST/upload and HTTP return (not settlement)
  fill_stream  passive user-stream connection state; a missing notice does not imply a missing fill
  place      a resting bid joined the queue: price, shares, size ahead of it
  queue      a print at our price shortened the size ahead (paper)
  fill       shares filled: price, shares, fee; for a resting bid also the print that filled it
  matched    a live resting order's matched size changed (seen by polling)
  cancel     a resting bid was pulled: shares filled before the cancel
  no_fill    a taker order found nothing to take, with the reason
  markout    the book 1, 5, 30 and 60 s after a fill: mid, and markout_c = (mid - fill price) in cents, signed so
             that a positive value means the price moved in our favour (adverse selection shows as negative)

The gold maker probe (lab `goldmk`, LabStrategy QUOTE_LOG_RULES) also writes, with `rule` and `tok`:

  gold_strike   the market's priceToBeat and how long after the start it was read
  quote         a bid placed (`placed` false: refused), with the fair value and its inputs, the best bid of the other
                makers, the size shown at our price before the post (join_shown) and after it (level_shown)
  unquote       a bid cancelled, with the reason (requote, feed, feed_age, session, filled, stop, settle_hold, ...)
  queue_est     live, at each poll: the shares shown at our price (raw), our open shares, and ahead_max, the running
                minimum of shown - ours from the first poll that shows our bid (the most that can be ahead of us)
  gold_fill     a fill: price, shares, fill_s (the matching print's receive time, live and paper alike; else the
                poll time, anchor "seen"), detect_lag_s, the fair value and edge_c = 100 (fair - price) at fill_s
  gold_markout  1, 5, 30 and 60 s after fill_s: the book mid and mid_markout_c = 100 (mid - price) (the markout of
                the gate), and the model fair value and markout_c = 100 (fair - price) (a diagnostic)
  gold_window   at the close: quote turns, why there were no quotes, the feed latency (receive - trade time) over
                the quote time, bids and fills
  recover       live: a bid that a restart left on the window's rows, read back (and cancelled) before the quotes
  gold_settle   after the resolution, per filled token: outcome, pnl_c per share, rebate_c (estimate)

The stop check of a staked bid (place_resting_order(stake_in_flight=True)) writes `stake_refused` when the bid's
worst loss with the other bids not booked yet could pass the stop loss.

Paper and live orders write the same fields, so the paper engine can be checked step by step against live orders.
`emit` never blocks the event loop and never raises: a background thread writes the lines (env ORDER_EVENT_LOG_DIR).
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import queue
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

LOG_DIR_ENV = "ORDER_EVENT_LOG_DIR"
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
DEFAULT_LOG_DIR = os.path.join(_REPO_ROOT, "order_events")
MAX_QUEUE = 100_000                # lines waiting for the writer; beyond this, lines are dropped and counted


def timing_ages_ms(price_data: Optional[Dict[str, Any]]) -> Optional[Dict[str, float]]:
    """Milliseconds since each perf_counter mark in price_data['_timing'] (how old the signal is at this step)."""
    timing = (price_data or {}).get("_timing")
    if not isinstance(timing, dict):
        return None
    now = time.perf_counter()
    ages = {}
    for key, value in timing.items():
        try:
            ages[key] = round((now - float(value)) * 1000, 3)
        except (TypeError, ValueError):
            continue
    return ages or None


class OrderEventLog:
    def __init__(self, directory: Optional[str] = None) -> None:
        self.directory = directory or os.getenv(LOG_DIR_ENV) or DEFAULT_LOG_DIR
        self._queue: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=MAX_QUEUE)
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.dropped = 0

    def emit(self, event: str, mode: Optional[str] = None, **fields: Any) -> None:
        try:
            row = {"ts_us": time.time_ns() // 1000, "event": event, "mode": mode}
            row.update({k: v for k, v in fields.items() if v is not None})
            self._queue.put_nowait(row)
            self._ensure_writer()
        except queue.Full:
            self.dropped += 1
        except Exception as exc:  # the log must never stop an order
            logger.debug("Order event %s not logged: %s", event, exc)

    def flush(self, timeout: float = 5.0) -> None:
        """Wait until the writer has written every queued line (tests, shutdown)."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)

    def _ensure_writer(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._write_loop, name="order-event-log", daemon=True)
                self._thread.start()

    def _write_loop(self) -> None:
        while True:
            rows = [self._queue.get()]
            while len(rows) < 1000:
                try:
                    rows.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            try:
                self._write(rows)
            except Exception as exc:
                logger.warning("Order event log write failed (%d lines lost): %s", len(rows), exc)
            finally:
                for _ in rows:
                    self._queue.task_done()

    def _write(self, rows) -> None:
        os.makedirs(self.directory, exist_ok=True)
        by_day: Dict[str, list] = {}
        for row in rows:
            day = datetime.datetime.fromtimestamp(row["ts_us"] / 1e6, datetime.timezone.utc).strftime("%Y-%m-%d")
            by_day.setdefault(day, []).append(json.dumps(row, default=str, separators=(",", ":")))
        for day, lines in by_day.items():
            with open(os.path.join(self.directory, f"{day}.jsonl"), "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")


order_event_log = OrderEventLog()
