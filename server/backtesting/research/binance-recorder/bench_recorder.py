"""CPU benchmark of recorder.py: the real recorder fed by a local websocket server at the box's message rates.

    python bench_recorder.py [--recorder recorder.py] [--seconds 60] [--tls] [--rate 1.0] [--uvloop]

The server sends the combined-stream frames Binance sends (compact JSON, the same envelope and key order) at the
rates and sizes of a busy hour (Oct 15 2026, 14h UTC): about 558 trades and 58 depth diffs a second over spot and
perp BTC/ETH/SOL. Depth sizes follow that hour's median and mean per stream. Sequence ids are consecutive, so no
gap events are written. REST snapshots return a canned body. Output goes to a temporary folder.

Prints one JSON line: the recorder process CPU (% of one core), messages written, and output bytes.
"""

import argparse
import asyncio
import importlib.util
import json
import math
import os
import random
import resource
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# Messages a second per stream and depth size (median, mean bytes of "d") in the busy hour.
TRADES = {("spot", "BTCUSDT"): 102, ("spot", "ETHUSDT"): 116, ("spot", "SOLUSDT"): 23,
          ("perp", "BTCUSDT"): 123, ("perp", "ETHUSDT"): 136, ("perp", "SOLUSDT"): 58}
DEPTH = {("spot", "BTCUSDT"): (1409, 2470), ("spot", "ETHUSDT"): (1373, 2023), ("spot", "SOLUSDT"): (411, 536),
         ("perp", "BTCUSDT"): (3942, 6389), ("perp", "ETHUSDT"): (3355, 5211), ("perp", "SOLUSDT"): (1177, 1397)}


