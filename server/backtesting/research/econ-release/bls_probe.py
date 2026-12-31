"""Live probe of the BLS release taker (JOLTS, jobs, CPI), rule v2. Dry run by default: a dry run posts nothing.

    python bls_probe.py --release jolts-2026-10 --root ~/bls-probe-dry                    # dry run at the release
    python bls_probe.py --release jolts-2026-10 --mode live --root ~/bls-probe-live \\
        --user-id <id> --wallet <public address>                                         # the owner starts this one
    python bls_probe.py --release jolts-2026-10 --root /tmp/bls-rehearsal --month September --now-offset-s 25 \\
        --path archive=file:///<repo>/server/backtesting/research/econ-release/fixtures/bls/jolts_11032026.htm.gz \\
        --path full=file:///nonexistent                                                   # rehearsal: a past page

Rule and gates: docs/research/strategy-lab/mechanism_econ_release_v2.md (frozen in commit 1ed9b2ae; amendment 1 of
2026-11-14, before any forward release). A probe is a measurement (CLAUDE.md 8.6): the seconds from the release second T
to a readable number, our send and answer times, the fills, and the book frames for the paper twin and the markouts.

What it does for one release of `bls_releases.json`
1. Start and T - 180 s: orders with no clear answer are reconciled from our CLOB trades, held fills are checked on
   Gamma (closed: settled, and a lost fill writes the kill file; open with our side at 0.95 or more: only the risk
   above that value counts). Then the events from Gamma. Each market question becomes a range (percent: 0.1 grid;
   jobs and JOLTS: thousands, [a, b) only when the event text sends a value on a bound to the higher bracket). An
   event is traded only if its ranges are a partition. CLOB market WebSocket for all YES and NO tokens, a PING each
   second (the socket is live when a PONG came in the last 3 s), full-depth book snapshots at T - 30, T, T + 60 and
   T + 120 s, and every frame from T - 30 s to T + order deadline + 65 s (the paper twin and the markouts).
2. T - 20 s: one request to each BLS address at once (keep-alive connection, 2 s timeout, the state before the
   release); the prior month's number must parse from an address that shows the prior release (`selfcheck`).
   From T - 2 s: each address once per second, the addresses 0.5 s apart (at most 2 requests per second to
   www.bls.gov); after T + 30 s once per 5 s; until the number or T + 120 s. HTTP 403 or 429 stops all requests to
   the host. Every answer is logged (send, first byte and answer µs, status, size, hash, cache headers, parse
   result); the body that gives the number is saved.
3. The number (`bls.py`): the page title and the table columns name the target month, and two fields agree.
4. Orders: candidates = YES of the winner bracket and NO of the other brackets of the event, with a best ask of 0.95
   or less in our book and a net edge 1 - a - fee >= 0.02 per share; largest edge first; one FAK BUY each at the market
   minimum size (5 shares at the limit L = min(0.95, ask + 0.02), at least 1 USD); one time per market and side;
   at most --max-orders (3) and --release-cap-usd (5 USD worst case, fee included) per release; no order after
   T + --order-deadline-s (30 s). Hard loss budget --stop-usd (5 USD): realised loss + USD at risk. The state file
   is written before the first answer, so a crash keeps the sent orders in the budget. A kill file (<root>/KILL)
   stops all orders. Each order line has `paper` (a fill on our book at the decision); the paper twin with delay
   is built by bls_report.py from the frames (live: at the send + half the answer time; dry run: --twin-delay-ms).

BLS access: see `bls.py` (contact User-Agent from BLS_CONTACT, rate floors, stop on refusal). A probe writes a claim
file (<claims>/<release>.json, pid and process start time) so that the recorder sends no request to www.bls.gov at the
same release. A live probe takes the claim from a dry run; the dry run then sends no BLS request.
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import os
import signal
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bls  # noqa: E402
import release_probe as rp  # noqa: E402
from release_probe import (CLOB_WS, GAMMA, Probe, get_json, is_partition, now_us, side_won, surprise_ok,  # noqa: E402
                           winner_index)
from hit_snipe_probe import answer_fill, make_live_client, new_state, paper_fill  # noqa: E402

log = logging.getLogger("bls-probe")
RELEASES = HERE / "bls_releases.json"
LIVE_S = 3.0              # the socket is live when a PONG came in the last 3 s (note 3.4: our last PING answered)
SNAP_AT = (-30, 0, 60, 120)
HOLD_FREE_PX = 0.95       # a held fill stops counting at risk when Gamma prices its side at this or more (amendment 1)
NO_FILL_AFTER_S = 60.0    # a sent FAK with no answer and no trade of ours this long after the send did not fill


def risk_of(h: dict) -> float:
    return float(h.get("risk", h["usd"]))


def bls_budget_left(state: dict, stop_usd: float) -> float:
    """Loss stop less the realised loss, the risk of the held fills and the worst case of orders with no clear answer."""
    at_risk = sum(risk_of(h) for h in state["held"].values()) + sum(float(u["usd"]) for u in state["unknown"])
    return round(stop_usd - state["loss_usd"] - at_risk, 6)


def hold_risk(h: dict, side_px: float | None) -> float:
    """USD at risk of a held fill: all of it, or (when Gamma prices its side at HOLD_FREE_PX or more after the
    release) what is left above the side's value at that price."""
    if side_px is None or side_px < HOLD_FREE_PX:
        return float(h["usd"])
    return round(max(0.0, float(h["usd"]) - side_px * float(h["shares"])), 6)


