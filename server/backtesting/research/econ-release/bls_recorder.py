"""Read-only recorder of the BLS release timing and of the CLOB books of the release markets. No orders, no keys.

    python bls_recorder.py --root ~/bls-recorder --claims ~/bls-claims           # the service (all releases)
    python bls_recorder.py --root /tmp/r --only cpi-2026-11 --now-offset-s 90 \\
        --path archive=file:///<fixture> --path nr0=file:///<fixture>             # a test run on local files

Mechanism note and rules: docs/research/strategy-lab/mechanism_econ_release_v2.md (commit 1ed9b2ae). This recorder
measures the premise of section 3: the second at which each BLS address gives the new release, and the stale
quotes in the book at that second. It has no decision logic beyond the parsers of `bls.py`.

For each release of bls_releases.json, in time order (a release more than 30 s in the past is skipped):
1. T - 300 s: if the release has events, read them from Gamma; CLOB market WebSocket for all YES and NO tokens
   (a PING each second): every frame from T - 60 s to T + 120 s, full book snapshots at T - 60, T, T + 60, T + 120 s.
2. BLS addresses (`paths` + `recorder_paths`): one request per address each 10 s from T - 60 s (the state before).
   The first two `paths` (the archive address and one current page) are primary: once per second each from T - 5 s
   to T + 30 s, 0.5 s apart (2 requests per second to www.bls.gov, the host limit). The other addresses (rss, nr0)
   send nothing from T - 5 s to T + 10 s, then one request each 4 s to T + 30 s. After T + 30 s each address once
   per 5 s until T + 120 s. An address stops when it gave the new release (and the number, for a release with a
   parser). HTTP 403 or 429 stops all requests to the host. Every answer is one `poll` line (send, first byte and
   answer µs, status, size, hash, cache headers, `month_ok`, parsed values); the first answer of the new release and
   the last answer before it are saved in bodies/. If a probe holds the release (a claim file of a running process),
   no request goes to www.bls.gov: the probe log has the same lines.
3. api.bls.gov (the release series): one POST per second from T - 2 s to T + 17 s without a key (at most 20 queries
   per day; the limit is 25), or to T + 60 s with BLS_API_KEY. Logged: the newest period and value of each series.
4. A `summary` line per release: per address the seconds from T to the first new answer and to the number, and the
   bounds of the change: `last_old_send` (send of the last old answer) and `first_new_send`, `first_new_ttfb`,
   `first_new_recv` (the first new answer). The page changed between the two send times.
Releases with the same second run at the same time (one task per release).

BLS access rules (`bls.py`): the User-Agent carries BLS_CONTACT (no contact: no BLS request); rate floors 1 s per
address and 0.5 s per host; official host names only.

Output: <root>/<YYYY-MM-DD>/bls_<release>_<run>.jsonl.gz and <root>/<YYYY-MM-DD>/bodies/*.htm.gz
    {"k": "start" | "event" | "clob_connect" | "f" | "snap" | "poll" | "api" | "claimed" | "summary" | ..., "r": µs, ...}
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gzip
import json
import logging
import os
import re
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bls  # noqa: E402

CLOB_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
GAMMA = "https://gamma-api.polymarket.com/events"
API = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
ARM_S, BEFORE_S, HOT_FROM_S, HOT_TO_S, END_S = 300, 60, 5, 30, 120
SECONDARY_FROM_S, SECONDARY_GAP_S, PRIMARY_GAP_S = 10, 4.0, 1.0
API_FREE_PER_DAY, API_KEY_PER_DAY = 20, 450
ET = ZoneInfo("America/New_York")
log = logging.getLogger("bls-recorder")


def now_us() -> int:
    return time.time_ns() // 1000


def get_json(url: str, params: dict):
    import urllib.parse
    import urllib.request
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": "polymarket-profiler-bls-recorder/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def rss_month_ok(body: str, month: str, year: int) -> bool:
    """The newest item of a BLS RSS feed names the target month."""
    m = re.search(r"<item>.*?<title>(.*?)</title>", body, re.S | re.I)
    return bool(m and re.search(rf"{month}\s+{year}", m.group(1), re.I))


def api_latest(raw: bytes) -> dict:
    """{series: [year, period, value]} of the newest observation of each series in a BLS API v2 answer."""
    d = json.loads(raw)
    out = {}
    for s in ((d.get("Results") or {}).get("series") or []):
        data = s.get("data") or []
        if data:
            out[s.get("seriesID")] = [data[0].get("year"), data[0].get("period"), data[0].get("value")]
    return dict(status=d.get("status"), latest=out, message=(d.get("message") or [])[:2])


def next_poll(now: float, t_next: float, t_rel: float, primary: bool, slot: int) -> float:
    """The next send time of one address (module docstring, step 2). slot = the address's 0.5 s offset."""
    off = slot * bls.MIN_HOST_GAP_S
    hot0, sec0 = t_rel - HOT_FROM_S + off, t_rel + SECONDARY_FROM_S + off
    if now < t_rel - HOT_FROM_S:                        # before: each 10 s
        t = max(t_next + 10.0, now)
        if primary:
            return hot0 if t > t_rel - HOT_FROM_S else t
        return sec0 if t >= t_rel - HOT_FROM_S else t
    if now < t_rel + HOT_TO_S:
        if primary:
            return max(t_next + PRIMARY_GAP_S, now)
        return sec0 if now < t_rel + SECONDARY_FROM_S else max(t_next + SECONDARY_GAP_S, now)
    return max(t_next + 5.0, now)


