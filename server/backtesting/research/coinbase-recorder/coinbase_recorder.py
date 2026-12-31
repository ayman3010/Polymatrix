"""Always-on Coinbase recorder, the twin of the Binance recorder for the feed-lead comparison.

Two public connections, no login:
  * Coinbase Exchange: `matches` (every trade), `ticker` (best bid and ask with each trade) and `heartbeat` (one a
    second per product, with the last trade id);
  * Coinbase Advanced Trade: `level2`, the full order book: a snapshot after each connect, then every level change.
    Its `sequence_num` counts the messages of the connection, so a break is a lost message (logged as seq_gap).
Products: BTC-USD, ETH-USD, SOL-USD, XRP-USD, DOGE-USD. It uses the Binance recorder's websocket client, writer and
file layout, so both feeds get their receive time on the same code path on the same box:

    <root>/<YYYY-MM-DD>/coinbase_<PRODUCT>_<kind>_<YYYYMMDDTHH>_<run>.jsonl.gz      kind: trade, ticker, heartbeat, l2

Each line is {"r": <local receive time, unix µs>, "d": <the Coinbase message as it came>}. An `l2` message holds
`events[].updates[]` (side, price_level, new_quantity, event_time); `events[].type` is "snapshot" for the full book.
The hourly "meta_events" files hold start/stop, connects/disconnects, stalls, breaks in the trade ids and in the
level2 sequence, and a minute heartbeat with message counts.

The Binance recorder's recorder.py must sit next to this file (deploy_to_remote.sh copies it) or in
../binance-recorder (the repo).
"""

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE if os.path.exists(os.path.join(HERE, "recorder.py"))
                else os.path.join(HERE, "..", "binance-recorder"))
import recorder as base  # noqa: E402  (the Binance recorder)

URL = "wss://ws-feed.exchange.coinbase.com"
ADVANCED_URL = "wss://advanced-trade-ws.coinbase.com"
PRODUCTS = ["BTC-USD", "ETH-USD", "SOL-USD", "XRP-USD", "DOGE-USD"]
CHANNELS = ["matches", "ticker", "heartbeat"]
KINDS = {"match": "trade", "last_match": "trade", "ticker": "ticker", "heartbeat": "heartbeat"}
STALL_SECONDS = 30            # both connections get a heartbeat each second, so 30 s of silence is a dead socket
RECONNECT_AFTER_SECONDS = 23 * 3600

log = logging.getLogger("coinbase-recorder")


def _subscribes(conn):
    if conn == "exchange":
        return [{"type": "subscribe", "product_ids": PRODUCTS, "channels": CHANNELS}]
    # Advanced Trade takes one channel per subscribe; `heartbeats` keeps a quiet connection open.
    return [{"type": "subscribe", "product_ids": PRODUCTS, "channel": "level2"},
            {"type": "subscribe", "channel": "heartbeats"}]