def side_price(market: dict | None, side: str) -> float | None:
    """Gamma price of YES or NO of an open market (outcomePrices), None when not readable."""
    try:
        prices = [float(x) for x in json.loads((market or {}).get("outcomePrices") or "[]")]
    except (TypeError, ValueError):
        return None
    if len(prices) != 2:
        return None
    return prices[0] if side == "YES" else prices[1]


def trades_fill(rows: list, token: str, order_id: str | None, t_send: float) -> tuple:
    """(USD, shares) of our taker trades on `token` for one order: by the taker order id when we have it, else every
    taker trade of ours on the token from 5 s before the send."""
    spent = shares = 0.0
    for r in rows or []:
        if str(r.get("asset_id")) != str(token):
            continue
        if order_id:
            if str(r.get("taker_order_id") or "").lower() != str(order_id).lower():
                continue
        else:
            if str(r.get("trader_side") or "TAKER").upper() != "TAKER":
                continue
            try:
                t = float(r.get("match_time") or 0)
            except (TypeError, ValueError):
                continue
            if t < t_send - 5:
                continue
        q, p = float(r.get("size") or 0), float(r.get("price") or 0)
        spent += q * p
        shares += q
    return round(spent, 6), round(shares, 6)


# ---- events and the order plan (tested) ---------------------------------------------------------------------------
def event_from_gamma(e: dict, metric: str, month: str | None = None, year: int | None = None) -> dict:
    """One Gamma event -> markets with ranges, size, fee and tick; ok = a partition of open markets, and (when month
    is given) the slug names the data month and the description names the month and the year of the release."""
    desc = e.get("description") or ""
    tie_high = bls.TIE_HIGH.search(desc) is not None
    count = metric in bls.COUNT_METRICS
    markets = []
    for m in e.get("markets") or []:
        try:
            tokens = json.loads(m.get("clobTokenIds") or "[]")
        except ValueError:
            tokens = []
        if len(tokens) != 2:
            continue
        q = m.get("question") or ""
        fee = (m.get("feeSchedule") or {}).get("rate")
        markets.append(dict(cid=m.get("conditionId"), slug=m.get("slug"), q=q, yes=str(tokens[0]), no=str(tokens[1]),
                            closed=bool(m.get("closed")), accepting=m.get("acceptingOrders", True) is not False,
                            range=bls.parse_count_range(q, tie_high) if count else rp.parse_range(q),
                            min_size=float(m.get("orderMinSize") or 5), tick=float(m.get("orderPriceMinTickSize") or 0.01),
                            fee=float(fee) if fee is not None else 0.05))
    step = Decimal(1) if count else Decimal("0.1")
    ranges = [m["range"] for m in markets]
    why = None
    if month and (month.lower() not in (e.get("slug") or "").lower() or f"{month} {year}" not in desc):
        why = "event_month_mismatch"
    elif len(markets) < 2:
        why = "fewer_than_2_markets"
    elif not is_partition(ranges, step):
        why = "not_a_partition"
    elif any(m["closed"] or not m["accepting"] for m in markets):
        why = "a_market_is_closed"
    return dict(slug=e.get("slug"), metric=metric, markets=markets, ok=why is None, why=why, tie_high=tie_high,
                step=str(step))


def load_bls_event(slug: str, metric: str, month: str, year: int) -> dict:
    ev = get_json(GAMMA, {"slug": slug})
    if not ev:
        raise ValueError(f"no Gamma event {slug}")
    return event_from_gamma(ev[0], metric, month, year)


def best_asks(book: dict | None) -> list:
    return sorted((float(p), float(s)) for p, s in ((book or {}).get("a") or {}).items() if float(s) > 0)


