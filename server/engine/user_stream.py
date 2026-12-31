"""User-WS order and fill state, in shadow (docs/engine_plan.md step 3). READ ONLY: it never posts or cancels.

One authenticated user-channel socket for the trading wallet (from fill_latency_stream.py). Liveness is PING/PONG:
a PING each 10 s; no PONG for 30 s = a dead socket, then reconnect. Each time without a live socket is a gap.

State from the socket:
    orders   clob id -> status, original_size, cumulative size_matched (never a sum), price, side, token, market
    fills    fills.FillBook: one fill per (trade_id, our order id); FAILED reverses; CONFIRMED is final

Each --poll-s (60 s) the REST state is read (/data/orders = open orders, /data/trades of the last --trades-h hours,
and /data/order/<id> for orders that the socket thinks open but REST does not list) and compared. A diff is written
only when it is in 2 polls in a row (a diff in one poll only is a race of the two paths, counted as "transient").
Each diff gets `explained` = the reason when a gap or the start of the service explains it, else null.

Files (--root, default ~/engine-shadow):
    log/events_<ET day>.jsonl     the raw order and trade events with the local receive time in us (owner ids
                                   are replaced by "self" / "other")
    log/state_diff_<ET day>.jsonl one line per diff (first poll seen, kind, ids, ws and rest values, explained)
    log/polls_<ET day>.jsonl      one line per poll (counts)
    status.json                   socket state, gaps, counts (the report reads it)

    python -m engine.user_stream --user-id <id> --wallet <0x..>       # the service (polymarket-engine-shadow)
    python -m engine.user_stream --report [--root ~/engine-shadow]    # the diff summary of all days
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import fills as fl

ET = ZoneInfo("America/New_York")
log = logging.getLogger("engine.user_stream")
_SOCKET_LOGGER = logging.Logger(__name__ + ".protocol", level=logging.CRITICAL + 1)   # no auth frame in logs

OPEN_STATUSES = {"LIVE", "OPEN", "DELAYED", "UNMATCHED"}
DONE_TYPES = {"CANCELLATION"}
GRACE_S = 15.0           # a change younger than this is not compared
STATUS_GRACE_S = 300.0   # a trade can stay MATCHED / MINED this long before CONFIRMED


def _f(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _ts(v: Any) -> float | None:
    """A CLOB time (unix s or ms, as a number or a string) in unix seconds."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x / 1000.0 if x > 1e11 else x


@dataclass
class WsOrder:
    clob_id: str
    status: str = ""
    original_size: float = 0.0
    size_matched: float = 0.0
    price: float = 0.0
    side: str = ""
    token_id: str | None = None
    market: str | None = None
    first_t: float = 0.0
    last_t: float = 0.0
    canceled: bool = False

    @property
    def open(self) -> bool:
        return not self.canceled and (self.original_size <= 0 or self.size_matched < self.original_size - 1e-9)


@dataclass
class Gaps:
    """Times without a live socket: [start, end) pairs; an open gap has end None."""
    start_t: float
    spans: list = field(default_factory=list)

    def __post_init__(self) -> None:
        self.spans.append([self.start_t, None])          # no socket before the first connect

    def down(self, t: float) -> None:
        if not self.spans or self.spans[-1][1] is not None:
            self.spans.append([t, None])

    def up(self, t: float) -> None:
        if self.spans and self.spans[-1][1] is None:
            self.spans[-1][1] = t

    def covers(self, a: float | None, b: float | None = None, pad: float = 2.0) -> bool:
        """True when [a, b] touches a gap (pad seconds of margin on each side)."""
        if a is None:
            return False
        b = a if b is None else b
        for s, e in self.spans:
            if a <= (e if e is not None else float("inf")) + pad and b >= s - pad:
                return True
        return False

    def prune(self, before: float) -> None:
        self.spans = [s for s in self.spans if s[1] is None or s[1] >= before]


