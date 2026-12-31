"""Report of one BLS probe log (bls_probe.py): the measurements of section 3.1 of the v2 mechanism note.

    python bls_report.py ~/bls-probe-live/release_jolts-2026-10_<run>.jsonl.gz [--json out.json] [--gamma]

Per release: seconds from T to the first answer of each address, to the first answer that names the target month and
to the number; the plan; each order (decision, send and answer times, fill price and shares, or the kill); the paper
twin of each order; the first rival informed print after T; the markouts and the P&L split.

Definitions (note v2, amendment 1):
- Book replay: the full-depth snapshot at T - 30 s, then every logged CLOB frame in local receive order.
- Paper twin: the same FAK BUY (amount, limit) on the replayed book at t_twin. Live order: t_twin = send + half the
  time from send to answer (the one-way delay; no taker hold on these markets). Dry run and cap-stopped candidates:
  t_twin = decision + twin_delay_ms of the run. A sensitivity twin at t_twin + 500 ms is also given.
- Markouts (cents per share, after the taker fee f p (1 - p)): token mid at t + 1, 5, 30, 60 s less the price. Live
  fills use the live price at the answer time; twin fills use the twin price at t_twin. An order with 0 shares has no
  markout. A horizon after the last frame is `None` and the order is flagged `truncated`.
- P&L split of a live fill at 60 s: spread (mid at the decision less the price), move (mid at 60 s less the mid at
  the decision), fee (minus f p (1 - p)), rebate (0: takers get no rebate). spread + move + fee = the 60 s markout.
- Settlement: with --gamma, 1 or 0 from the Gamma `outcomePrices` of a closed market (else `open`); without it,
  `settle_if_right` assumes the number is right.
- First rival informed print: the first `last_trade_price` after T on the informed side (a buy of the winner or a sell
  of a loser) that earns 1c per share or more after the fee, whose price was a level of the book at T - 1 s (it took
  a stale quote), and that is not one of our fills (same token, after our send, same size within 0.01 share).
"""
from __future__ import annotations

import argparse
import copy
import json
import zlib
from decimal import Decimal
from pathlib import Path

H = (1, 5, 30, 60)
SENSITIVITY_MS = 500.0


def read(path: str) -> list:
    """All lines, also of a log that is still open (no gzip trailer yet)."""
    raw = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(Path(path).read_bytes())
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def fee_ps(p: float, f: float) -> float:
    return f * p * (1 - p)


class Books:
    def __init__(self):
        self.b: dict = {}

    def snap(self, books: dict) -> None:
        for t, bk in (books or {}).items():
            if bk:
                self.b[t] = dict(b={float(p): float(s) for p, s in bk.get("bids") or []},
                                 a={float(p): float(s) for p, s in bk.get("asks") or []})

    def apply(self, m: dict) -> None:
        kind = m.get("event_type")
        if kind == "book":
            self.b[m.get("asset_id")] = dict(b={float(x["price"]): float(x["size"]) for x in m.get("bids") or []},
                                             a={float(x["price"]): float(x["size"]) for x in m.get("asks") or []})
        elif kind == "price_change":
            for c in m.get("price_changes") or []:
                bk = self.b.get(c.get("asset_id"))
                if bk is None:
                    continue
                side = bk["b"] if c.get("side") == "BUY" else bk["a"]
                p, s = float(c.get("price")), float(c.get("size") or 0)
                if s == 0:
                    side.pop(p, None)
                else:
                    side[p] = s

    def mid(self, token: str):
        bk = self.b.get(token)
        if not bk or not bk["b"] or not bk["a"]:
            return None
        return round((max(bk["b"]) + min(bk["a"])) / 2, 4)

    def fill(self, token: str, usd: float, limit: float) -> dict:
        """A FAK BUY of `usd` at `limit` on the asks of the token."""
        spent = shares = 0.0
        for px, size in sorted((self.b.get(token) or {}).get("a", {}).items()):
            if px > limit + 1e-9:
                break
            take = min(size, (usd - spent) / px)
            if take <= 1e-12:
                break
            spent += take * px
            shares += take
        return dict(usd=round(spent, 4), shares=round(shares, 4),
                    price=round(spent / shares, 4) if shares > 1e-9 else None)