def plan_bls(events: list, values: dict, books: dict, *, cap: float = 0.95, slip: float = 0.02,
             min_edge: float = 0.02) -> tuple:
    """(candidates largest edge first, skipped events). A candidate is a minimum-size FAK BUY of the winner YES or of
    a dead bracket's NO, with a best ask <= cap and a net edge >= min_edge per share."""
    cands, skipped = [], []
    for ev in events:
        value = values.get(ev["metric"])
        ranges = [m["range"] for m in ev["markets"]]
        if not ev["ok"]:
            skipped.append(dict(event=ev["slug"], why=ev.get("why") or "not_ok"))
            continue
        if value is None:
            skipped.append(dict(event=ev["slug"], why="no_number"))
            continue
        if not surprise_ok(ranges, value, bls.MAX_SURPRISE[ev["metric"]]):
            skipped.append(dict(event=ev["slug"], why="value_far_outside_the_brackets", value=str(value)))
            continue
        w = winner_index(ranges, value)
        if w is None:
            skipped.append(dict(event=ev["slug"], why="no_single_winner", value=str(value)))
            continue
        for i, m in enumerate(ev["markets"]):
            side, token = ("YES", m["yes"]) if i == w else ("NO", m["no"])
            asks = best_asks(books.get(token))
            if not asks or asks[0][0] > cap + 1e-9:
                continue
            a = asks[0][0]
            edge = bls.net_edge(a, m["fee"])
            if edge < min_edge - 1e-9:
                continue
            size = bls.order_size(a, cap=cap, slip=slip, tick=m["tick"], min_shares=m["min_size"], rate=m["fee"])
            cands.append(dict(event=ev["slug"], metric=ev["metric"], value=str(value), market=m, side=side, token=token,
                              ask=a, edge=round(edge, 4), winner=i == w,
                              stale_usd=round(sum(p * s for p, s in asks if p <= cap + 1e-9), 2), **size))
    cands.sort(key=lambda c: (-c["edge"], c["ask"]))
    return cands, skipped


def prior_month(month: str, year: int) -> tuple:
    """The month before (name, year): the current page shows it before the release."""
    i = bls.month_index(month)
    return (bls.MONTHS[i - 2], year) if i > 1 else (bls.MONTHS[11], year - 1)


def held_cost(spent: float, shares: float, rate: float) -> float:
    """USD at risk of a fill: what we paid plus the taker fee at the average price."""
    if shares <= 0:
        return 0.0
    p = spent / shares
    return round(spent + bls.fee_per_share(p, rate) * shares, 6)


