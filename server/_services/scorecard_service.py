"""Scorecard tab of the Bots page: what each live bot made per US Eastern day, checked against the wallet.

Sources: the live app bots (future_orders of strategy_instance rows with live_trading), the live probes
(probe_state / probe_order, filled by deploy/box/probe_sync.py), the wallet on data-api v2 (/activity and /positions),
and on the box the account guard files (evidence check of control 3, the pause events).
deploy/box/scorecard_job.py writes bot_scorecard each 15 min; GET /api/scorecard reads it and adds the database part
again at the time of the call. The bot worker does not import this module (auto_deploy.sh does not restart it).

Per bot and ET day:
    fills, staked     the fills of the day (fill time), the USD cost
    settled P&L       the fills that settled on the day (settle time)
    rebate            app: rebate_usdc; probe: rebate estimate of the probe log
    open cost/value   open fills at the last run of the day, value at the data-api position price
    wallet staked     wallet BUY USDC on the bot's markets on the day (activity TRADE)
    wallet P&L        realized + unrealized P&L of the wallet positions of the markets that the bot settled on the day
    flag              |gap| > 0.50 USD, or a market that two bots trade (the wallet cannot split it)
"""
from __future__ import annotations

import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
WALLET = os.getenv("SCORECARD_WALLET", "").strip()
GAP_USD = 0.50
DAYS = 7

APP_BOTS = """
    SELECT strat_instance_id AS key, COALESCE(bot_name, strat_name) AS name, is_active
    FROM strategy_instance WHERE live_trading AND archived_at IS NULL
"""
APP_FILLS = """
    SELECT fo.strat_id AS key, EXTRACT(EPOCH FROM COALESCE(fo.triggered_at, fo.updated_at)) AS t_fill,
           fo.making_amount AS cost, fo.taking_amount AS shares, fo.pnl,
           EXTRACT(EPOCH FROM fo.settled_at) AS t_settle, fo.rebate_usdc AS rebate,
           fo.token_id AS token, fo.condition_id AS cid, fo.outcome
    FROM future_orders fo JOIN strategy_instance si ON si.strat_instance_id = fo.strat_id
    WHERE si.live_trading AND fo.status = 'filled' AND fo.making_amount IS NOT NULL AND fo.taking_amount IS NOT NULL
      AND COALESCE(fo.order_id, '') NOT LIKE 'paper-%%'
      AND (COALESCE(fo.triggered_at, fo.updated_at) >= %s OR fo.settled_at >= %s OR fo.pnl IS NULL)
"""
PROBE_BOTS = """
    SELECT name AS key, label AS name, unit_state, stopped FROM probe_state
    WHERE mode = 'live' AND family <> 'guard'
"""
PROBE_FILLS = """
    SELECT name AS key, EXTRACT(EPOCH FROM filled_at) AS t_fill, cost, fill_shares AS shares, pnl,
           EXTRACT(EPOCH FROM settled_at) AS t_settle, rebate, token, cid, outcome
    FROM probe_order
    WHERE mode = 'live' AND status = 'filled' AND cost IS NOT NULL
      AND (filled_at >= %s OR settled_at >= %s OR pnl IS NULL)
"""


def _f(v):
    if v is None:
        return None
    return float(v) if isinstance(v, (Decimal, int, float)) else float(v)


def et_day(t: float) -> date:
    return datetime.fromtimestamp(t, ET).date()


def window(now: float, days: int = DAYS) -> list:
    """The ET days of the view, newest first: today and the days - 1 before it."""
    today = et_day(now)
    return [today - timedelta(days=i) for i in range(days)]


def window_start(now: float, days: int = DAYS) -> datetime:
    first = window(now, days)[-1]
    return datetime(first.year, first.month, first.day, tzinfo=ET).astimezone(timezone.utc)


