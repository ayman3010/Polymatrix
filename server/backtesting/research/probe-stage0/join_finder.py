"""Stage 0 join finder: the true queue ahead of the Oct 28 live maker bids.

Read-only. Two steps:

  extract  Stream the CLOB recorder files one hour at a time. For each live bid, keep a trace of the bid level
           (our token, BUY side, our price) from send - 2 s to the bid end + 1 s: every level change, every
           snapshot of the level, and every print that can trade with our bid. Write traces.jsonl.
  analyze  Read traces.jsonl, find the join frame of each bid, and write joins_<method>.csv, q2_fills_<method>.csv and summary.json.

Usage:
  python join_finder.py --package "./data/research/maker_probe_2026-10-28" \
      --out "./data/research/probe-stage0" [--step extract|analyze|all]
"""
from __future__ import annotations

import argparse
import csv
import glob
import gzip
import heapq
import json
import math
import os
import statistics
import sys
from collections import defaultdict

import orjson

LIVE_STRAT = "094e1554-790b-45d0-bd2a-3b068337c04c"
PRE_US = 2_000_000          # trace starts this long before the send
POST_US = 1_000_000         # trace ends this long after the bid end
MAX_TRACE_US = 600_000_000  # cap for a bid with no end line
OUR_SIZE = 5.0
TOL = 0.005                 # size tolerance (sizes have 2 decimals)
MARGINS_MS = (0, 100, 300)  # window ends after the ack; 100 ms is the main one
MAIN_MARGIN_MS = 100
YOUNG_US = 1_000_000        # a level younger than 1 s at the send


def pkey(p) -> str:
    return f"{float(p):.4f}"


# ----------------------------------------------------------------------------- inputs

def load_bids(pkg: str) -> list[dict]:
    sends: dict[tuple, list[dict]] = defaultdict(list)
    acks = []
    with open(os.path.join(pkg, "derived/live_and_twin_events.jsonl"), "rb") as fh:
        for line in fh:
            e = orjson.loads(line)
            if e.get("strat_id") != LIVE_STRAT or e.get("mode") != "live":
                continue
            if e["event"] == "send":
                sends[(e["order_id"], e["token_id"], pkey(e["price"]))].append(e)
            elif e["event"] == "ack":
                acks.append(e)
    used = set()
    pairs = {}
    for a in sorted(acks, key=lambda x: x["ts_us"]):
        cands = [s for s in sends[(a["order_id"], a["token_id"], pkey(a["price"]))]
                 if s["ts_us"] <= a["ts_us"] and id(s) not in used]
        if not cands:
            continue
        s = max(cands, key=lambda x: x["ts_us"])
        used.add(id(s))
        if a.get("success") and a.get("key"):
            pairs[a["key"]] = (s, a)

    bids = []
    with open(os.path.join(pkg, "derived/bids.csv"), newline="") as fh:
        for row in csv.DictReader(fh):
            if row["bot"] != "live":
                continue
            s, a = pairs[row["key"]]
            end_us = int(row["end_us"]) if row["end_us"] else None
            bids.append({
                "key": row["key"], "order_id": row["order_id"], "market_slug": row["market_slug"],
                "token_id": row["token_id"], "price": float(row["price"]), "pk": pkey(row["price"]),
                "shown": float(row["queue_ahead_at_join"]), "send_us": s["ts_us"], "ack_us": a["ts_us"],
                "send_book_bid": s.get("book_bid"), "send_book_ask": s.get("book_ask"),
                "end_us": end_us, "end_reason": row["end_reason"],
            })
    return bids


def load_pairs(pkg: str) -> dict[str, str]:
    pair = {}
    for fn in sorted(glob.glob(os.path.join(pkg, "raw/meta_events_2026-10-28/*.jsonl.gz"))):
        with gzip.open(fn, "rb") as fh:
            for line in fh:
                try:
                    d = orjson.loads(line)["d"]
                except Exception:
                    continue
                if d.get("event") == "market" and len(d.get("tokens") or []) == 2:
                    u, dn = d["tokens"]
                    pair[u], pair[dn] = dn, u
    return pair


