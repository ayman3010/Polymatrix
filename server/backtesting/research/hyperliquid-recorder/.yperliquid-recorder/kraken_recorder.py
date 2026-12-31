"""Always-on Kraken derivatives recorder (BTC perpetual), the twin of the Binance recorder for the Kraken lead study.

One public connection to wss://uws.kraken.com/v2/public (no login, no orders). This endpoint takes only
`asset_class: "derivatives"` (checked 2026-11-18: "spot" is refused), so there is no Kraken spot pair here.
Channels for each symbol (default PF_XBTUSD, the BTC/USD multi-collateral perpetual):
  * `book` with depth 10: a snapshot after each subscribe, then each level change with the exchange `timestamp`
    (ns) and a CRC32 `checksum` of the top 10 levels. The recorder keeps the book and checks every checksum; a
    mismatch (a lost update) is logged and the connection is opened again, so the book can always be rebuilt;
  * `trade`: every trade with `trade_id` (consecutive; a break is logged as seq_gap) and `timestamp`;
  * `ticker`: about one a second, with mark and index prices.
It uses the Binance recorder's websocket client, writer and file layout, so all feeds get their receive time on the
same code path on the same box:

    <root>/<YYYY-MM-DD>/kraken_<SYMBOL>_<kind>_<YYYYMMDDTHH>_<run>.jsonl.gz      kind: book, trade, ticker

Each line is {"r": <local receive time, unix µs>, "d": <the Kraken message as it came>}. The hourly "meta_events"
files hold start/stop, connects/disconnects, subscribe answers, status messages, stalls, trade-id breaks, checksum
mismatches, disk pauses and a minute heartbeat with message counts.

The Binance recorder's recorder.py must sit next to this file (deploy_to_remote.sh copies it) or in
../binance-recorder (the repo). This file is not called recorder.py because it imports that one.
"""

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE if os.path.exists(os.path.join(HERE, "recorder.py"))
                else os.path.join(HERE, "..", "binance-recorder"))
import recorder as base  # noqa: E402  (the Binance recorder)

URL = "wss://uws.kraken.com/v2/public"
SYMBOLS = ["PF_XBTUSD"]
BOOK_DEPTH = 10
KINDS = {"book": "book", "trade": "trade", "ticker": "ticker"}
STALL_SECONDS = 30            # the server sends a heartbeat each second
RECONNECT_AFTER_SECONDS = 23 * 3600
MARKET = "kraken_derivatives"

log = logging.getLogger("kraken-recorder")


class BookChecksumError(Exception):
    """Our book does not give Kraken's checksum: an update was lost. The connection is opened again."""


def subscribes(symbols):
    base_params = {"asset_class": "derivatives", "symbol": list(symbols)}
    return [{"method": "subscribe", "params": {"channel": "book", "depth": BOOK_DEPTH, **base_params}, "req_id": 1},
            {"method": "subscribe", "params": {"channel": "trade", **base_params}, "req_id": 2},
            {"method": "subscribe", "params": {"channel": "ticker", **base_params}, "req_id": 3}]


def _digits(text):
    """Kraken's checksum form of a decimal: no ".", no leading zeros."""
    return text.replace(".", "").lstrip("0")


class Book:
    """The top BOOK_DEPTH levels of one symbol. Prices and sizes are kept as the decimal text of the message, as
    the checksum needs (parse the message with parse_float=str, parse_int=str)."""

    def __init__(self, depth=BOOK_DEPTH):
        self.depth = depth
        self.bids = {}   # price text -> size text
        self.asks = {}

    def apply(self, item, snapshot=False):
        if snapshot:
            self.bids, self.asks = {}, {}
        for side, levels in ((self.bids, item.get("bids") or []), (self.asks, item.get("asks") or [])):
            for lv in levels:
                price, qty = str(lv["price"]), str(lv["qty"])
                if float(qty) == 0:
                    side.pop(price, None)
                else:
                    side[price] = qty
        # Kraken drops the levels that leave the top `depth`; it sends the level that comes in.
        for side, rev in ((self.bids, True), (self.asks, False)):
            if len(side) > self.depth:
                for p in sorted(side, key=float, reverse=rev)[self.depth:]:
                    del side[p]

    def checksum(self):
        parts = []
        for side, rev in ((self.asks, False), (self.bids, True)):
            for p in sorted(side, key=float, reverse=rev)[:self.depth]:
                parts.append(_digits(p) + _digits(side[p]))
        return zlib.crc32("".join(parts).encode())

    def best(self):
        bid = max(self.bids, key=float) if self.bids else None
        ask = min(self.asks, key=float) if self.asks else None
        return (float(bid) if bid else None), (float(ask) if ask else None)


