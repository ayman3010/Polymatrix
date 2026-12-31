"""Always-on recorder of the Polymarket CLOB market channel for the crypto up/down markets.

Records every raw frame of wss://ws-subscriptions-clob.polymarket.com/ws/market (the `book` snapshot on subscribe,
`price_change`, `last_trade_price`, `tick_size_change`, `best_bid_ask` ...) for the current, the previous and the next
few markets of each coin and timeframe, with a local receive time on every frame. The exchange's own ms timestamp
stays inside the frame. One socket per coin and timeframe (the channel drops a socket that reads too slowly: "1013
slow consumer"), and the receive loops only queue the frames; one writer thread does the gzip. Output is gzip JSON
lines rotated hourly, as the Binance recorder writes them:

    <root>/<YYYY-MM-DD>/clob_<coin>_<tf>m_<YYYYMMDDTHH>_<run>.jsonl.gz   {"r": <receive µs>, "d": <frame text>}
    <root>/<YYYY-MM-DD>/meta_events_<YYYYMMDDTHH>_<run>.jsonl.gz          start/stop, connects, gaps, subscriptions,
                                                                            markets (slug, condition id, token ids),
                                                                            heartbeats with frame counts per socket

The `market` meta lines map every token id to its market, so a frame's `asset_id` can be joined to a slug later. A
`gap` line marks every reconnect with the receive time of the last frame before it and of the first frame after
it: trades in between are lost, and the book is whole again from the `book` snapshot of the new subscription.
Files still being written end in ".part", are readable up to their last flush (sync flush every 5 s), and can end
in a partial line while open.

    python recorder.py --root ~/polymarket-data --coins btc,eth,sol,xrp --timeframes 5,15,60,240 --ahead 2 \
        --series doge:5,bnb:5,hype:5,doge:15,bnb:15,hype:15

`--coins` x `--timeframes` gives one group per pair; `--series` adds single coin:timeframe groups (the thin coins
DOGE, BNB and HYPE at 5m and 15m, without their 1h and 4h markets).

Timeframe 240 is the 4h markets (slug `<coin>-updown-4h-<start>`, files `clob_<coin>_240m_...`). They start at midnight
New York time and every 4 hours after it (00:00 UTC in summer time, 01:00 UTC in winter time), as the bots'
`OrderStrategy.next_timestamp_mark` finds them.

Timeframe 60 is the 1h markets: slug `<coin>-updown-1h-<start>` from 2026-11-18 near 01:00 UTC (before that, name
slugs in New York time such as `bitcoin-up-or-down-november-13-2026-10am-et`); files `clob_<coin>_60m_...`.

Needs the `websockets` package (the deploy script installs it in the recorder's venv).
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import os
import queue
import shutil
import signal
import threading
import time
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import websockets

WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
GAMMA = "https://gamma-api.polymarket.com/markets?"
FLUSH_SECONDS = 5
HEARTBEAT_SECONDS = 60
MARKETS_SECONDS = 20          # how often the market list is refreshed
TEXT_PING_SECONDS = 10        # the channel closes a connection that sends no text "PING"
STALL_SECONDS = 30
KEEP_AFTER_END_SECONDS = 180  # keep a market subscribed this long after its end (resolution frames)
MAX_MESSAGE_BYTES = 2**24

log = logging.getLogger("polymarket-recorder")
NEW_YORK = ZoneInfo("America/New_York")


def four_hour_starts(now: int, before: int, ahead: int) -> list:
    """Starts (s) of the 4h windows: `before` windows before the current one, the current one and `ahead` after."""
    day = datetime.fromtimestamp(now, timezone.utc).astimezone(NEW_YORK).date()
    starts = sorted(int(datetime(d.year, d.month, d.day, h, tzinfo=NEW_YORK).timestamp())
                    for d in (day - timedelta(days=1), day, day + timedelta(days=1)) for h in range(0, 24, 4))
    current = max(i for i, start in enumerate(starts) if start <= now)
    return starts[max(0, current - before):current + ahead + 1]


HOURLY_SLUG_COINS = {"btc": "bitcoin", "eth": "ethereum", "sol": "solana", "xrp": "xrp",
                     "bnb": "bnb", "doge": "dogecoin", "hype": "hyperliquid"}
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")


def hourly_slug(coin: str, start: int) -> str:
    """The slug of the 1h market that starts at `start` (s). Polymarket changed the 1h slugs on 2026-11-18 near
    01:00 UTC from the New York name form to `<coin>-updown-1h-<start>` (the name form is in `name_hourly_slug`)."""
    return f"{coin}-updown-1h-{start}"


def name_hourly_slug(coin: str, start: int) -> str:
    """The old name slug of a 1h market (until 2026-11-18): the New York hour, 12am to 11pm."""
    et = datetime.fromtimestamp(start, timezone.utc).astimezone(NEW_YORK)
    hour = f"{et.hour % 12 or 12}{'am' if et.hour < 12 else 'pm'}"
    return f"{HOURLY_SLUG_COINS[coin]}-up-or-down-{MONTHS[et.month - 1]}-{et.day}-{et.year}-{hour}-et"


def now_us() -> int:
    return time.time_ns() // 1000


class Writer:
    """Hourly gzip files, one per key (the Binance recorder's layout)."""

    def __init__(self, root: str, run_id: str, min_free_gb: float):
        self.root, self.run_id, self.min_free = root, run_id, min_free_gb * 1e9
        self.files: dict = {}
        self.paused = False
        self._hour = (0, 0, "")

    def _open(self, key, hour):
        day = f"{hour[:4]}-{hour[4:6]}-{hour[6:8]}"
        os.makedirs(os.path.join(self.root, day), exist_ok=True)
        path = os.path.join(self.root, day, f"{key}_{hour}_{self.run_id}.jsonl.gz.part")
        return path, gzip.open(path, "ab", compresslevel=6)

    def _close(self, key):
        _, path, fh = self.files.pop(key)
        fh.close()
        os.rename(path, path[: -len(".part")])

    def write(self, key: str, recv_us: int, payload: bytes, force: bool = False) -> None:
        if self.paused and not force:
            return
        seconds = recv_us / 1e6
        start, end, hour = self._hour
        if not start <= seconds < end:
            start = int(seconds // 3600) * 3600
            hour = time.strftime("%Y%m%dT%H", time.gmtime(seconds))
            self._hour = (start, start + 3600, hour)
        cur = self.files.get(key)
        if cur and cur[0] != hour:
            self._close(key)
            cur = None
        if cur is None:
            path, fh = self._open(key, hour)
            cur = self.files[key] = (hour, path, fh)
        cur[2].write(b'{"r":%d,"d":%s}\n' % (recv_us, payload))

    def flush(self):
        for _, _, fh in self.files.values():
            fh.flush(zlib.Z_SYNC_FLUSH)

    def rotate_idle(self):
        hour = time.strftime("%Y%m%dT%H", time.gmtime())
        for key in [k for k, v in self.files.items() if v[0] != hour]:
            self._close(key)

    def close_all(self):
        for key in list(self.files):
            self._close(key)

    def free_bytes(self):
        return shutil.disk_usage(self.root).free


def finalize_leftovers(root: str) -> int:
    n = 0
    for dirpath, _, names in os.walk(root):
        for name in names:
            if name.endswith(".jsonl.gz.part"):
                p = os.path.join(dirpath, name)
                os.rename(p, p[: -len(".part")])
                n += 1
    return n


def fetch_market(slug: str) -> dict | None:
    """The Gamma record of a market by slug: condition id, token ids, end time; None when it is not listed yet."""
    url = GAMMA + urllib.parse.urlencode({"slug": slug})
    request = urllib.request.Request(url, headers={"User-Agent": "polymarket-profiler-recorder/1.0"})
    with urllib.request.urlopen(request, timeout=10) as response:
        rows = json.loads(response.read())
    if not rows:
        return None
    row = rows[0]
    tokens = row.get("clobTokenIds")
    tokens = json.loads(tokens) if isinstance(tokens, str) else list(tokens or [])
    if not tokens:
        return None
    return {"slug": slug, "condition_id": row.get("conditionId"), "tokens": [str(t) for t in tokens],
            "outcomes": row.get("outcomes"), "end": row.get("endDate")}


class Group:
    """One socket: the markets of one coin and timeframe."""

    def __init__(self, coin: str, tf: int):
        self.coin, self.tf, self.key = coin, tf, f"clob_{coin}_{tf}m"
        self.tokens: dict = {}           # token id -> slug
        self.ws = None
        self.last_frame_us = 0
        self.frames = self.bytes = 0


class Recorder:
    def __init__(self, args):
        self.args = args
        self.run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        self.writer = Writer(args.root, self.run_id, args.min_free_gb)
        pairs = [(c, tf) for c in args.coins for tf in args.timeframes] + list(args.series)
        self.groups = {pair: Group(*pair) for pair in dict.fromkeys(pairs)}
        self.markets: dict = {}          # slug -> {"start": s, "step": s, "tokens": [...], "group": (coin, tf), ...}
        self.missing: dict = {}          # slug -> next Gamma try (s)
        self.lines: "queue.Queue[tuple]" = queue.Queue()      # (key, recv_us, bytes) for the writer thread
        self.stopping = asyncio.Event()
        self.writer_stop = threading.Event()

    # ---- meta -----------------------------------------------------------------------------------------------------
    def event(self, kind: str, **fields) -> None:
        line = json.dumps({"event": kind, **fields}, separators=(",", ":")).encode()
        self.lines.put(("meta_events", now_us(), line, True))
        log.info("%s %s", kind, fields if fields else "")

    # ---- writer thread ----------------------------------------------------------------------------------------------
    def writer_loop(self) -> None:
        """Drain the queue into the hourly files; flush and rotate every FLUSH_SECONDS. Off the event loop, so a
        slow disk or the gzip never slows the sockets (the channel drops a slow reader)."""
        last_flush = time.time()
        while not (self.writer_stop.is_set() and self.lines.empty()):
            try:
                key, recv_us, payload, force = self.lines.get(timeout=1.0)
            except queue.Empty:
                pass
            else:
                try:
                    self.writer.write(key, recv_us, payload, force=force)
                except Exception as exc:
                    log.error("write failed: %s", exc)
            if time.time() - last_flush >= FLUSH_SECONDS:
                last_flush = time.time()
                self.writer.rotate_idle()
                self.writer.flush()
        self.writer.close_all()

    # ---- markets --------------------------------------------------------------------------------------------------
    def wanted_slugs(self) -> dict:
        now = int(time.time())
        wanted = {}
        for (coin, tf) in self.groups:
            step = tf * 60
            if tf == 240:
                for start in four_hour_starts(now, 1, self.args.ahead):
                    wanted[f"{coin}-updown-4h-{start}"] = (start, step, (coin, tf))
                continue
            current = now // step * step
            for k in range(-1, self.args.ahead + 1):
                start = current + k * step
                slug = hourly_slug(coin, start) if tf == 60 else f"{coin}-updown-{tf}m-{start}"
                wanted[slug] = (start, step, (coin, tf))
        return wanted

    async def refresh_markets(self) -> None:
        wanted = self.wanted_slugs()
        now = time.time()
        new_tokens: dict = {}            # group -> [tokens]
        for slug, (start, step, group) in wanted.items():
            if slug in self.markets or self.missing.get(slug, 0) > now:
                continue
            try:
                market = await asyncio.get_running_loop().run_in_executor(None, fetch_market, slug)
            except Exception as exc:
                self.event("gamma_error", slug=slug, error=str(exc)[:200])
                self.missing[slug] = now + 30
                continue
            if market is None:                       # not created yet: try again soon
                self.missing[slug] = now + 10
                continue
            self.markets[slug] = {**market, "start": start, "step": step, "group": list(group)}
            for token in market["tokens"]:
                self.groups[group].tokens[token] = slug
            new_tokens.setdefault(group, []).extend(market["tokens"])
            self.event("market", **self.markets[slug])
        gone_tokens: dict = {}
        for slug in [s for s, m in self.markets.items()
                     if m["start"] + m["step"] + KEEP_AFTER_END_SECONDS < now and s not in wanted]:
            market = self.markets.pop(slug)
            group = tuple(market["group"])
            for token in market["tokens"]:
                self.groups[group].tokens.pop(token, None)
                gone_tokens.setdefault(group, []).append(token)
        for group, tokens in new_tokens.items():
            await self.send(self.groups[group], {"assets_ids": tokens, "operation": "subscribe",
                                                 "custom_feature_enabled": True})
            self.event("subscribe", group=self.groups[group].key, tokens=len(tokens),
                       markets=sorted({self.groups[group].tokens.get(t) for t in tokens}))
        for group, tokens in gone_tokens.items():
            await self.send(self.groups[group], {"assets_ids": tokens, "operation": "unsubscribe"})
            self.event("unsubscribe", group=self.groups[group].key, tokens=len(tokens))

    @staticmethod
    async def send(group: Group, message: dict) -> None:
        if group.ws is not None:
            try:
                await group.ws.send(json.dumps(message))
            except Exception as exc:
                log.warning("%s send failed: %s", group.key, exc)

    # ---- websockets -----------------------------------------------------------------------------------------------
    async def connection(self, group: Group) -> None:
        backoff = 1.0
        while not self.stopping.is_set():
            last_before = group.last_frame_us
            try:
                async with websockets.connect(WS_URL, ping_interval=20, ping_timeout=10, max_size=MAX_MESSAGE_BYTES,
                                              open_timeout=15, max_queue=None) as ws:
                    group.ws = ws
                    self.event("connect", group=group.key)
                    backoff = 1.0
                    if group.tokens:
                        await self.send(group, {"assets_ids": list(group.tokens), "operation": "subscribe",
                                                "custom_feature_enabled": True})
                    first = True
                    pinger = asyncio.create_task(self.text_pings(group, ws))
                    try:
                        async for raw in ws:
                            recv = now_us()
                            data = raw if isinstance(raw, bytes) else raw.encode()
                            if data == b"PONG":
                                continue
                            if first:
                                first = False
                                if last_before:
                                    self.event("gap", group=group.key, last_frame_us=last_before, first_frame_us=recv,
                                               gap_ms=round((recv - last_before) / 1000, 1))
                            group.frames += 1
                            group.bytes += len(data)
                            group.last_frame_us = recv
                            self.lines.put((group.key, recv, data, False))      # the writer thread does the rest
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.event("disconnect", group=group.key, error=f"{type(exc).__name__}: {str(exc)[:200]}")
            else:
                self.event("disconnect", group=group.key, error="closed")
            group.ws = None
            if self.stopping.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def text_pings(self, group: Group, ws) -> None:
        while True:
            await asyncio.sleep(TEXT_PING_SECONDS)
            try:
                await ws.send("PING")
            except Exception:
                return
            silent = (now_us() - group.last_frame_us) / 1e6
            if group.tokens and group.last_frame_us and silent > STALL_SECONDS:
                self.event("stall", group=group.key, silent_s=round(silent, 1))
                await ws.close()
                return

    # ---- housekeeping ---------------------------------------------------------------------------------------------
    async def housekeeping(self) -> None:
        last_heartbeat = last_markets = 0.0
        while not self.stopping.is_set():
            now = time.time()
            if now - last_markets >= MARKETS_SECONDS:
                last_markets = now
                try:
                    await self.refresh_markets()
                except Exception as exc:
                    self.event("markets_error", error=str(exc)[:200])
            free = self.writer.free_bytes()
            if not self.writer.paused and free < self.writer.min_free:
                self.writer.paused = True
                self.event("disk_pause", free_gb=round(free / 1e9, 2))
            elif self.writer.paused and free > self.writer.min_free * 1.5:
                self.writer.paused = False
                self.event("disk_resume", free_gb=round(free / 1e9, 2))
            if now - last_heartbeat >= HEARTBEAT_SECONDS:
                last_heartbeat = now
                counts = {}
                for g in self.groups.values():
                    counts[g.key] = {"frames": g.frames, "bytes": g.bytes, "tokens": len(g.tokens),
                                     "connected": g.ws is not None}
                    g.frames = g.bytes = 0
                self.event("heartbeat", markets=len(self.markets), queued=self.lines.qsize(), groups=counts)
            try:
                await asyncio.wait_for(self.stopping.wait(), FLUSH_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def main(self) -> None:
        os.makedirs(self.args.root, exist_ok=True)
        leftovers = finalize_leftovers(self.args.root)
        writer = threading.Thread(target=self.writer_loop, name="writer", daemon=True)
        writer.start()
        self.event("start", run=self.run_id, coins=self.args.coins, timeframes=self.args.timeframes,
                   series=[f"{c}:{tf}" for c, tf in self.args.series],
                   groups=[g.key for g in self.groups.values()], leftovers_finalized=leftovers)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.stopping.set)
        tasks = [asyncio.create_task(self.connection(g)) for g in self.groups.values()]
        tasks.append(asyncio.create_task(self.housekeeping()))
        await self.stopping.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.event("stop")
        self.writer_stop.set()
        writer.join(timeout=20)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", default=os.path.expanduser("~/polymarket-data"))
    p.add_argument("--min-free-gb", type=float, default=3.0)
    p.add_argument("--coins", default="btc", help="comma list: btc,eth,sol,xrp")
    p.add_argument("--timeframes", default="5", help="comma list of minutes: 5,15,60,240")
    p.add_argument("--ahead", type=int, default=2, help="markets after the current one to subscribe")
    p.add_argument("--series", default="", help="extra coin:minutes groups, comma list: doge:5,hype:15")
    args = p.parse_args(argv)
    args.coins = [c.strip().lower() for c in args.coins.split(",") if c.strip()]
    args.timeframes = [int(t) for t in args.timeframes.split(",") if t.strip()]
    args.series = parse_series(args.series)
    return args


def parse_series(text: str) -> list:
    """'doge:5,hype:15' -> [("doge", 5), ("hype", 15)]."""
    out = []
    for item in (text or "").split(","):
        if not item.strip():
            continue
        coin, _, tf = item.strip().lower().partition(":")
        if not coin or not tf.isdigit():
            raise SystemExit(f"--series: {item!r} is not coin:minutes")
        if int(tf) == 60 and coin not in HOURLY_SLUG_COINS:
            raise SystemExit(f"--series: no 1h slug for {coin}")
        out.append((coin, int(tf)))
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(Recorder(parse_args()).main())