class Writer:
    def __init__(self, root: str, key: str, run: str, t_rel: float):
        day = dt.datetime.fromtimestamp(t_rel, dt.timezone.utc).strftime("%Y-%m-%d")
        self.dir = Path(root) / day
        (self.dir / "bodies").mkdir(parents=True, exist_ok=True)
        self.fh = gzip.open(self.dir / f"bls_{key}_{run}.jsonl.gz", "ab", compresslevel=6)

    def write(self, **rec) -> None:
        rec.setdefault("r", now_us())
        self.fh.write(json.dumps(rec, separators=(",", ":"), default=str).encode() + b"\n")

    def body(self, name: str, raw: bytes) -> str:
        p = self.dir / "bodies" / name
        with gzip.open(p, "wb") as fh:
            fh.write(raw)
        return str(p)

    def close(self) -> None:
        self.fh.close()


class ReleaseRun:
    """One release: the BLS addresses, the API and the books, from T - 300 s to T + 125 s."""

    def __init__(self, rec: "Recorder", key: str, rel: dict, t_rel: float):
        self.rec, self.args, self.key, self.rel, self.t_rel = rec, rec.args, key, rel, t_rel
        self.month, self.year = self.args.month or rel["month"], int(rel["year"])
        self.parser = bls.PARSERS.get(rel.get("parser") or "")
        self.addresses = {**rel.get("paths", {}), **rel.get("recorder_paths", {})}
        for item in self.args.path or []:
            name, _, url = item.partition("=")
            self.addresses[name] = url
        self.w = Writer(self.args.root, key, rec.run, t_rel)
        self.books: dict = {}
        self.tokens: list = []
        self.last_pong = self.last_frame = 0.0
        self.state: dict = {}                      # address -> dict(prev, first_new, first_number, done)
        self.stop = asyncio.Event()

    # -- CLOB ---------------------------------------------------------------------------------------------------------
    def apply(self, msg: dict) -> None:
        kind = msg.get("event_type")
        if kind == "book":
            self.books[msg.get("asset_id")] = dict(b={x["price"]: x["size"] for x in msg.get("bids") or []},
                                                   a={x["price"]: x["size"] for x in msg.get("asks") or []})
        elif kind == "price_change":
            for c in msg.get("price_changes") or []:
                b = self.books.get(c.get("asset_id"))
                if b is None:
                    continue
                side = b["b"] if c.get("side") == "BUY" else b["a"]
                if float(c.get("size") or 0) == 0:
                    side.pop(c.get("price"), None)
                else:
                    side[c.get("price")] = c.get("size")

    def book_copy(self, token: str):
        b = self.books.get(token)
        if not b:
            return None
        return dict(bids=sorted(([float(p), float(s)] for p, s in b["b"].items()), reverse=True),
                    asks=sorted([float(p), float(s)] for p, s in b["a"].items()))

    async def clob(self) -> None:
        import websockets
        backoff = 1
        while not self.stop.is_set():
            try:
                async with websockets.connect(CLOB_WS, ping_interval=5, ping_timeout=5, max_size=2**24,
                                              open_timeout=10) as ws:
                    await ws.send(json.dumps({"assets_ids": self.tokens, "type": "market"}))
                    self.w.write(k="clob_connect", tokens=len(self.tokens))
                    backoff = 1
                    pinger = asyncio.create_task(self._pings(ws))
                    try:
                        async for raw in ws:
                            recv = now_us()
                            if raw in ("PONG", b"PONG"):
                                self.last_pong = recv / 1e6
                                continue
                            self.last_frame = recv / 1e6
                            try:
                                frame = json.loads(raw)
                            except ValueError:
                                continue
                            for msg in frame if isinstance(frame, list) else [frame]:
                                if isinstance(msg, dict):
                                    self.apply(msg)
                                    if self.t_rel - BEFORE_S <= recv / 1e6 <= self.t_rel + END_S:
                                        self.w.write(k="f", r=recv, m=msg)
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.w.write(k="clob_disconnect", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 15)

    @staticmethod
    async def _pings(ws) -> None:
        while True:
            try:
                await ws.send("PING")
            except Exception:
                return
            await asyncio.sleep(1.0)

    async def snaps(self) -> None:
        for at in (-BEFORE_S, 0, 60, END_S):
            await self.rec.sleep_until(self.t_rel + at, self.stop)
            if self.stop.is_set():
                return
            live = time.time() - max(self.last_pong, self.last_frame) <= 3.0
            self.w.write(k="snap", at=at, live=live, books={t: self.book_copy(t) for t in self.tokens})

    # -- BLS pages ----------------------------------------------------------------------------------------------------
    def claimed(self) -> dict | None:
        p = Path(self.args.claims) / f"{self.key}.json" if self.args.claims else None
        return None if p is None else bls.read_claim(p)

    def fetch(self, name: str, page: bls.Page) -> tuple:
        res = page.get()
        out = dict(month_ok=None, values=None, error=None)
        if res["status"] == 200 and res["body"]:
            body = bls.decode_body(res["body"])
            if name == "rss" or res["body"][:200].lstrip().startswith(b"<?xml"):
                out["month_ok"] = rss_month_ok(body, self.month, self.year)
            else:
                text = bls.page_text(body)
                out["month_ok"] = (bls.title_ok(text, self.rel["title"], self.month, self.year)
                                   or bls.names_month(text, self.month, self.year))
                if out["month_ok"] and self.parser is not None:
                    try:
                        out["values"] = {k: str(v) for k, v in self.parser(text, self.month, self.year)["values"].items()} or None
                    except ValueError as exc:
                        out["error"] = str(exc)
        return res, out

    async def address(self, name: str, url: str, i: int, primary: bool) -> None:
        loop = asyncio.get_running_loop()
        page = bls.Page(url, self.rec.ua, timeout=4.0)
        st = self.state.setdefault(name, dict(prev=None, first_new=None, first_number=None, polls=0, url=url,
                                              primary=primary, last_old_send=None, first_new_send=None,
                                              first_new_ttfb=None, first_new_recv=None))
        t_next = self.t_rel - BEFORE_S + i * bls.MIN_HOST_GAP_S
        try:
            while not self.stop.is_set() and time.time() < self.t_rel + END_S:
                await self.rec.sleep_until(t_next, self.stop)
                if self.stop.is_set() or time.time() >= self.t_rel + END_S:
                    break
                if bls.is_bls(page.host) and self.claimed():
                    self.w.write(k="claimed", path=name, by=self.claimed())
                    break
                res, out = await loop.run_in_executor(self.rec.pool, self.fetch, name, page)
                st["polls"] += 1
                h = bls.body_hash(res["body"]) if res["body"] else None
                prev = st["prev"]
                changed = prev is not None and (prev[0] != res["status"] or prev[1] != h)
                s_after = round(res["recv"] / 1e6 - self.t_rel, 3)
                self.w.write(k="poll", path=name, send=res["send"], ttfb=res.get("ttfb"), recv=res["recv"],
                             status=res["status"], size=len(res["body"]), hash=h, reused=res.get("reused"),
                             headers=res.get("headers"), changed=changed, month_ok=out["month_ok"],
                             values=out["values"], error=res.get("error") or out["error"], s_after=s_after)
                if res["status"] == "blocked":             # HTTP 403 or 429 at this host: stop
                    self.w.write(k="bls_refused", path=name, why=res.get("error"))
                    break
                rel_s = lambda us: None if us is None else round(us / 1e6 - self.t_rel, 3)   # noqa: E731
                if not out["month_ok"] and st["first_new"] is None and isinstance(res["status"], int):
                    st["last_old_send"] = rel_s(res["send"])
                if out["month_ok"] and st["first_new"] is None:
                    st["first_new"] = s_after
                    st["first_new_send"], st["first_new_ttfb"] = rel_s(res["send"]), rel_s(res.get("ttfb"))
                    st["first_new_recv"] = s_after
                    self.w.write(k="new", path=name, s_after=s_after, recv=res["recv"],
                                 file=self.w.body(f"{self.key}_{name}_{res['recv']}.htm.gz", res["body"]))
                    if prev is not None and prev[2]:
                        self.w.write(k="before_body", path=name,
                                     file=self.w.body(f"{self.key}_{name}_before.htm.gz", prev[2]))
                if out["values"] and st["first_number"] is None:
                    st["first_number"] = s_after
                    self.w.write(k="number", path=name, values=out["values"], s_after=s_after, recv=res["recv"])
                if not out["month_ok"]:
                    st["prev"] = (res["status"], h, res["body"] if res["status"] == 200 else b"")
                if st["first_new"] is not None and (self.parser is None or st["first_number"] is not None
                                                    or not (name in self.rel.get("paths", {}))):
                    break                                  # this address gave the new release: stop it
                t_next = next_poll(time.time(), t_next, self.t_rel, primary, i)
        finally:
            page.close()

    # -- api.bls.gov --------------------------------------------------------------------------------------------------
    def api_quota_ok(self) -> bool:
        path = Path(self.args.root) / "api_quota.json"
        day = dt.datetime.now(ET).strftime("%Y-%m-%d")
        try:
            q = json.loads(path.read_text())
        except (OSError, ValueError):
            q = {}
        limit = API_KEY_PER_DAY if self.rec.api_key else API_FREE_PER_DAY
        if q.get(day, 0) >= limit:
            return False
        q = {day: q.get(day, 0) + 1}
        path.write_text(json.dumps(q))
        return True

    async def api(self) -> None:
        series = self.rel.get("api_series") or []
        if not series or self.args.no_api:
            return
        loop = asyncio.get_running_loop()
        body = dict(seriesid=series, startyear=str(self.year), endyear=str(self.year))
        if self.rec.api_key:
            body["registrationkey"] = self.rec.api_key
        page = bls.Page(API, self.rec.ua, method="POST", body=json.dumps(body).encode(), content_type="application/json",
                        timeout=4.0)
        until = self.t_rel + (60 if self.rec.api_key else 17)
        t_next, want = self.t_rel - 2, f"M{bls.month_index(self.month):02d}"
        try:
            while not self.stop.is_set() and time.time() < until:
                await self.rec.sleep_until(t_next, self.stop)
                if not self.api_quota_ok():
                    self.w.write(k="api_skip", why="daily_quota")
                    return
                res = await loop.run_in_executor(self.rec.pool, page.get)
                if res["status"] == "blocked":
                    self.w.write(k="api_refused", why=res.get("error"))
                    return
                info = None
                if res["status"] == 200:
                    try:
                        info = api_latest(res["body"])
                    except ValueError as exc:
                        info = dict(error=str(exc)[:200])
                latest = (info or {}).get("latest") or {}
                ok = bool(latest) and all(v[0] == str(self.year) and v[1] == want for v in latest.values())
                self.w.write(k="api", send=res["send"], ttfb=res.get("ttfb"), recv=res["recv"], status=res["status"],
                             size=len(res["body"]), headers=res.get("headers"), info=info, month_ok=ok,
                             s_after=round(res["recv"] / 1e6 - self.t_rel, 3))
                if ok:
                    self.state["api"] = dict(first_new=round(res["recv"] / 1e6 - self.t_rel, 3))
                    return
                t_next = max(t_next + 1.0, time.time())
        finally:
            page.close()

    # -- main ---------------------------------------------------------------------------------------------------------
    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        self.w.write(k="start", release=self.key, t_release=self.t_rel, addresses=self.addresses,
                     ua_set=bool(self.rec.ua), api_key=bool(self.rec.api_key), parser=self.rel.get("parser"),
                     month=self.month, year=self.year, pid=os.getpid())
        for slug, metric in (self.rel.get("events") or {}).items():
            try:
                ev = await loop.run_in_executor(None, get_json, GAMMA, {"slug": slug})
                e = ev[0] if ev else None
            except Exception as exc:
                self.w.write(k="event_error", slug=slug, error=str(exc)[:200])
                continue
            if not e:
                self.w.write(k="event_error", slug=slug, error="not on Gamma")
                continue
            ms = []
            for m in e.get("markets") or []:
                try:
                    toks = json.loads(m.get("clobTokenIds") or "[]")
                except ValueError:
                    toks = []
                if len(toks) == 2:
                    ms.append(dict(q=m.get("question"), cid=m.get("conditionId"), yes=str(toks[0]), no=str(toks[1]),
                                   closed=m.get("closed"), min_size=m.get("orderMinSize"),
                                   tick=m.get("orderPriceMinTickSize"), fee=(m.get("feeSchedule") or {}).get("rate")))
                    self.tokens += [str(toks[0]), str(toks[1])]
            self.w.write(k="event", slug=slug, metric=metric, description=e.get("description"), markets=ms)
        tasks = []
        if self.tokens:
            tasks += [asyncio.create_task(self.clob()), asyncio.create_task(self.snaps())]
        if not self.rec.ua and any(bls.is_bls(urlsplit(u).hostname) for u in self.addresses.values()):
            self.w.write(k="no_bls", why="no_contact", note="set BLS_CONTACT: BLS blocks robots with no contact address")
            addresses = {n: u for n, u in self.addresses.items() if not bls.is_bls(urlsplit(u).hostname)}
        else:
            addresses = self.addresses
        primaries = [n for n in self.rel.get("paths", {}) if n in addresses][:2]
        tasks += [asyncio.create_task(self.address(name, url, i, name in primaries))
                  for i, (name, url) in enumerate(addresses.items())]
        if self.rec.ua:
            tasks.append(asyncio.create_task(self.api()))
        await self.rec.sleep_until(self.t_rel + END_S + 5, self.stop)
        self.stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.w.write(k="summary", release=self.key,
                     addresses={k: {x: v.get(x) for x in ("url", "primary", "polls", "last_old_send", "first_new_send",
                                                          "first_new_ttfb", "first_new_recv", "first_new", "first_number")}
                                if "url" in v else v for k, v in self.state.items()})
        self.w.close()