class Feed:
    """The frames of one market, in Binance's format, with consecutive ids."""

    def __init__(self, market, seed):
        self.market = market
        self.rng = random.Random(seed)
        self.trade_id = {sym: 8_000_000_000 + 1000 * i for i, (m, sym) in enumerate(TRADES) if m == market}
        self.update_id = {sym: 11_000_000_000_000 + 10**9 * i for i, (m, sym) in enumerate(DEPTH) if m == market}

    def trade(self, sym, now_ms):
        self.trade_id[sym] += 1
        price = f"{self.rng.uniform(2000, 90000):.2f}"
        if self.market == "spot":
            data = (f'{{"e":"trade","E":{now_ms},"s":"{sym}","t":{self.trade_id[sym]},"p":"{price}000000",'
                    f'"q":"{self.rng.random():.8f}","T":{now_ms},"m":{"true" if self.rng.random() < .5 else "false"},'
                    f'"M":true}}')
        else:
            data = (f'{{"e":"trade","E":{now_ms},"T":{now_ms},"s":"{sym}","t":{self.trade_id[sym]},"p":"{price}",'
                    f'"q":"{self.rng.random():.3f}","X":"MARKET","m":{"true" if self.rng.random() < .5 else "false"},'
                    f'"st":1}}')
        return f'{{"stream":"{sym.lower()}@trade","data":{data}}}'

    def depth(self, sym, now_ms):
        median, mean = DEPTH[(self.market, sym)]
        sigma = math.sqrt(2 * math.log(mean / median))           # lognormal with this median and mean
        size = max(200, int(median * math.exp(self.rng.gauss(0, sigma))))
        level = 30 if self.market == "spot" else 20
        n = max(1, size // level // 2)
        dec = 8 if self.market == "spot" else 3
        bids = ",".join(f'["{90000 - k * 0.01:.{2 if self.market == "perp" else 8}f}","{self.rng.random():.{dec}f}"]'
                        for k in range(n))
        asks = ",".join(f'["{90001 + k * 0.01:.{2 if self.market == "perp" else 8}f}","{self.rng.random():.{dec}f}"]'
                        for k in range(n))
        first = self.update_id[sym] + 1
        last = first + self.rng.randrange(1, 400)
        if self.market == "spot":
            head = f'"e":"depthUpdate","E":{now_ms},"s":"{sym}","U":{first},"u":{last}'
        else:
            head = (f'"e":"depthUpdate","E":{now_ms},"T":{now_ms - 1},"s":"{sym}","ps":"{sym}","U":{first},"u":{last},'
                    f'"pu":{self.update_id[sym]}')
        self.update_id[sym] = last
        return f'{{"stream":"{sym.lower()}@depth@100ms","data":{{{head},"b":[{bids}],"a":[{asks}]}}}}'


async def serve(port, tls_dir, rate):
    import ssl
    import websockets
    from websockets.extensions.permessage_deflate import ServerPerMessageDeflateFactory

    ctx = None
    if tls_dir:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(os.path.join(tls_dir, "cert.pem"), os.path.join(tls_dir, "key.pem"))

    async def handler(ws):
        market = "spot" if ws.request.path.startswith("/spot") else "perp"
        feed = Feed(market, seed=1 if market == "spot" else 2)
        # One schedule per stream: (next send time, interval, kind, symbol); 10 ms ticks send what is due.
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        due = [[t0 + random.random() / n, 1.0 / (n * rate), "trade", sym]
               for (m, sym), n in TRADES.items() if m == market]
        due += [[t0 + random.random() / 10, 0.1 / rate, "depth", sym] for (m, sym) in DEPTH if m == market]
        try:
            while True:
                now = loop.time()
                now_ms = int(time.time() * 1000)
                for d in due:
                    while d[0] <= now:
                        await ws.send(feed.trade(d[3], now_ms) if d[2] == "trade" else feed.depth(d[3], now_ms))
                        d[0] += d[1]
                await asyncio.sleep(0.01)
        except websockets.ConnectionClosed:
            pass

    # Compression as Binance answers it (Oct 16 2026): "permessage-deflate; server_no_context_takeover;
    # client_max_window_bits=15", so the client inflates every message with a fresh decompressor.
    deflate = ServerPerMessageDeflateFactory(server_no_context_takeover=True)
    async with websockets.serve(handler, "127.0.0.1", port, ssl=ctx, max_size=2**24, compression=None,
                                extensions=[deflate]):
        await asyncio.Future()


def load_recorder(path):
    spec = importlib.util.spec_from_file_location("recorder_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def run_recorder(mod, port, tls, seconds, warmup, root, depth=False):
    import ssl

    scheme = "wss" if tls else "ws"
    for market in mod.MARKETS:
        mod.MARKETS[market]["ws"] = f"{scheme}://127.0.0.1:{port}/{market}/stream?streams="
    mod.fetch = lambda url: b'{"lastUpdateId":1,"bids":[["1.0","1.0"]],"asks":[["2.0","1.0"]]}'
    if tls:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        if hasattr(mod, "SSL_CONTEXT"):
            mod.SSL_CONTEXT = ctx
        else:                                 # a recorder on the websockets library
            real_connect = mod.websockets.connect
            mod.websockets.connect = lambda url, **kw: real_connect(url, ssl=ctx, **kw)
    mod.HEARTBEAT_SECONDS = 10**10            # no heartbeat: it would reset the message counts mid-run
    # The local server sends every stream it knows, whatever the recorder asks for; --depth only turns on the
    # recorder's REST snapshot loop (a recorder without the switch always has it).
    rec = mod.Recorder(root, 0.0, depth=True) if depth else mod.Recorder(root, 0.0)
    task = asyncio.ensure_future(rec.main())
    await asyncio.sleep(warmup)
    n0 = sum(rec.counts.values())
    r0 = resource.getrusage(resource.RUSAGE_SELF)
    t0 = time.perf_counter()
    await asyncio.sleep(seconds)
    r1 = resource.getrusage(resource.RUSAGE_SELF)
    wall = time.perf_counter() - t0
    n1 = sum(rec.counts.values())
    rec.stop.set()
    await task
    cpu = (r1.ru_utime - r0.ru_utime) + (r1.ru_stime - r0.ru_stime)
    return {"cpu_pct": round(100 * cpu / wall, 2), "user_pct": round(100 * (r1.ru_utime - r0.ru_utime) / wall, 2),
            "messages": n1 - n0, "msg_per_s": round((n1 - n0) / wall, 1),
            "us_per_msg": round(1e6 * cpu / max(n1 - n0, 1), 2)}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--recorder", default=os.path.join(HERE, "recorder.py"))
    p.add_argument("--seconds", type=float, default=60.0)
    p.add_argument("--warmup", type=float, default=5.0)
    p.add_argument("--rate", type=float, default=1.0, help="multiplier on every message rate")
    p.add_argument("--tls", action="store_true", help="wss with a self-signed certificate, as the real feed")
    p.add_argument("--uvloop", action="store_true", help="run the recorder on uvloop")
    p.add_argument("--depth", action="store_true", help="run the recorder with its depth switch on")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--serve", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument("--tls-dir", default=None, help=argparse.SUPPRESS)
    args = p.parse_args()

    if args.serve is not None:
        asyncio.run(serve(args.serve, args.tls_dir, args.rate))
        return

    work = tempfile.mkdtemp(prefix="bench_recorder_")
    tls_dir = None
    if args.tls:
        tls_dir = os.path.join(work, "tls")
        os.makedirs(tls_dir)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-keyout", os.path.join(tls_dir, "key.pem"),
                        "-out", os.path.join(tls_dir, "cert.pem")], check=True, capture_output=True)
    port = args.port or random.randrange(20000, 40000)
    cmd = [sys.executable, os.path.abspath(__file__), "--serve", str(port), "--rate", str(args.rate)]
    if tls_dir:
        cmd += ["--tls-dir", tls_dir]
    server = subprocess.Popen(cmd)
    try:
        time.sleep(1.5)
        mod = load_recorder(os.path.abspath(args.recorder))
        mod.log.disabled = True
        root = os.path.join(work, "data")
        os.makedirs(root)
        run = asyncio.run
        if args.uvloop:
            import uvloop
            run = uvloop.run
        result = run(run_recorder(mod, port, args.tls, args.seconds, args.warmup, root, args.depth))
        result["output_bytes"] = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(root) for f in fs)
        result["recorder"] = os.path.basename(args.recorder) + (" uvloop" if args.uvloop else "")
        print(json.dumps(result))
    finally:
        server.terminate()
        server.wait()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