class ShadowState:
    def __init__(self, wallet: str, api_key: str | None, clock: Callable[[], float] = time.time):
        self.wallet = (wallet or "").lower()
        self.api_key = api_key
        self.clock = clock
        self.orders: dict[str, WsOrder] = {}
        self.book = fl.FillBook(clock)
        self.counts = {"order_events": 0, "trade_events": 0, "fills": 0, "fill_changes": 0}

    def ours(self, oid: str, entry: dict) -> bool:
        if entry.get("event_type") == "trade" or "taker_order_id" in entry:     # the taker leg
            return str(entry.get("trader_side") or "").upper() == "TAKER"
        if self.api_key and entry.get("owner") == self.api_key:
            return True
        return bool(self.wallet) and str(entry.get("maker_address") or "").lower() == self.wallet

    def on_order(self, ev: dict, t: float) -> WsOrder | None:
        cid = str(ev.get("id") or "").lower()
        if not cid:
            return None
        self.counts["order_events"] += 1
        o = self.orders.get(cid)
        if o is None:
            o = self.orders[cid] = WsOrder(cid, first_t=t)
        o.last_t = t
        o.status = str(ev.get("status") or ev.get("type") or o.status).upper()
        if ev.get("original_size") is not None:
            o.original_size = _f(ev["original_size"])
        o.size_matched = max(o.size_matched, _f(ev.get("size_matched")))
        o.price = _f(ev.get("price")) or o.price
        o.side = str(ev.get("side") or o.side).upper()
        o.token_id = ev.get("asset_id") or o.token_id
        o.market = ev.get("market") or o.market
        if str(ev.get("type") or "").upper() in DONE_TYPES or o.status in ("CANCELED", "CANCELLED"):
            o.canceled = True
        return o

    def on_trade(self, ev: dict, t: float) -> list[fl.Fill]:
        self.counts["trade_events"] += 1
        out = []
        for leg in fl.legs(ev, self.ours):
            res = self.book.apply(leg)
            if res is None:
                continue
            f, _ = res
            self.counts["fill_changes"] += 1
            out.append(f)
        self.counts["fills"] = len(self.book.fills)
        return out

    def prune(self, keep_s: float = 24 * 3600) -> None:
        cut = self.clock() - keep_s
        self.orders = {k: o for k, o in self.orders.items() if o.open or o.last_t >= cut}
        self.book.fills = {k: f for k, f in self.book.fills.items() if f.updated_t >= cut}


