"""Bot registry, read model only (docs/engine_plan.md step 4). It changes no bot and no control reads it yet.

Import (each run): app bots from strategy_instance (not archived) and probe roots from the probe units (their
ExecStart flags, unit states and KILL files) into engine_bot (migration 056). A bot that is gone keeps its row with
present = false (no DELETE).

Check (each run; the day summary is the last run of the ET day): for each live bot, the old state (app: is_active;
probe: an active unit and no KILL file) against the new pause set (engine/pause.py: running = empty set):

    agree_running   old runs, set empty
    agree_paused    old off, set has a reason
    off_no_reason   old off, set empty: a stop by hand or by the owner, or a pause from before the dry wiring
                    (the KILL file marker or the bot's last stop says which)
    on_with_reason  old runs, set has a reason: a stale reason (a resume that the set did not get) -> UNEXPLAINED

    python -m engine.registry            # import + check, log to ~/engine-registry (polymarket-engine-registry.timer)
    python -m engine.registry --seed     # once: add the reasons of the pauses that exist now (KILL file markers,
                                         # the account guard state), each by its own writer
    python -m engine.registry --report [--day YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .pause import PauseSet, app_id, probe_id

ET = ZoneInfo("America/New_York")
HOME = Path(os.getenv("PROBE_HOME") or Path.home())
# The same unit patterns as deploy/box/account_guard.py LIVE_UNITS, plus the dry-run probes (paper; kept as
# not-live rows so the registry lists every bot).
UNIT_PATTERNS = ("esports-maker-probe@*", "sports-maker-probe@*", "pair-maker-probe@*", "release-probe@*",
                 "reward-probe@*", "hit-snipe-probe@*", "creation-maker-probe@*", "bls-probe@*", "bls-probe-dry@*")
# KILL file marker -> the writer that owns the pause.
MARKER_WRITER = {"account-guard": "account_guard", "account-guard-trail": "trail",
                 "account-guard-evidence": "evidence"}


# ---- import (pure parts) ----------------------------------------------------------------------------------------------
def flags(argv: str) -> dict:
    """The flags of an ExecStart command line: --x v and --x=v -> {"x": "v"}; a flag with no value -> True."""
    try:
        parts = shlex.split(argv)
    except ValueError:
        parts = argv.split()
    out: dict = {}
    i = 0
    while i < len(parts):
        p = parts[i]
        if p.startswith("--"):
            if "=" in p:
                k, v = p[2:].split("=", 1)
                out[k] = v
            elif i + 1 < len(parts) and not parts[i + 1].startswith("--"):
                out[p[2:]] = parts[i + 1]
                i += 1
            else:
                out[p[2:]] = True
        i += 1
    return out


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def kill_marker(root: Path) -> str | None:
    """None = no KILL file; else the writer marker ('by') of the file, or 'file' when it has none."""
    p = root / "KILL"
    if not p.exists():
        return None
    try:
        first = json.loads((p.read_text().splitlines() or ["{}"])[0])
        return str(first.get("by") or "file")
    except (OSError, ValueError, AttributeError):
        return "file"


def probe_bots(units: list[dict], kill: Callable[[Path], str | None] = kill_marker) -> list[dict]:
    """One bot per probe root. units: dict(name, active, argv)."""
    roots: dict[str, dict] = {}
    for u in units:
        f = flags(u.get("argv") or "")
        root = f.get("root")
        if not isinstance(root, str):
            continue
        mode = str(f.get("mode") or ("dry-run" if "dry" in u["name"] else "live"))
        b = roots.setdefault(root, dict(bot_id=probe_id(root), kind="probe", name=Path(root).name, root=root,
                                        live=mode == "live" and "dry" not in Path(root).name, units=[],
                                        active_units=[], stop_usd=None, day_cap=None, stage_usd=None,
                                        twin_id=None, settings={}))
        b["units"].append(u["name"])
        if u.get("active"):
            b["active_units"].append(u["name"])
        stop = _num(f.get("stop-usd"))
        if stop is not None:
            b["stop_usd"] = max(b["stop_usd"] or 0.0, stop)
        cap = _num(f.get("max-fills-day"))
        if cap is not None:
            b["day_cap"] = int(max(b["day_cap"] or 0, cap))
        stage = _num(f.get("cap-usd")) or _num(f.get("max-order-usd"))
        if stage is not None:
            b["stage_usd"] = stage
        b["settings"][u["name"]] = {k: v for k, v in f.items() if k not in ("root",)}
    out = []
    for b in roots.values():
        marker = kill(Path(b["root"]))
        b["kill"] = marker
        b["old_running"] = bool(b["active_units"]) and marker is None
        out.append(b)
    return out


def app_bots(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        params = r.get("updown_parameters") or {}
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except ValueError:
                params = {}
        cap = params.get("max_fills_day") if isinstance(params, dict) else None
        sid = str(r["strat_instance_id"])
        out.append(dict(bot_id=app_id(sid), kind="app", name=r.get("bot_name") or r.get("strat_name") or sid,
                        root=None, live=bool(r.get("live_trading")), units=[], active_units=[], kill=None,
                        stop_usd=_num(r.get("stop_loss")), day_cap=int(cap) if _num(cap) is not None else None,
                        stage_usd=_num(r.get("order_size_usdc")),
                        twin_id=app_id(r["twin_id"]) if r.get("twin_id") else None,
                        settings=dict(strat_name=r.get("strat_name"), strat_instance_id=sid),
                        old_running=int(r.get("is_active") or 0) == 1))
    return out


def check(bots: list[dict], pauses: PauseSet) -> list[dict]:
    """The old and new state of each live bot."""
    out = []
    for b in bots:
        if not b["live"]:
            continue
        reasons = sorted(pauses.reasons(b["bot_id"]))
        if b["old_running"]:
            kind = "on_with_reason" if reasons else "agree_running"
        else:
            kind = "agree_paused" if reasons else "off_no_reason"
        note = None
        if kind == "off_no_reason":
            if b["kind"] == "probe" and not b["active_units"]:
                note = "no active unit (stopped by hand)"
            elif b.get("kill"):
                note = f"KILL file by {b['kill']}"
            else:
                note = "is_active = 0 (stopped by hand, by the owner or before the dry wiring)"
        out.append(dict(bot_id=b["bot_id"], name=b["name"], kind=kind, old_running=b["old_running"],
                        reasons=reasons, kill=b.get("kill"), note=note,
                        unexplained=kind == "on_with_reason"))
    return out


def seed(bots: list[dict], guard_state: dict, pauses: PauseSet) -> list[tuple]:
    """The reasons of the pauses that exist now, each by its writer: KILL file markers of the probe roots, the
    account guard's paused_ids and the trail stop's paused entries."""
    added = []
    for b in bots:
        w = MARKER_WRITER.get(b.get("kill") or "")
        if b["kind"] == "probe" and w and pauses.add(b["bot_id"], w, {"seed": "KILL file"}):
            added.append((b["bot_id"], w))
    for sid in guard_state.get("paused_ids") or []:
        if pauses.add(app_id(sid), "account_guard", {"seed": "guard state"}):
            added.append((app_id(sid), "account_guard"))
    for key, e in (guard_state.get("trail") or {}).items():
        if not e.get("paused"):
            continue
        bid = app_id(key) if e.get("kind") == "app" else None
        if bid is None:
            root = next((b["root"] for b in bots if b["kind"] == "probe" and b["name"].startswith(str(key))), None)
            bid = probe_id(root) if root else None
        if bid and pauses.add(bid, "trail", {"seed": "trail state"}):
            added.append((bid, "trail"))
    return added


# ---- the box side ---------------------------------------------------------------------------------------------------
def list_units(run=subprocess.run) -> list[dict]:
    out = run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--no-pager", "--type=service",
               *UNIT_PATTERNS], capture_output=True, text=True).stdout
    units = []
    for line in out.splitlines():
        parts = line.split()
        if not parts or not parts[0].endswith(".service"):
            continue
        name = parts[0][:-len(".service")]
        show = run(["systemctl", "show", "-p", "ExecStart", "-p", "ActiveState", name], capture_output=True,
                   text=True).stdout
        m = re.search(r"argv\[\]=([^;]*)", show)
        active = "ActiveState=active" in show
        units.append(dict(name=name, active=active, argv=m.group(1).strip() if m else ""))
    return units


APP_SQL = ("SELECT strat_instance_id, strat_name, bot_name, live_trading, is_active, stop_loss, order_size_usdc, "
           "updown_parameters, twin_id FROM strategy_instance WHERE archived_at IS NULL")


def upsert(db, bots: list[dict]) -> int:
    for b in bots:
        db.execute_query(
            "INSERT INTO engine_bot (bot_id, kind, name, live, root, units, stop_usd, day_cap, stage_usd, twin_id, "
            "settings, old_running, kill_marker, present, seen_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s::jsonb, %s, %s, TRUE, NOW(), NOW()) ON CONFLICT (bot_id) DO UPDATE SET kind = "
            "EXCLUDED.kind, name = EXCLUDED.name, live = EXCLUDED.live, root = EXCLUDED.root, units = EXCLUDED.units, "
            "stop_usd = EXCLUDED.stop_usd, day_cap = EXCLUDED.day_cap, stage_usd = EXCLUDED.stage_usd, twin_id = "
            "EXCLUDED.twin_id, settings = EXCLUDED.settings, old_running = EXCLUDED.old_running, kill_marker = "
            "EXCLUDED.kill_marker, present = TRUE, seen_at = NOW(), updated_at = CASE WHEN (engine_bot.settings, "
            "engine_bot.live, engine_bot.old_running, engine_bot.kill_marker) IS DISTINCT FROM (EXCLUDED.settings, "
            "EXCLUDED.live, EXCLUDED.old_running, EXCLUDED.kill_marker) THEN NOW() ELSE engine_bot.updated_at END",
            (b["bot_id"], b["kind"], b["name"], b["live"], b.get("root"), ",".join(b.get("units") or []) or None,
             b.get("stop_usd"), b.get("day_cap"), b.get("stage_usd"), b.get("twin_id"),
             json.dumps(b.get("settings") or {}, default=str), b["old_running"], b.get("kill")))
    ids = [b["bot_id"] for b in bots]
    if ids:
        db.execute_query(f"UPDATE engine_bot SET present = FALSE, updated_at = NOW() WHERE present AND bot_id NOT IN "
                         f"({', '.join(['%s'] * len(ids))})", tuple(ids))
    return len(bots)


def _day(t: float) -> str:
    return datetime.fromtimestamp(t, ET).strftime("%Y-%m-%d")


def report(root: Path, day: str | None = None) -> dict:
    day = day or _day(time.time())
    runs, kinds, unexplained = 0, {}, {}
    try:
        lines = (root / "log" / f"check_{day}.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    last = None
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        runs += 1
        last = r
        for row in r.get("rows") or []:
            kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
            if row.get("unexplained"):
                unexplained.setdefault(row["bot_id"], dict(name=row["name"], runs=0, reasons=row["reasons"]))
                unexplained[row["bot_id"]]["runs"] += 1
    return dict(day=day, runs=runs, row_kinds=kinds, unexplained=unexplained,
                last=dict(t=last.get("t"), counts=last.get("counts"), errors=last.get("errors")) if last else None)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(HOME / "engine-registry"))
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--day")
    a = ap.parse_args(argv)
    root = Path(a.root)
    if a.report:
        print(json.dumps(report(root, a.day), indent=1, default=str))
        return
    (root / "log").mkdir(parents=True, exist_ok=True)
    try:
        from dotenv import load_dotenv
        load_dotenv(HOME / ".pg_profiler_env")
    except ImportError:
        pass
    from _core.database_service import database_service as db
    now = time.time()
    errors = []
    bots: list[dict] = []
    try:
        bots += app_bots(db.execute_query(APP_SQL, fetch_all=True) or [])
    except Exception as e:
        errors.append(f"apps: {type(e).__name__}: {str(e)[:200]}")
    try:
        bots += probe_bots(list_units())
    except Exception as e:
        errors.append(f"probes: {type(e).__name__}: {str(e)[:200]}")
    if not errors:
        upsert(db, bots)
    pauses = PauseSet(db).load()
    seeded = []
    if a.seed:
        try:
            guard = json.loads((HOME / "account-guard" / "state.json").read_text())
        except (OSError, ValueError):
            guard = {}
        seeded = seed(bots, guard, pauses)
    rows = check(bots, pauses)
    counts: dict = {}
    for r in rows:
        counts[r["kind"]] = counts.get(r["kind"], 0) + 1
    rec = dict(t=now, bots=len(bots), live=sum(1 for b in bots if b["live"]), counts=counts, errors=errors,
               seeded=seeded, rows=rows)
    with open(root / "log" / f"check_{_day(now)}.jsonl", "a") as fh:
        fh.write(json.dumps(rec, default=str) + "\n")
    print(f"engine registry: {len(bots)} bots ({rec['live']} live), check {counts}"
          + (f", seeded {seeded}" if seeded else "") + (f", ERRORS {errors}" if errors else ""))
    for r in rows:
        if r["kind"] not in ("agree_running", "agree_paused"):
            print(f"  {r['kind']}: {r['name']} ({r['bot_id']}) reasons {r['reasons']} {r['note'] or ''}")


if __name__ == "__main__":
    sys.exit(main())