# ---- inputs -----------------------------------------------------------------------------------------------------------
def load_db(db, now: float, days: int = DAYS) -> tuple[list, list]:
    """(bots, fills) of the live app bots and the live probes, from the database."""
    start = window_start(now, days).replace(tzinfo=None)
    bots = [dict(r, kind="app", key=str(r["key"]), active=bool(r["is_active"]))
            for r in db.execute_query(APP_BOTS, fetch_all=True) or []]
    bots += [dict(r, kind="probe") for r in db.execute_query(PROBE_BOTS, fetch_all=True) or []]
    fills = [dict(r, key=str(r["key"])) for r in db.execute_query(APP_FILLS, (start, start), fetch_all=True) or []]
    start_tz = window_start(now, days)
    fills += [dict(r) for r in db.execute_query(PROBE_FILLS, (start_tz, start_tz), fetch_all=True) or []]
    for f in fills:
        for k in ("t_fill", "cost", "shares", "pnl", "t_settle", "rebate"):
            f[k] = _f(f.get(k))
    return bots, fills


def load_wallet(now: float, days: int = DAYS, api=None) -> tuple[list, list]:
    """(positions, activity) of the trading wallet from data-api v2. Raises on a failed read."""
    if not WALLET:
        raise ValueError("Set SCORECARD_WALLET to enable wallet reconciliation.")
    if api is None:
        from _clients.polymarket_api_service import PolymarketAPIService as api
    positions = api.get_all_positions(WALLET) + api.get_all_closed_positions(WALLET)
    start = int(window_start(now, days).timestamp())
    activity, offset = [], 0
    while True:
        rows = api.get_user_activity(WALLET, limit=1000, offset=offset, start=start, sort_direction="ASC",
                                     raise_on_error=True)
        activity += rows
        if len(rows) < 1000 or offset > 20000:
            break
        offset += 1000
    return positions, activity


# ---- pause state ------------------------------------------------------------------------------------------------------
def app_pause_reason(key: str, events: list) -> str:
    """Reason of the last real (not dry) guard event that names this app bot."""
    for e in reversed(events):
        if e.get("dry"):
            continue
        k = e.get("k")
        if k in ("trail_pause", "evidence_pause") and e.get("key") == key:
            if k == "trail_pause":
                return f"drawdown stop: P {e.get('p', 0):+.2f}, M {e.get('m', 0):.2f}"
            return f"evidence check: t {e.get('t_stat', 0):.2f}" if e.get("t_stat") is not None else "evidence check"
        if k == "event" and e.get("action") in ("pause", "stop") and any(b.get("id") == key for b in e.get("bots") or []):
            return f"account guard {e['action']}"
    return "stopped (not by the guard)"


def pause_state(bot: dict, events: list) -> tuple[bool, str | None]:
    if bot["kind"] == "app":
        return (False, None) if bot.get("active") else (True, app_pause_reason(bot["key"], events))
    if bot.get("unit_state") != "active":
        return True, bot.get("stopped") or f"unit {bot.get('unit_state')}"
    if bot.get("stopped"):
        return True, bot["stopped"]
    return False, None


# ---- the build (pure) -------------------------------------------------------------------------------------------------
def _pos_maps(positions: list) -> tuple[dict, dict, dict]:
    by_asset, by_out, pnl_cid, open_cid = {}, {}, defaultdict(float), defaultdict(list)
    for p in positions:
        cid = p.get("conditionId")
        price = p.get("curPrice", p.get("currentPrice"))
        if p.get("status") != "CLOSED" and float(p.get("size") or 0) > 0:
            by_asset[str(p.get("asset") or p.get("tokenId"))] = price
            by_out[(cid, str(p.get("outcome") or "").lower())] = price
            open_cid[cid].append(price)
        pnl_cid[cid] += float(p.get("realizedPnl") or 0) + float(p.get("unrealizedPnl") or 0)
    for cid, prices in open_cid.items():                  # a fill with no token and no outcome: the one open side
        if len(prices) == 1:
            by_out[(cid, "")] = prices[0]
    return by_asset, by_out, pnl_cid