# ---- the comparison (pure) --------------------------------------------------------------------------------------------
def compare(state: ShadowState, gaps: Gaps, rest_open: list[dict], rest_trades: list[dict], rest_orders: dict,
            now: float, start_t: float) -> list[dict]:
    """Diffs between the socket state and the REST state of one poll. `rest_orders` = /data/order/<id> answers for
    the orders that the socket thinks open but /data/orders does not list."""
    diffs: list[dict] = []

    def add(kind: str, key: str, ws: Any, rest: Any, t0: float | None, t1: float | None = None) -> None:
        why = None
        if t0 is not None and t0 < start_t + GRACE_S:
            why = "before_start"
        elif gaps.covers(t0, t1):
            why = "ws_gap"
        diffs.append(dict(kind=kind, key=key, ws=ws, rest=rest, explained=why))

    open_ids = set()
    for r in rest_open:
        cid = str(r.get("id") or "").lower()
        if not cid:
            continue
        open_ids.add(cid)
        created = _ts(r.get("created_at"))
        if created is not None and now - created < GRACE_S:
            continue
        o = state.orders.get(cid)
        rsm = _f(r.get("size_matched"))
        if o is None:
            add("open_order_missing_in_ws", cid, None, dict(size_matched=rsm, created_at=created), created)
        elif o.canceled:
            add("ws_canceled_rest_open", cid, dict(status=o.status), dict(status=r.get("status")), o.last_t, now)
        elif abs(o.size_matched - rsm) > 1e-6 and now - o.last_t > GRACE_S:
            add("size_matched_differs", cid, o.size_matched, rsm, o.last_t, now)
    for cid, o in state.orders.items():
        if not o.open or cid in open_ids or now - o.last_t < GRACE_S:
            continue
        r = rest_orders.get(cid) or {}
        rst = str(r.get("status") or "").upper()
        rsm = _f(r.get("size_matched"))
        if not r:
            add("ws_open_rest_unknown", cid, dict(status=o.status, size_matched=o.size_matched), None, o.last_t, now)
            continue
        if rst in OPEN_STATUSES:
            continue                                      # REST lists it later in its own page: not a diff
        exp = _ts(r.get("expiration"))
        kind = "ws_open_rest_done"
        if exp and exp > 0 and exp <= now and rst in ("CANCELED", "CANCELLED", "EXPIRED"):
            kind = "ws_open_rest_expired"                 # a GTD expiry that the socket did not send
        add(kind, cid, dict(status=o.status, size_matched=o.size_matched),
            dict(status=rst, size_matched=rsm, expiration=exp), o.last_t, now)

    rest_fills: dict[tuple, fl.Leg] = {}
    rest_t: dict[tuple, float | None] = {}
    for row in rest_trades:
        for leg in fl.legs({**row, "event_type": "trade"}, state.ours):
            k = (leg.trade_id, leg.clob_order_id)
            rest_fills[k] = leg
            rest_t[k] = _ts(row.get("match_time")) or _ts(row.get("last_update"))
    oldest = min((t for t in rest_t.values() if t), default=None)
    for k, leg in rest_fills.items():
        t = rest_t.get(k)
        if t is not None and now - t < GRACE_S:
            continue
        f = state.book.fills.get(k)
        key = f"{k[0]}:{k[1]}"
        if f is None:
            add("fill_missing_in_ws", key, None, dict(status=leg.status, size=leg.size), t)
            continue
        if abs(f.size - leg.size) > 1e-6 and not f.reversed:
            add("fill_size_differs", key, f.size, leg.size, t, now)
        rest_failed = leg.status == "FAILED"
        if rest_failed != f.reversed:
            add("fill_failed_differs", key, f.status, leg.status, t, now)
        elif leg.status == "CONFIRMED" and f.status != "CONFIRMED" and t is not None and now - t > STATUS_GRACE_S:
            add("fill_not_confirmed_in_ws", key, f.status, leg.status, t, now)
    if oldest is not None:
        for k, f in state.book.fills.items():
            if k in rest_fills or f.first_t < oldest + 60 or now - f.first_t < GRACE_S + 60:
                continue
            add("ws_fill_not_in_rest", f"{k[0]}:{k[1]}", dict(status=f.status, size=f.size), None, f.first_t)
    return diffs


class Persist:
    """A diff counts when it is in 2 polls in a row; it is written once (its first poll)."""

    def __init__(self) -> None:
        self.prev: dict[tuple, dict] = {}
        self.written: set[tuple] = set()
        self.transient = 0

    def step(self, diffs: list[dict]) -> list[dict]:
        cur = {(d["kind"], d["key"]): d for d in diffs}
        new = []
        for k, d in cur.items():
            if k in self.prev and k not in self.written:
                self.written.add(k)
                new.append(d)
        self.transient += sum(1 for k in self.prev if k not in cur and k not in self.written)
        self.prev = cur
        if len(self.written) > 50_000:
            self.written = set(list(self.written)[-20_000:])
        return new


# ---- files ------------------------------------------------------------------------------------------------------------
def _day(t: float) -> str:
    return datetime.fromtimestamp(t, ET).strftime("%Y-%m-%d")


class Files:
    def __init__(self, root: Path):
        self.root = root
        (root / "log").mkdir(parents=True, exist_ok=True)

    def append(self, name: str, rec: dict) -> None:
        with open(self.root / "log" / f"{name}_{_day(rec.get('t') or time.time())}.jsonl", "a") as fh:
            fh.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")

    def status(self, rec: dict) -> None:
        tmp = self.root / "status.json.tmp"
        tmp.write_text(json.dumps(rec, default=str, indent=1))
        os.replace(tmp, self.root / "status.json")


def redact(ev: dict, api_key: str | None) -> dict:
    def r(d: dict) -> dict:
        if "owner" in d:
            d = {**d, "owner": "self" if api_key and d["owner"] == api_key else "other"}
        if "trade_owner" in d:
            d = {**d, "trade_owner": "self" if api_key and d["trade_owner"] == api_key else "other"}
        return d
    out = r(ev)
    if isinstance(out.get("maker_orders"), list):
        out = {**out, "maker_orders": [r(m) if isinstance(m, dict) else m for m in out["maker_orders"]]}
    return out