def winners(events: list, values: dict) -> dict:
    """token -> True (wins if the number is right) / False, from the event ranges and the number."""
    out = {}
    for ev in events:
        v = values.get(ev["metric"])
        if v is None:
            continue
        v = Decimal(v)
        for m in ev["markets"]:
            r = m.get("range")
            if not r:
                continue
            lo, hi = Decimal(r[0]), Decimal(r[1])
            yes_wins = lo <= v <= hi
            out[m["yes"]], out[m["no"]] = yes_wins, not yes_wins
    return out


def informed_profit(buy: bool, wins: bool, p: float, f: float) -> float | None:
    """Profit per share of an informed print (note 2): a buy of the winner earns 1 - p - fee; a sell of a loser
    earns p - fee. None when the print is not on the informed side."""
    if buy and wins:
        return 1 - p - fee_ps(p, f)
    if not buy and not wins:
        return p - fee_ps(p, f)
    return None


def gamma_outcomes(slugs: list) -> dict:
    """condition id -> (yes payout, no payout) of closed markets, from Gamma."""
    import urllib.parse
    import urllib.request
    out = {}
    for slug in slugs:
        req = urllib.request.Request("https://gamma-api.polymarket.com/events?" + urllib.parse.urlencode({"slug": slug}),
                                     headers={"User-Agent": "release-report/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            ev = json.loads(r.read())
        for m in (ev[0].get("markets") if ev else None) or []:
            if not m.get("closed"):
                continue
            try:
                px = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
            except ValueError:
                continue
            if len(px) == 2 and max(px) >= 0.99:
                out[m.get("conditionId")] = (round(px[0]), round(px[1]))
    return out


def report(lines: list, outcomes: dict | None = None) -> dict:
    start = next(x for x in lines if x["k"] == "start")
    t_rel = float(start["t_release"])
    twin_delay = float(start.get("twin_delay_ms") or 12.0) / 1e3
    s = lambda us: None if us is None else round(us / 1e6 - t_rel, 3)  # noqa: E731
    paths: dict = {}
    for x in (x for x in lines if x["k"] == "poll"):
        p = paths.setdefault(x["path"], dict(polls=0, first_200=None, first_new=None, first_number=None, statuses={},
                                             last_old_send=None, first_new_send=None, first_new_ttfb=None))
        p["polls"] += 1
        p["statuses"][str(x["status"])] = p["statuses"].get(str(x["status"]), 0) + 1
        if x.get("phase") == "before":                 # the warm request (the state before the release)
            continue
        if x["status"] == 200 and p["first_200"] is None:
            p["first_200"] = x["s_after"]
        if x.get("month_ok") and p["first_new"] is None:
            p["first_new"] = x["s_after"]
            p["first_new_send"], p["first_new_ttfb"] = s(x.get("send")), s(x.get("ttfb"))
        if not x.get("month_ok") and p["first_new"] is None:
            p["last_old_send"] = s(x.get("send"))
        if x.get("values") and p["first_number"] is None:
            p["first_number"] = x["s_after"]
    number = next((x for x in lines if x["k"] == "number"), None)
    events = [x for x in lines if x["k"] == "event"]
    win = winners(events, number["values"]) if number else {}
    fee_of, token_of, cid_of = {}, {}, {}
    for ev in events:
        for m in ev["markets"]:
            for side, tok in (("YES", m["yes"]), ("NO", m["no"])):
                fee_of[tok] = float(m.get("fee") if m.get("fee") is not None else 0.05)
                token_of[(m["q"], side)] = tok
                cid_of[tok] = m.get("cid")
    snap0 = next((x for x in lines if x["k"] == "snap" and x.get("at") == -30), None)
    timeline = sorted(((x["r"], x["m"]) for x in lines if x["k"] == "f"), key=lambda z: z[0])
    last_frame = timeline[-1][0] / 1e6 if timeline else t_rel

    # -- orders --------------------------------------------------------------------------------------------------------
    orders = []
    for x in (x for x in lines if x["k"] == "order"):
        tok = token_of.get((x["q"], x["side"]))
        decided = x.get("s_after_release")
        o = dict(q=x["q"], side=x["side"], token=tok, ask=x["ask"], limit=x["limit"], amount=x["amount"],
                 edge=x["edge"], mode=x.get("mode"), paper_only=x.get("paper_only"), why=x.get("why"),
                 decided=decided, paper_at_decision=x.get("paper"), fee=fee_of.get(tok, 0.05))
        live = bool(x.get("send"))
        if live:
            o.update(send=s(x["send"]), answer=s(x["recv"]), post_ms=x.get("post_ms"), error=x.get("error"),
                     order_id=x.get("order_id"))
            a = x.get("answer") or {}
            spent, shares = (float(a.get("makingAmount") or 0), float(a.get("takingAmount") or 0)) \
                if a.get("success") else (0.0, 0.0)
            o["fill"] = dict(usd=spent, shares=shares, price=round(spent / shares, 4) if shares > 1e-9 else None)
            o["t_twin"] = round((o["send"] + o["answer"]) / 2, 4) if o["answer"] is not None else o["send"]
        else:
            o["t_twin"] = round(decided + twin_delay, 4) if decided is not None else None
        orders.append(o)

    # -- one replay: twin fills, mids for markouts, the book at T - 1 s, rival prints ------------------------------
    books = Books()
    if snap0:
        books.snap(snap0["books"])
    wants = []                                         # (abs time, kind, order index, horizon)
    for i, o in enumerate(orders):
        if o["t_twin"] is not None:
            wants.append((t_rel + o["t_twin"], "twin", i, 0))
            wants.append((t_rel + o["t_twin"] + SENSITIVITY_MS / 1e3, "twin_slow", i, 0))
        if o["decided"] is not None:
            wants.append((t_rel + o["decided"], "mid_decision", i, 0))
    wants.append((t_rel - 1.0, "book_t_minus_1", -1, 0))
    wants.sort(key=lambda z: z[0])
    marks = []                                         # filled later, once the fill times are known
    book_tm1: dict = {}
    rival, ours = None, [(o["token"], t_rel + o["send"], o["fill"]["shares"]) for o in orders
                         if o.get("fill") and o["fill"]["shares"] > 0]

    def run_wants(r_s: float, k: int, items: list) -> int:
        while k < len(items) and items[k][0] <= r_s:
            t, kind, i, h = items[k]
            if kind == "book_t_minus_1":
                book_tm1.update(copy.deepcopy(books.b))
            elif kind == "mid_decision":
                orders[i]["mid_decision"] = books.mid(orders[i]["token"]) if orders[i]["token"] else None
            elif kind in ("twin", "twin_slow"):
                o = orders[i]
                orders[i][kind] = books.fill(o["token"], o["amount"], o["limit"]) if o["token"] else None
            elif kind == "mark":
                o, tag = i
                tok = o["token"]
                mid = books.mid(tok) if tok else None
                o.setdefault(f"markout_{tag}_c", {})[f"{h}s"] = mid
            k += 1
        return k

    k = 0
    for r, m in timeline + [(10 ** 18, {})]:
        k = run_wants(r / 1e6, k, wants)
        if not m:
            break
        if rival is None and r / 1e6 >= t_rel and m.get("event_type") == "last_trade_price" and m.get("asset_id") in win:
            tok, buy = m["asset_id"], m.get("side") == "BUY"
            p, size = float(m.get("price") or 0), float(m.get("size") or 0)
            gain = informed_profit(buy, win[tok], p, fee_of.get(tok, 0.05))
            level = (book_tm1.get(tok) or {}).get("a" if buy else "b", {})
            mine = any(t == tok and r / 1e6 >= ts and abs(size - q) < 0.01 for t, ts, q in ours)
            if gain is not None and gain >= 0.01 and p in level and not mine:
                rival = dict(s_after=s(r), asset=tok, side=m.get("side"), price=p, size=size,
                             profit_per_share=round(gain, 4))
        books.apply(m)

    # -- markouts: a second replay, now that the fill times are known ---------------------------------------------------
    marks = []
    for i, o in enumerate(orders):
        live_fill = (o.get("fill") or {}).get("price")
        if live_fill and o.get("answer") is not None:
            o["_live"] = (o["answer"], live_fill)
        twin = o.get("twin") or {}
        if twin.get("price") and o["t_twin"] is not None:
            o["_twin"] = (o["t_twin"], twin["price"])
        for tag in ("live", "twin"):
            base = o.get(f"_{tag}")
            if base:
                for h in H:
                    marks.append((t_rel + base[0] + h, "mark", (o, tag), h))
                if tag == "live":
                    marks.append((t_rel + base[0] + 60, "mark", (o, "move"), 60))
    marks.sort(key=lambda z: z[0])
    books = Books()
    if snap0:
        books.snap(snap0["books"])
    k = 0
    for r, m in timeline + [(10 ** 18, {})]:
        k = run_wants(r / 1e6, k, marks)
        if not m:
            break
        books.apply(m)
    for o in orders:
        for tag in ("live", "twin"):
            base = o.pop(f"_{tag}", None)
            mids = o.pop(f"markout_{tag}_c", None)
            if not base:
                continue
            t0, price = base
            fee_c = 100 * fee_ps(price, o["fee"])
            out, trunc = {}, False
            for h in H:
                mid = (mids or {}).get(f"{h}s")
                if t_rel + t0 + h > last_frame:
                    trunc = True
                    out[f"{h}s"] = None
                else:
                    out[f"{h}s"] = None if mid is None else round(100 * (mid - price) - fee_c, 2)
            if trunc:
                out["truncated"] = True
            settle = None
            cid = cid_of.get(o["token"])
            if outcomes is not None:
                pay = outcomes.get(cid)
                settle = "open" if pay is None else round(100 * ((pay[0] if o["side"] == "YES" else pay[1]) - price) - fee_c, 2)
                out["settle_c"] = settle
            else:
                out["settle_if_right_c"] = round(100 * (1 - price) - fee_c, 2)
            o[f"markout_{tag}_c"] = out
        mv = (o.pop("markout_move_c", None) or {}).get("60s")
        lf = (o.get("fill") or {}).get("price")
        if lf and o.get("mid_decision") is not None:
            o["split_60s_c"] = dict(spread=round(100 * (o["mid_decision"] - lf), 2),
                                    move=None if mv is None else round(100 * (mv - o["mid_decision"]), 2),
                                    fee=round(-100 * fee_ps(lf, o["fee"]), 2), rebate=0.0)
    live = [o for o in orders if o.get("send")]
    summary = dict(live_orders=len(live), live_fills=sum(1 for o in live if (o.get("fill") or {}).get("shares")),
                   twin_fills=sum(1 for o in live if (o.get("twin") or {}).get("shares")),
                   twin_slow_fills=sum(1 for o in live if (o.get("twin_slow") or {}).get("shares")))
    plan = next((x for x in lines if x["k"] == "plan"), None)
    return dict(release=start.get("release"), mode=start.get("mode"), t_release=t_rel, paths=paths,
                number=dict(values=number["values"], path=number["path"], s_after=number["s_after_release"]) if number else None,
                first_rival_informed_print=rival, candidates=plan["n"] if plan else 0,
                skipped=plan["skipped"] if plan else None, orders=orders, summary=summary,
                selfcheck=[dict(path=x["path"], ok=x["ok"], values=x.get("values")) for x in lines if x["k"] == "selfcheck"],
                exit=[x.get("why") for x in lines if x["k"] in ("exit", "no_number")])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log")
    ap.add_argument("--json", default="")
    ap.add_argument("--gamma", action="store_true", help="settle from the Gamma outcomePrices of closed markets")
    a = ap.parse_args()
    lines = read(a.log)
    outcomes = gamma_outcomes([x["slug"] for x in lines if x["k"] == "event"]) if a.gamma else None
    rep = report(lines, outcomes)
    text = json.dumps(rep, indent=1, default=str)
    if a.json:
        Path(a.json).write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
