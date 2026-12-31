"""Strategy lab: runs the rule-based paper strategies of `lab/rules.py`, one rule per bot.

A bot named `{coin}_lab_{rule}_{interval}` gets one Up and one Down row per window, like UpDown. The rows
start when the monitoring window opens; the clock then drives the rule:
  * taker rules pick a side once per window and buy it TAKER_DELAY_S later through the normal paper fill
    (depth walk, taker fee, price cap);
  * maker rules rest post-only bids through the resting-order executor and book the fills at the stop.
  * the `protmaker` maker also pulls its bids on each Binance update that leaves them stale (`_maker_spot_event`);
  * the `staleask` taker rule is event driven: every Binance update runs the fair-value move detector of
    `lab/stale_ask.py`, and a 5c move buys the stale ask (`_stale_ask_event`). Paper fills on the book 12 ms plus
    a drawn exchange hold later (the order leg, then one of the holds measured on live orders: 173 ms to 3.5 s; no
    hold on the 4h markets, which have no taker delay);
    live sends the same order at once, because the exchange adds its hold itself. The decision is the same code
    for both: only the send differs.
Live runs only the rules in LIVE_RULES (staleask, and the protmaker maker for the live maker probe of
strategy-lab/live_plan_2026-10-28.md); windows of live rows of the other rules are skipped. A live maker window cancels
at once on a pull (no simulated leg), reads its fills from the exchange at most every LIVE_POLL_S, and stops quoting
on a guard: LIVE_MAX_PLACES bids in the window (LIVE_MAX_PLACES_BY_RULE for a rule that re-quotes more), or
LIVE_MAX_FAILS refused bids in a row.
The `goldmk` maker (gold 15m probe, `lab/gold_maker.py`) reads the Binance XAUUSDT futures tape that this strategy
keeps from the `perp_spot` updates of xauusdt, and the market's priceToBeat that it reads from Gamma (`_gold_strike`).
Its windows also write the `quote`, `unquote`, `queue_est`, `gold_fill`, `gold_markout`, `gold_window`, `recover` and
`gold_settle` lines of the order event log (QUOTE_LOG_RULES). For these rules the live window and its paper twin keep
the same guards (bids per window, refused posts in a row, the settle hold, the stake in flight), a live window reads
back the bid that a restart left on its rows before it quotes (RECOVER_RULES), and its bids expire shortly after the
rule's stop.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from _core import market_cap
from _core.trading import fill_model
from _services.updown_parameters import parse_snapshot
from _workers.services.execution.order_event_log import order_event_log
from _workers.services.strategies.lab import gold_maker, maker_delays, rules, stale_ask, thin_maker
from _workers.services.strategies.lab.signals import SPOT_FEEDS, Signals, feed_key
from _workers.services.strategies.late_favourite import twap_lock
from _workers.services.strategies.resting_maker_strategy import (MakerWindow, Placement, RestingMakerStrategy,
                                                                  _start_now)

logger = logging.getLogger(__name__)

# Rules that also trade live: the stale-ask takers, the protected maker (live maker probe, Oct 28) and the sub-cent
# favourite bid (live probe, strategy-lab/mechanism_subcent_favourite.md) and the touch probe (queue-place probe,
# strategy-lab/probe_plan_queue_place.md) and the gold maker probe (strategy-lab/mechanism_gold_maker.md). The other
# lab rules are paper only: their live windows are skipped.
# signalbid: the Binance-move maker probe (research/signal-maker, 2026-11-15; settings move_bp 2.7, hold_s 30).
LIVE_MAKER_RULES = frozenset({"protmaker", "subcentfav", "touchprobe", "goldmk", "thinmk", "signalbid"})
LIVE_RULES = frozenset(stale_ask.MARGINS) | LIVE_MAKER_RULES
# Fast rules whose LIVE windows also step on each update of their feed (not only on the 100 ms clock). signalbid: the
# live BTC move maker posted 121 ms p50 / 384 ms p90 after the Binance receive (2026-11-15); about half of that is the
# wait for the next clock turn.
# The fast step (research/signal-maker section 9, speed fixes): live and twin alike, the step starts inside the feed
# handler (an eager task) and sends its posts before any other work: the rule runs, each side's cancel then post goes
# out at once (the two sides in parallel), and the risk gates read memory only (market cap, day cap, live guard here;
# pause and stop in the executor's fast gate). The fill reads, cancel retries and checks come after the sends. Each
# post writes a `signal_post` line: Binance trade ms, box receive us, decision us, send start us, and live also send
# end us and ack us.
LIVE_FAST_RULES = frozenset({"signalbid"})
# Paper bids of these rules use the cancels-ahead queue model (OrderExecutionService.PAPER_CANCEL_SHARE). From
# 2026-11-15 no rule does: every paper bid joins behind fill_model.QUEUE_SHARE['crypto'] of its level and moves on
# prints only (the shared fill model, fit on the live thinmk, touchprobe and signalbid bids:
# research/fill-calibration). The set stays so that a rule can go back to the old model.
PAPER_CANCELS_AHEAD_RULES = frozenset()
# Rules whose prices are sub-cent on purpose: a live bid off the market tick is refused, never rounded down.
EXACT_PRICE_RULES = frozenset({"subcentfav"})
# Rules whose windows write the quote, unquote, queue_est, fill, fair-value markout and settle lines (goldmk:
# gold_fill, gold_markout, gold_window, gold_settle; thinmk, the thin-coin 5m probe of lab/thin_maker.py: thin_*).
QUOTE_LOG_RULES = frozenset({"goldmk", "thinmk"})
LOG_PREFIX = {"goldmk": "gold", "thinmk": "thin"}
# Live bids per window for a rule that re-quotes more than LIVE_MAX_PLACES allows (goldmk: the simulation on the data
# gives a median 142 and a max 401 bids per window).
LIVE_MAX_PLACES_BY_RULE = {"goldmk": gold_maker.LIVE_MAX_PLACES, "thinmk": thin_maker.LIVE_MAX_PLACES}
# Rules that post on a token at most once per this many seconds (a post refused by the stake check counts), live and
# twin alike, and that count their cancelled bids as their own in the book for GHOST_S_BY_RULE (thinmk v1.2: the first
# live session followed every move of the touch, several posts a second, and rejoined its own cancelled bid).
REPLACE_GAP_S_BY_RULE = {"thinmk": thin_maker.REPLACE_GAP_S}
GHOST_S_BY_RULE = {"thinmk": thin_maker.GHOST_S}
# Live windows of these rules read the bid that the row holds from before a restart (polymarket_order_id), cancel it
# and book its matched shares before the first quote.
RECOVER_RULES = QUOTE_LOG_RULES


def _ms(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class _Window(MakerWindow):
    rule: str = ""
    taker: Optional[rules.TakerRule] = None
    maker: Optional[rules.MakerRule] = None
    params: Dict[str, Any] = field(default_factory=dict)  # the bot's settings (rules.resolve)
    begin: float = 0.0
    stop: float = 0.0
    armed: Optional[Tuple[str, float]] = None              # taker: (token, decision time)
    resting: Dict[str, Placement] = field(default_factory=dict)
    state: Dict[str, Any] = field(default_factory=dict)
    ticks: int = 0                                         # steps run in this process
    view_inputs: Optional[Tuple[str, str, FrozenSet[str]]] = None   # (Up token, Down token, rule inputs)
    idle: Optional[Callable[["_Window", float], bool]] = None        # taker: True on ticks its rule passes
    quiet: bool = False                                    # taker: a step ran to the end and the rule passed

    @property
    def live(self) -> bool:
        return self.rows["U"].get("live_trading") is not False

    @property
    def skips_live(self) -> bool:
        """A live window of a paper-only rule: skipped on its first step."""
        return self.live and self.rule not in LIVE_RULES

    def due(self, now: float):
        if now >= self.stop:
            return "close"
        if now >= self.begin:
            # Once a step has run to the end (the live-row and executor checks are done and the view built
            # without an error), a tick the rule provably passes is skipped: it would only build a view, get
            # None and count the tick. A view that raises keeps every tick, so its error is logged each time.
            if (self.idle is not None and self.quiet and self.armed is None
                    and not self.skips_live and self.idle(self, now)):
                return None
            return "tick"
        return None


def _idle_always(window: _Window, now: float) -> bool:
    return True


def _idle_hourend(window: _Window, now: float) -> bool:
    """`_hourend` before the last 10 s, once the candle open is kept or no longer read: None, nothing written."""
    return now < window.end - rules.HOUREND_S and ("open" in window.state or now >= window.start + 30)


# Taker decides that pass on some ticks without reading or writing anything that matters: decide -> idle test.
_IDLE_TICKS: Dict[Callable, Callable[[_Window, float], bool]] = {
    rules._never: _idle_always,
    rules._hourend: _idle_hourend,
}


class LabStrategy(RestingMakerStrategy):
    STRAT_NAME = "lab"
    STRAT_NAME_SEGMENT = "_lab_"
    LOG_NAME = "Lab"
    # Rows load monitor_interval + 60 s before the end. A window that opens sooner than this after the
    # 5-minute order poll would start late, so the poll then also queues the window after it.
    GENERATION_LEAD_S = 360
    # A staleask window with no strike reads the market's start price; Polymarket shows it shortly after the start.
    STRIKE_WAIT_S = 10.0
    STRIKE_RETRY_S = 30.0
    # Paper bids rest, and paper cancels take effect, after a delay drawn from the live send-to-ack times of the
    # rule's own order path (lab/maker_delays.py with rule=, _core/trading/fill_model.py: signalbid post p50 361 ms,
    # thinmk 47 ms, touchprobe 34 ms). Prints in the cancel delay can still fill the bid, as live. Tests set it off.
    PAPER_ORDER_DELAYS = True
    # Live maker windows: the exchange's order record is read at most this often per bid (one REST call each), and
    # the window stops quoting after LIVE_MAX_PLACES bids (the paper bot placed 34 a window on average) or after
    # LIVE_MAX_FAILS refused bids in a row (a key, balance or venue problem: the bot must not hammer the CLOB).
    LIVE_POLL_S = 0.5
    LIVE_MAX_PLACES = 150
    # A live bid with less than this left is filled: the exchange matches to 4.99 and refuses to cancel the rest.
    LIVE_DUST_SHARES = 0.05
    # After a confirmed cancel the side stays blocked until a fill read that left this long after the cancel came
    # back: a read that failed, or an order record that lags the match, would otherwise free a filled side. Counted
    # from the clock turn before the cancel's answer (a pull answers between turns): 0.35 s is 0.25 s after the
    # answer with 0.1 s turns.
    LIVE_VERIFY_S = 0.35
    LIVE_MAX_FAILS = 5
    # A live close waits up to this long past the stop for a pull still on its way or an unconfirmed cancel.
    LIVE_CLOSE_WAIT_S = 10.0
    # A live stale-ask order refused by a venue pause: paper stale-ask fills are refused this long after it, as the
    # venue took no orders (the halt of 2026-10-29 18:05 to 18:13 UTC refused three live orders that paper filled).
    VENUE_PAUSE_S = 60.0

    def __init__(self, monitor_service):
        super().__init__(monitor_service)
        self.signals = Signals()
        self._peer_tokens: Dict[str, Tuple[str, str]] = {}     # market slug -> (Up token, Down token)
        self._now = time.time                                   # tests replace the clock
        self._stale_log: Optional[stale_ask.StaleAskLog] = None
        # (windows version, coin -> staleask windows in window order): rebuilt when a window comes or goes.
        self._stale_index: Tuple[int, Dict[str, List[_Window]]] = (-1, {})
        # Start price reads (`_stale_strike`), per (coin, window start): one serves every twin bot on that window.
        self._strike_reads: Set[Tuple[str, int]] = set()
        self._strike_retry: Dict[Tuple[str, int], float] = {}
        self._strike_pool: Optional[ThreadPoolExecutor] = None
        # A live stale-ask order refused by a venue pause (restart, post-only, cancel-only, trading disabled):
        # the paper twins buy nothing until this time either, since live could not (VENUE_PAUSE_S).
        self._venue_pause_until = 0.0
        # The candle open of `hourendtk` per (coin, hour start): the first Binance trade at or after the start, read
        # from the Binance REST (`_endgame_open`); None when the hour has no trade in its first 30 s. The stream
        # cannot give it: it drops a trade at the last price, and a restart or a reconnect loses the first trades.
        self._hour_opens: Dict[Tuple[str, int], Optional[float]] = {}
        self._open_reads: Set[Tuple[str, int]] = set()
        self._open_retry: Dict[Tuple[str, int], float] = {}
        self._open_pool: Optional[ThreadPoolExecutor] = None
        # The Binance XAUUSDT futures trades of the goldmk windows (every trade, stream perp_spot of xauusdt), and the
        # priceToBeat of each gold market (`_gold_strike`: one Gamma read per market at a time, shared by the twins).
        self.gold_tape = gold_maker.Tape()
        self._gold_strikes: Dict[str, float] = {}
        self._gold_strike_reads: Set[str] = set()
        self._gold_strike_retry: Dict[str, float] = {}
        # Gamma reads of goldmk on pools of their own: a slow outcome read must not hold the next window's priceToBeat
        # read, nor a staleask strike read.
        self._gold_pool: Optional[ThreadPoolExecutor] = None
        self._gold_settle_pool: Optional[ThreadPoolExecutor] = None
        # The settle hold of each live goldmk bot: (checked at, hold), refreshed in the background (_gold_hold).
        self._gold_holds: Dict[str, Tuple[float, bool]] = {}
        self._gold_hold_reads: Set[str] = set()

    def generate_strategy_orders(self, strategy_row: Dict[str, Any]) -> None:
        """Queue the next window, plus the one after it when the next one opens too soon."""
        row = dict(strategy_row)
        name = str(row.get("strat_name") or "").strip().lower()
        for _ in range(2):
            _, _, _, market_expires_at, start_ts = self.define_market_props(row.get("last_order_expires_at"), name)
            super().generate_strategy_orders(row)
            if start_ts - time.time() >= self.GENERATION_LEAD_S:
                return
            row["last_order_expires_at"] = market_expires_at

    @staticmethod
    def _after_close_s(strat_name: str) -> int:
        """Seconds a rule's rows outlive the market end (0 for every rule but the after-the-end ones)."""
        _, _, rule, _ = rules.resolve(rules.rule_name(strat_name, LabStrategy.STRAT_NAME_SEGMENT) or "")
        return rule.after_close_s if rule is not None else 0

    def expires_after_end_s(self, strat_name: str) -> int:
        # create_future_order sets expires_at from the market's endDate, so the extra seconds go there.
        return self._after_close_s(strat_name)

    def define_market_props(self, last_order_expires_at, strat_name: str):
        """Like UpDown, but a rule that quotes after the end gets rows that expire `after_close_s` later.

        The next window still starts at the previous market's end: the extra seconds are taken off the last
        row's expiry before the next window is chosen."""
        extra = self._after_close_s(strat_name)
        if extra and last_order_expires_at is not None:
            last_order_expires_at = last_order_expires_at - timedelta(seconds=extra)
        market_slug, coin, minutes, market_expires_at, start_ts = super().define_market_props(
            last_order_expires_at, strat_name
        )
        return market_slug, coin, minutes, market_expires_at + timedelta(seconds=extra), start_ts

    def record_crypto_price(self, update: Dict[str, Any]) -> None:
        coin = self._slug_coin(str(update.get("symbol", "")))
        if coin == gold_maker.COIN:
            # Gold: only the goldmk tape reads it (no Chainlink TWAP rule, no stale-ask or fast step on gold).
            if update.get("stream") == "perp_spot":
                self.gold_tape.add_update(update)
            return
        self.signals.record(coin, update)
        feed = SPOT_FEEDS.get(str(update.get("stream")))
        if feed is not None and feed != "binance":          # Coinbase or the Binance perp: the rules on that feed
            try:
                self._stale_ask_event(coin, update, feed)
            except Exception as e:
                logger.error("Lab staleask failed on a %s update: %s", feed, e, exc_info=True)
            try:
                self._fast_steps(coin, feed, update)
            except Exception as e:
                logger.error("Lab fast step failed on a %s update: %s", feed, e, exc_info=True)
            return
        if update.get("stream") == "spot":
            try:
                self._stale_ask_event(coin, update, "binance")
            except Exception as e:      # a rule must never break the price feed
                logger.error("Lab staleask failed on a Binance update: %s", e, exc_info=True)
            try:
                self._maker_spot_event(coin, update)
            except Exception as e:
                logger.error("Lab maker pull failed on a Binance update: %s", e, exc_info=True)

    # --- protected maker pull (event driven) --------------------------------

    def _fast_steps(self, coin: str, feed: str, update: Optional[Dict[str, Any]] = None) -> None:
        """Run a step of each free window of a fast rule (setting fast) on this feed (setting feed) at once, not at
        the next clock turn (paper windows; live windows of LIVE_FAST_RULES). The step starts here, in the feed
        handler, and runs up to its first wait (the send of a post), before this update's other work."""
        now = self._now()
        rcv_s = None
        if update is not None:
            try:
                rcv_s = float(update["received_timestamp"]) / 1000.0
            except (KeyError, TypeError, ValueError):
                rcv_s = None
        for window in list(self._windows.values()):     # an eager step must not change the dict under the loop
            if self._fast_window(window, coin, feed, now):
                window.busy = True
                window.clock = now
                window.state["feed_step"] = rcv_s
                self._spawn_stale_task(self._run(window, "tick"), eager=True)
            elif window.busy and self._fast_window(window, coin, feed, now, busy_ok=True):
                # A step is busy (a cancel or a post on its way): keep only the latest feed update; it runs as soon
                # as the step ends (_run), not at the next clock turn.
                window.state["feed_pending"] = rcv_s

    async def _run(self, window, action) -> None:
        """A step, then the latest feed update that came while it was busy (one step for all of them)."""
        await super()._run(window, action)
        while action != "close" and "feed_pending" in window.state:
            rcv_s = window.state.pop("feed_pending")
            now = self._now()
            maker = window.maker
            if (maker is None or window.busy
                    or not self._fast_window(window, window.coin, maker.feed, now)):
                return
            window.busy = True
            window.clock = now
            window.state["feed_step"] = rcv_s
            window.state["step_coalesced"] = True
            await super()._run(window, "tick")

    @staticmethod
    def _fast_window(window, coin: str, feed: str, now: float, busy_ok: bool = False) -> bool:
        """A window that steps on this feed update: a fast rule on this feed and coin, free (or busy with busy_ok),
        inside its quote time; paper always, live only for LIVE_FAST_RULES."""
        return (window.maker is not None and window.maker.fast and window.maker.feed == feed and window.coin == coin
                and not window.done and (busy_ok or not window.busy)
                and (not window.live or window.rule in LIVE_FAST_RULES)
                and window.begin <= now < window.stop)

    def _maker_spot_event(self, coin: str, update: Dict[str, Any]) -> None:
        """Pull the resting bids of the on_spot maker windows (protmaker) that this Binance update leaves stale, and
        run the fast steps of the Binance windows."""
        self._fast_steps(coin, "binance", update)
        windows = [w for w in self._windows.values() if w.resting and w.maker is not None and w.maker.on_spot
                   and w.coin == coin and not w.done]
        if not windows:
            return
        try:
            rcv_s = float(update["received_timestamp"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            return
        now = self._now()
        move = self.signals.move_bp(coin, rcv_s, rules.PROT_MOVE_S)
        for window in windows:
            # Not in the last second before the stop: the close books the fills, and a pull still running then
            # would leave its fill out.
            if not (window.begin <= now < window.stop - 1.0):
                continue
            fair_up = self.signals.fair_up(coin, window.start, window.end, rcv_s, binance=True,
                                           vol_scale=rules.PROT_VOL_SCALE)
            for tok in list(window.resting):
                fair = None if fair_up is None else (fair_up if tok == "U" else 1 - fair_up)
                reason = rules.protmaker_pull(window.state, tok, fair, move, now)
                if reason is None:
                    continue
                placement = window.resting.pop(tok)
                logger.info(
                    "Lab %s %s pulls %s at %.2f: %s, fair %s, 1 s move %s bp, %.1f ms after the Binance receive",
                    window.rule, window.rows[tok].get("market_slug"), tok, placement.price, reason,
                    None if fair is None else round(fair, 4), None if move is None else round(move, 2),
                    (now - rcv_s) * 1000.0,
                )
                if window.live:     # marked now, not when the task starts: a turn may quote before that
                    window.state.setdefault("cancelling", set()).add(tok)
                self._spawn_stale_task(self._pull(window, tok, placement))

    async def _pull(self, window: _Window, tok: str, placement: Placement) -> None:
        """Cancel a pulled bid after the order leg: in paper, prints in that time can still fill it, as live."""
        executor = self._executor()
        if executor is None:
            window.state.get("cancelling", set()).discard(tok)
            return
        if not window.live:             # live: the real order leg is the cancel's own trip to the exchange
            await self._paper_delay(maker_delays.cancel_s, window)
            placement.filled = await executor.cancel_resting_order(window.rows[tok], placement.key)
            await self._paper_confirm_leg()
            return
        try:
            await self._live_cancel(window, tok, placement, executor)
        finally:
            window.state.get("cancelling", set()).discard(tok)

    async def _live_cancel(self, window: _Window, tok: str, placement: Placement, executor) -> None:
        """Cancel a live bid. If the exchange did not confirm the cancel and the bid is not fully filled, it may still
        rest: keep it as stuck, quote no new bid on that side, and cancel it again (each step, and at the close)."""
        matched = await executor.cancel_resting_order(window.rows[tok], placement.key)
        placement.filled = max(placement.filled, matched)       # matched shares only grow (read after the await)
        confirmed = getattr(executor, "cancel_confirmed", lambda key: True)(placement.key)
        stuck = window.state.setdefault("stuck", {})
        if confirmed or placement.filled >= placement.shares - self.LIVE_DUST_SHARES:
            if stuck.get(tok) is placement:
                del stuck[tok]
            if placement.filled < placement.shares - self.LIVE_DUST_SHARES:
                if confirmed and getattr(executor, "cancel_final", lambda key: False)(placement.key):
                    # The user WebSocket gave the cancel and the final matched size (fill identity checked): the side
                    # is free now, no LIVE_VERIFY_S read. Else (a gap, stale, a FAILED or missing trade): verify.
                    # The final size may come from another cancel of the same bid (a stop sweep): take it too.
                    final = getattr(executor, "final_matched", None)
                    if final is not None:
                        placement.filled = max(placement.filled, final(placement.key))
                    verify = window.state.get("verify") or {}
                    if verify.get(tok, (None,))[0] is placement:
                        del verify[tok]
                else:
                    window.state.setdefault("verify", {})[tok] = (placement, window.clock)
            return
        if stuck.get(tok) is not placement:
            logger.error("Lab %s %s: cancel of live bid %s on %s not confirmed; side blocked, cancel retried",
                         window.rule, window.rows[tok].get("market_slug"), placement.key, tok)
        stuck[tok] = placement

    # --- stale-ask taker (event driven) -----------------------------------

    def _stale_ask_event(self, coin: str, update: Dict[str, Any], feed: str = "binance") -> None:
        """Run the move detector of every open staleask window on this coin and feed (setting feed): the fair-value
        move, or with setting event_move_bp the feed's own price move; act on an event."""
        windows = [w for w in self._stale_windows(coin) if not w.done and stale_ask.spot_feed_for(w.params) == feed]
        if not windows:
            return
        try:
            rcv_s = float(update["received_timestamp"]) / 1000.0
        except (KeyError, TypeError, ValueError):
            return
        now = self._now()
        for window in windows:
            if window.rule in stale_ask.ENDGAME_S:
                self._endgame_event(window, coin, update, rcv_s, now, feed)
                continue
            if not (window.begin <= now < window.stop):
                continue
            fair_up = self.signals.fair_up(coin, window.start, window.end, rcv_s, binance=True,
                                           vol_scale=stale_ask.vol_scale_for(window.params), feed=feed)
            if fair_up is None:
                self._stale_strike(window, now)
                continue
            move_z = stale_ask.event_move_z_for(window.params)
            if move_z > 0:
                self._stale_z_event(window, coin, feed, fair_up, update, rcv_s, now, move_z)
                continue
            move_bp = stale_ask.event_move_bp_for(window.params)
            if move_bp > 0:
                detector = window.state.setdefault("stale_bp_detector", stale_ask.PriceMoveDetector(move_bp))
                side = detector.update(rcv_s, self.signals.move_bp(feed_key(coin, feed), rcv_s,
                                                                   stale_ask.EVENT_LOOKBACK_S))
                if side is not None:
                    self._stale_decide(window, side, fair_up, None, update, now)
                continue
            detector = window.state.setdefault("stale_detector", stale_ask.FairMoveDetector())
            side = detector.update(rcv_s, fair_up)
            if side is not None:
                self._stale_decide(window, side, fair_up, detector.base, update, now)

    def _stale_z_event(self, window: _Window, coin: str, feed: str, fair_up: float, update: Dict[str, Any],
                       rcv_s: float, now: float, move_z: float) -> None:
        """The altz event (strategy-lab/mechanism_altz_staleask.md): the feed's 1 s move is move_z or more times the
        coin's own 1 s volatility. Buy the side of the move with a FAK capped at its best ask + ask_plus_cents."""
        if not (window.start + stale_ask.Z_BEGIN_S <= rcv_s <= window.end - stale_ask.Z_STOP_BEFORE_END_S):
            return
        key = feed_key(coin, feed)
        sigma_bp = self.signals.sigma_bp(key, rcv_s, 1.0)
        if not sigma_bp:
            return                                  # too few ticks for the coin's volatility: no event
        detector = window.state.setdefault("stale_z_detector", stale_ask.PriceMoveDetector(move_z * sigma_bp))
        detector.move_bp = move_z * sigma_bp
        side = detector.update(rcv_s, self.signals.move_bp(key, rcv_s, stale_ask.EVENT_LOOKBACK_S))
        if side is None:
            return
        levels = self._order_books().levels(str(window.rows[side]["token_id"]), "BUY") or []
        limit = stale_ask.z_limit(float(levels[0][0]) if levels else None, window.params)
        if limit is None:
            return
        self._stale_decide(window, side, fair_up, None, update, now, limit=limit)

    HOUR_OPENS_KEEP = 64

    def _endgame_open(self, coin: str, start: int, now: float) -> Tuple[bool, Optional[float]]:
        """(known, open) of the hour that starts at `start`: the first Binance trade at or after the start, within
        ENDGAME_OPEN_WAIT_MS (the 1h kline open, as the L1 code and the forward ledger take it). Read from the
        Binance REST in a thread, one read per coin and hour at a time, every ENDGAME_OPEN_RETRY_S until known."""
        key = (coin, start)
        if key in self._hour_opens:
            return True, self._hour_opens[key]
        if now < start + 1.0 or key in self._open_reads or now < self._open_retry.get(key, 0.0):
            return False, None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False, None
        if len(self._open_retry) > 256:
            self._open_retry.clear()
        self._open_retry[key] = now + stale_ask.ENDGAME_OPEN_RETRY_S
        self._open_reads.add(key)
        self._spawn_stale_task(self._load_hour_open(key, now))
        return False, None

    async def _load_hour_open(self, key: Tuple[str, int], asked: float) -> None:
        coin, start = key
        try:
            if self._open_pool is None:
                self._open_pool = ThreadPoolExecutor(1, thread_name_prefix="lab-hour-open")
            first = await asyncio.get_running_loop().run_in_executor(
                self._open_pool, stale_ask.binance_first_trade, coin, start)
        except Exception as e:
            logger.warning("Lab hourendtk: no candle open for %s %d: %r", coin, start, e)
            return
        finally:
            self._open_reads.discard(key)
        if first is None:
            # No trade in the first 30 s, final once the read was asked after that time (and a margin for the REST).
            if asked < start + stale_ask.ENDGAME_OPEN_WAIT_MS / 1000.0 + 5.0:
                return
            opened = None
        else:
            opened = first[0] if first[0] > 0 else None
        for old in sorted(self._hour_opens)[:-self.HOUR_OPENS_KEEP]:
            del self._hour_opens[old]
        self._hour_opens[key] = opened
        logger.info("Lab hourendtk %s %d: candle open %s", coin, start, opened)

    def _endgame_event(self, window: _Window, coin: str, update: Dict[str, Any], rcv_s: float, now: float,
                       feed: str) -> None:
        """The 1h end-game taker (`stale_ask.ENDGAME_S`): the candle open (`_endgame_open`), then in the last
        seconds decide on every update and send through `_stale_decide`. Only on a 1h window and the Binance feed:
        the fair value is the Binance 1h candle, not a Chainlink 5m/15m/4h window or another venue's price."""
        if window.end - window.start != 3600 or feed != "binance":
            return
        state = window.state
        known, open_px = self._endgame_open(coin, window.start, now)
        if not (window.begin <= now < window.stop) or now < window.end - stale_ask.ENDGAME_S[window.rule]:
            return
        # One order per market: a side still in stale_sides had an order with no clean answer (an error or a
        # refusal after the send can hide a fill); only a kill (no_match) frees it. 1 s after a kill.
        if (state.get("stale_bought") or state.get("stale_inflight") or state.get("stale_sides")
                or now < state.get("endgame_next", 0.0)):
            return
        if not known or open_px is None:
            return
        trade_ms, price, rcv_ms = (_ms(update.get(k)) for k in ("timestamp", "value", "received_timestamp"))
        if price is None or price <= 0 or trade_ms is None or rcv_ms is None:
            return
        if rcv_ms - trade_ms > stale_ask.ENDGAME_MAX_FEED_AGE_MS:
            return                                  # a late frame: its price is old against a fresh book (8.9)
        key = feed_key(coin, feed)
        if self.signals.max_gap_s(key, rcv_s - stale_ask.ENDGAME_GAP_LOOKBACK_S, rcv_s) > stale_ask.ENDGAME_GAP_MAX_S:
            return                                  # the L1 Binance outage skip (a restart or a long reconnect)
        sigma_bp = self.signals.sigma_bp(key, rcv_s, 1.0)
        if sigma_bp is None:
            return                                  # too few ticks for sigma: no floor guess
        fair_up = stale_ask.endgame_fair_up(open_px, price, sigma_bp / 1e4, window.end - rcv_s,
                                            stale_ask.ENDGAME_TICKS.get(coin, 0.01))
        books = self._order_books()
        asks = []
        for tok in ("U", "D"):
            levels = books.levels(str(window.rows[tok]["token_id"]), "BUY") or []
            asks.append(float(levels[0][0]) if levels else None)
        params = parse_snapshot(window.rows["U"].get("updown_parameters"))
        pick = stale_ask.endgame_pick(fair_up, asks[0], asks[1], stale_ask.margin_for(window.rule, params))
        if pick is None:
            return
        tok, ask, _ = pick
        state["endgame_next"] = now + stale_ask.ENDGAME_KILL_GAP_S
        self._stale_decide(window, tok, fair_up, None, update, now, limit=ask)

    def _stale_strike(self, window: _Window, now: float) -> None:
        """A window longer than the Chainlink buffer with no strike: the monitor did not see the start report (a
        restart during a 4h window). Read the start price the market shows, one read per coin and start at a
        time, at most every STRIKE_RETRY_S. Shorter windows keep the old rule: no strike, no trade. Only ticker
        markets ('-updown-') start at the TWAP60 report; the hourly markets start at the Binance candle open."""
        if window.end - window.start <= twap_lock.KEEP_SECONDS or now < window.start + self.STRIKE_WAIT_S:
            return
        key = (window.coin, window.start)
        if key in self._strike_reads or now < self._strike_retry.get(key, 0.0):
            return
        if "-updown-" not in str(window.rows["U"].get("market_slug")):
            return
        if self.signals.has_strike(window.coin, window.start, window.end):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if len(self._strike_retry) > 256:
            self._strike_retry.clear()
        self._strike_retry[key] = now + self.STRIKE_RETRY_S
        self._strike_reads.add(key)
        self._spawn_stale_task(self._load_strike(window, key))

    async def _load_strike(self, window: _Window, key: Tuple[str, int]) -> None:
        slug = str(window.rows["U"].get("market_slug"))
        try:
            if self._strike_pool is None:
                self._strike_pool = ThreadPoolExecutor(1, thread_name_prefix="lab-strike")
            event = await asyncio.get_running_loop().run_in_executor(
                self._strike_pool, self.polymarket_api.get_event_by_slug, slug, 10.0)
            price = float((event.get("eventMetadata") or {})["priceToBeat"])
        except Exception as e:
            logger.warning("Lab staleask: no start price for %s: %r", slug, e)
            return
        finally:
            self._strike_reads.discard(key)
        if price > 0:
            self.signals.set_strike(window.coin, window.start, price)
            logger.info("Lab staleask %s: start price %.2f from the market", slug, price)

    def _stale_windows(self, coin: str) -> List[_Window]:
        """The staleask windows on this coin, in window order (done or not). A window's rule and coin never
        change, so the index is rebuilt only when the windows map changed."""
        version, by_coin = self._stale_index
        if version != self._windows.version:
            by_coin = {}
            for w in self._windows.values():
                if isinstance(w, _Window) and w.rule in stale_ask.MARGINS:
                    by_coin.setdefault(w.coin, []).append(w)
            self._stale_index = (self._windows.version, by_coin)
        return by_coin.get(coin, [])

    def _stale_decide(self, window: _Window, tok: str, fair_up: float, base_up: Optional[float],
                      update: Dict[str, Any], now: float, limit: Optional[float] = None) -> None:
        """A move of 5c or more: the side whose fair value rose is underpriced. Log the decision and send the buy.

        Paper and live share this decision. Paper schedules its fill ORDER_LEG_S plus a drawn exchange hold later
        (`stale_ask.hold_ms`, the holds measured on live orders); live sends at once, as the exchange adds its
        hold itself."""
        decide_started = time.perf_counter()
        row = window.rows[tok]
        if row.get("status") != "started":
            return
        live = row.get("live_trading") is not False
        pending = window.state.setdefault("stale_sides", set())
        if tok in pending:                                      # one fill per row
            return
        params = parse_snapshot(row.get("updown_parameters"))
        if window.rule in stale_ask.ENDGAME_S:
            params = {**stale_ask.ENDGAME_DEFAULTS, **(params or {})}
        if stale_ask.alternates(params):
            if window.state.get("stale_last_side") == tok or window.state.get("stale_inflight"):
                return              # the sides take turns: the other side buys next, once its order has an answer
        else:
            last = window.state.get("stale_last_buy", {}).get(tok)
            if last is not None and now < last + stale_ask.buy_gap_for(params):
                return                                          # the next buy on this side needs a new move
        fair = fair_up if tok == "U" else 1 - fair_up
        before = None if base_up is None else (base_up if tok == "U" else 1 - base_up)
        margin = stale_ask.margin_for(window.rule, params)
        if limit is None:
            limit = stale_ask.limit_price(fair, margin)
        limit = stale_ask.capped_limit(limit, params)
        token = str(row["token_id"])
        books = self._order_books()
        book_age, stale_book = self._book_health(books, token)
        levels = books.levels(token, "BUY") or []
        ask = levels[0][0] if levels else None
        ask_age = None if ask is None else books.ask_age_s(token, ask)
        events = books.changes_in(token, stale_ask.BOOK_EVENTS_WINDOW_S)
        # The row's own budget, read before a sized buy rewrites its order_size_usdc.
        budget = window.state.setdefault("stale_budget", {}).setdefault(tok, self._clip(row))
        sizing = stale_ask.sizing_for(params)
        stake, kelly_f = stale_ask.stake_for(sizing, budget, params, fair, ask, limit)
        hold = None if live else stale_ask.hold_ms(str(row.get("market_slug")), tok, now * 1000.0, events)
        delay = 0.0 if live else stale_ask.ORDER_LEG_S + hold / 1000.0
        record = stale_ask.DelayRecord(
            market_slug=str(row.get("market_slug")), side=tok, row_id=str(row.get("id")),
            feed=stale_ask.feed_of(update),
            binance_event_ms=_ms(update.get("timestamp")), receive_ms=_ms(update.get("received_timestamp")),
            decision_ms=now * 1000.0, send_ms=now * 1000.0, planned_fill_ms=(now + delay) * 1000.0,
            fair=round(fair, 4), fair_before=None if before is None else round(before, 4), limit=limit,
            ask_at_decision=ask, book_at_decision=[(float(p), float(q)) for p, q in levels[:stale_ask.BOOK_LEVELS_LOGGED]],
            seconds_left=round(window.end - now, 3),
            mode="live" if live else "paper", strat_id=None if row.get("strat_id") is None else str(row["strat_id"]),
            margin=margin, min_gap=stale_ask.min_gap_for(params), min_gap_pct=stale_ask.min_gap_pct_for(params),
            min_ask_age=stale_ask.min_ask_age_for(params),
            min_book_events=stale_ask.min_book_events_for(params), vol_scale=stale_ask.vol_scale_for(params),
            ask_age_ms=None if ask_age is None else round(ask_age * 1000.0, 1), book_events=events,
            book_age_ms=None if book_age is None else round(book_age * 1000.0, 1),
            sizing=sizing, kelly_f=kelly_f, stake_usdc=stake,
            hold_ms=hold, hold_bucket=None if live else stale_ask.hold_bucket(events),
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        # The filters of the 24 h live run and the 6-day replay (Oct 25): money only on gaps of 12c or more, on
        # asks that had rested in the book, and outside the quiet moments that go with a long hold.
        small_gap = ask is not None and stale_ask.gap_too_small(fair, ask, record.min_gap, record.min_gap_pct)
        fresh = bool(record.min_ask_age) and (ask_age is None or ask_age < record.min_ask_age - 1e-9)
        quiet = bool(record.min_book_events) and (events is None or events < record.min_book_events)
        if (stale_book or ask is None or ask > limit + 1e-9 or small_gap or fresh or quiet
                or (sizing != "usd" and stale_ask.below_minimum(stake, limit))):
            record.execution = self._execution_decision(token, now, stake)
            if stale_book:
                record.status = "stale_book"
                self._warn_stale_book(record, book_age)
            elif ask is None or ask > limit + 1e-9:
                record.status = "no_stale_ask"
            elif small_gap:
                record.status = "small_gap"
            elif fresh:
                record.status = "fresh_ask"
            elif quiet:
                record.status = "quiet_book"
            else:
                record.status = "small_stake"
            # No order and the side stays free; the line waits for the book of the paper fill time, walked
            # with the budget (a Kelly stake at an ask above the limit is 0, and would measure nothing).
            if loop is None:
                self._stale_writer().write(record)
            else:
                self._spawn_stale_task(self._stale_shadow(token, record, budget, write=True))
            return
        if loop is None:
            logger.warning("Lab staleask has no running loop; decision not sent")
            return
        if self._market_refused(window, tok, stake):
            record.status = market_cap.REASON
            record.execution = self._execution_decision(token, now, stake)
            self._stale_writer().write(record)
            return
        self._mc_book(window, tok, stake)                      # paid until the order's answer (_mc_settle)
        pending.add(tok)
        window.state.setdefault("stale_inflight", set()).add(tok)  # until the fill task ends

        def bookkeeping() -> None:
            record.execution = self._execution_decision(token, now, stake)
            self._schedule_execution_benchmark(token, record, window.end, "decision_horizon", now)

        if live:
            # The send starts at once, in this call (up to its first wait); the bookkeeping runs after it starts.
            # The order log's tick-to-trade marks (perf_counter): the feed frame's receive and this decision.
            timing = {"feed_received_at": update.get("received_perf"), "stale_decide_started_at": decide_started}
            self._spawn_stale_task(self._stale_fill(window, tok, record, limit, after_send=bookkeeping,
                                                    timing=timing), eager=True)
        else:
            bookkeeping()
            loop.call_later(delay, self._spawn_stale_fill, window, tok, record, limit)

    def _spawn_stale_fill(self, window: _Window, tok: str, record: stale_ask.DelayRecord, limit: float) -> None:
        self._spawn_stale_task(self._stale_fill(window, tok, record, limit))

    def _spawn_stale_task(self, coro, eager: bool = False) -> asyncio.Task:
        """A task of this strategy. `eager`: it runs at once, in this call, up to its first wait (Python 3.12+;
        a normal task before): a live send does not wait behind the rest of this price update and other work."""
        loop = asyncio.get_running_loop()
        factory = getattr(asyncio, "eager_task_factory", None) if eager else None
        task = factory(loop, coro) if factory is not None else loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _execution_decision(self, token: str, now: float, stake: float) -> Dict[str, Any]:
        decision_mid = self._execution_mid(token)
        return {
            "decision_mid": decision_mid,
            "decision_at": self._execution_at(now),
            "decision_target_at": self._execution_at(now),
            "decision_source": "captured_book" if decision_mid is not None else None,
            "benchmark_shares": stake / decision_mid if decision_mid and stake else None,
            "quantity_basis": "cash_budget_at_decision_mid",
        }

    @staticmethod
    def _execution_at(seconds: float) -> str:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()

    def _book_health(self, books, token: str) -> Tuple[Optional[float], bool]:
        """(age of the market's last book message, stale): stale when the market stream is down, the token has no
        book, or the last message is older than BOOK_MAX_AGE_S. A closed socket keeps the last book, and a frozen
        book looks like an ask that has rested for a long time, which is what the ask-age gate selects (10-28: the
        bot saw 0.26 for 14 s and paid 0.51)."""
        stream = self.monitor_service.websocket_service
        drain = getattr(stream, "drain", None)
        if callable(drain):
            drain()                 # frames that wait between coalesced reads: the age is of the newest frame
        age = books.quote_age_s(token)
        market_open = getattr(stream, "market_open", None)
        connected = market_open(token) if callable(market_open) else getattr(stream, "is_connected", True)
        return age, not connected or age is None or age > stale_ask.BOOK_MAX_AGE_S

    @staticmethod
    def _warn_stale_book(record: stale_ask.DelayRecord, book_age: Optional[float]) -> None:
        logger.warning("Lab staleask %s %s: no order, the book may be behind the exchange (last book message %s)",
                       record.market_slug, record.side,
                       "missing" if book_age is None else "%.1f s ago" % book_age)

    def _execution_mid(self, token: str) -> Optional[float]:
        """Missing or crossed books are not execution benchmarks."""
        try:
            books = self._order_books()
            age = books.quote_age_s(token)
            if age is None or age > stale_ask.BOOK_MAX_AGE_S:     # the same bound as the stale-book guard
                return None
            bids, asks = books.levels(token, "SELL"), books.levels(token, "BUY")
            bid, ask = float(bids[0][0]), float(asks[0][0])
            if math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask < 1:
                return (bid + ask) / 2
        except (AttributeError, IndexError, TypeError, ValueError):
            pass
        return None

    def _schedule_execution_benchmark(self, token: str, record: stale_ask.DelayRecord,
                                      market_end: float, prefix: str, origin: float) -> None:
        target = origin + 30
        record.execution[f"{prefix}_target_at"] = self._execution_at(target)
        if target < market_end:
            asyncio.get_running_loop().call_later(
                max(0.0, target - self._now()),
                lambda: self._spawn_stale_task(self._execution_benchmark(token, record, market_end, prefix, origin)))

    async def _execution_benchmark(self, token: str, record: stale_ask.DelayRecord,
                                   market_end: float, prefix: str, origin: float) -> None:
        """Observe a 30-second quote in the background, without delaying execution."""
        target = origin + 30
        record.execution[f"{prefix}_target_at"] = self._execution_at(target)
        if target >= market_end:
            return  # Do not treat a post-expiry cached book as a trading-price benchmark.
        try:
            await asyncio.sleep(max(0.0, target - self._now()))
            sampled = self._now()
            mid = self._execution_mid(token) if target <= sampled <= target + 1 and sampled < market_end else None
            record.execution.update({
                f"{prefix}_mid": mid, f"{prefix}_at": self._execution_at(sampled),
                f"{prefix}_source": "captured_book" if mid is not None else None,
            })
            self._stale_writer().write(record, benchmark=True)  # amendment, not another trading decision
        except Exception:
            logger.debug("Execution benchmark unavailable for %s", record.row_id, exc_info=True)

    @staticmethod
    def _clip(row: Dict[str, Any]) -> float:
        return float(row.get("order_size_usdc") or 5.0)

    async def _stale_shadow(self, token: str, record: stale_ask.DelayRecord, clip: float, write: bool) -> None:
        """Logging only: read the book at the paper fill time (ORDER_LEG_S + EXCHANGE_DELAY_S after the decision,
        no EXCHANGE_DELAY_S on a market with no taker delay)
        for a decision with no paper walk, and walk it up to the limit as paper would."""
        try:
            hold = stale_ask.EXCHANGE_DELAY_S if stale_ask.has_taker_delay(record.market_slug) else 0.0
            await asyncio.sleep(stale_ask.ORDER_LEG_S + hold)
            levels = self._order_books().levels(token, "BUY") or []
            record.record_shadow(self._now() * 1000.0, levels, stale_ask.walk_levels(levels, record.limit, clip))
        except Exception as e:
            logger.error("Lab staleask shadow book failed: %s", e, exc_info=True)
        finally:
            if write:
                self._stale_writer().write(record)

    async def _stale_fill(self, window: _Window, tok: str, record: stale_ask.DelayRecord, limit: float,
                          after_send: Optional[Callable[[], None]] = None,
                          timing: Optional[Dict[str, Any]] = None) -> None:
        """Send the order for this decision.

        Paper: the order lands now (the order leg and the drawn exchange hold after the decision); walk the book
        of this moment up to the limit, and send the row to the paper fill only if the walk takes something. A
        hold that outlives the market buys nothing (`expired`). Live: the decision moment; send the FAK at once,
        and the exchange matches it after its own hold. Both cap at the limit with no slippage, send one shot,
        and free the side for a later event when nothing matched; a bot with `retry_at_fair` first sends one
        retry capped at the fair value (`_stale_retry`). `after_send` (the decision's bookkeeping) runs once the live
        send has started, and at the latest before the line is written."""
        row = window.rows[tok]
        live = record.mode == "live"
        shadow = None
        retry = False
        books_left = [after_send] if after_send is not None else []

        def run_bookkeeping() -> None:
            while books_left:
                try:
                    books_left.pop()()
                except Exception as e:
                    logger.error("Lab staleask bookkeeping failed: %s", e, exc_info=True)

        try:
            token = str(row["token_id"])
            if not live and self._now() >= window.end:
                record.status = "expired"           # the exchange would have killed it: the market is over
                window.state["stale_sides"].discard(tok)
                return
            if not live and self._now() < self._venue_pause_until:
                record.status = "venue_pause"       # a live order was just refused: the venue takes no orders
                window.state["stale_sides"].discard(tok)
                return
            books = self._order_books()
            levels = books.levels(token, "BUY") or []
            if not live:
                walked = stale_ask.walk_levels(levels, limit, record.stake_usdc)
                record.record_fill(self._now() * 1000.0, levels, walked)
                if walked.shares <= 0 or row.get("status") != "started":
                    record.status = "no_stale_ask" if row.get("status") == "started" else "not_started"
                    retry = record.status == "no_stale_ask" and self._retries(row, record)
                    if not retry:
                        window.state["stale_sides"].discard(tok)    # the row is free for a later event
                    return
            elif row.get("status") != "started":
                record.status = "not_started"
                window.state["stale_sides"].discard(tok)
                return
            record.status = "sent"
            bids = books.levels(token, "SELL") or []
            price_data = {"asset_id": token, "best_bid": bids[0][0] if bids else None,
                          "best_ask": levels[0][0] if levels else record.ask_at_decision}
            marks = {k: v for k, v in (timing or {}).items() if isinstance(v, (int, float))}
            if marks:                           # the order log's ages then start at the tick
                price_data["_timing"] = marks
            # The cap is current_price_snapshot + slippage_cents: the limit itself, no slippage. One FAK shot,
            # the bot's own daily live stake cap, and (paper) a book depth of its own, so twins with other
            # limits do not take the same asks from one another.
            row["updown_parameters"] = {**(parse_snapshot(row.get("updown_parameters")) or {}),
                                        "slippage_cents": 0, "fak_attempts": 1, "daily_stake_cap": True,
                                        "own_depth": True}
            if record.sizing != "usd":          # the paper fill and the live FAK spend order_size_usdc
                row["order_size_usdc"] = record.stake_usdc
                # The paper claim reads the row back from the DB (the budget): the stake goes with the order.
                row["updown_parameters"]["stake_usdc"] = record.stake_usdc
            if live:
                # The send runs at once up to its first wait (the claim and the sign are then under way); the
                # bookkeeping and the book paper would fill on (read while the FAK is on its way) come after it.
                send = self._spawn_stale_task(
                    self.monitor_service._handle_triggered_order(row, limit, price_data), eager=True)
                run_bookkeeping()
                shadow = self._spawn_stale_task(self._stale_shadow(token, record, record.stake_usdc, write=False))
                result = await send
            else:
                result = await self.monitor_service._handle_triggered_order(row, limit, price_data)
            record.record_outcome(self._now() * 1000.0, result)
            if live and "venue pause" in str((result or {}).get("error") or ""):
                self._venue_pause_until = max(self._venue_pause_until, self._now() + self.VENUE_PAUSE_S)
            if result and result.get("success"):
                captured = price_data.get("_execution_quote") or {}
                observed = self._now()
                fill_at = captured.get("at", observed) if not live else observed
                record.execution.update({
                    "filled_shares": record.fill_shares,
                    "fill_price": captured.get("price") if not live else None,
                    "net_fees": result.get("fee") if not live else None,
                    "fill_mid": captured.get("mid") if not live else None,
                    "fill_quote_source": "paper_execution_book" if not live and captured.get("mid") is not None else None,
                    "fill_at": self._execution_at(fill_at),
                    "fill_time_source": "confirmation_observed" if live else "paper_book",
                })
                self._schedule_execution_benchmark(token, record, window.end, "post_fill", fill_at)
            timing = price_data.get("_timing") or {}
            # The POST itself (after signing); the sign start when the post raised before its answer.
            posted = timing.get("execution_before_post_order_at", timing.get("execution_before_create_market_order_at"))
            if posted is not None:
                record.post_ms = round((time.time() - (time.perf_counter() - posted)) * 1000.0, 1)
            elif record.outcome == "failed":
                record.outcome = "not_sent"      # refused before the post (bot deactivated, no client): nothing went out
            if record.outcome in ("filled", "unresolved"):
                self._stale_next_row(window, tok, row, record)
            if record.outcome == "no_match":
                retry = self._retries(row, record)
                if not retry:
                    window.state["stale_sides"].discard(tok)        # as a paper walk that found nothing
                # The trigger took the row out of the monitor index; put it back, or the market book can be
                # unsubscribed for the rest of the window.
                if row.get("status") == "started":
                    readd = getattr(self.monitor_service, "_add_or_update_active_order", None)
                    if readd is not None:
                        readd(row)
        except Exception as e:
            record.status = "error"
            if retry:                       # nothing in flight (no match): no retry, the side is free
                window.state["stale_sides"].discard(tok)
            retry = False
            logger.error("Lab staleask fill failed: %s", e, exc_info=True)
        finally:
            self._mc_settle(window, tok, record, float(record.stake_usdc or 0))
            if retry:                       # at once: not after the logging-only shadow book of the first order
                self._stale_retry(window, tok, record)
            else:
                window.state.get("stale_inflight", set()).discard(tok)
            run_bookkeeping()
            if shadow is not None:
                await shadow                # never raises: it logs its own errors
            self._stale_writer().write(record)

    @staticmethod
    def _retries(row: Dict[str, Any], record: stale_ask.DelayRecord) -> bool:
        """A first order that bought nothing, on a bot with `retry_at_fair` whose fair value is above that order's
        limit (a margin of 0 or less would send the same order again, or a cheaper one)."""
        params = parse_snapshot(row.get("updown_parameters"))
        return (record.attempt == 1 and stale_ask.retries_at_fair(params)
                and stale_ask.capped_limit(stale_ask.limit_price(record.fair, 0.0), params) > record.limit + 1e-9)

    def _stale_retry(self, window: _Window, tok: str, first: stale_ask.DelayRecord) -> None:
        """The first order of a decision bought nothing: send one more at once, capped at the decision's fair value
        (margin 0), when the best ask is at or under it. The stake is sized again at the new limit (a share count
        stays a share count) and must meet the venue minimum. Paper draws a new hold for it. The retry has its own
        log line (`attempt` 2) with the decision's reaction delay `l_ms`; with no send, the side is free for a later
        event."""
        try:
            row = window.rows[tok]
            now = self._now()
            limit = stale_ask.capped_limit(stale_ask.limit_price(first.fair, 0.0),
                                           parse_snapshot(row.get("updown_parameters")))
            token = str(row["token_id"])
            books = self._order_books()
            book_age, stale_book = self._book_health(books, token)
            levels = books.levels(token, "BUY") or []
            ask = levels[0][0] if levels else None
            ask_age = None if ask is None else books.ask_age_s(token, ask)
            events = books.changes_in(token, stale_ask.BOOK_EVENTS_WINDOW_S)
            live = first.mode == "live"
            budget = window.state.get("stale_budget", {}).get(tok, first.stake_usdc)
            stake, kelly_f = stale_ask.stake_for(first.sizing, budget, parse_snapshot(row.get("updown_parameters")),
                                                 first.fair, ask, limit)
            hold = None if live else stale_ask.hold_ms(first.market_slug, tok, now * 1000.0, events)
            delay = 0.0 if live else stale_ask.ORDER_LEG_S + hold / 1000.0
            record = replace(
                first, attempt=2, decision_ms=now * 1000.0, send_ms=now * 1000.0,
                planned_fill_ms=(now + delay) * 1000.0, limit=limit, margin=0.0, ask_at_decision=ask,
                book_at_decision=[(float(p), float(q)) for p, q in levels[:stale_ask.BOOK_LEVELS_LOGGED]],
                seconds_left=round(window.end - now, 3), status="decided",
                ask_age_ms=None if ask_age is None else round(ask_age * 1000.0, 1), book_events=events,
                book_age_ms=None if book_age is None else round(book_age * 1000.0, 1),
                hold_ms=hold, hold_bucket=None if live else stale_ask.hold_bucket(events),
                stake_usdc=stake, kelly_f=kelly_f, fill_ms=None, book_at_fill=[], sim_shares=0.0, sim_avg_price=None, sim_fee=0.0, outcome=None,
                post_ms=None, outcome_ms=None, fill_shares=None, fill_spent=None, shadow_ms=None,
                book_at_shadow=[], shadow_sim_shares=None,
                execution=self._execution_decision(token, now, stake))
            record.l_ms = first.l_ms          # the report groups a decision and its retry by the decision's delay
            if row.get("status") != "started" or now >= window.stop or stale_book or ask is None or ask > limit + 1e-9:
                record.status = ("not_started" if row.get("status") != "started"
                                 else "expired" if now >= window.stop
                                 else "stale_book" if stale_book else "no_stale_ask")
                if record.status == "stale_book":
                    self._warn_stale_book(record, book_age)
                self._stale_writer().write(record)
            elif record.sizing != "usd" and stale_ask.below_minimum(stake, limit):
                record.status = "small_stake"
                self._stale_writer().write(record)
            elif self._market_refused(window, tok, stake):
                record.status = market_cap.REASON
                self._stale_writer().write(record)
            else:
                self._mc_book(window, tok, stake)
                if live:            # the send starts at once; the benchmark is scheduled after it starts
                    self._spawn_stale_task(self._stale_fill(
                        window, tok, record, limit, after_send=lambda: self._schedule_execution_benchmark(
                            token, record, window.end, "decision_horizon", now)), eager=True)
                else:
                    self._schedule_execution_benchmark(token, record, window.end, "decision_horizon", now)
                    asyncio.get_running_loop().call_later(delay, self._spawn_stale_fill, window, tok, record, limit)
                return
        except Exception as e:
            logger.error("Lab staleask retry failed: %s", e, exc_info=True)
        window.state["stale_sides"].discard(tok)                    # no retry sent: free for a later event
        window.state.get("stale_inflight", set()).discard(tok)

    def _stale_next_row(self, window: _Window, tok: str, row: Dict[str, Any], record: stale_ask.DelayRecord) -> None:
        """After a buy (one fill per row): a bot with buys left in this window moves the side to its next started
        row, and the side is free again `buy_gap_s` after this decision (with `alternate`, after a buy on the other
        side)."""
        bought = window.state.setdefault("stale_bought", {})
        bought[tok] = bought.get(tok, 0) + 1
        window.state.setdefault("stale_last_buy", {})[tok] = record.decision_ms / 1000.0
        window.state["stale_last_side"] = tok
        if bought[tok] >= stale_ask.buys_for(parse_snapshot(row.get("updown_parameters"))):
            return
        used = window.state.setdefault("stale_rows", set())
        used.add(str(row.get("id")))
        token = str(row["token_id"])
        for by_token in self.monitor_service.active_orders.values():
            for order in by_token.get(token, ()):
                if (order.get("status") == "started" and str(order.get("id")) not in used
                        and order.get("strat_id") == row.get("strat_id")):
                    window.rows[tok] = order
                    window.state["stale_sides"].discard(tok)
                    return
        logger.warning("Lab staleask %s: no row left for buy %d on %s", row.get("market_slug"), bought[tok] + 1, tok)

    def rows_per_side(self, strat_name: str, updown_parameters: Optional[Dict[str, Any]]) -> int:
        """A staleask bot with several buys per side and window gets one row per buy."""
        if rules.rule_name(strat_name, self.STRAT_NAME_SEGMENT) in stale_ask.MARGINS:
            return stale_ask.buys_for(updown_parameters)
        return 1

    # --- per-market limit (control 2, server/_core/market_cap.py) ------------------------------------------------

    @staticmethod
    def _mc_exposure(window: _Window) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, float]]:
        """(USD paid, shares held, USD of open orders) per side of the window: the maker placements plus the
        taker stakes booked in window.state["mc"] (a sent stake counts as paid until its order is known)."""
        cost: Dict[str, float] = {}
        shares: Dict[str, float] = {}
        opened: Dict[str, float] = {}
        for p in window.placements:
            cost[p.tok] = cost.get(p.tok, 0.0) + p.filled * p.price
            shares[p.tok] = shares.get(p.tok, 0.0) + p.filled
        for tok, p in window.resting.items():
            opened[tok] = opened.get(tok, 0.0) + max(p.shares - p.filled, 0.0) * p.price
        for tok, usd in (window.state.get("inflight") or {}).items():
            opened[tok] = opened.get(tok, 0.0) + usd           # a fast post on its way (_fast_side)
        mc = window.state.get("mc") or {}
        for tok, (c, q) in (mc.get("side") or {}).items():
            cost[tok] = cost.get(tok, 0.0) + c
            shares[tok] = shares.get(tok, 0.0) + q
        return cost, shares, opened

    DAY_CAP_REFRESH_S = 15.0
    DAY_CAP_SQL = """
        SELECT si.strat_instance_id, si.updown_parameters,
               (SELECT COUNT(*) FROM future_orders AS fo
                 WHERE fo.strat_id = si.strat_instance_id AND fo.status = 'filled'
                   AND COALESCE(fo.triggered_at, fo.updated_at) >= %s) AS fills_today
        FROM strategy_instance AS si WHERE si.strat_instance_id = ANY(%s)"""

    def _day_caps(self) -> Dict[str, Any]:
        caps = getattr(self, "_day_cap_cache", None)
        if caps is None:
            caps = self._day_cap_cache = {"at": 0.0, "day": None, "bots": {}, "want": set(), "busy": False}
        return caps

    def _day_cap_refresh(self) -> None:
        """Read each known bot's day cap (updown_parameters.max_fills_day) and its fills of the ET day, on a thread
        each DAY_CAP_REFRESH_S. Never on the order path: the check reads the last result."""
        caps = self._day_caps()
        now = time.time()
        if caps["busy"] or now - caps["at"] < self.DAY_CAP_REFRESH_S or not caps["want"]:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        caps["busy"] = True
        ids = sorted(caps["want"])

        def read():
            from _core.database_service import database_service
            return database_service.execute_query(self.DAY_CAP_SQL, (market_cap.et_day_start_utc(now), ids),
                                                  fetch_all=True) or []

        async def run():
            try:
                pool = getattr(self, "_day_cap_pool", None)
                if pool is None:                       # its own thread: a busy default pool delayed the first read
                    pool = self._day_cap_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="day-cap")
                rows = await loop.run_in_executor(pool, read)
                caps["bots"] = {str(r["strat_instance_id"]): (market_cap.day_cap_of(parse_snapshot(r["updown_parameters"])),
                                                             int(r["fills_today"] or 0)) for r in rows}
                caps["day"] = market_cap.et_day(now)
            except Exception as e:
                logger.warning("Lab day cap read failed: %s", e)
            finally:
                caps["at"], caps["busy"] = time.time(), False

        task = loop.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _day_capped(self, window: _Window) -> bool:
        """Control 4: True (when enforced) once the bot's fills of the ET day reached its max_fills_day. The count
        is at most DAY_CAP_REFRESH_S old, so a burst can pass the cap by the fills of that time."""
        sid = window.rows["U"].get("strat_id")
        if sid is None:
            return False
        caps = self._day_caps()
        caps["want"].add(str(sid))
        self._day_cap_refresh()
        if caps["day"] != market_cap.et_day(time.time()) or str(sid) not in caps["bots"]:
            # No count of this ET day for this bot yet (start, midnight ET, a new bot): live mode fails closed until
            # the read (at most a few seconds); dry mode lets the order go.
            if not market_cap.day_enforced():
                return False
            told = window.state.setdefault("mc_told", set())
            if "day_cap_wait" not in told:
                told.add("day_cap_wait")
                logger.info("Lab %s %s: day_cap_wait, no fill count of the ET day yet", window.rule,
                            window.rows["U"].get("market_slug"))
            return True
        cap, n = caps["bots"][str(sid)]
        if not market_cap.day_capped(n, cap):
            return False
        live = market_cap.day_enforced()
        reason = market_cap.DAY_REASON if live else market_cap.DAY_REASON + "_dry"
        told = window.state.setdefault("mc_told", set())
        if reason not in told:
            told.add(reason)
            logger.info("Lab %s %s: %s, %d fills today, cap %d", window.rule, window.rows["U"].get("market_slug"),
                        reason, n, cap)
            self._event_line(reason, window, None, fills_today=n, cap=cap)
        return live

    def _market_refused(self, window: _Window, tok: str, usd: float) -> bool:
        """True (and one log line per side and window) when an order of `usd` on `tok` takes the window's worst-case
        loss above the bot's market cap: max(stop_loss / 4, one order at the stage size). Live and paper alike.
        Control 4 first: no new order once the bot's fills of the ET day reached its max_fills_day."""
        if self._day_capped(window):
            return True
        stop = window.rows[tok].get("bot_stop_loss", window.rows["U"].get("bot_stop_loss"))
        if stop is None:
            return False
        stage = window.state.get("mc_stage")
        if stage is None:
            stage = window.state["mc_stage"] = float(window.rows["U"].get("order_size_usdc") or 0)
        cap = market_cap.cap_usd(float(stop), stage)
        cost, shares, opened = self._mc_exposure(window)
        refused, loss = market_cap.refuse(cost, shares, opened, tok, usd, cap, outcomes=("U", "D"))
        if refused:
            live = market_cap.enforced()
            reason = market_cap.REASON if live else market_cap.REASON + "_dry"
            told = window.state.setdefault("mc_told", set())
            if (tok, reason) not in told:
                told.add((tok, reason))
                logger.info("Lab %s %s: %s %s %.2f USD, market loss %.2f > cap %.2f",
                            window.rule, window.rows[tok].get("market_slug"), reason, tok, usd, loss, cap)
                self._event_line(reason, window, tok, usd=round(usd, 6), loss=loss, cap=round(cap, 6))
            return live
        return False

    @staticmethod
    def _mc_book(window: _Window, tok: str, usd: float, shares: float = 0.0) -> None:
        side = window.state.setdefault("mc", {}).setdefault("side", {})
        c, q = side.get(tok, (0.0, 0.0))
        side[tok] = (max(c + usd, 0.0), max(q + shares, 0.0))

    _MC_RELEASE = frozenset({"no_match", "stake_cap", "stop_loss", "not_sent"})

    def _mc_settle(self, window: _Window, tok: str, record: stale_ask.DelayRecord, stake: float) -> None:
        """After a stale-ask order: a filled order books its real cost and shares, an order that took nothing
        gives its stake back; an unknown answer (failed, unresolved) keeps the stake as paid."""
        if record.outcome == "filled" and record.fill_spent is not None:
            self._mc_book(window, tok, float(record.fill_spent) - stake, float(record.fill_shares or 0))
        elif record.outcome in self._MC_RELEASE or (record.outcome is None and record.status not in ("sent", "error")):
            self._mc_book(window, tok, -stake)

    def _stale_writer(self) -> stale_ask.StaleAskLog:
        if self._stale_log is None:
            self._stale_log = stale_ask.StaleAskLog()
        return self._stale_log

    def _make_window(self, start, end, coin, rows) -> _Window:
        name, taker, maker, params = rules.resolve(
            rules.rule_name(rows["U"].get("strat_name"), self.STRAT_NAME_SEGMENT) or "",
            parse_snapshot(rows["U"].get("updown_parameters")))
        rule = taker or maker
        if maker is not None and maker.after_close_s:
            # The rows expire after the market end: put the window back on the market's own clock. The slug
            # names the start, so rows that expire at the end itself (made before the fix) stay correct.
            start, end = self._market_window(rows["U"].get("market_slug"), end - start) or (
                start - maker.after_close_s, end - maker.after_close_s)
        window = _Window(start=start, end=end, coin=coin, rows=rows, rule=name, taker=taker, maker=maker,
                         params=params)
        if rule is None:
            logger.warning("Lab has no rule %r for %s", name, rows["U"].get("strat_name"))
            window.done = True
            return window
        window.begin, window.stop = rule.begin(start, end), rule.stop(start, end)
        # The rows and the rule are fixed for the window's life: read their tokens and inputs once.
        window.view_inputs = (str(rows["U"]["token_id"]), str(rows["D"]["token_id"]), rule.inputs)
        if taker is not None:
            window.idle = _IDLE_TICKS.get(taker.decide)
            if window.idle is _idle_hourend and not rules.hour_window_allowed(window.start):
                window.idle = _idle_always                     # a quiet hour: `_hourend` passes on every tick
        return window

    @staticmethod
    def _market_window(slug, length: int) -> Optional[Tuple[int, int]]:
        """(start, end) from a '{coin}-updown-{5m|15m}-{start}' slug, or None for any other slug."""
        tail = str(slug or "").rsplit("-", 1)[-1]
        return (int(tail), int(tail) + length) if tail.isdigit() else None

    def _view(self, window: _Window) -> rules.View:
        fixed = window.view_inputs
        if fixed is None:
            fixed = (str(window.rows["U"]["token_id"]), str(window.rows["D"]["token_id"]),
                     (window.taker or window.maker).inputs)
        up_token, down_token, inputs = fixed
        bid, ask = self._top(up_token, down_token)
        sizes: Tuple[Optional[float], Optional[float]] = (None, None)
        if "sizes" in inputs:
            bid, ask, sizes = self._book_top(up_token, (bid, ask))
        shares, cost = window._totals()
        return rules.View(
            signals=self.signals,
            coin=window.coin,
            start=window.start,
            end=window.end,
            now=window.clock,
            up_bid=None if bid is None else float(bid),
            up_ask=None if ask is None else float(ask),
            usdc=float(window.rows["U"].get("order_size_usdc") or 0.0),     # _buy_at_ask rewrites it
            filled={"U": shares["U"], "D": shares["D"]},
            paid={tok: self._paid(shares[tok], cost[tok]) for tok in "UD"},
            state=window.state,
            up_bid_size=sizes[0],
            up_ask_size=sizes[1],
            peer=self._peer(window) if "peer" in inputs else None,
            params=window.params,
            feed=window.maker.feed if window.maker is not None else "binance",
            books=self._order_books() if "books" in inputs else None,
            tokens=(up_token, down_token) if "books" in inputs else None,
            tape=self.gold_tape if "gold" in inputs else None,
        )

    def _book_top(self, up_token: str, fallback):
        """The Up best bid and ask with their queue sizes, from the level-2 book (the queue the paper fills use).

        Each side's best level is the one `levels()` sorts first, found without sorting: max() and min() keep
        the first of equal levels, as the stable sort does (book prices are never NaN)."""
        books = self._order_books()
        book = books.books.get(str(up_token))
        if book is not None:
            # Prices are the dict keys, so no two levels tie and the size never decides.
            bid = max((p for p, size in book.bids.items() if size > 0), default=None)
            ask = min((p for p, size in book.asks.items() if size > 0), default=None)
            if bid is None or ask is None:
                return fallback[0], fallback[1], (None, None)
            return bid, ask, (book.bids[bid], book.asks[ask])
        other = books.books.get(books.pair(up_token) or "")
        if other is None:
            return fallback[0], fallback[1], (None, None)
        # Mirrored from the pair's book: the best bid is the pair's lowest ask at 1 - p, and the reverse. Prices
        # rounded to 4 decimals can tie, and then (price, size) decides as in levels(); a price 0.001 or more
        # past the pair's best cannot tie, so only the prices near it are rounded.
        low = min((p for p, size in other.asks.items() if size > 0), default=None)
        high = max((p for p, size in other.bids.items() if size > 0), default=None)
        if low is None or high is None:
            return fallback[0], fallback[1], (None, None)
        low, high = low + 0.001, high - 0.001
        bid = max((round(1 - p, 4), size) for p, size in other.asks.items() if size > 0 and p <= low)
        ask = min((round(1 - p, 4), size) for p, size in other.bids.items() if size > 0 and p >= high)
        return bid[0], ask[0], (bid[1], ask[1])

    def _peer(self, window: _Window) -> Optional[rules.Peer]:
        """The 5m market that ends with a 15m window: its top of book and both strikes."""
        if window.end - window.start != 900:
            return None
        inner_start = window.end - 300
        tokens = self._market_tokens(f"{window.coin}-updown-5m-{inner_start}")
        if tokens is None:
            return None
        bid, ask = self._top(*tokens)
        return rules.Peer(
            up_bid=None if bid is None else float(bid),
            up_ask=None if ask is None else float(ask),
            k_outer=self.signals.strike(window.coin, window.start),
            k_inner=self.signals.strike(window.coin, inner_start),
        )

    def _market_tokens(self, slug: str) -> Optional[Tuple[str, str]]:
        """(Up token, Down token) of a market some bot has rows on, from the monitor's active orders."""
        tokens = self._peer_tokens.get(slug)
        if tokens is not None:
            return tokens
        found: Dict[str, str] = {}
        for by_token in self.monitor_service.active_orders.values():
            for orders in by_token.values():
                for order in orders:
                    if order.get("market_slug") == slug:
                        found["U" if str(order.get("outcome")).lower() == "up" else "D"] = str(order.get("token_id"))
        if "U" not in found or "D" not in found:
            return None
        if len(self._peer_tokens) > 16:
            self._peer_tokens.clear()
        self._peer_tokens[slug] = (found["U"], found["D"])
        return self._peer_tokens[slug]

    @staticmethod
    def _paid(shares: float, cost: float) -> Optional[float]:
        """Average fill price of one side, None before its first fill."""
        if shares <= 0:
            return None
        return cost / shares

    async def _step(self, window: _Window, action, executor) -> None:
        if window.skips_live:
            logger.warning("Lab skips live window %s (rule %s is paper only)",
                           window.rows["U"].get("market_slug"), window.rule)
            window.done = True
            return
        if (window.maker is not None and window.live and window.rule in RECOVER_RULES
                and not window.state.get("recovered")):
            closing = action == "close"
            read = await self._recover_live_bids(window, executor, closing=closing)
            if closing and not window.state.get("recovered"):
                # A bid left by a restart is not read yet: its fill must be booked before the close books. The wait
                # counts from this process's first close turn (a restart can come long after the stop).
                first_close = window.state.setdefault("recover_close_at", window.clock)
                if window.clock < first_close + self.LIVE_CLOSE_WAIT_S:
                    return
                await self._recover_give_up(window, executor)
            elif not read:
                return              # the read of the bid left by a restart failed: no quote until it succeeds
        if window.maker is not None and action == "close" and window.ticks == 0 and not window.placements:
            # Created after its stop (the monitor restarted): nothing was placed in this process.
            window.done = True
            logger.info("Lab %s %s ended before its first tick, nothing to book",
                        window.rule, window.rows["U"].get("market_slug"))
            return
        window.ticks += 1
        if window.taker is not None:
            await self._taker_step(window, action)
        else:
            await self._maker_step(window, action, executor)

    # --- taker -----------------------------------------------------------

    async def _taker_step(self, window: _Window, action) -> None:
        if window.armed is not None:
            tok, decided_at = window.armed
            if window.clock >= decided_at + rules.TAKER_DELAY_S:
                window.done = True
                await self._take(window, tok)
            return
        if action == "close":
            window.done = True
            return
        view = self._view(window)
        tok = window.taker.decide(view)
        if tok is None:
            window.quiet = True
            return
        window.armed = (tok, window.clock)
        logger.info(
            "Lab %s %s decides %s at %.1fs left: up %s/%s fair %s",
            window.rule, window.rows[tok].get("market_slug"), tok, window.end - window.clock,
            view.up_bid, view.up_ask, view._cache.get(("fair", True), view._cache.get(("fair", False))),
        )

    async def _take(self, window: _Window, tok: str) -> None:
        """Send the row for `tok` to the paper fill at the current book."""
        view = self._view(window)
        ask = view.ask(tok)
        row = window.rows[tok]
        if ask is None or row.get("status") != "started":
            logger.info("Lab %s %s: no %s ask to take", window.rule, row.get("market_slug"), tok)
            return
        usd = float(row.get("order_size_usdc") or 0)
        if self._market_refused(window, tok, usd):
            return
        self._mc_book(window, tok, usd)
        price_data = {"asset_id": str(row["token_id"]), "best_bid": view.bid(tok), "best_ask": ask}
        await self.monitor_service._handle_triggered_order(row, ask, price_data)

    # --- maker -----------------------------------------------------------

    async def _maker_step(self, window: _Window, action, executor) -> None:
        if action != "close" and self._fast_path(window):
            await self._fast_maker_step(window, executor)
            return
        live = window.live
        # Every paper window of a rule that also runs live (LIVE_MAKER_RULES, not only a linked twin) keeps the live
        # bot's order rules (one fill per side), so its paper result is the rule as live runs it: a cancel that finds
        # a fill after the quote was read places no new bid. On 2026-11-13 all 3 paper bots of these rules are twins.
        as_live = live or window.rule in LIVE_MAKER_RULES
        quote_log = window.rule in QUOTE_LOG_RULES
        # The live guards (bids per window, refused posts in a row); a QUOTE_LOG_RULES twin keeps them too, so it
        # stops quoting where live stops.
        guarded = live or (as_live and quote_log)
        polled = window.state.setdefault("polled", {}) if live else None
        for tok, placement in list(window.resting.items()):     # a pull can pop a bid while a live read awaits
            if live:
                # A fill on a resting bid changes nothing until the bid moves: the cancel returns the matched
                # shares, and a filled side quotes no more. So a live bid is read at most every LIVE_POLL_S.
                if action != "close" and window.clock < polled.get(placement.key, float("-inf")) + self.LIVE_POLL_S:
                    continue
                polled[placement.key] = window.clock
            # Matched shares only grow: a read that left before a newer one (a pull's cancel) must not undo it.
            # (read first: placement.filled is taken after the await).
            matched = await executor.resting_order_matched(window.rows[tok], placement.key)
            placement.filled = max(placement.filled, matched)
            if quote_log and live:
                self._queue_estimate(window, tok, placement)
        if live:
            await self._retry_stuck(window, executor, force=action == "close")
            await self._verify_cancels(window, executor, force=action == "close")
        if quote_log:
            self._gold_fills(window)
        if action == "close":
            window.state["closing"] = True
            for tok in list(window.resting):
                await self._cancel(window, tok, executor)
            if live and (window.state.get("cancelling") or window.state.get("stuck") or window.state.get("verify")):
                if window.clock < window.stop + self.LIVE_CLOSE_WAIT_S:
                    return          # a live cancel is still on its way or unconfirmed: close on a later turn
                logger.error("Lab %s %s closes with live bids unconfirmed: cancelling %s, stuck %s, unread %s",
                             window.rule, window.rows["U"].get("market_slug"),
                             sorted(window.state.get("cancelling") or ()), sorted(window.state.get("stuck") or ()),
                             sorted(window.state.get("verify") or ()))
            if window.maker.close is not None:
                await self._close_take(window)
            await self._book_fills(window, executor)
            logger.info(
                "Lab %s %s closed: up %.2f down %.2f shares",
                window.rule, window.rows["U"].get("market_slug"), window.filled("U"), window.filled("D"),
            )
            if quote_log:
                self._gold_fills(window)
                self._gold_window_line(window)
                self._gold_settle_later(window)
            return
        view = None
        if window.maker.scratch is not None:
            view = await self._scratch_step(window, executor)
            if view is None:
                return
        # Live: the rule may need our own open bids, which the public book holds (paper bids are not in it).
        window.state["live_resting"] = {tok: (p.price, max(p.shares - p.filled, 0.0))
                                        for tok, p in window.resting.items()} if live else {}
        if "gold" in window.maker.inputs or "thin" in window.maker.inputs:
            window.state["resting_px"] = {tok: p.price for tok, p in window.resting.items()}
            # The twin: its live sibling's open bids are in the public book (the rule counts them as ours), and it
            # holds when the live bot holds.
            sibling = None if live else self._gold_sibling(window)
            window.state["sibling_resting"] = {} if sibling is None else {
                tok: (p.price, max(p.shares - p.filled, 0.0)) for tok, p in sibling.resting.items()}
            if window.rule in GHOST_S_BY_RULE:
                # Our bids cancelled in the last GHOST_S that the public book may still show: the live bot's own, the
                # twin's live sibling's (the twin's own paper bids are never in the book).
                window.state["ghost_bids"] = self._ghost_bids(window if live else sibling, window.rule)
            if live:
                window.state["settle_hold"] = self._gold_hold(window, executor)
            else:
                window.state["settle_hold"] = bool(sibling is not None and sibling.state.get("settle_hold"))
            if "gold" in window.maker.inputs:
                self._gold_strike(window)
        if window.state.get("recover_failed"):
            wanted = {}
        elif quote_log:
            # A quote that raises cancels every bid: a bid must never rest on a rule that no longer runs (no feed
            # pull, no re-quote).
            try:
                wanted = window.maker.quote(view if view is not None else self._view(window))
            except Exception as exc:
                logger.error("Lab %s %s: quote failed, bids cancelled: %r", window.rule,
                             window.rows["U"].get("market_slug"), exc, exc_info=True)
                window.state["gold"] = {"why": "error", "side": {}}
                wanted = {}
        else:
            wanted = window.maker.quote(view if view is not None else self._view(window))
        for tok in "UD":
            want = wanted.get(tok)
            resting = window.resting.get(tok)
            if resting is not None and (
                want is None or want[0] != resting.price
                or resting.filled >= resting.shares - (self.LIVE_DUST_SHARES if live else 1e-9)
            ):
                before = resting.filled
                await self._cancel(window, tok, executor)        # sets resting.filled to the matched shares
                found = resting.filled > before + 1e-9
                resting = None
                if as_live and found:
                    continue        # the cancel found a fill the quote did not know of; quote next step
            if resting is not None or want is None:
                continue
            if live and (tok in window.state.get("cancelling", ()) or tok in window.state.get("stuck", ())
                         or tok in window.state.get("verify", ())):
                continue            # live: a pull of this side is on its way, unconfirmed or its fill not read yet
            price, shares = want[0], self._shares(want[1])
            if shares < self.MIN_ORDER_SHARES:
                continue
            if as_live and window.filled(tok) > 0:
                continue            # live and its paper twin: one fill per side, whatever the quote read
            if guarded and self._live_guard(window):
                continue
            gap = REPLACE_GAP_S_BY_RULE.get(window.rule)
            posted_at = window.state.setdefault("posted_at", {})
            if gap is not None and window.clock < posted_at.get(tok, float("-inf")) + gap:
                continue            # at most one post per token per gap (the rule holds a covered bid meanwhile)
            if self._market_refused(window, tok, price * shares):
                continue            # control 2: nothing is sent, so it is no refusal of the live guard
            posted_at[tok] = window.clock
            placement = await self._place(window, executor, tok, price, shares)
            if placement is not None:
                window.resting[tok] = placement
                if guarded:
                    window.state["live_fails"] = 0
            elif guarded and not (gap is not None and self._stake_refused(executor, window.rows[tok])):
                # A refusal by the stake check sends nothing to the exchange: it does not count towards the
                # refused-in-a-row guard (the gap spaces those checks), so the other token can still quote.
                window.state["live_fails"] = window.state.get("live_fails", 0) + 1
        if quote_log:
            self._gold_fills(window)            # fills that a cancel of this step found

    @staticmethod
    def _fast_path(window: _Window) -> bool:
        """A fast rule's window (signalbid) that takes the fast step: no scratch and no quote-log inputs."""
        maker = window.maker
        return (maker is not None and maker.fast and maker.scratch is None and window.rule not in QUOTE_LOG_RULES
                and not ({"gold", "thin"} & set(maker.inputs)))

    async def _fast_maker_step(self, window: _Window, executor) -> None:
        """The fast step, live and twin alike (LIVE_FAST_RULES note): the rule, then the sends, then the reads."""
        live = window.live
        as_live = live or window.rule in LIVE_MAKER_RULES
        warm = getattr(executor, "warm_gate", None)
        if warm is not None:
            warm(window.rows["U"])              # keeps the in-memory pause and stop copy fresh (never waits)
        step_rcv = window.state.pop("feed_step", None)
        coalesced = window.state.pop("step_coalesced", False)
        window.state["live_resting"] = {tok: (p.price, max(p.shares - p.filled, 0.0))
                                        for tok, p in window.resting.items()} if live else {}
        wanted = window.maker.quote(self._view(window))
        decided_us = self._wall_us()
        trig = window.state.pop("trig_last", None) or {}
        def stamps(tok: str) -> Dict[str, Any]:
            out = self._signal_stamps(window, tok, trig, step_rcv, decided_us)
            if coalesced:
                out["coalesced"] = True         # a feed update that came while the last step was busy
            return out

        sides = [_start_now(self._fast_side(window, executor, tok, wanted.get(tok), as_live,
                                            lambda tok=tok: stamps(tok)))
                 for tok in "UD"]
        for result in await asyncio.gather(*sides, return_exceptions=True):
            if isinstance(result, BaseException):
                logger.error("Lab %s %s fast side failed: %r", window.rule, window.rows["U"].get("market_slug"),
                             result, exc_info=result)
        # Book-keeping after the sends: the fill reads (live: at most every LIVE_POLL_S), cancel retries and checks.
        polled = window.state.setdefault("polled", {}) if live else None
        for tok, placement in list(window.resting.items()):
            if live:
                if window.clock < polled.get(placement.key, float("-inf")) + self.LIVE_POLL_S:
                    continue
                polled[placement.key] = window.clock
            matched = await executor.resting_order_matched(window.rows[tok], placement.key)
            placement.filled = max(placement.filled, matched)
        if live:
            await self._retry_stuck(window, executor)
            await self._verify_cancels(window, executor)

    async def _fast_side(self, window: _Window, executor, tok: str, want, as_live: bool, stamps) -> None:
        """One side of the fast step: the cancel of a bid the rule no longer wants (or a filled one), then the post.
        The same order rules as the clock step (one fill per side, a fill found by the cancel quotes next step, the
        live blocks and guard, the market and day caps), all in memory before the send."""
        live = window.live
        resting = window.resting.get(tok)
        cancel_us = None
        if resting is not None and (want is None or want[0] != resting.price
                                    or resting.filled >= resting.shares - (self.LIVE_DUST_SHARES if live else 1e-9)):
            before = resting.filled
            cancel_us = self._wall_us()
            await self._cancel(window, tok, executor)
            found = resting.filled > before + 1e-9
            resting = None
            if as_live and found:
                return                  # the cancel found a fill the quote did not know of; quote next step
        if resting is not None or want is None:
            return
        if live and (tok in window.state.get("cancelling", ()) or tok in window.state.get("stuck", ())
                     or tok in window.state.get("verify", ())):
            return
        price, shares = want[0], self._shares(want[1])
        if shares < self.MIN_ORDER_SHARES:
            return
        if as_live and window.filled(tok) > 0:
            return                      # one fill per side
        if live and self._live_guard(window):
            return
        if self._market_refused(window, tok, price * shares):
            return                      # market cap and day cap (control 2 and 4), in memory
        timing = stamps()
        if cancel_us is not None:
            # A re-price: the bid of this side was cancelled in this step, then the replacement is sent.
            timing["reprice"] = True
            timing["cancel_start_us"] = cancel_us
        # The two sides send in parallel: reserve this order in memory before the send, so the other side's market
        # cap and live guard count it (_mc_exposure, _live_guard).
        inflight = window.state.setdefault("inflight", {})
        inflight[tok] = price * shares
        try:
            placement = await self._place(window, executor, tok, price, shares, timing=timing)
        finally:
            inflight.pop(tok, None)
        if placement is not None:
            window.resting[tok] = placement
            if live:
                window.state["live_fails"] = 0
        elif live:
            window.state["live_fails"] = window.state.get("live_fails", 0) + 1
        self._signal_line(window, tok, price, shares, placement, timing)

    @staticmethod
    def _wall_us(perf: Optional[float] = None) -> int:
        now_us = time.time_ns() // 1000
        return now_us if perf is None else now_us - int(round((time.perf_counter() - float(perf)) * 1e6))

    def _signal_stamps(self, window: _Window, tok: str, trig: Dict[str, Tuple[float, float, int, float]],
                       step_rcv: Optional[float], decided_us: int) -> Dict[str, Any]:
        """The decision stamps of a post: the tick that fired it (the crossing tick of trigger_mode 1, else the feed
        update that ran the step), its Binance trade ms and box receive us, and the decision us."""
        out: Dict[str, Any] = {"decision_us": decided_us, "step": "feed" if step_rcv is not None else "clock"}
        hit = trig.get(tok)
        rcv = hit[1] if hit else step_rcv
        if hit:
            out["trigger_bp"] = round(float(hit[0]), 3)
        if rcv is None:
            return out
        out["trigger_rcv_ms"] = round(rcv * 1000.0, 3)
        read = getattr(self.signals, "tick_stamps", None)
        feed = window.maker.feed if window.maker is not None else "binance"
        got = None
        if read is not None:
            # The crossing tick by its receive time and arrival index (ticks can share a receive ms).
            got = read(feed_key(window.coin, feed), rcv, hit[2]) if hit else read(feed_key(window.coin, feed), rcv)
        trade_ms, perf = got if got else (None, None)
        if trade_ms is not None:
            out["trade_ms"] = trade_ms
        out["rcv_us"] = self._wall_us(perf) if perf is not None else int(round(rcv * 1e6))
        return out

    def _signal_line(self, window: _Window, tok: str, price: float, shares: float, placement: Optional[Placement],
                     timing: Dict[str, Any]) -> None:
        """The `signal_post` line of a fast post (live: up to the ack; paper: up to the send start). Never raises."""
        try:
            row = window.rows[tok]
            fields = {k: v for k, v in timing.items() if v is not None}
            if not window.live:
                fields["fm"] = fill_model.VERSION
            order_event_log.emit(
                "signal_post", "live" if window.live else "paper", strat_id=row.get("strat_id"),
                order_id=row.get("id"), market_slug=row.get("market_slug"), token_id=row.get("token_id"), tok=tok,
                rule=window.rule, key=None if placement is None else placement.key, price=price, size=shares,
                placed=placement is not None, **fields)
        except Exception as exc:
            logger.debug("Lab %s signal_post line not logged: %s", window.rule, exc)

    async def _retry_stuck(self, window: _Window, executor, force: bool = False) -> None:
        """Cancel again each live bid whose cancel was not confirmed, at most every LIVE_POLL_S (always at the close)."""
        stuck = window.state.get("stuck")
        if not stuck:
            return
        last = window.state.get("stuck_retry", float("-inf"))
        if not force and window.clock < last + self.LIVE_POLL_S:
            return
        window.state["stuck_retry"] = window.clock
        for tok, placement in list(stuck.items()):
            await self._live_cancel(window, tok, placement, executor)

    async def _verify_cancels(self, window: _Window, executor, force: bool = False) -> None:
        """Read the fill of each cancelled live bid LIVE_VERIFY_S after its cancel (always at the close); the side is
        free again only after a read that succeeded."""
        verify = window.state.get("verify")
        if not verify:
            return
        read_ok = getattr(executor, "matched_read_ok", lambda key: True)
        for tok, (placement, at) in list(verify.items()):
            if not force and window.clock < at + self.LIVE_VERIFY_S:
                continue
            matched = await executor.resting_order_matched(window.rows[tok], placement.key)
            placement.filled = max(placement.filled, matched)
            if read_ok(placement.key) and verify.get(tok, (None,))[0] is placement:
                del verify[tok]

    def _live_guard(self, window: _Window) -> bool:
        """True when a live maker window must place no more bids (logged once per window)."""
        reason = None
        placed = len(window.placements) + len(window.state.get("inflight") or ())   # with fast posts on their way
        if placed >= LIVE_MAX_PLACES_BY_RULE.get(window.rule, self.LIVE_MAX_PLACES):
            reason = f"{placed} bids placed"
        elif window.state.get("live_fails", 0) >= self.LIVE_MAX_FAILS:
            reason = f"{window.state['live_fails']} bids refused in a row"
        if reason is None:
            return False
        if not window.state.get("live_guard"):
            window.state["live_guard"] = reason
            logger.error("Lab %s %s live guard: %s; no more bids in this window",
                         window.rule, window.rows["U"].get("market_slug"), reason)
        return True

    async def _scratch_step(self, window: _Window, executor) -> Optional[rules.View]:
        """Close the leg the rule wants out of; None once the window is scratched (it quotes no more).

        While it still quotes, return the view the scratch rule read: nothing runs before the quote reads it,
        and scratch rules change neither the state nor the view, so the quote gets what a new view would hold."""
        if window.state.get("scratched"):
            return None
        view = self._view(window)
        wanted = window.maker.scratch(view)
        if wanted is None:
            return view
        window.state["scratched"] = True
        for tok in list(window.resting):
            await self._cancel(window, tok, executor)
        await self._buy_at_ask(window, *wanted, "scratch")
        return None

    async def _close_take(self, window: _Window) -> None:
        """At the stop: buy the side the rule names at the ask, before the maker fills are booked."""
        wanted = window.maker.close(self._view(window))
        if wanted is not None:
            await self._buy_at_ask(window, *wanted, "close")

    async def _buy_at_ask(self, window: _Window, tok: str, shares: float, why: str) -> None:
        """A paper taker buy of `shares` of `tok` on its row, which must have no maker fill (one fill per row)."""
        view = self._view(window)
        ask = view.ask(tok)
        row = window.rows[tok]
        if ask is None or row.get("status") != "started" or window.filled(tok) > 0:
            logger.info("Lab %s %s: no %s on %s (ask %s)", window.rule, row.get("market_slug"), why, tok, ask)
            return
        if self._market_refused(window, tok, shares * ask):
            return
        self._mc_book(window, tok, shares * ask, shares)
        logger.info("Lab %s %s %s: buys %.2f %s at %.2f", window.rule, row.get("market_slug"), why, shares, tok, ask)
        price_data = {"asset_id": str(row["token_id"]), "best_bid": view.bid(tok), "best_ask": ask}
        # The paper fill spends order_size_usdc: size this row (unused by the maker) to the shares wanted.
        row["order_size_usdc"] = round(shares * ask, 4)
        await self.monitor_service._handle_triggered_order(row, ask, price_data)

    async def _cancel(self, window: _Window, tok: str, executor) -> None:
        placement = window.resting.pop(tok)
        if window.rule in QUOTE_LOG_RULES:
            self._quote_line("unquote", window, tok, placement.price, placement.shares, placement.key,
                             reason=self._unquote_reason(window, tok), filled=placement.filled)
        if window.live:
            await self._live_cancel(window, tok, placement, executor)
        else:
            await self._paper_delay(maker_delays.cancel_s, window)
            placement.filled = await executor.cancel_resting_order(window.rows[tok], placement.key)
            await self._paper_confirm_leg()
        if window.rule in GHOST_S_BY_RULE:
            open_shares = max(placement.shares - placement.filled, 0.0)
            if open_shares > 1e-9:
                window.state.setdefault("ghosts", []).append((tok, placement.price, open_shares, self._now()))

    def _ghost_bids(self, window: Optional[_Window], rule: str) -> Dict[str, List[Tuple[float, float]]]:
        """{token: [(price, open shares)]} of the window's bids cancelled less than GHOST_S_BY_RULE ago."""
        if window is None:
            return {}
        keep = GHOST_S_BY_RULE.get(rule, 0.0)
        now = self._now()
        ghosts = window.state.get("ghosts") or []
        ghosts[:] = [g for g in ghosts if now - g[3] < keep]
        out: Dict[str, List[Tuple[float, float]]] = {}
        for tok, price, shares, _ in ghosts:
            out.setdefault(tok, []).append((price, shares))
        return out

    @staticmethod
    def _stake_refused(executor, row: Dict[str, Any]) -> bool:
        """True when the executor's last refusal of a resting bid on this row was the stake-in-flight check."""
        read = getattr(executor, "resting_refusal", None)
        return read is not None and read(row.get("id")) == "stake"

    async def _place(self, window: _Window, executor, tok: str, price: float, shares: float,
                     timing: Optional[Dict[str, Any]] = None):
        if not window.live:
            if timing is not None:
                timing["send_start_us"] = self._wall_us()     # the twin's send: its drawn post delay starts here
            await self._paper_delay(maker_delays.post_s, window)
        cancels = not window.live and window.rule in PAPER_CANCELS_AHEAD_RULES
        quote_log = window.rule in QUOTE_LOG_RULES
        join = self._shown(window, tok, price) if quote_log else None      # the queue at the join, before the post
        fast = window.maker is not None and window.maker.fast
        placement = await super()._place(window, executor, tok, price, shares,
                                         exact_price=window.rule in EXACT_PRICE_RULES, paper_cancels_ahead=cancels,
                                         expires_s=window.stop if quote_log else None, stake_in_flight=quote_log,
                                         fast_gate=fast, timing=timing if window.live else None)
        if quote_log:
            self._quote_line("quote", window, tok, price, shares, None if placement is None else placement.key,
                             placed=placement is not None, join_shown=join)
        return placement

    async def _paper_confirm_leg(self) -> None:
        """The twin of the live cancel confirm: live posts a replacement when the user WebSocket reports the cancel,
        one push leg after the cancel takes effect (fill_model.cancel_confirm_leg_s)."""
        if self.PAPER_ORDER_DELAYS:
            leg = fill_model.cancel_confirm_leg_s()
            if leg > 0:
                await asyncio.sleep(leg)

    async def _paper_delay(self, draw, window: _Window) -> None:
        """Wait a delay drawn for the window's market speed now (the 1 s Binance move; lab/maker_delays.py)."""
        if self.PAPER_ORDER_DELAYS:
            if window.coin == gold_maker.COIN:          # gold: the move of the futures tape (no Binance spot)
                move = self.gold_tape.move_bp(self._now(), 1.0)
            else:
                move = self.signals.move_bp(window.coin, self._now(), 1.0)
            await asyncio.sleep(draw(move_bp=move, rule=getattr(window, "rule", None)))

    # --- gold maker probe (goldmk): start price, order-log lines, fills, markouts, settlement --------------------

    GOLD_MARKOUT_HORIZONS_S = (1, 5, 30, 60)
    # Gamma closes a gold 15m market 52 to 100 s after its end (median 80 s, metals-endgame markets): the outcome is
    # read from 45 s after the end, then every 5 s for 20 minutes. It also frees the settle hold of the next window.
    GOLD_SETTLE_WAIT_S = 45.0
    GOLD_SETTLE_RETRY_S = 5.0
    GOLD_SETTLE_TRIES = 240
    GOLD_STRIKES_KEEP = 64
    GOLD_HOLD_CHECK_S = 5.0             # the settle hold is read again this often (one DB read per live bot)
    GOLD_PRINT_LOOKBACK_S = 1.5         # live fill time: the last print at our price this long before the poll
    RECOVER_TRIES = 20                  # reads of a bid left by a restart before the window is skipped
    RECOVER_RETRY_S = 5.0               # then the read is sent again this often (until the close), to book its fill

    def _gold_strike(self, window: _Window) -> None:
        """Give the window the market's priceToBeat (Gamma eventMetadata). One read per market at a time, from 1 s
        after the start and again every STRIKE_RETRY_S until it is there; both twins of a market get the same
        value at the same turn. `gold_maker.quote` places no bid before it."""
        state = window.state
        if state.get("ptb"):
            return
        slug = str(window.rows["U"].get("market_slug"))
        strikes = self._gold_strikes
        if slug in strikes:
            state["ptb"] = strikes[slug]
            return
        reads, retry = self._gold_strike_reads, self._gold_strike_retry
        now = window.clock
        if slug in reads or now < window.start + 1.0 or now < retry.get(slug, 0.0):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if len(retry) > 256:
            retry.clear()
        retry[slug] = now + gold_maker.STRIKE_RETRY_S
        reads.add(slug)
        self._spawn_stale_task(self._load_gold_strike(window, slug))

    async def _load_gold_strike(self, window: _Window, slug: str) -> None:
        price = None
        try:
            if self._gold_pool is None:
                self._gold_pool = ThreadPoolExecutor(1, thread_name_prefix="lab-gold-strike")
            event = await asyncio.get_running_loop().run_in_executor(
                self._gold_pool, self.polymarket_api.get_event_by_slug, slug, 10.0)
            price = gold_maker.strike_from_event(event)
        except Exception as e:
            logger.warning("Lab goldmk: no priceToBeat for %s yet: %r", slug, e)
        finally:
            self._gold_strike_reads.discard(slug)
        if price is None:
            return
        strikes = self._gold_strikes
        for old in list(strikes)[:-self.GOLD_STRIKES_KEEP]:
            del strikes[old]
        strikes[slug] = price
        window.state["ptb"] = price
        after = self._now() - window.start
        logger.info("Lab goldmk %s: priceToBeat %s, read %.1f s after the start", slug, price, after)
        self._event_line("gold_strike", window, None, ptb=price, after_start_s=round(after, 3))

    def _event_line(self, event: str, window: _Window, tok: Optional[str], **fields: Any) -> None:
        """One line of the order event log for a QUOTE_LOG_RULES window (never raises)."""
        try:
            row = window.rows[tok] if tok else window.rows["U"]
            order_event_log.emit(
                event, "live" if window.live else "paper", strat_id=row.get("strat_id"),
                order_id=row.get("id") if tok else None, market_slug=row.get("market_slug"),
                token_id=row.get("token_id") if tok else None, tok=tok, rule=window.rule, **fields)
        except Exception as exc:
            logger.debug("Lab %s line %s not logged: %s", window.rule, event, exc)

    def _quote_line(self, event: str, window: _Window, tok: str, price: float, shares: float, key: Optional[str],
                    **fields: Any) -> None:
        """`quote` (a bid placed, with the fair value inputs of the turn) or `unquote` (a bid cancelled, with why)."""
        gold = window.state.get("gold") or {}
        side = gold.get(tok) or {}
        inputs = {k: gold.get(k) for k in ("fair_up", "px", "open_px", "ptb", "premium_bp", "x_bp", "sigma_bp",
                                           "tau_s", "feed_age_ms", "feed_lat_ms", "chain_age_ms", "px_age_ms")}
        self._event_line(event, window, tok, key=key, price=price, size=shares, fair=side.get("fair"),
                         cap=side.get("cap"), target=side.get("target"), best_bid=side.get("bid"),
                         top_bid=side.get("top"), best_ask=side.get("ask"),
                         level_shown=self._shown(window, tok, price), **inputs, **fields)

    def _shown(self, window: _Window, tok: str, price: float) -> Optional[float]:
        """The shares the public book shows at `price` on the token's bid (None when the book is not known)."""
        try:
            return self._order_books().bid_depth(str(window.rows[tok]["token_id"]), price)
        except Exception:
            return None

    @staticmethod
    def _unquote_reason(window: _Window, tok: str) -> str:
        """Why the bid on `tok` is cancelled: the stop, the rule's reason for no bid (window or token), or a re-quote."""
        if window.state.get("closing"):
            return "stop"
        gold = window.state.get("gold") or {}
        return gold.get("why") or (gold.get("side") or {}).get(tok) or "requote"

    def _queue_estimate(self, window: _Window, tok: str, placement: Placement) -> None:
        """Live, at each poll: a `queue_est` line with the shares the book shows at our price (raw), our open shares
        and ahead_max, the running minimum of shown - ours: the most that can be ahead of our bid (shares that join
        later join behind it). The minimum starts only once the book shows at least our open shares at our price
        (before that it may not show our bid yet), and a poll that finds the level missing (a resync, a level
        drop) leaves it as it was."""
        shown = self._shown(window, tok, placement.price)
        ours = max(placement.shares - placement.filled, 0.0)
        estimates = window.state.setdefault("queue_est", {})
        est = estimates.setdefault(placement.key, {"seen": False, "min": None})
        if shown is not None and shown > 1e-9 and ours > 1e-9:
            if not est["seen"] and shown >= ours - 1e-9:
                est["seen"] = True
            if est["seen"]:
                ahead = max(shown - ours, 0.0)
                est["min"] = ahead if est["min"] is None else min(est["min"], ahead)
        self._event_line("queue_est", window, tok, key=placement.key, price=placement.price, level_shown=shown,
                         ours_open=round(ours, 4), shown_ours=est["seen"],
                         ahead_raw=None if shown is None else round(max(shown - ours, 0.0), 4),
                         ahead_max=None if est["min"] is None else round(est["min"], 4), filled=placement.filled)

    @staticmethod
    def _log_name(window: _Window, event: str) -> str:
        """The order-log event name of a QUOTE_LOG_RULES line: gold_fill for goldmk, thin_fill for thinmk, ..."""
        return f"{LOG_PREFIX.get(window.rule, 'gold')}_{event}"

    def _gold_fair(self, window: _Window, tok: str, t: float) -> Tuple[Optional[float], Optional[float]]:
        """(F_up, F of `tok`) at t with the window's start price and open (no guards), or (None, None). thinmk: the
        TWAP model with the Binance lead (`thin_maker.fair_up`)."""
        if window.rule == "thinmk":
            up = thin_maker.fair_up(self.signals, window.coin, window.start, window.end, t)
        else:
            up = gold_maker.fair_value(self.gold_tape, window.state, window.start, window.end, t)
        if up is None:
            return None, None
        return up, (up if tok == "U" else 1.0 - up)

    def _gold_fills(self, window: _Window) -> None:
        """A `gold_fill` line for each new fill of a QUOTE_LOG_RULES window, and its markouts. Both start at the
        fill time (`_fill_time`), not at the step that sees the fill."""
        seen = window.state.setdefault("gold_seen", {})
        for placement in window.placements:
            before = seen.get(placement.key)
            if placement.filled <= (before or 0.0) + 1e-9:
                continue
            seen[placement.key] = placement.filled
            tok, price = placement.tok, placement.price
            now = self._now()
            t_fill, anchor = self._fill_time(window, placement, now)
            up, fair = self._gold_fair(window, tok, t_fill)
            self._event_line(self._log_name(window, "fill"), window, tok, key=placement.key, price=round(price, 4),
                             shares=round(placement.filled - (before or 0.0), 4), filled=round(placement.filled, 4),
                             fill_s=round(t_fill, 3), anchor=anchor, detect_lag_s=round(now - t_fill, 3),
                             fair_up=up, fair=fair, tau_s=round(window.end - t_fill, 3),
                             edge_c=None if fair is None else round(100.0 * (fair - price), 3))
            if before is not None:
                continue                                # markouts once per bid, from its first fill
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                continue
            if self.GOLD_MARKOUT_HORIZONS_S:
                self._spawn_stale_task(self._gold_markouts(window, tok, price, t_fill, placement.key))

    def _fill_time(self, window: _Window, placement: Placement, now: float) -> Tuple[float, str]:
        """(epoch s, source) of a bid's first fill. Paper: the print that filled it (`paper_print`). Live: the receive
        time of the last print at our price on our token (or at 1 - price on its pair) in the
        GOLD_PRINT_LOOKBACK_S before the poll that saw the fill (`print`), the same clock as the paper print. Else
        the poll time (`seen`)."""
        executor = self._executor()
        if not window.live:
            first = getattr(executor, "first_fill_s", lambda key: None)(placement.key)
            return (first, "paper_print") if first is not None and first <= now else (now, "seen")
        try:
            books = self._order_books()
            token = str(window.rows[placement.tok]["token_id"])
            clock_now = books.clock()
            best = None
            for tid, px in ((token, placement.price), (books.pair(token), 1.0 - placement.price)):
                for t, _side, price, _size in books.trades.get(str(tid)) or ():
                    if abs(float(price) - px) < 1e-6 and 0.0 <= clock_now - t <= self.GOLD_PRINT_LOOKBACK_S:
                        best = t if best is None else max(best, t)
            if best is not None:
                return now - (clock_now - best), "print"
        except Exception:
            pass
        return now, "seen"

    async def _gold_markouts(self, window: _Window, tok: str, price: float, t0: float, key: str) -> None:
        """`gold_markout` lines 1, 5, 30 and 60 s after the fill time t0: the book mid of the token (mid_markout_c =
        100 (mid - fill price), the markout of the gate) and the model fair value at t0 + h (markout_c, a
        diagnostic: the rule bids under it by construction). Positive when the price moved for us."""
        token = str(window.rows[tok]["token_id"])
        for horizon in self.GOLD_MARKOUT_HORIZONS_S:
            await asyncio.sleep(max(0.0, t0 + horizon - self._now()))
            now = self._now()
            _, fair = self._gold_fair(window, tok, t0 + horizon)
            try:
                bid, ask = self._order_books().top(token)
            except Exception:
                bid, ask = None, None
            mid = (bid + ask) / 2.0 if bid is not None and ask is not None else None
            age = (self.signals.stream_age_s(now) if window.rule == "thinmk"
                   else self.gold_tape.age_s(now))
            self._event_line(self._log_name(window, "markout"), window, tok, key=key, horizon_s=horizon,
                             fill_price=round(price, 4),
                             fill_s=round(t0, 3), late_s=round(now - t0 - horizon, 3), book_bid=bid, book_ask=ask,
                             mid=mid, mid_markout_c=None if mid is None else round(100.0 * (mid - price), 3),
                             fair=None if fair is None else round(fair, 5),
                             markout_c=None if fair is None else round(100.0 * (fair - price), 3),
                             feed_age_ms=round(age * 1000.0, 1) if math.isfinite(age) else None)

    def _gold_window_line(self, window: _Window) -> None:
        """At the close: a `gold_window` line with the window's quote turns, why they had no quote, the feed age
        and latency (receive - trade time) over the quote time, the bids and the fills (premises of 8.12(c))."""
        stats = dict(window.state.get("feed_stats") or {})
        lat = sorted(self.gold_tape.latencies_ms(window.begin, window.stop)) if window.rule == "goldmk" else []

        def pct(q: float) -> Optional[float]:
            return None if not lat else round(lat[min(len(lat) - 1, int(q * len(lat)))], 1)

        self._event_line(self._log_name(window, "window"), window, None, stats=stats, bids=len(window.placements),
                         filled_up=round(window.filled("U"), 4), filled_down=round(window.filled("D"), 4),
                         feed_lat_ms_p50=pct(0.5), feed_lat_ms_p90=pct(0.9), feed_lat_ms_max=pct(1.0),
                         trades=len(lat), premium_bp=(window.state.get("gold") or {}).get("premium_bp"),
                         open_px=window.state.get("open_px"), ptb=window.state.get("ptb"),
                         live_guard=window.state.get("live_guard"), recovered=window.state.get("recovered"),
                         recover_failed=window.state.get("recover_failed"))

    def _gold_sibling(self, window: _Window) -> Optional[_Window]:
        """The live window of the same rule on the same market (the twin's live sibling), or None."""
        slug = window.rows["U"].get("market_slug")
        for other in self._windows.values():
            if (other is not window and getattr(other, "rule", None) == window.rule and other.live
                    and other.rows["U"].get("market_slug") == slug):
                return other
        return None

    def _gold_hold(self, window: _Window, executor) -> bool:
        """True while the live bot holds a fill of an ended market that is not settled and whose result Gamma has not
        shown (the stop check marks it at 0): no bid until then. Read in the background each GOLD_HOLD_CHECK_S;
        True until the first read comes back, and when a read fails."""
        read = getattr(executor, "ended_unsettled_positions", None)
        if read is None:
            return False
        strat = str(window.rows["U"].get("strat_id"))
        cached = self._gold_holds.get(strat)
        now = self._now()
        if (cached is None or now - cached[0] >= self.GOLD_HOLD_CHECK_S) and strat not in self._gold_hold_reads:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return True if cached is None else cached[1]
            self._gold_hold_reads.add(strat)
            self._spawn_stale_task(self._load_gold_hold(strat, read))
        return True if cached is None else cached[1]

    async def _load_gold_hold(self, strat: str, read) -> None:
        hold = True
        try:
            count = await asyncio.get_running_loop().run_in_executor(None, read, strat)
            hold = bool(count)
        except Exception as exc:
            logger.warning("Lab goldmk bot %s: settle hold read failed, bids held: %r", strat, exc)
        finally:
            self._gold_hold_reads.discard(strat)
        before = self._gold_holds.get(strat)
        self._gold_holds[strat] = (self._now(), hold)
        if before is None or before[1] != hold:
            logger.info("Lab goldmk bot %s: settle hold %s", strat, "on" if hold else "off")

    def _recover_pending(self, window: _Window) -> List[Tuple[str, Dict[str, Any], str]]:
        """(token, row, CLOB id) of each live bid placed before a restart (polymarket_order_id) not read yet."""
        known = {p.key for p in window.placements}
        return [(tok, row, str(row.get("polymarket_order_id"))) for tok, row in window.rows.items()
                if row.get("polymarket_order_id") and not str(row.get("polymarket_order_id")).startswith("paper-")
                and str(row.get("polymarket_order_id")) not in known]

    async def _recover_live_bids(self, window: _Window, executor, closing: bool = False) -> bool:
        """A live window's rows may hold the CLOB id of a bid placed before a restart (polymarket_order_id): read
        that order, cancel it when it may still rest, and track it as a placement, so its matched shares are booked
        at the close and count for one fill per token. True when every such bid was read, or once the reads failed
        RECOVER_TRIES times: then the unread bids get a cancel by id at once, the window quotes nothing
        (recover_failed), and the read is sent again every RECOVER_RETRY_S (LIVE_POLL_S at the close) so a fill found
        later is still booked. `state["recovered"]` is set only when no bid is left unread."""
        state = window.state
        read = getattr(executor, "read_resting_order", None)
        pending = self._recover_pending(window)
        if not pending:
            state["recovered"] = True
            return True
        failed = bool(state.get("recover_failed"))
        poll = self.RECOVER_RETRY_S if failed and not closing else self.LIVE_POLL_S
        last = state.get("recover_at", float("-inf"))
        if window.clock < last + poll:
            return failed
        state["recover_at"] = window.clock
        for tok, row, key in pending:
            record = None if read is None else await read(row, key)
            if record is None or record.get("price") is None:
                if failed:
                    continue        # read again on a later turn
                tries = state["recover_tries"] = state.get("recover_tries", 0) + 1
                if tries >= self.RECOVER_TRIES:
                    state["recover_failed"] = True
                    logger.error("Lab %s %s: bid %s of row %s left by a restart could not be read; no bids in this "
                                 "window, the old bids are cancelled by id", window.rule, row.get("market_slug"),
                                 key, row.get("id"))
                    self._event_line("recover", window, tok, key=key, status="read_failed", tries=tries)
                    await self._recover_cancel_unread(window, executor)
                    return True
                return False
            shares = record.get("size") or gold_maker.SHARES
            placement = Placement(key=key, tok=tok, price=float(record["price"]), shares=float(shares),
                                  filled=float(record.get("matched") or 0.0))
            window.placements.append(placement)
            status = str(record.get("status") or "").upper()
            done = status.startswith("CANCEL") or status in ("MATCHED", "EXPIRED", "INVALID")
            logger.warning("Lab %s %s: bid %s of row %s left by a restart: %s, %.2f of %.2f matched%s", window.rule,
                           row.get("market_slug"), key, row.get("id"), status or "?", placement.filled,
                           placement.shares, "" if done else "; cancelled")
            if not done and placement.filled < placement.shares - self.LIVE_DUST_SHARES:
                await self._live_cancel(window, tok, placement, executor)
            self._event_line("recover", window, tok, key=key, price=placement.price, size=placement.shares,
                             matched=placement.filled, status=status, cancelled=not done)
        if not self._recover_pending(window):
            state["recovered"] = True
            return True
        return failed

    async def _recover_cancel_unread(self, window: _Window, executor) -> None:
        """Send a cancel by id for each bid left by a restart that is not read yet (once per bid): a cancel by id is
        safe, and an unread bid must not rest without an owner until its GTD expiration."""
        sent = window.state.setdefault("recover_cancelled", set())
        for tok, row, key in self._recover_pending(window):
            if key in sent:
                continue
            sent.add(key)
            try:
                await executor.cancel_resting_order(row, key)
            except Exception as exc:
                logger.error("Lab %s %s: cancel of unread bid %s left by a restart failed: %s", window.rule,
                             row.get("market_slug"), key, exc)
            self._event_line("recover", window, tok, key=key, status="cancel_unread")

    async def _recover_give_up(self, window: _Window, executor) -> None:
        """The close waited LIVE_CLOSE_WAIT_S and a bid left by a restart is still not read: cancel it by id and close
        without it. Its matched shares, if any, are not booked: the error line names it for a check by hand."""
        await self._recover_cancel_unread(window, executor)
        for tok, row, key in self._recover_pending(window):
            logger.error("Lab %s %s: bid %s of row %s left by a restart was never read; the window closes without "
                         "it, so a fill on it is not booked (check it by hand)", window.rule, row.get("market_slug"),
                         key, row.get("id"))
            self._event_line("recover", window, tok, key=key, status="unbooked")
        window.state["recovered"] = True

    def _gold_settle_later(self, window: _Window) -> None:
        """After the market resolves: a `gold_settle` line per filled token (outcome, P&L per share, rebate)."""
        fills = [(p.tok, p.price, p.filled, p.key) for p in window.placements if p.filled > 0]
        if not fills:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._spawn_stale_task(self._gold_settle(window, fills))

    async def _gold_settle(self, window: _Window, fills: List[Tuple[str, float, float, str]]) -> None:
        """Read the outcome from Gamma after the end; give it to the execution service (the stop check marks the
        fills at it until the settle job books them, which frees the settle hold), and write the settle lines."""
        slug = str(window.rows["U"].get("market_slug"))
        await asyncio.sleep(max(0.0, window.end + self.GOLD_SETTLE_WAIT_S - self._now()))
        outcome, event = None, None
        for attempt in range(self.GOLD_SETTLE_TRIES):
            if attempt:
                await asyncio.sleep(self.GOLD_SETTLE_RETRY_S)
            try:
                if self._gold_settle_pool is None:
                    self._gold_settle_pool = ThreadPoolExecutor(2, thread_name_prefix="lab-gold-settle")
                event = await asyncio.get_running_loop().run_in_executor(
                    self._gold_settle_pool, self.polymarket_api.get_event_by_slug, slug, 10.0)
                outcome = gold_maker.outcome_from_event(event)
            except Exception as e:
                logger.debug("Lab goldmk %s: outcome read failed: %r", slug, e)
            if outcome is not None:
                break
        if outcome is None:
            logger.warning("Lab goldmk %s: no outcome %.0f s after the end; no settle lines", slug,
                           self._now() - window.end)
            return
        executor = self._executor()
        note = getattr(executor, "note_settlement", None)
        if note is not None:
            for tok in "UD":
                try:
                    note(window.rows[tok].get("token_id"), 1.0 if tok == outcome else 0.0)
                except Exception as exc:
                    logger.warning("Lab goldmk %s: settlement not noted: %r", slug, exc)
        meta = (event or {}).get("eventMetadata") or {}
        for tok, price, shares, key in fills:
            win = 1.0 if tok == outcome else 0.0
            self._event_line(self._log_name(window, "settle"), window, tok, key=key, fill_price=price, shares=shares,
                             outcome=outcome,
                             win=win, pnl_c=round(100.0 * (win - price), 3),
                             rebate_c=round(100.0 * gold_maker.REBATE * price * (1.0 - price), 4),
                             final=meta.get("finalPrice"), ptb=meta.get("priceToBeat"))
