"""Always-on Hyperliquid recorder for the HYPE lead study (public feed, no login, no orders).

HYPE trades mainly on Hyperliquid. Our other recorders have Binance and Kraken only. One public connection to
wss://api.hyperliquid.xyz/ws with these subscriptions:
  * `trades` and `bbo` for each coin (default HYPE, BTC, ETH, SOL, XRP, DOGE, BNB);
  * `l2Book` and `activeAssetCtx` (open interest, funding, mark and oracle prices) for the first coin only.
It uses the Kraken recorder's connection loop and the Binance recorder's websocket client, writer and file layout:

    <root>/<YYYY-MM-DD>/hl_<COIN>_<kind>_<YYYYMMDDTHH>_<run>.jsonl.gz      kind: trades, bbo, l2Book, ctx

Each line is {"r": <local receive time, unix µs>, "d": <the Hyperliquid message as it came>}. The "meta_events"
files hold start/stop, connects/disconnects, subscribe answers and stalls.

kraken_recorder.py and the Binance recorder.py must sit next to this file (deploy_to_remote.sh copies them) or in
../kraken-recorder and ../binance-recorder (the repo).
"""

import argparse
import asyncio
import json
import logging
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(HERE, "kraken_recorder.py")):
    sys.path.insert(0, os.path.join(HERE, "..", "kraken-recorder"))
sys.path.insert(0, HERE)
import kraken_recorder as kr  # noqa: E402
base = kr.base

URL = "wss://api.hyperliquid.xyz/ws"
MARKET = "hyperliquid"
COINS = ["HYPE", "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB"]
KINDS = {"trades": "trades", "bbo": "bbo", "l2Book": "l2Book", "activeAssetCtx": "ctx"}
PING_SECONDS = 30             # the server closes a connection that sends nothing for 60 s
kr.MARKET, kr.URL = MARKET, URL   # the inherited read() and main() label their events with these


def subscribes(coins):
    subs = []
    for c in coins:
        subs += [{"type": "trades", "coin": c}, {"type": "bbo", "coin": c}]
    subs += [{"type": "l2Book", "coin": coins[0]}, {"type": "activeAssetCtx", "coin": coins[0]}]
    return [{"method": "subscribe", "subscription": s} for s in subs]


class Recorder(kr.Recorder):
    async def run(self):
        backoff = 1
        disconnected_at = None
        while not self.stop.is_set():
            pinger = None
            try:
                sock = await base.open_socket(URL)
                try:
                    for sub in subscribes(self.symbols):
                        sock.send_text(json.dumps(sub, separators=(",", ":")))
                    self.event("connect", market=MARKET, gap_since_us=disconnected_at)
                    backoff = 1
                    pinger = asyncio.ensure_future(self.ping(sock))
                    await self.read(sock)
                finally:
                    if pinger is not None:
                        pinger.cancel()
                    sock.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, server closes, DNS failures
                self.event("disconnect", market=MARKET, error=repr(exc)[:300])
            disconnected_at = base.now_us()
            if self.stop.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def ping(self, sock):
        while True:
            await asyncio.sleep(PING_SECONDS)
            sock.send_text('{"method":"ping"}')

    def handle(self, raw):
        recv = base.now_us()
        if raw.__class__ is str:
            raw = raw.encode()
        try:
            m = json.loads(raw)
        except ValueError:
            self.event("bad_message", text=raw[:200].decode("utf-8", "replace"))
            return
        channel = m.get("channel") if isinstance(m, dict) else None
        if channel == "pong":
            self.last_msg[MARKET] = recv
            return
        kind = KINDS.get(channel)
        data = m.get("data") if kind else None
        if isinstance(data, list):
            coin = data[0].get("coin") if data else None
        elif isinstance(data, dict):
            coin = data.get("coin")
        else:
            coin = None
        if coin is None:
            # subscribe answers and errors: to the meta file, as they came
            self.event("feed_message", market=MARKET, message=raw[:2000].decode("utf-8", "replace"))
            return
        self.writer.write(f"hl_{coin}_{kind}", recv, raw)
        self.counts[f"{coin}_{kind}"] = self.counts.get(f"{coin}_{kind}", 0) + 1
        self.last_msg[MARKET] = recv


def parse_args():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", default=os.path.expanduser("~/hyperliquid-data"))
    p.add_argument("--min-free-gb", type=float, default=5.0,
                   help="pause writing (and log it) when free disk drops below this")
    p.add_argument("--coins", default=",".join(COINS), help="comma-separated coins; the first also gets the book")
    return p.parse_args()


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit("hyperliquid_recorder.py needs Python 3.11 or newer")
    args = parse_args()
    os.makedirs(args.root, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        import uvloop
    except ImportError:
        uvloop = None
    rec = Recorder(args.root, args.min_free_gb, [c for c in args.coins.split(",") if c])
    (uvloop.run if uvloop is not None else asyncio.run)(rec.main())