# ----------------------------------------------------------------------------- extract

def iter_frames(fn: str):
    with gzip.open(fn, "rb") as fh:
        for line in fh:
            try:
                o = orjson.loads(line)
            except Exception:
                continue  # cut last line
            d = o.get("d")
            if isinstance(d, (str, bytes)):
                try:
                    d = orjson.loads(d)
                except Exception:
                    continue
            r = o.get("r")
            if isinstance(d, list):
                for f in d:
                    if isinstance(f, dict):
                        yield r, f
            elif isinstance(d, dict):
                yield r, d


def extract(pkg: str, out: str) -> None:
    bids = load_bids(pkg)
    pair = load_pairs(pkg)
    tokens = {b["token_id"] for b in bids}
    paired_of = {t: pair.get(t) for t in tokens}
    watch_pair = {paired_of[t]: t for t in tokens if paired_of[t]}

    # time-triggered actions: open trace, state at send, close trace
    acts = []
    for i, b in enumerate(bids):
        end = b["end_us"] if b["end_us"] else b["ack_us"] + MAX_TRACE_US
        b["t0"] = b["send_us"] - PRE_US
        b["t1"] = max(end, b["ack_us"]) + POST_US
        acts.append((b["t0"], 0, i))
        acts.append((b["send_us"], 1, i))
        acts.append((b["t1"], 2, i))
    heapq.heapify(acts)

    book: dict[str, dict[str, float]] = defaultdict(dict)   # token -> price -> size (bid side)
    born: dict[str, dict[str, int]] = defaultdict(dict)     # token -> price -> r when the level became non-empty
    seen_book: set[str] = set()
    open_by_level: dict[tuple, set[int]] = defaultdict(set)
    open_by_token: dict[str, set[int]] = defaultdict(set)
    traces = {i: [] for i in range(len(bids))}
    at_send = {}

    def best_bid(tok):
        lv = [float(p) for p, s in book[tok].items() if s > 0]
        return max(lv) if lv else None

    def run_acts(now):
        while acts and acts[0][0] <= now:
            t, kind, i = heapq.heappop(acts)
            b = bids[i]
            lvl = (b["token_id"], b["pk"])
            if kind == 0:
                open_by_level[lvl].add(i)
                open_by_token[b["token_id"]].add(i)
                if b["token_id"] in watch_pair.values():
                    pass
            elif kind == 1:
                tok = b["token_id"]
                size = book[tok].get(b["pk"], 0.0)
                bo = born[tok].get(b["pk"])
                at_send[i] = {
                    "rec_size_at_send": size,
                    "rec_level_age_us": (b["send_us"] - bo) if (size > 0 and bo is not None) else 0,
                    "rec_age_lower_bound": bool(size > 0 and bo is not None and bo == -1),
                    "rec_best_bid_at_send": best_bid(tok),
                    "rec_book_seen": tok in seen_book,
                }
            else:
                open_by_level[lvl].discard(i)
                open_by_token[b["token_id"]].discard(i)

    files = sorted(glob.glob(os.path.join(pkg, "raw/clob_recorder_2026-10-28/clob_btc_5m_*.jsonl.gz")))
    first_t = min(b["t0"] for b in bids)
    last_t = max(b["t1"] for b in bids)
    import datetime as dt
    hours_needed = set()
    h = dt.datetime.fromtimestamp((first_t - 3_600_000_000) / 1e6, dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
    while h.timestamp() * 1e6 <= last_t:
        hours_needed.add(h.strftime("%Y%m%dT%H"))
        h += dt.timedelta(hours=1)
    files = [f for f in files if os.path.basename(f).split("_")[3] in hours_needed]
    n_frames = 0
    for fn in files:
        print("reading", os.path.basename(fn), file=sys.stderr, flush=True)
        for r, f in iter_frames(fn):
            n_frames += 1
            if r is not None:
                run_acts(r)
            et = f.get("event_type")
            if et == "price_change":
                ts = int(f.get("timestamp") or 0)
                for c in f.get("price_changes") or []:
                    tok = c.get("asset_id")
                    if tok not in tokens or c.get("side") != "BUY":
                        continue
                    pk = pkey(c["price"])
                    new = float(c["size"])
                    old = book[tok].get(pk, 0.0)
                    if new > 0:
                        book[tok][pk] = new
                        if old <= 0:
                            born[tok][pk] = r
                    else:
                        book[tok].pop(pk, None)
                        born[tok].pop(pk, None)
                    for i in open_by_level.get((tok, pk), ()):
                        traces[i].append(("pc", r, ts, old, new, c.get("best_bid")))
            elif et == "book":
                tok = f.get("asset_id")
                if tok not in tokens:
                    continue
                ts = int(f.get("timestamp") or 0)
                newb = {pkey(x["price"]): float(x["size"]) for x in (f.get("bids") or []) if float(x["size"]) > 0}
                first = tok not in seen_book
                seen_book.add(tok)
                for pk in list(born[tok]):
                    if pk not in newb:
                        born[tok].pop(pk)
                for pk in newb:
                    if pk not in book[tok] or book[tok][pk] <= 0:
                        born[tok][pk] = -1 if first else r
                old_book = book[tok]
                book[tok] = newb
                for i in open_by_token.get(tok, ()):
                    pk = bids[i]["pk"]
                    traces[i].append(("bk", r, ts, old_book.get(pk, 0.0), newb.get(pk, 0.0), None))
            elif et == "last_trade_price":
                tok = f.get("asset_id")
                ts = int(f.get("timestamp") or 0)
                price = float(f.get("price") or 0)
                size = float(f.get("size") or 0)
                side = f.get("side")
                if tok in tokens:
                    for i in open_by_token.get(tok, ()):
                        traces[i].append(("tp", r, ts, price, size, side, "own"))
                if tok in watch_pair:
                    for i in open_by_token.get(watch_pair[tok], ()):
                        traces[i].append(("tp", r, ts, price, size, side, "pair"))
        # born of the first book of a token counts as unknown age; keep -1 marker as lower bound
    run_acts(10**18)

    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "traces.jsonl"), "wb") as fh:
        for i, b in enumerate(bids):
            rec = {k: v for k, v in b.items()}
            rec.update(at_send.get(i, {}))
            rec["trace"] = traces[i]
            fh.write(orjson.dumps(rec) + b"\n")
    with open(os.path.join(out, "extract_meta.json"), "w") as fh:
        json.dump({"files": [os.path.basename(f) for f in files], "frames": n_frames, "bids": len(bids)}, fh, indent=1)
    print("frames", n_frames, "bids", len(bids), file=sys.stderr)