# ---- probe --------------------------------------------------------------------------------------------------------
class BlsProbe(Probe):
    def __init__(self, args, release: dict, client=None):
        release = dict(release)
        release.setdefault("url", next(iter(release["paths"].values())))
        super().__init__(args, release, client=client)
        self.paths = dict(release["paths"])
        for item in args.path or []:                                   # dry run only: other addresses
            name, _, url = item.partition("=")
            self.paths[name] = url
        self.month, self.year = args.month or release["month"], int(release["year"])
        self.parser = bls.PARSERS[release["parser"]]
        self.ua = bls.user_agent()
        self.pages: dict = {}
        self.got_number: asyncio.Event | None = None
        self.last_pong = self.last_frame = 0.0
        self.sent = 0
        self.release_used = 0.0
        self.sent_keys: set = set()
        self.first_200: set = set()
        self.to_save: list = []
        self.claim_path = Path(args.claims) / f"{release['key']}.json" if args.claims else None
        self.saved = threading.Event()          # the sends post only once the state file holds them
        self.frames_to_s = max(SNAP_AT[-1], args.order_deadline_s + 65)    # every order has its 60 s markout
        os.makedirs(os.path.join(args.root, "bodies"), exist_ok=True)

    # -- claim (the recorder leaves www.bls.gov to the probe at this release) ----------------------------------------
    def claim(self) -> bool:
        """Take the claim of the release. A live probe takes it from a dry run (the dry run then sends no BLS
        request); a dry run never takes it from a running probe. A claim of a process that does not run (also a pid
        used again: the start time differs) is stale."""
        if self.claim_path is None:
            return True
        self.claim_path.parent.mkdir(parents=True, exist_ok=True)
        other = bls.read_claim(self.claim_path)
        if other is not None and int(other["pid"]) != os.getpid():
            if not (self.live and other.get("mode") != "live"):
                self.write(k="exit", why="another_probe_holds_the_release", other=other)
                return False
            self.write(k="claim_taken", other=other)
        tmp = self.claim_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(pid=os.getpid(), start=bls.proc_start(os.getpid()), mode=self.args.mode,
                                       t=time.time())))
        os.replace(tmp, self.claim_path)
        return True

    def own_claim(self) -> bool:
        if self.claim_path is None:
            return True
        c = bls.read_claim(self.claim_path)
        return c is not None and int(c["pid"]) == os.getpid()

    def unclaim(self) -> None:
        try:
            if self.claim_path is not None and json.loads(self.claim_path.read_text()).get("pid") == os.getpid():
                self.claim_path.unlink()
        except (OSError, ValueError):
            pass

    # -- budget -------------------------------------------------------------------------------------------------------
    def left(self) -> float:
        return bls_budget_left(self.state, self.args.stop_usd)

    def save(self) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_path)
        self.write(k="budget", left=self.left(), loss_usd=self.state["loss_usd"], won_usd=self.state["won_usd"],
                   held=len(self.state["held"]), unknown=len(self.state["unknown"]))
        self.fh.flush()

    async def check_held(self) -> None:
        """Gamma: a closed market settles a held fill (a lost fill writes the kill file: stop 2, a wrong bracket);
        an open market whose side Gamma prices at HOLD_FREE_PX or more counts only the risk above that value."""
        loop, changed = asyncio.get_running_loop(), False
        for key, h in list(self.state["held"].items()):
            try:
                ev = await loop.run_in_executor(None, get_json, GAMMA, {"slug": h["event"]})
            except Exception:
                continue
            mk = next((x for x in (ev[0].get("markets") if ev else None) or [] if x.get("conditionId") == h["cid"]), None)
            if mk is None:
                continue
            res = side_won(mk, h["side"])
            if res is None:
                risk = hold_risk(h, side_price(mk, h["side"]))
                if risk != risk_of(h):
                    h["risk"] = risk
                    self.write(k="hold_risk", key=key, risk=risk, usd=h["usd"], side_px=side_price(mk, h["side"]))
                    changed = True
                continue
            del self.state["held"][key]
            self.state["done"].append(key)
            if res == "won":
                self.state["won_usd"] = round(self.state["won_usd"] + h["shares"] - h["usd"], 6)
            else:
                self.state["loss_usd"] = round(self.state["loss_usd"] + h["usd"], 6)
                with open(self.kill_path, "a") as fh:                  # stop 2: a fill on a wrong bracket
                    fh.write(json.dumps(dict(why="a_fill_lost", key=key, slug=h["slug"], t=time.time())) + "\n")
                self.write(k="kill_file", why="a_fill_lost", key=key)
            self.write(k="resolved", key=key, slug=h["slug"], result=res, usd=h["usd"], shares=h["shares"])
            changed = True
            if res == "won" and self.live and getattr(self.client, "relays", False):
                try:
                    self.write(k="redeem", cid=h["cid"], tx=await loop.run_in_executor(self.pool, self.client.redeem, h["cid"]))
                except Exception as exc:
                    self.write(k="redeem", cid=h["cid"], error=str(exc)[:200])
        if changed:
            self.save()

    async def reconcile(self) -> None:
        """Orders with no clear answer: our CLOB trades on the token (by the order id when known) give the fill; no
        trade NO_FILL_AFTER_S after the send = no fill (a FAK fills at once or is killed); an order that was never
        posted (signing failed) is not at risk. If the CLOB cannot be read, the order stays at risk."""
        if not self.state["unknown"]:
            return
        loop, keep, changed = asyncio.get_running_loop(), [], False
        for u in self.state["unknown"]:
            key = u.get("tid") or u.get("cid")
            if u.get("posted") is False:
                self.state["done"].append(key)
                self.write(k="reconciled", key=key, result="not_posted")
                changed = True
                continue
            if self.client is None or not u.get("token"):
                keep.append(u)
                continue
            try:
                rows = await loop.run_in_executor(self.pool, self.client.get_trades,
                                                  {"asset_id": u["token"], "after": int(u.get("t", 0)) - 60})
            except Exception as exc:
                self.write(k="reconcile_error", key=key, error=str(exc)[:200])
                keep.append(u)
                continue
            spent, shares = trades_fill(rows, u["token"], u.get("order_id"), float(u.get("t", 0)))
            if shares > 0:
                self.state["fills"] += 1
                self.state["held"][key] = dict(usd=held_cost(spent, shares, float(u.get("fee", 0.05))), spent=spent,
                                               shares=shares, slug=u.get("slug"), event=u.get("event"),
                                               side=u.get("side"), cid=u.get("cond"), t=int(time.time()))
                self.write(k="reconciled", key=key, result="fill", spent=spent, shares=shares)
            elif time.time() - float(u.get("t", 0)) >= NO_FILL_AFTER_S:
                self.state["done"].append(key)
                self.write(k="reconciled", key=key, result="no_fill")
            else:
                keep.append(u)
                continue
            changed = True
        self.state["unknown"] = keep
        if changed:
            self.save()

    # -- CLOB with a liveness PING ------------------------------------------------------------------------------------
    def socket_live(self) -> bool:
        return time.time() - self.last_pong <= LIVE_S

    async def _pings(self, ws) -> None:
        while True:
            try:
                await ws.send("PING")
            except Exception:
                return
            await asyncio.sleep(1.0)

    async def clob(self, tokens: list) -> None:
        import websockets
        backoff = 1
        while not self.stop.is_set():
            try:
                async with websockets.connect(CLOB_WS, ping_interval=5, ping_timeout=5, max_size=2**24,
                                              open_timeout=10) as ws:
                    await ws.send(json.dumps({"assets_ids": tokens, "type": "market"}))
                    self.write(k="clob_connect", tokens=len(tokens))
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
                                    if self.t_rel - 30 <= recv / 1e6 <= self.t_rel + self.frames_to_s:
                                        self.write(k="f", r=recv, m=msg)
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.write(k="clob_disconnect", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 15)

    async def snaps(self, tokens: list) -> None:
        for dt_s in SNAP_AT:
            await self.sleep_until(self.t_rel + dt_s)
            if self.stop.is_set():
                return
            self.write(k="snap", at=dt_s, books={t: self.book_full(t) for t in tokens}, live=self.socket_live())

    def book_full(self, token: str):
        """The whole book (book_copy keeps 20 levels): the report replays the frames from this snapshot."""
        b = self.books.get(token)
        if not b:
            return None
        return dict(bids=sorted(([float(p), float(s)] for p, s in b["b"].items()), reverse=True),
                    asks=sorted([float(p), float(s)] for p, s in b["a"].items()))

    # -- the number ---------------------------------------------------------------------------------------------------
    def save_body(self, name: str, res: dict) -> str:
        path = os.path.join(self.args.root, "bodies", f"{self.rel['key']}_{name}_{res['recv']}.htm.gz")
        with gzip.open(path, "wb") as fh:
            fh.write(res["body"])
        return path

    def fetch_and_parse(self, name: str, month: str | None = None, year: int | None = None) -> tuple:
        res = self.pages[name].get()
        month, year = month or self.month, year or self.year
        out = dict(values=None, error=None, fields=None, month_ok=None)
        if res["status"] == 200 and res["body"]:
            t0 = time.perf_counter()
            text = bls.page_text(bls.decode_body(res["body"]))
            out["month_ok"] = bls.title_ok(text, self.rel["title"], month, year)
            try:
                parsed = self.parser(text, month, year)
                out["values"], out["fields"] = parsed["values"] or None, parsed["fields"]
            except ValueError as exc:
                out["error"] = str(exc)
            out["parse_ms"] = round((time.perf_counter() - t0) * 1e3, 2)
        return res, out

    def log_poll(self, name: str, res: dict, out: dict, phase: str) -> None:
        fields = {k: {a: str(b) for a, b in f.items()} for k, f in (out.get("fields") or {}).items()} or None
        self.write(k="poll", path=name, phase=phase, send=res["send"], ttfb=res.get("ttfb"), recv=res["recv"],
                   status=res["status"], size=len(res["body"]), hash=bls.body_hash(res["body"]) if res["body"] else None,
                   reused=res.get("reused"), headers=res.get("headers"), error=res.get("error") or out.get("error"),
                   month_ok=out.get("month_ok"), parse_ms=out.get("parse_ms"),
                   values={k: str(v) for k, v in (out.get("values") or {}).items()} or None, fields=fields,
                   s_after=round(res["recv"] / 1e6 - self.t_rel, 3))

    async def warm_bls(self) -> None:
        """T - warm_s: open the connections, all addresses at once (2 s timeout; the host gate keeps 0.5 s between
        them); one request per address gives the state before the release. Self-check: an address that shows the
        prior release must give the prior month's number with the same parser (`selfcheck`); else the address
        has a layout that the parser does not read (a lost source, never a wrong number)."""
        loop = asyncio.get_running_loop()
        if not self.own_claim():                                   # a live probe took the release: no BLS request
            self.write(k="exit", why="claim_lost")
            return
        self.write(k="bls_start", ua_set=bool(self.ua), paths=self.paths)
        for name, url in self.paths.items():
            self.pages[name] = bls.Page(url, self.ua, timeout=2.0)
        pm, py = prior_month(self.month, self.year)
        outs = await asyncio.gather(*(loop.run_in_executor(self.pool, self.fetch_and_parse, n, pm, py)
                                      for n in self.paths))
        for name, (res, out) in zip(self.paths, outs):
            self.log_poll(name, res, dict(out, month_ok=None, values=None, fields=None), "before")   # target: not read
            if res["status"] == 200:
                self.write(k="selfcheck", path=name, month=pm, ok=bool(out["values"]),
                           values={k: str(v) for k, v in (out["values"] or {}).items()} or None, error=out["error"])
        for p in self.pages.values():
            p.timeout = 5.0
            if p.conn is not None:
                p.conn.timeout = 5.0

    async def poller(self, name: str, offset: float) -> None:
        loop = asyncio.get_running_loop()
        t_next = self.t_rel - 2 + offset
        while not self.stop.is_set() and self.values is None and time.time() < self.t_rel + self.args.poll_for_s:
            await self.sleep_until(t_next)
            if self.values is not None or self.stop.is_set():
                return
            if not self.own_claim():                               # a live probe took the release: stop BLS requests
                self.write(k="exit", why="claim_lost", path=name)
                return
            res, out = await loop.run_in_executor(self.pool, self.fetch_and_parse, name)
            if out["values"] and self.values is None:          # first: the orders wait for nothing else
                self.values = out["values"]
                self.got_number.set()
                self.write(k="number", path=name, values={k: str(v) for k, v in self.values.items()},
                           send=res["send"], recv=res["recv"], s_after_release=round(res["recv"] / 1e6 - self.t_rel, 3))
                log.info("number %s from %s at %+.3f s", self.values, name, res["recv"] / 1e6 - self.t_rel)
            self.log_poll(name, res, out, "poll")
            if res["status"] == 200 and (name not in self.first_200 or out["values"]):
                self.first_200.add(name)
                self.to_save.append((name, res))                   # saved after the orders (gzip of 1 MB is slow)
            if self.got_number.is_set():
                return
            if res["status"] == "blocked":                    # HTTP 403 or 429: BLS refused us, stop this host
                self.write(k="bls_refused", path=name, why=res.get("error"))
                return
            gap = 1.0 if time.time() < self.t_rel + self.args.hot_s else 5.0
            t_next = max(t_next + gap, time.time())

    async def poll_source(self) -> None:
        if not self.ua and any(bls.is_bls(urlsplit(u).hostname) for u in self.paths.values()):
            self.write(k="no_number", why="no_contact", note="set BLS_CONTACT: BLS blocks robots with no contact address")
            return
        if not self.own_claim() or not self.pages:
            self.write(k="no_number", why="claim_lost")
            return
        tasks = [asyncio.create_task(self.poller(name, 0.5 * i)) for i, name in enumerate(self.paths)]
        deadline = self.t_rel + self.args.poll_for_s
        while not self.got_number.is_set() and time.time() < deadline and not self.stop.is_set() \
                and not all(t.done() for t in tasks):
            try:
                await asyncio.wait_for(self.got_number.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- orders -------------------------------------------------------------------------------------------------------
    def _send(self, c: dict) -> dict:
        out = dict(send=now_us(), posted=False)
        try:
            t0 = time.perf_counter()
            signed = self.client.create_market_order(asset_id=c["token"], side="BUY", amount=c["amount"],
                                                     cap_price=c["limit"], max_spend=c["worst"], order_type="FAK")
            t1 = time.perf_counter()
            if hasattr(self.client, "order_hash"):
                try:
                    out["order_id"] = self.client.order_hash(signed)
                except Exception:
                    pass
            self.saved.wait(timeout=0.5)                         # the state file holds this order (sub-ms)
            out["send"] = now_us()
            out["posted"] = True                                 # from here the order can be at the CLOB
            out["answer"] = self.client.post_order(signed)
            out.update(sign_ms=round((t1 - t0) * 1e3, 2), post_ms=round((time.perf_counter() - t1) * 1e3, 2))
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        out["recv"] = now_us()
        return out

    async def trade(self) -> None:
        a = self.args
        cands, skipped = plan_bls(self.events, self.values, self.books, cap=a.limit, slip=a.slip, min_edge=a.min_edge)
        live_socket = self.socket_live()
        self.write(k="plan", n=len(cands), skipped=skipped, socket_live=live_socket,
                   orders=[dict(event=c["event"], q=c["market"]["q"], side=c["side"], ask=c["ask"], edge=c["edge"],
                                limit=c["limit"], worst=c["worst"], stale_usd=c["stale_usd"]) for c in cands])
        stop_all = None
        if os.path.exists(self.kill_path):
            stop_all = "kill_file"
        elif not live_socket:
            stop_all = "socket_not_live"
        elif time.time() > self.t_rel + a.order_deadline_s:
            stop_all = "after_the_order_deadline"
        loop, jobs = asyncio.get_running_loop(), []
        self.saved.clear()
        for c in cands:
            m, key = c["market"], f"{c['market']['cid']}:{c['side']}"
            why = stop_all
            if why is None:
                if key in self.state["held"] or key in self.state["done"] or key in self.sent_keys \
                        or key in {u.get("tid") or u.get("cid") for u in self.state["unknown"]}:
                    why = "already_sent"
                elif self.sent >= a.max_orders:
                    why = "max_orders"
                elif self.release_used + c["worst"] > a.release_cap_usd + 1e-9:
                    why = "release_cap"
                elif c["worst"] > self.left() + 1e-9:
                    why = "no_budget"
            book = self.book_copy(c["token"])
            base = dict(event=c["event"], cid=m["cid"], q=m["q"], side=c["side"], winner=c["winner"],
                        value=c["value"], ask=c["ask"], edge=c["edge"], limit=c["limit"], amount=c["amount"],
                        worst=c["worst"], stale_usd=c["stale_usd"], mode=a.mode,
                        s_after_release=round(time.time() - self.t_rel, 3))
            paper = paper_fill(book, None, c["amount"], c["limit"])
            if why is not None:
                self.write(k="order", paper_only=True, why=why, paper=paper, book=book, **base)
                continue
            self.sent += 1
            self.sent_keys.add(key)
            self.release_used = round(self.release_used + c["worst"], 6)
            if not self.live:
                self.state["orders"] += 1
                self.write(k="order", paper_only=False, paper=paper, book=book, **base)
                continue
            # at risk until the answer is clear; enough to reconcile it from our CLOB trades after a crash
            self.state["unknown"].append(dict(cid=key, tid=key, usd=c["worst"], token=c["token"], cond=m["cid"],
                                              side=c["side"], slug=m["slug"], event=c["event"], fee=m["fee"],
                                              t=time.time()))
            jobs.append((loop.run_in_executor(self.pool, self._send, c), c, key, base, book, paper))
        if jobs:
            self.save()                     # signing runs already; the posts wait for this write (a crash keeps them)
        self.saved.set()
        for fut, c, key, base, book, paper in jobs:
            out = await fut
            self.state["orders"] += 1
            pending = next((u for u in self.state["unknown"] if u["tid"] == key), {})
            self.state["unknown"] = [u for u in self.state["unknown"] if u["tid"] != key]
            answer = out.get("answer")
            if answer is None:
                if out.get("posted"):
                    self.state["unknown"].append(dict(pending, error=out.get("error"), order_id=out.get("order_id")))
                else:                                            # signing failed: nothing went to the CLOB
                    self.state["done"].append(key)
            else:
                spent, shares = answer_fill(answer) if answer.get("success") else (0.0, 0.0)
                if shares > 0:
                    self.state["fills"] += 1
                    self.state["held"][key] = dict(usd=held_cost(spent, shares, c["market"]["fee"]), spent=spent,
                                                   shares=shares, slug=c["market"]["slug"], event=c["event"],
                                                   side=c["side"], cid=c["market"]["cid"], t=int(time.time()))
                else:                                            # killed or refused: one shot per market and side
                    self.state["done"].append(key)
            self.write(k="order", paper_only=False, send=out["send"], recv=out["recv"], sign_ms=out.get("sign_ms"),
                       post_ms=out.get("post_ms"), order_id=out.get("order_id"), answer=answer,
                       error=out.get("error"), paper=paper, book=book, **base)
            log.info("order %s %s %.2f USD answer %s %s", c["side"], c["market"]["q"], c["amount"], answer,
                     out.get("error") or "")
        self.save()

    # -- main ---------------------------------------------------------------------------------------------------------
    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        self.got_number = asyncio.Event()
        a = self.args
        self.write(k="start", release=self.rel["key"], mode=a.mode, t_release=self.t_rel, paths=self.paths,
                   month=self.month, year=self.year, stop_usd=a.stop_usd, release_cap_usd=a.release_cap_usd,
                   max_orders=a.max_orders, cap=a.limit, slip=a.slip, min_edge=a.min_edge, ua_set=bool(self.ua),
                   left=self.left(), wallet=getattr(self.client, "wallet", None), twin_delay_ms=a.twin_delay_ms,
                   order_deadline_s=a.order_deadline_s)
        if not self.claim():
            self.fh.close()
            return 1
        try:
            return await self._run(loop)
        finally:
            self.unclaim()

    async def _run(self, loop) -> int:
        a = self.args
        await self.reconcile()
        await self.check_held()
        if time.time() > self.t_rel + a.late_s:                 # a start after the release (a reboot): never trade late
            self.write(k="exit", why="late_start", s_after_release=round(time.time() - self.t_rel, 1))
            self.save()
            self.fh.close()
            return 0
        await self.sleep_until(self.t_rel - a.arm_s)
        if os.path.exists(self.state_path):                     # another release can share this budget: read it again
            try:
                with open(self.state_path) as fh:
                    self.state = {**new_state(), **json.load(fh)}
                self.write(k="state_reloaded", left=self.left())
            except (OSError, ValueError) as exc:
                self.write(k="state_reload_error", error=str(exc)[:200])
        if self.own_client and not self.stop.is_set():          # the process can wait for days: a new client now
            try:
                self.client = await loop.run_in_executor(self.pool, make_live_client, a)
                self.write(k="client_renewed", wallet=self.client.wallet)
            except BaseException as exc:
                self.write(k="client_renew_error", error=str(exc)[:200])
        await self.reconcile()
        await self.check_held()
        for slug, metric in self.rel["events"].items():
            try:
                ev = await loop.run_in_executor(None, load_bls_event, slug, metric, self.rel["month"], self.year)
            except Exception as exc:
                self.write(k="event_error", slug=slug, error=str(exc)[:200])
                continue
            self.events.append(ev)
            self.write(k="event", slug=slug, metric=metric, ok=ev["ok"], why=ev["why"], tie_high=ev["tie_high"],
                       markets=[dict(q=m["q"], range=[str(x) for x in m["range"]] if m["range"] else None, cid=m["cid"],
                                     yes=m["yes"], no=m["no"], min_size=m["min_size"], tick=m["tick"], fee=m["fee"])
                                for m in ev["markets"]])
            log.info("event %s ok=%s (%s) markets=%d", slug, ev["ok"], ev["why"], len(ev["markets"]))
        tokens = [t for ev in self.events for m in ev["markets"] for t in (m["yes"], m["no"])]
        if not tokens:
            self.write(k="exit", why="no_events")
            self.fh.close()
            return 1
        ws = asyncio.create_task(self.clob(tokens))
        snaps = asyncio.create_task(self.snaps(tokens))
        if self.live:
            for ev in self.events:
                for m in ev["markets"]:
                    try:
                        await loop.run_in_executor(self.pool, self.client.warm_market, m["cid"])
                    except Exception as exc:
                        self.write(k="warm_error", cid=m["cid"], error=str(exc)[:200])
            if hasattr(self.client, "warm_signer"):                 # sign one order that is never posted: warm code
                try:
                    ms = await loop.run_in_executor(self.pool, self.client.warm_signer, tokens[0])
                    self.write(k="warm_signer", ms=round(ms, 2))
                except Exception as exc:
                    self.write(k="warm_error", what="signer", error=str(exc)[:200])
        warmed = False
        while not self.stop.is_set() and time.time() < self.t_rel - 2:
            if not warmed and time.time() >= self.t_rel - a.warm_s:
                warmed = True
                await self.warm_bls()
                continue
            if self.live and int(time.time()) % 20 == 0:
                try:
                    await loop.run_in_executor(self.pool, self.client.ping_all)
                except Exception as exc:
                    self.write(k="ping_error", error=str(exc)[:200])
            await asyncio.sleep(min(1.0, max(0.05, self.t_rel - 2 - time.time())))
        if not warmed and not self.stop.is_set():
            await self.warm_bls()
        await self.poll_source()
        if self.values is not None:
            await self.trade()
        else:
            self.write(k="exit", why="no_number")
        for name, res in self.to_save:                              # the raw pages: the evidence of the number
            self.write(k="body", path=name, recv=res["recv"],
                       file=await loop.run_in_executor(self.pool, self.save_body, name, res))
        await self.sleep_until(max(time.time() + 5, self.t_rel + self.frames_to_s + 5))    # the frames after T
        self.stop.set()
        for t in (ws, snaps):
            t.cancel()
        await asyncio.gather(ws, snaps, return_exceptions=True)
        for p in self.pages.values():
            p.close()
        await self.reconcile()
        self.save()
        self.fh.close()
        return 0


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--release", required=True, help="key in bls_releases.json")
    ap.add_argument("--releases", default=str(RELEASES))
    ap.add_argument("--mode", default="dry-run", choices=("dry-run", "live"))
    ap.add_argument("--root", required=True)
    ap.add_argument("--stop-usd", type=float, default=5.0, help="hard loss budget of the probe (worst case)")
    ap.add_argument("--release-cap-usd", type=float, default=5.0, help="worst case of all orders of one release")
    ap.add_argument("--max-orders", type=int, default=3, help="orders per release")
    ap.add_argument("--cap", type=float, default=0.95, help="highest price we pay")
    ap.add_argument("--slip", type=float, default=0.02, help="limit = min(cap, best ask + slip)")
    ap.add_argument("--min-edge", type=float, default=0.02, help="net edge per share after the fee")
    ap.add_argument("--poll-for-s", type=float, default=120.0)
    ap.add_argument("--hot-s", type=float, default=30.0, help="polls once per second until T + hot-s, then once per 5 s")
    ap.add_argument("--order-deadline-s", type=float, default=30.0,
                    help="no order after T + this (amendment 1: the informed window is T + 1 to T + 10 s)")
    ap.add_argument("--warm-s", type=float, default=20.0, help="first request to each address at T - this")
    ap.add_argument("--twin-delay-ms", type=float, default=12.0,
                    help="dry run: the paper twin fills on the book this long after the decision (one-way to the CLOB)")
    ap.add_argument("--late-s", type=float, default=30.0, help="a start later than this after the release sends no order")
    ap.add_argument("--arm-s", type=float, default=180.0, help="load events and books this long before the release")
    ap.add_argument("--claims", default=os.path.expanduser("~/bls-claims"), help="claim folder shared with bls_recorder.py")
    ap.add_argument("--user-id", default=os.getenv("BLS_PROBE_USER_ID", ""))
    ap.add_argument("--wallet", default=os.getenv("BLS_PROBE_WALLET", ""), help="public address, checked")
    ap.add_argument("--path", action="append", help="dry run only: NAME=URL in place of an address (file:// is allowed)")
    ap.add_argument("--month", default="", help="dry run only: the month named on that page")
    ap.add_argument("--now-offset-s", type=float, default=None, help="dry run only: the release second is N s from now")
    args = ap.parse_args(argv)
    if args.mode == "live" and (args.path or args.month or args.now_offset_s is not None):
        ap.error("--path, --month and --now-offset-s are for dry runs only")
    if args.stop_usd > 25 or args.release_cap_usd > args.stop_usd or args.max_orders < 1:
        ap.error("stage 1: --stop-usd at most 25, --release-cap-usd at most --stop-usd, --max-orders at least 1")
    # names that the base release probe reads
    args.limit, args.cap_usd, args.min_usd, args.max_surprise, args.poll_ms, args.url = \
        args.cap, args.release_cap_usd, 1.0, 0.3, 1000.0, ""
    return args


def load_release(path: str, key: str) -> dict:
    with open(path) as fh:
        rel = json.load(fh)[key]
    if not rel.get("parser") or not rel.get("events"):
        raise SystemExit(f"{key} has no parser or no events: it is a recorder-only release")
    return dict(rel, key=key)


def main() -> int:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    probe = BlsProbe(args, load_release(args.releases, args.release))
    loop = asyncio.new_event_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, probe.stop.set)
    return loop.run_until_complete(probe.run())


if __name__ == "__main__":
    sys.exit(main())