class Recorder(base.Recorder):
    def __init__(self, root, min_free_gb):
        super().__init__(root, min_free_gb)
        self.last_trade = {}  # product -> last trade id seen on the exchange connection
        self.last_l2_seq = None  # sequence_num of the last Advanced Trade message on its connection

    async def run(self, conn):
        url = URL if conn == "exchange" else ADVANCED_URL
        market = f"coinbase_{conn}"
        backoff = 1
        disconnected_at = None
        while not self.stop.is_set():
            try:
                sock = await base.open_socket(url)
                try:
                    for sub in _subscribes(conn):
                        sock.send_text(json.dumps(sub))
                    self.event("connect", market=market, gap_since_us=disconnected_at)
                    backoff = 1
                    if conn == "exchange":
                        self.last_trade = {}
                    else:
                        self.last_l2_seq = None
                    await self.read(sock, market, self.handle if conn == "exchange" else self.handle_advanced)
                finally:
                    sock.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, server closes, DNS failures
                self.event("disconnect", market=market, error=repr(exc)[:300])
            disconnected_at = base.now_us()
            if self.stop.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def read(self, sock, market, handle):
        """Handle the messages until the socket closes (raised), the planned reconnect or STALL_SECONDS of silence."""
        loop = asyncio.get_running_loop()
        last = loop.time()
        done = loop.create_future()

        def on_message(raw):
            nonlocal last
            last = loop.time()
            handle(raw)

        def finish(outcome):
            if not done.done():
                sock.on_message = base._ignore
                done.set_result(outcome)

        def ring():
            nonlocal timer
            due = last + STALL_SECONDS
            if loop.time() < due - 0.005:
                timer = loop.call_at(due, ring)
            else:
                finish("stall")

        timer = loop.call_at(last + STALL_SECONDS, ring)
        planned = loop.call_at(last + RECONNECT_AFTER_SECONDS, finish, "planned_reconnect")
        pending, sock.pending = sock.pending, []
        sock.on_message = on_message
        sock.closed.add_done_callback(lambda f: finish(f.result()))
        try:
            for raw in pending:
                on_message(raw)
            outcome = await done
        finally:
            timer.cancel()
            planned.cancel()
            sock.on_message = base._ignore
        if outcome in ("stall", "planned_reconnect"):
            self.event(outcome, market=market)
        else:
            raise outcome

    def _parse(self, raw):
        if raw.__class__ is str:
            raw = raw.encode()
        try:
            return raw, json.loads(raw)
        except ValueError:
            self.event("bad_message", text=raw[:200].decode("utf-8", "replace"))
            return raw, None

    def _write(self, product, kind, recv, payload, market):
        self.writer.write(f"coinbase_{product}_{kind}", recv, payload)
        self.counts[f"{product}_{kind}"] = self.counts.get(f"{product}_{kind}", 0) + 1
        self.last_msg[market] = recv

    def handle(self, raw):
        """One Coinbase Exchange message (matches, ticker, heartbeat)."""
        recv = base.now_us()
        raw, m = self._parse(raw)
        if m is None:
            return
        kind = KINDS.get(m.get("type"))
        product = m.get("product_id")
        if kind is None or product is None:
            if m.get("type") == "error":
                self.event("feed_error", market="coinbase_exchange", message=m)
            return
        self._write(product, kind, recv, raw, "coinbase_exchange")
        trade_id = m.get("trade_id") if kind == "trade" else m.get("last_trade_id") if kind == "heartbeat" else None
        if trade_id is None:
            return
        prev = self.last_trade.get(product)
        if kind == "trade" and prev is not None and trade_id > prev + 1:
            self.event("seq_gap", symbol=product, kind="trade", after=prev, next=trade_id)
        elif kind == "heartbeat" and prev is not None and trade_id > prev:
            self.event("seq_gap", symbol=product, kind="trade", after=prev, next=trade_id, seen_by="heartbeat")
        if prev is None or trade_id > prev:
            self.last_trade[product] = trade_id

    def handle_advanced(self, raw):
        """One Coinbase Advanced Trade message: a level2 message goes to its product's l2 file (split by product
        when it holds several); the sequence is checked over every message of the connection."""
        recv = base.now_us()
        raw, m = self._parse(raw)
        if m is None:
            return
        seq = m.get("sequence_num")
        if isinstance(seq, int):
            if self.last_l2_seq is not None and seq != self.last_l2_seq + 1:
                self.event("seq_gap", market="coinbase_advanced", kind="l2", prev=self.last_l2_seq, got=seq)
            self.last_l2_seq = seq
        channel = m.get("channel")
        if channel == "l2_data":
            events = m.get("events") or []
            products = {e.get("product_id") for e in events}
            if len(products) == 1 and None not in products:
                self._write(products.pop(), "l2", recv, raw, "coinbase_advanced")
                return
            for product in products - {None}:
                part = {**m, "events": [e for e in events if e.get("product_id") == product]}
                self._write(product, "l2", recv, json.dumps(part, separators=(",", ":")).encode(), "coinbase_advanced")
        elif channel not in ("heartbeats", "subscriptions") or m.get("type") == "error":
            self.event("feed_error", market="coinbase_advanced", message=str(m)[:300])

    async def main(self):
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stop.set)
        leftovers = base.finalize_leftovers(self.root)
        self.event("start", symbols=PRODUCTS, markets=["coinbase_exchange", "coinbase_advanced"],
                   finalized_leftover_parts=leftovers, loop=type(loop).__module__.split(".")[0])
        tasks = [asyncio.ensure_future(self.run("exchange")), asyncio.ensure_future(self.run("advanced")),
                 asyncio.ensure_future(self.housekeeping())]
        await self.stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.event("stop")
        self.writer.close_all()


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", default=os.path.expanduser("~/coinbase-data"))
    p.add_argument("--min-free-gb", type=float, default=3.0,
                   help="pause writing (and log it) when free disk drops below this")
    return p.parse_args()


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit("coinbase_recorder.py needs Python 3.11 or newer")
    args = parse_args()
    os.makedirs(args.root, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        import uvloop
    except ImportError:
        uvloop = None
    (uvloop.run if uvloop is not None else asyncio.run)(Recorder(args.root, args.min_free_gb).main())