def build(now: float, bots: list, fills: list, positions: list | None, activity: list | None,
          evidence: dict | None = None, events: list | None = None, days: int = DAYS) -> dict:
    """Rows of bot_scorecard by (bot_key, day). Box-only fields (marks, markout, cap, pause) go on today's row."""
    view = window(now, days)
    today, in_view = view[0], set(view)
    names = {b["key"]: b for b in bots}
    rows: dict = {}

    def row(key, day, kind=None, name=None):
        r = rows.get((key, day))
        if r is None:
            b = names.get(key, {})
            r = rows[(key, day)] = dict(bot_key=key, day=day, kind=kind or b.get("kind", "other"),
                                        name=name or b.get("name") or key, fills=0, staked=0.0, settled_pnl=0.0,
                                        rebate=0.0, settled_cids=set())
        return r

    by_asset, by_out, pnl_cid = _pos_maps(positions or [])
    cid_bots = defaultdict(set)
    open_cost, open_value, open_missing = defaultdict(float), defaultdict(float), defaultdict(int)
    for f in fills:
        if f["key"] not in names:
            continue
        if f.get("cid"):
            cid_bots[f["cid"]].add(f["key"])
        if f.get("t_fill"):
            d = et_day(f["t_fill"])
            if d in in_view:
                r = row(f["key"], d)
                r["fills"] += 1
                r["staked"] += f["cost"] or 0
                r["rebate"] += f.get("rebate") or 0
        if f.get("pnl") is not None and f.get("t_settle"):
            d = et_day(f["t_settle"])
            if d in in_view:
                r = row(f["key"], d)
                r["settled_pnl"] += f["pnl"]
                if f.get("cid"):
                    r["settled_cids"].add(f["cid"])
        elif f.get("pnl") is None:
            price = by_asset.get(str(f.get("token"))) if f.get("token") else None
            if price is None:
                price = by_out.get((f.get("cid"), str(f.get("outcome") or "").lower()))
            open_cost[f["key"]] += f["cost"] or 0
            if price is None:
                open_missing[f["key"]] += 1
            else:
                open_value[f["key"]] += (f["shares"] or 0) * float(price)

    seen = {k for k, _ in rows} | {k for k, v in open_cost.items() if v}
    for b in bots:                       # each running bot, and each bot with fills in the view, has a row today
        paused, why = pause_state(b, events or [])
        if paused and b["key"] not in seen:
            continue
        r = row(b["key"], today)
        ev = (evidence or {}).get(b["key"]) or {}
        r.update(open_cost=round(open_cost[b["key"]], 6),
                 open_value=None if open_missing[b["key"]] else round(open_value[b["key"]], 6),
                 markout_mean=ev.get("mean"), markout_se=ev.get("se"), markout_n=ev.get("n"),
                 markout_horizon=ev.get("horizon"), fills_today=ev.get("fills_today"), day_cap=ev.get("day_cap"),
                 paused=paused, pause_reason=why)

    if activity is not None:
        buys = defaultdict(float)
        for a in activity:
            t = a.get("timestamp")
            if not t:
                continue
            d = et_day(float(t))
            if d not in in_view:
                continue
            typ, usd = a.get("type"), float(a.get("usdcSize") or 0)
            if typ == "TRADE" and a.get("side") == "BUY":
                owners = cid_bots.get(a.get("conditionId")) or set()
                if len(owners) == 1:
                    owner = next(iter(owners))
                    row(owner, d)                      # a wallet buy with no fill of ours on the day still shows
                    buys[(owner, d)] += usd
                elif not owners:
                    row("_other", d, "other", "Other wallet trades")
                    buys[("_other", d)] += usd
                else:
                    buys[(tuple(sorted(owners)), d)] += usd
            if typ in ("MAKER_REBATE", "REWARD"):
                row("_wallet", d, "wallet", "Wallet rebates and rewards")["rebate"] += usd
        for (key, d), r in list(rows.items()):
            if r["kind"] in ("wallet",):
                continue
            r["wallet_staked"] = round(buys.get((key, d), 0.0), 6)
            if r["kind"] == "other":
                continue
            shared = [c for c in r["settled_cids"] if len(cid_bots[c]) > 1]
            r["wallet_pnl"] = round(sum(pnl_cid.get(c, 0.0) for c in r["settled_cids"]), 6) if positions else None
            r["gap_staked"] = round(r["wallet_staked"] - r["staked"], 6)
            r["gap_pnl"] = None if r["wallet_pnl"] is None else round(r["wallet_pnl"] - r["settled_pnl"], 6)
            flags = []
            if abs(r["gap_staked"]) > GAP_USD:
                flags.append(f"staked gap {r['gap_staked']:+.2f}")
            if r["gap_pnl"] is not None and abs(r["gap_pnl"]) > GAP_USD:
                flags.append(f"P&L gap {r['gap_pnl']:+.2f}")
            if shared:
                flags.append(f"{len(shared)} shared markets")
            r["flag"] = "; ".join(flags) or None

    for r in rows.values():
        r.pop("settled_cids", None)
        for k in ("staked", "settled_pnl", "rebate"):
            r[k] = round(r[k], 6)
    return rows