# ---- the service ------------------------------------------------------------------------------------------------------
class Shadow:
    PING_S = 10.0
    PONG_TIMEOUT_S = 30.0

    def __init__(self, client: Any, wallet: str, root: Path, poll_s: float = 60.0, trades_h: float = 6.0):
        creds = client.sdk.credentials
        self.client = client
        self.auth = {"apiKey": creds.key, "secret": creds.secret, "passphrase": creds.passphrase}
        self.url = client.sdk._ctx.environment_config.clob_user_ws_url
        self.start_t = time.time()
        self.state = ShadowState(wallet, creds.key)
        self.gaps = Gaps(self.start_t)
        self.files = Files(root)
        self.persist = Persist()
        self.poll_s = poll_s
        self.trades_h = trades_h
        self.ws_state = "starting"
        self.connects = 0
        self.last_pong: float | None = None
        self.diff_counts: dict[str, dict[str, int]] = {}
        self.polls = 0
        self.poll_errors = 0
        self.last_poll: dict = {}

    # socket
    async def run_socket(self) -> None:
        import websockets
        delay = 1.0
        while True:
            try:
                async with websockets.connect(self.url, ping_interval=None, open_timeout=10, close_timeout=2,
                                              max_queue=256, max_size=2 ** 20, logger=_SOCKET_LOGGER) as sock:
                    await sock.send(json.dumps({"auth": self.auth, "type": "user"}))
                    self.connects += 1
                    self.ws_state = "live"
                    self.gaps.up(time.time())
                    self.files.append("polls", dict(k="ws", t=time.time(), state="live", connects=self.connects))
                    delay = 1.0
                    await self._listen(sock)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                now = time.time()
                self.gaps.down(now)
                self.ws_state = "down"
                self.files.append("polls", dict(k="ws", t=now, state="down", error=type(e).__name__))
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def _listen(self, sock: Any) -> None:
        self.last_pong = time.time()

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(self.PING_S)
                if time.time() - self.last_pong >= self.PONG_TIMEOUT_S:
                    raise TimeoutError("no PONG for 30 s")
                await sock.send("PING")

        async def receive() -> None:
            async for raw in sock:
                t = time.time()
                if raw == "PONG":
                    self.last_pong = t
                    continue
                if raw == "PING":
                    await sock.send("PONG")
                    continue
                try:
                    msg = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                for ev in msg if isinstance(msg, list) else [msg]:
                    if isinstance(ev, dict):
                        self.on_event(ev, t)
            raise ConnectionError("socket closed")

        tasks = [asyncio.create_task(heartbeat()), asyncio.create_task(receive())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def on_event(self, ev: dict, t: float) -> None:
        kind = ev.get("event_type")
        if kind not in ("order", "trade"):
            return
        self.files.append("events", dict(t=t, received_ts_us=int(t * 1e6), ev=redact(ev, self.state.api_key)))
        if kind == "order":
            self.state.on_order(ev, t)
        else:
            self.state.on_trade(ev, t)

    # REST
    def _get(self, path: str, params: dict | None = None) -> Any:
        return self.client.sdk._ctx.secure_clob.get_json(path, params=params or {}) or {}

    def _pages(self, path: str, params: dict) -> list[dict]:
        rows: list[dict] = []
        cursor = "MA=="
        for _ in range(200):
            page = self._get(path, {**params, "next_cursor": cursor})
            if isinstance(page, list):
                rows.extend(page)
                break
            rows.extend(page.get("data") or [])
            cursor = page.get("next_cursor")
            if not cursor or cursor == "LTE=":
                break
        return rows

    def read_rest(self, now: float) -> tuple[list, list, dict]:
        rest_open = self._pages("/data/orders", {})
        after = int(max(self.start_t, now - self.trades_h * 3600))
        rest_trades = self._pages("/data/trades", {"after": str(after)})
        listed = {str(r.get("id") or "").lower() for r in rest_open}
        ask = [cid for cid, o in self.state.orders.items()
               if o.open and cid not in listed and now - o.last_t >= GRACE_S][:50]
        rest_orders = {}
        for cid in ask:
            try:
                rest_orders[cid] = self._get(f"/data/order/{cid}")
            except Exception:
                rest_orders[cid] = {}
        return rest_open, rest_trades, rest_orders

    async def run_polls(self) -> None:
        while True:
            await asyncio.sleep(self.poll_s)
            now = time.time()
            try:
                rest_open, rest_trades, rest_orders = await asyncio.to_thread(self.read_rest, now)
            except Exception as e:
                self.poll_errors += 1
                self.files.append("polls", dict(k="poll_error", t=now, error=f"{type(e).__name__}: {str(e)[:200]}"))
                continue
            now2 = time.time()
            diffs = compare(self.state, self.gaps, rest_open, rest_trades, rest_orders, now2, self.start_t)
            new = self.persist.step(diffs)
            for d in new:
                self.files.append("state_diff", dict(t=now2, **d))
                c = self.diff_counts.setdefault(d["kind"], {"explained": 0, "unexplained": 0})
                c["explained" if d["explained"] else "unexplained"] += 1
            self.polls += 1
            self.last_poll = dict(t=now2, rest_open=len(rest_open), rest_trades=len(rest_trades),
                                  rest_orders=len(rest_orders), ws_orders=len(self.state.orders),
                                  ws_open=sum(1 for o in self.state.orders.values() if o.open),
                                  ws_fills=len(self.state.book.fills), diffs_now=len(diffs), diffs_new=len(new))
            self.files.append("polls", dict(k="poll", **self.last_poll))
            self.state.prune()
            self.gaps.prune(now2 - 24 * 3600)
            self.write_status()

    def write_status(self) -> None:
        self.files.status(dict(t=time.time(), start_t=self.start_t, ws_state=self.ws_state, connects=self.connects,
                               last_pong=self.last_pong, gaps=self.gaps.spans[-50:], polls=self.polls,
                               poll_errors=self.poll_errors, last_poll=self.last_poll, counts=self.state.counts,
                               diffs=self.diff_counts, transient=self.persist.transient))

    async def main(self) -> None:
        self.write_status()
        await asyncio.gather(self.run_socket(), self.run_polls())


# ---- report -----------------------------------------------------------------------------------------------------------
def report(root: Path) -> dict:
    out: dict = {"kinds": {}, "unexplained": [], "days": []}
    for p in sorted((root / "log").glob("state_diff_*.jsonl")):
        out["days"].append(p.stem.split("_")[-1])
        for line in p.read_text().splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            c = out["kinds"].setdefault(d["kind"], {"explained": 0, "unexplained": 0})
            c["explained" if d.get("explained") else "unexplained"] += 1
            if not d.get("explained"):
                out["unexplained"].append(d)
    try:
        st = json.loads((root / "status.json").read_text())
        out["status"] = {k: st.get(k) for k in ("start_t", "ws_state", "connects", "polls", "poll_errors", "counts",
                                                  "transient")}
        out["status"]["gap_count"] = len(st.get("gaps") or [])
    except (OSError, ValueError):
        pass
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user-id", default=os.getenv("GUARD_USER_ID"))
    ap.add_argument("--wallet", default=os.getenv("GUARD_WALLET"))
    ap.add_argument("--root", default=str(Path.home() / "engine-shadow"))
    ap.add_argument("--poll-s", type=float, default=60.0)
    ap.add_argument("--trades-h", type=float, default=6.0)
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root)
    if a.report:
        print(json.dumps(report(root), indent=1, default=str))
        return
    if not a.user_id or not a.wallet:
        raise SystemExit("--user-id and --wallet are necessary")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        from dotenv import load_dotenv
        load_dotenv(Path.home() / ".pg_profiler_env")
    except ImportError:
        pass
    from _clients.polymarket_api_service import PolymarketAPIService
    client = PolymarketAPIService().get_authenticated_clob_client(a.user_id)
    if client is None:
        raise SystemExit("no CLOB client for this user")
    if str(client.wallet).lower() != a.wallet.lower():
        raise SystemExit(f"client wallet {client.wallet} is not {a.wallet}")
    shadow = Shadow(client, a.wallet, root, a.poll_s, a.trades_h)
    log.info("engine shadow: user-WS state for %s, root %s (read only)", a.wallet, root)
    asyncio.run(shadow.main())


if __name__ == "__main__":
    sys.exit(main())