# ----------------------------------------------------------------------------- analyze

def q(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def dist(xs):
    xs = [x for x in xs if x is not None and not (isinstance(x, float) and math.isnan(x))]
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "p25": round(q(xs, .25), 4), "median": round(q(xs, .5), 4), "p75": round(q(xs, .75), 4),
            "mean": round(statistics.fmean(xs), 4)}


def load_fills(pkg):
    out = {}
    with open(os.path.join(pkg, "derived/fills.csv"), newline="") as fh:
        for row in csv.DictReader(fh):
            if row["bot"] == "live" and row["first_fill_of_bid"] == "True":
                out[row["key"]] = row
    return out


ACK_HALF_MS = 10


def analyze(pkg: str, out: str) -> None:
    fills = load_fills(pkg)
    rows = []
    with open(os.path.join(out, "traces.jsonl"), "rb") as fh:
        for line in fh:
            rows.append(orjson.loads(line))
    allsum = {}
    for method in ("plan", "ack"):
        allsum[method] = analyze_method(rows, fills, out, method)
    allsum["method_note"] = {
        "plan": "join = a +5 change of our level received from the send to the ack + 100 ms (plan section 5.1)",
        "ack": f"join = a +5 change of our level received within {ACK_HALF_MS} ms of the ack (the exact joins of "
               "the plan method sit at ack - 4.7 to ack + 0.9 ms, quartiles); control = a window of the same length "
               "just before the send"}
    with open(os.path.join(out, "summary.json"), "w") as fh:
        json.dump(allsum, fh, indent=1, default=str)
    print(json.dumps(allsum, indent=1, default=str))