class Recorder:
    def __init__(self, args):
        self.args = args
        self.run = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        self.ua = bls.user_agent()
        self.api_key = os.getenv("BLS_API_KEY", "").strip() or None
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.stop = asyncio.Event()

    @staticmethod
    async def sleep_until(t: float, *events: asyncio.Event) -> None:
        while time.time() < t and not any(e.is_set() for e in events):
            await asyncio.sleep(min(1.0, max(0.005, t - time.time())))

    def schedule(self) -> list:
        with open(self.args.releases) as fh:
            rels = json.load(fh)
        out = []
        for key, rel in rels.items():
            if key.startswith("_") or (self.args.only and key not in self.args.only):
                continue
            t = dt.datetime.fromisoformat(rel["time"].replace("Z", "+00:00")).timestamp()
            if self.args.now_offset_s is not None:
                t = self.t0 + self.args.now_offset_s
            out.append((t, key, rel))
        return sorted(out, key=lambda x: x[0])

    async def run_one(self, key: str, rel: dict, t: float) -> None:
        log.info("release %s at %s", key, dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat())
        run = ReleaseRun(self, key, rel, t)
        try:
            await run.run()
        except Exception as exc:                            # one bad release must not stop the next ones
            log.exception("release %s failed", key)
            try:
                run.w.write(k="error", error=f"{type(exc).__name__}: {str(exc)[:300]}")
                run.w.close()
            except Exception:
                pass

    async def main(self) -> int:
        """Each release runs as its own task from T - ARM_S, so releases at the same second all record."""
        self.t0 = time.time()
        done: set = set()
        running: dict = {}
        log.info("start: BLS contact %s, API key %s", bool(self.ua), bool(self.api_key))
        while not self.stop.is_set():
            for key in [k for k, task in running.items() if task.done()]:
                done.add(key)
                del running[key]
            todo = [x for x in self.schedule() if x[1] not in done and x[1] not in running and x[0] > time.time() - 30]
            for t, key, rel in todo:
                if time.time() >= t - ARM_S:
                    running[key] = asyncio.create_task(self.run_one(key, rel, t))
            todo = [x for x in todo if x[1] not in running]
            if not todo and not running and (self.args.only or self.args.now_offset_s is not None):
                return 0
            wake = min([t - ARM_S for t, _, _ in todo] + [time.time() + (1 if running else 600)])
            await self.sleep_until(max(wake, time.time() + 0.2), self.stop)    # read the schedule again
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--releases", default=str(HERE / "bls_releases.json"))
    ap.add_argument("--claims", default=os.path.expanduser("~/bls-claims"), help="claim folder of bls_probe.py")
    ap.add_argument("--only", action="append", help="record only this release key (repeatable)")
    ap.add_argument("--now-offset-s", type=float, default=None, help="test: the release second of --only is N s from now")
    ap.add_argument("--path", action="append", help="test: NAME=URL in place of an address (file:// is allowed)")
    ap.add_argument("--month", default="", help="test: the month named on the --path pages")
    ap.add_argument("--no-api", action="store_true", help="no api.bls.gov queries")
    args = ap.parse_args()
    if (args.now_offset_s is not None or args.path or args.month) and not args.only:
        ap.error("--now-offset-s, --path and --month need --only")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    rec = Recorder(args)
    loop = asyncio.new_event_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, rec.stop.set)
    return loop.run_until_complete(rec.main())


if __name__ == "__main__":
    sys.exit(main())
