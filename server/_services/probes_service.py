"""Probes tab of the Bots page: reads probe_state and probe_order (filled by deploy/box/probe_sync.py).

The bot worker does not import this module (deploy/box/auto_deploy.sh does not restart the worker for it).
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

STATES = "SELECT * FROM probe_state ORDER BY name, mode"
ORDERS = """
    SELECT order_id, posted_at, slug, market, outcome, price, shares, usd, status, end_reason, filled_at,
           fill_shares, cost, payout, pnl, settled_at
    FROM probe_order WHERE name = %s AND mode = %s
    ORDER BY posted_at DESC LIMIT %s
"""
PNL = """
    SELECT mode, settled_at, pnl FROM probe_order
    WHERE name = %s AND status = 'filled' AND pnl IS NOT NULL AND settled_at IS NOT NULL
    ORDER BY settled_at, order_id
"""
SKIP = {"name", "mode", "label", "family", "unit", "twin"}


def _json(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def _row(r: dict) -> dict:
    return {k: _json(v) for k, v in r.items()}


class ProbesService:
    def __init__(self, db):
        self.db = db

    def probes(self) -> list:
        """One entry per probe: the live row and the paper twin row (dry-run), when one exists."""
        out: dict[str, dict] = {}
        for r in self.db.execute_query(STATES, fetch_all=True) or []:
            p = out.setdefault(r["name"], dict(name=r["name"], label=r["label"], family=r["family"], live=None, twin=None))
            side = "live" if r["mode"] == "live" else "twin"
            p[side] = dict({k: _json(v) for k, v in r.items() if k not in SKIP}, mode=r["mode"], unit=r["unit"])
        order = {"active": 0}
        return sorted(out.values(), key=lambda p: (order.get(((p["live"] or p["twin"]) or {}).get("unit_state"), 1),
                                                   p["label"]))

    def orders(self, name: str, mode: str, limit: int = 2000) -> list:
        return [_row(r) for r in self.db.execute_query(ORDERS, (name, mode, limit), fetch_all=True) or []]

    def pnl(self, name: str) -> dict:
        """Cumulative settled P&L by settle time, per mode: {mode: [{t, pnl}]}."""
        series: dict[str, list] = {}
        total: dict[str, float] = {}
        for r in self.db.execute_query(PNL, (name,), fetch_all=True) or []:
            m = r["mode"]
            total[m] = round(total.get(m, 0.0) + float(r["pnl"]), 6)
            series.setdefault(m, []).append(dict(t=r["settled_at"].isoformat(), pnl=total[m]))
        return series