class Recorder(base.Recorder):
    def __init__(self, root, min_free_gb, symbols=SYMBOLS):
        super().__init__(root, min_free_gb)
        self.symbols = list(symbols)
        self.books = {}         # symbol -> Book, for the connection that is open
        self.last_trade = {}    # symbol -> last trade id on the connection that is open

    async def run(self):
        backoff = 1
        disconnected_at = None
        while not self.stop.is_set():
            try:
                sock = await base.open_socket(URL)
                try:
                    self.books, self.last_trade = {}, {}
                    for sub in subscribes(self.symbols):
                        sock.send_text(json.dumps(sub, separators=(",", ":")))
                    self.event("connect", market=MARKET, gap_since_us=disconnected_at)
                    backoff = 1
                    await self.read(sock)
                finally:
                    sock.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, server closes, DNS failures, checksum mismatches
                self.event("disconnect", market=MARKET, error=repr(exc)[:300])
            disconnected_at = base.now_us()
            if self.stop.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def read(self, sock):
        """Handle the messages until the socket closes (raised), the planned reconnect or STALL_SECONDS of silence."""
        loop = asyncio.get_running_loop()
        last = loop.time()
        done = loop.create_future()

        def on_message(raw):
            nonlocal last
            last = loop.time()
            self.handle(raw)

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
            self.event(outcome, market=MARKET)
        else:
            raise outcome

    def _write(self, symbol, kind, recv, payload):
        self.writer.write(f"kraken_{symbol}_{kind}", recv, payload)
        self.counts[f"{symbol}_{kind}"] = self.counts.get(f"{symbol}_{kind}", 0) + 1
        self.last_msg[MARKET] = recv

    def handle(self, raw):
        """One message. Raises BookChecksumError when the book no longer gives Kraken's checksum."""
        recv = base.now_us()
        if raw.__class__ is str:
            raw = raw.encode()
        try:
            m = json.loads(raw, parse_float=str, parse_int=str)
        except ValueError:
            self.event("bad_message", text=raw[:200].decode("utf-8", "replace"))
            return
        if not isinstance(m, dict):
            self.event("bad_message", text=raw[:200].decode("utf-8", "replace"))
            return
        channel = m.get("channel")
        if channel == "heartbeat":
            self.counts["heartbeat"] = self.counts.get("heartbeat", 0) + 1
            self.last_msg[MARKET] = recv
            return
        kind = KINDS.get(channel)
        if kind is None:
            # subscribe answers, status (maintenance notices), errors: all to the meta file, as they came
            self.event("feed_message", market=MARKET, message=raw[:2000].decode("utf-8", "replace"))
            return
        data = m.get("data") or []
        symbols = {d.get("symbol") for d in data if isinstance(d, dict)}
        if len(symbols) == 1 and None not in symbols:
            self._write(next(iter(symbols)), kind, recv, raw)
        else:
            plain = json.loads(raw)           # numbers as numbers again, for the re-dump
            for sym in symbols - {None}:
                part = {**plain, "data": [d for d in plain["data"] if d.get("symbol") == sym]}
                self._write(sym, kind, recv, json.dumps(part, separators=(",", ":")).encode())
        if kind == "trade":
            self._check_trades(data)
        elif kind == "book":
            self._check_book(m.get("type"), data)

    def _check_trades(self, data):
        for d in data:
            sym, tid = d.get("symbol"), d.get("trade_id")
            if tid is None:
                continue
            tid = int(tid)
            prev = self.last_trade.get(sym)
            if prev is not None and tid > prev + 1:
                self.event("seq_gap", market=MARKET, symbol=sym, kind="trade", after=prev, next=tid)
            if prev is None or tid > prev:
                self.last_trade[sym] = tid

    def _check_book(self, typ, data):
        for d in data:
            sym = d.get("symbol")
            book = self.books.get(sym)
            if typ == "snapshot":
                book = self.books[sym] = Book()
                book.apply(d, snapshot=True)
            elif book is None:
                continue                      # an update before the snapshot: nothing to check against
            else:
                book.apply(d)
            want = d.get("checksum")
            if want is not None and book.checksum() != int(want):
                self.event("book_checksum_mismatch", market=MARKET, symbol=sym, want=int(want), got=book.checksum())
                self.books.pop(sym, None)
                raise BookChecksumError(f"{sym} book checksum mismatch")

    async def main(self):
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stop.set)
        leftovers = base.finalize_leftovers(self.root)
        self.event("start", symbols=self.symbols, markets=[MARKET], url=URL, book_depth=BOOK_DEPTH,
                   finalized_leftover_parts=leftovers, loop=type(loop).__module__.split(".")[0])
        tasks = [asyncio.ensure_future(self.run()), asyncio.ensure_future(self.housekeeping())]
        await self.stop.wait()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.event("stop")
        self.writer.close_all()


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", default=os.path.expanduser("~/kraken-data"))
    p.add_argument("--min-free-gb", type=float, default=3.0,
                   help="pause writing (and log it) when free disk drops below this")
    p.add_argument("--symbols", default=",".join(SYMBOLS), help="comma-separated Kraken derivatives symbols")
    return p.parse_args()


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit("kraken_recorder.py needs Python 3.11 or newer")
    args = parse_args()
    os.makedirs(args.root, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        import uvloop
    except ImportError:
        uvloop = None
    rec = Recorder(args.root, args.min_free_gb, [s for s in args.symbols.split(",") if s])
    (uvloop.run if uvloop is not None else asyncio.run)(rec.main())