# ---- storage ----------------------------------------------------------------------------------------------------------
COLS = ["kind", "name", "fills", "staked", "settled_pnl", "rebate", "open_cost", "open_value", "markout_mean",
        "markout_se", "markout_n", "markout_horizon", "fills_today", "day_cap", "paused", "pause_reason",
        "wallet_staked", "wallet_pnl", "gap_staked", "gap_pnl", "flag"]
KEEP_OLD = {"open_cost", "open_value", "markout_mean", "markout_se", "markout_n", "markout_horizon", "fills_today",
            "day_cap", "paused", "pause_reason", "wallet_staked", "wallet_pnl", "gap_staked", "gap_pnl", "flag"}


def upsert(db, rows: dict) -> int:
    """Insert or update each row; a missing (None) box-only field keeps its stored value (the last run of that day)."""
    sql = (f"INSERT INTO bot_scorecard (bot_key, day, {', '.join(COLS)}, updated_at) "
           f"VALUES ({', '.join(['%s'] * (len(COLS) + 2))}, NOW()) ON CONFLICT (bot_key, day) DO UPDATE SET "
           + ", ".join(f"{c} = COALESCE(EXCLUDED.{c}, bot_scorecard.{c})" if c in KEEP_OLD else f"{c} = EXCLUDED.{c}"
                       for c in COLS) + ", updated_at = NOW()")
    for r in rows.values():
        db.execute_query(sql, tuple([r["bot_key"], r["day"]] + [r.get(c) for c in COLS]))
    return len(rows)


STORED = "SELECT * FROM bot_scorecard WHERE day >= %s ORDER BY day DESC, kind, name"


class ScorecardService:
    def __init__(self, db):
        self.db = db

    def view(self, now: float, days: int = DAYS) -> dict:
        """Stored rows of the last `days` ET days, with the database part (fills, staked, settled P&L, rebate) built
        again now, so the numbers of the day are current between two runs of the box job."""
        first = window(now, days)[-1]
        stored = {(r["bot_key"], r["day"]): r for r in self.db.execute_query(STORED, (first,), fetch_all=True) or []}
        bots, fills = load_db(self.db, now, days)
        fresh = build(now, bots, fills, None, None, None, None, days)
        out = {}
        for key, r in stored.items():
            out[key] = {k: (_f(v) if isinstance(v, Decimal) else v) for k, v in r.items()}
        for key, r in fresh.items():
            base = out.setdefault(key, {})
            for k in ("bot_key", "day", "kind", "name", "fills", "staked", "settled_pnl"):
                base[k] = r[k]
            if base.get("kind") in ("app", "probe"):
                base["rebate"] = r["rebate"]
            if "paused" not in base or base.get("paused") is None:
                base["paused"], base["pause_reason"] = r.get("paused"), r.get("pause_reason")
        rows = []
        for r in out.values():
            r["day"] = r["day"].isoformat() if isinstance(r["day"], date) else r["day"]
            if isinstance(r.get("updated_at"), datetime):
                r["updated_at"] = r["updated_at"].isoformat()
            rows.append(r)
        rows.sort(key=lambda r: (r["day"], r.get("kind") or "", r.get("name") or ""), reverse=False)
        return dict(days=[d.isoformat() for d in window(now, days)], rows=rows)