def analyze_method(rows, fills, out, method):

    joins = []
    for b in rows:
        send, ack = b["send_us"], b["ack_us"]
        tr = b["trace"]
        pcs = [t for t in tr if t[0] == "pc"]
        found = {}
        for m in MARGINS_MS:
            hi = ack + m * 1000
            found[m] = [t for t in pcs if send <= t[1] <= hi and abs((t[4] - t[3]) - OUR_SIZE) < TOL]
        # control: a window of the same length just before the send
        span = ack + MAIN_MARGIN_MS * 1000 - send
        ctrl = [t for t in pcs if send - span <= t[1] < send and abs((t[4] - t[3]) - OUR_SIZE) < TOL]
        snaps = [t for t in tr if t[0] == "bk" and send <= t[1] <= ack + MAIN_MARGIN_MS * 1000]
        if method == "plan":
            main = found[MAIN_MARGIN_MS]
        else:  # "ack": only frames received within ACK_HALF_MS of the ack
            main = [t for t in pcs if abs(t[1] - ack) <= ACK_HALF_MS * 1000 and abs((t[4] - t[3]) - OUR_SIZE) < TOL]
            ctrl = [t for t in pcs if send - 2 * ACK_HALF_MS * 1000 <= t[1] < send
                    and abs((t[4] - t[3]) - OUR_SIZE) < TOL]
        status = "exact" if len(main) == 1 else ("ambiguous" if len(main) > 1 else "not_found")
        j = main[0] if len(main) == 1 else None
        at_touch_bot = b["send_book_bid"] is not None and abs(b["price"] - b["send_book_bid"]) < 1e-9
        rbb = b.get("rec_best_bid_at_send")
        at_touch_rec = rbb is not None and abs(b["price"] - rbb) < 1e-9
        rec = {
            "key": b["key"], "market_slug": b["market_slug"], "token_id": b["token_id"], "price": b["price"],
            "send_us": send, "ack_us": ack, "post_ms": round((ack - send) / 1000, 3), "end_reason": b["end_reason"],
            "shown_at_send": b["shown"], "rec_size_at_send": b.get("rec_size_at_send"),
            "level_age_ms": round(b.get("rec_level_age_us", 0) / 1000, 1),
            "age_lower_bound": b.get("rec_age_lower_bound"),
            "young_level": b.get("rec_level_age_us", 0) < YOUNG_US,
            "at_touch_bot": at_touch_bot, "at_touch_rec": at_touch_rec,
            "status": status, "n_cand_0ms": len(found[0]), "n_cand_100ms": len(found[100]),
            "n_cand_300ms": len(found[300]), "n_ctrl": len(ctrl), "snapshots_in_window": len(snaps),
            "join_r_us": j[1] if j else None, "join_ex_ms": j[2] if j else None,
            "true_ahead": j[3] if j else None,
            "r_ratio": (j[3] / b["shown"]) if (j and b["shown"] > 0) else None,
            "r_ratio_rec": (j[3] / b["rec_size_at_send"]) if (j and b.get("rec_size_at_send")) else None,
            "send_to_join_ex_ms": round(j[2] - send / 1000, 1) if j else None,
            "send_to_join_r_ms": round((j[1] - send) / 1000, 1) if j else None,
            "join_r_minus_ack_ms": round((j[1] - ack) / 1000, 1) if j else None,
        }
        joins.append(rec)

    keys = list(joins[0].keys())
    with open(os.path.join(out, f"joins_{method}.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(joins)

    n = len(joins)
    def share(pred):
        k = sum(1 for x in joins if pred(x))
        return {"n": k, "share": round(k / n, 4)}

    def r_block(sel):
        ex = [x for x in sel if x["status"] == "exact"]
        return {"bids": len(sel), "exact": len(ex),
                "found_share_exact": round(len(ex) / len(sel), 4) if sel else None,
                "r": dist([x["r_ratio"] for x in ex]),
                "true_ahead": dist([x["true_ahead"] for x in ex]),
                "shown_at_send": dist([x["shown_at_send"] for x in ex]),
                "r_vs_recorder_size_at_send": dist([x["r_ratio_rec"] for x in ex]),
                "r_above_1.2_share": round(sum(1 for x in ex if x["r_ratio"] and x["r_ratio"] > 1.2) / len(ex), 4) if ex else None,
                "r_under_0.8_share": round(sum(1 for x in ex if x["r_ratio"] is not None and x["r_ratio"] < 0.8) / len(ex), 4) if ex else None}

    summary = {
        "bids": n,
        "join_status": {s: share(lambda x, s=s: x["status"] == s) for s in ("exact", "ambiguous", "not_found")},
        "found_exactly_once_by_margin_ms": {m: share(lambda x, m=m: x[f"n_cand_{m}ms"] == 1) for m in MARGINS_MS},
        "found_any_by_margin_ms": {m: share(lambda x, m=m: x[f"n_cand_{m}ms"] >= 1) for m in MARGINS_MS},
        "control_window_plus5_rate": share(lambda x: x["n_ctrl"] >= 1),
        "not_found_with_snapshot_in_window": share(lambda x: x["status"] == "not_found" and x["snapshots_in_window"] > 0),
        "r_all": r_block(joins),
        "r_by_age": {"young_lt_1s": r_block([x for x in joins if x["young_level"]]),
                     "old_ge_1s": r_block([x for x in joins if not x["young_level"]])},
        "r_by_touch_bot_book": {"at_best_bid": r_block([x for x in joins if x["at_touch_bot"]]),
                                "under_best_bid": r_block([x for x in joins if not x["at_touch_bot"]])},
        "r_by_touch_and_age": {
            f"{t}_{a}": r_block([x for x in joins if x["at_touch_bot"] == (t == "touch") and x["young_level"] == (a == "young")])
            for t in ("touch", "under") for a in ("young", "old")},
        "r_shown_zero_exact": sum(1 for x in joins if x["status"] == "exact" and x["shown_at_send"] == 0),
        "send_to_join_exchange_ms": dist([x["send_to_join_ex_ms"] for x in joins if x["status"] == "exact"]),
        "send_to_join_receive_ms": dist([x["send_to_join_r_ms"] for x in joins if x["status"] == "exact"]),
        "join_receive_minus_ack_ms": dist([x["join_r_minus_ack_ms"] for x in joins if x["status"] == "exact"]),
        "post_ms": dist([x["post_ms"] for x in joins]),
    }

    # --------------------------------------------------------------- Q2
    by_key = {b["key"]: b for b in rows}
    jby = {x["key"]: x for x in joins}
    q2 = []
    for key, f in fills.items():
        b, j = by_key.get(key), jby.get(key)
        if b is None or j is None:
            continue
        through = f["print_through"] == "True"
        p = b["price"]
        rec = {"key": key, "price": p, "at_touch_bot": j["at_touch_bot"], "print_through": f["print_through"],
               "join_status": j["status"], "shown_at_send": j["shown_at_send"], "true_ahead": j["true_ahead"]}
        if j["status"] != "exact" or not f["print_exchange_ms"]:
            rec["q2_ok"] = False
            q2.append(rec)
            continue
        jr, jex = j["join_r_us"], j["join_ex_ms"]
        end_ms = int(f["print_exchange_ms"])
        poll_ms = int(f["poll_before_us"]) // 1000
        prints_at, prints_lo = 0.0, 0.0
        drops = 0.0
        for t in b["trace"]:
            if t[0] == "tp":
                _, r, ts, price, size, side, role = t
                at_price = (role == "own" and side == "SELL" and abs(price - p) < 1e-9) or \
                           (role == "pair" and side == "BUY" and abs(price - (1 - p)) < 1e-9)
                if at_price and r > jr and ts <= end_ms:
                    prints_at += size
                    if ts <= poll_ms:
                        prints_lo += size
            elif t[0] == "pc":
                _, r, ts, old, new, _bb = t
                if r > jr and ts <= end_ms and new < old:
                    drops += old - new
        A = j["true_ahead"]
        prints_ahead = min(A, max(0.0, prints_at - OUR_SIZE))
        cancels_ahead = A - prints_ahead
        rec.update({"q2_ok": True, "prints_at_price_join_to_fill": prints_at,
                    "prints_at_price_before_poll": prints_lo,
                    "level_drops_join_to_fill": round(drops, 2),
                    "drops_not_explained_by_prints": round(drops - prints_at, 2),
                    "ahead_left_by_prints": round(prints_ahead, 2), "ahead_left_by_cancels": round(cancels_ahead, 2),
                    "cancel_share_of_ahead": round(cancels_ahead / A, 4) if A > 0 else None,
                    "cancel_share_lo_prints": round((A - min(A, prints_lo)) / A, 4) if A > 0 else None})
        q2.append(rec)
    qkeys = sorted({k for r in q2 for k in r}, key=lambda k: list(q2[0].keys()).index(k) if k in q2[0] else 99)
    with open(os.path.join(out, f"q2_fills_{method}.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=qkeys)
        w.writeheader()
        w.writerows(q2)

    def q2_block(sel):
        ok = [x for x in sel if x.get("q2_ok")]
        A = sum(x["true_ahead"] for x in ok)
        c = sum(x["ahead_left_by_cancels"] for x in ok)
        return {"fills": len(sel), "with_exact_join_and_print": len(ok),
                "cancel_share_of_ahead_per_fill": dist([x["cancel_share_of_ahead"] for x in ok]),
                "cancel_share_upper_bound_prints_before_poll": dist([x["cancel_share_lo_prints"] for x in ok]),
                "pooled_ahead_shares": round(A, 2), "pooled_left_by_cancels": round(c, 2),
                "pooled_cancel_share": round(c / A, 4) if A > 0 else None,
                "fills_ahead_zero": sum(1 for x in ok if x["true_ahead"] == 0),
                "fills_cancel_share_ge_0.5": sum(1 for x in ok if (x["cancel_share_of_ahead"] or 0) >= 0.5)}

    summary["q2"] = {
        "first_fills": len(q2),
        "touch_not_through": q2_block([x for x in q2 if x["at_touch_bot"] and x["print_through"] == "False"]),
        "all_not_through": q2_block([x for x in q2 if x["print_through"] == "False"]),
        "touch_all": q2_block([x for x in q2 if x["at_touch_bot"]]),
    }
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", default="./data/research/maker_probe_2026-10-28")
    ap.add_argument("--out", default="./data/research/probe-stage0")
    ap.add_argument("--step", default="all", choices=["extract", "analyze", "all"])
    a = ap.parse_args()
    if a.step in ("extract", "all"):
        extract(a.package, a.out)
    if a.step in ("analyze", "all"):
        analyze(a.package, a.out)


if __name__ == "__main__":
    main()
