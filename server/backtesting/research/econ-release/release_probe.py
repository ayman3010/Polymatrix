"""Live probe of the economic release taker. Dry run by default: a dry run posts nothing.

    python release_probe.py --release pce-2026-10 --root ~/release-dry                 # dry run
    python release_probe.py --release pce-2026-10 --mode live --root ~/release-live \
        --user-id <id> --wallet <public address> --cap-usd 5 --stop-usd 20

Lead and numbers: README.md (this folder). A probe is a measurement: it measures (1) how many seconds after the
release second the official page gives the number, (2) which stale quotes are in the book at that moment, and
(3) what our orders get. The releases are in `releases.json` (release second, official page, Polymarket events).

What it does for one release
1. Before the release: read the events from Gamma, parse each market question into a value range, and check that the
   ranges of an event are a partition (each possible value is in exactly one market). An event that fails is not traded.
2. CLOB market WebSocket for all YES and NO tokens: books in memory; every frame from 30 s before the release to
   120 s after it goes to the log (the paper twin of the release).
3. From 2 s before the release second: poll the official page (a new query string each time, so no cache answers) until
   the page exists and the parser reads the numbers. Each poll is logged with its send and answer time.
4. At the number: for each event, the market whose range holds the value is the winner. Orders, in this sequence:
   one FAK BUY of the winner's YES token, then one FAK BUY of the NO token of each other market that has a NO ask at
   or below the limit in our book (cheapest first). Limit --limit (0.95), amount min(--cap-usd, budget left).
5. Loss budget (hard, worst case), the same as the hit-snipe probe: a fill is at risk until Gamma shows its market
   closed on our side; an order with no clear answer stays at risk; the order amount is never above
   --stop-usd - realised loss - USD at risk. A kill file (<root>/KILL) stops all orders.

Guards against a wrong number: the page title must name the release month; the two readings of the same value on
the page (sentence and table) must agree; the value must be inside --max-surprise of the range of the listed
markets; an event whose ranges are not a partition is skipped. If a guard fails, no order is sent.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gzip
import html
import json
import logging
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER_DIR = HERE.parents[2]
for path in (str(SERVER_DIR), str(HERE), str(HERE.parent / "hit-snipe")):
    if path not in sys.path:
        sys.path.insert(0, path)

from hit_snipe_probe import answer_fill, budget_left, make_live_client, new_state, order_usd, paper_fill  # noqa: E402

CLOB_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
GAMMA = "https://gamma-api.polymarket.com/events"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Cache-Control": "no-cache", "Pragma": "no-cache"}
INF = Decimal("Infinity")
log = logging.getLogger("release-probe")


def now_us() -> int:
    return time.time_ns() // 1000


# ---- market questions -> value ranges (tested) --------------------------------------------------------------------
NUM = r"(-?\d+(?:\.\d+)?)"


def parse_range(question: str, step: Decimal = Decimal("0.1")):
    """(lo, hi) inclusive, in the unit of the question (percent). None if the question is not understood."""
    q = question.replace("−", "-").replace("–", "-")
    m = re.search(rf"between {NUM}%? and {NUM}%?", q)
    if m:
        return Decimal(m.group(1)), Decimal(m.group(2))
    m = re.search(rf"(?:be|by) {NUM}% or (less|lower|more|higher|greater)", q)
    if m:
        v = Decimal(m.group(1))
        return (-INF, v) if m.group(2) in ("less", "lower") else (v, INF)
    m = re.search(rf"(?:be|by) (≤|≥|<=|>=){NUM}%", q)
    if m:
        v = Decimal(m.group(2))
        return (-INF, v) if m.group(1) in ("≤", "<=") else (v, INF)
    m = re.search(rf"(?:less than|below) {NUM}%", q)
    if m:
        return -INF, Decimal(m.group(1)) - step
    m = re.search(rf"(?:greater than|more than|above) {NUM}%", q)
    if m:
        return Decimal(m.group(1)) + step, INF
    m = re.search(rf"at least {NUM}%", q)
    if m:
        return Decimal(m.group(1)), INF
    m = re.search(rf"(?:be|by) {NUM}%", q)
    if m:
        v = Decimal(m.group(1))
        return v, v
    return None


def is_partition(ranges: list, step: Decimal = Decimal("0.1")) -> bool:
    """True if each value on the step grid is in exactly one range."""
    if not ranges or any(r is None for r in ranges):
        return False
    finite = [x for r in ranges for x in r if x not in (INF, -INF)]
    if not finite:
        return False
    v, end = min(finite) - 3 * step, max(finite) + 3 * step
    while v <= end:
        if sum(1 for lo, hi in ranges if lo <= v <= hi) != 1:
            return False
        v += step
    return True


def winner_index(ranges: list, value: Decimal):
    hits = [i for i, (lo, hi) in enumerate(ranges) if lo <= value <= hi]
    return hits[0] if len(hits) == 1 else None


def surprise_ok(ranges: list, value: Decimal, max_surprise: Decimal) -> bool:
    finite = [x for r in ranges for x in r if x not in (INF, -INF)]
    return min(finite) - max_surprise <= value <= max(finite) + max_surprise


def parse_bps(question: str):
    """(lo, hi) inclusive, in basis points of rate change, for a central bank decision question. None if not understood."""
    q = question.lower()
    if re.search(r"no change|\bhold\b|unchanged|maintain", q):
        return Decimal(0), Decimal(0)
    down = re.search(r"decrease|\bcut\b|lower|reduce", q)
    up = re.search(r"increase|\bhike\b|raise", q)
    m = re.search(r"(\d+)\s*(\+)?\s*bps( or more)?", q)
    if not m or bool(down) == bool(up):
        return None
    v, more = Decimal(m.group(1)), bool(m.group(2) or m.group(3))
    if up:
        return (v, INF) if more else (v, v)
    return (-INF, -v) if more else (-v, -v)


# ---- official pages -> numbers (tested) ---------------------------------------------------------------------------
def page_text(raw: str) -> str:
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))


def signed(verb: str, number: str | None) -> Decimal | None:
    if verb.startswith("was unchanged") or verb.startswith("unchanged"):
        return Decimal("0.0")
    if number is None:
        return None
    v = Decimal(number)
    return -v if verb.startswith("decreas") else v


CHANGE = r"(?:also )?(increased|decreased|was unchanged)(?: (\d+\.\d) percent)?"


def parse_bea_pio(raw: str, month: str, year: int) -> dict:
    """BEA 'Personal Income and Outlays': core PCE price index, percent change from the preceding month and from one
    year ago. Raises ValueError if a guard fails."""
    t = page_text(raw)
    if not re.search(rf"Personal Income and Outlays, {month} {year}", t):
        raise ValueError("the page does not name the release month")
    m = re.search(rf"From the preceding month, the PCE price index for {month} {CHANGE}\s*\. "
                  rf"Excluding food and energy, the PCE price index {CHANGE}\s*\.", t)
    y = re.search(rf"From the same month one year ago, the PCE price index for {month} {CHANGE}\s*\. "
                  rf"Excluding food and energy, the PCE price index {CHANGE} from one year ago", t)
    row = re.search(r"PCE price index excluding food and energy (-?\d+\.\d) (-?\d+\.\d)", t)
    if not m or not y or not row:
        raise ValueError("a core PCE sentence or the table row is not on the page")
    mom, yoy, table = signed(m.group(3), m.group(4)), signed(y.group(3), y.group(4)), Decimal(row.group(2))
    if mom is None or yoy is None:
        raise ValueError("a core PCE sentence has no number")
    if mom != table:
        raise ValueError(f"the sentence ({mom}) and the table ({table}) do not agree")
    return {"core_mom": mom, "core_yoy": yoy}


def parse_boi_api(raw: str, rel: dict) -> dict:
    """Bank of Israel rate API (https://www.boi.org.il/PublicApi/GetInterest): the change of the rate in basis points.

    The answer has currentInterest, nextInterestDate and lastPublishedDate. A decision is read only if all are true:
    (1) an earlier poll of this run showed the state before the decision (lastPublishedDate = `last_published` of
    releases.json and nextInterestDate = the meeting date); (2) lastPublishedDate is now different and is not more
    than `fresh_s` (120) seconds before the decision second; (3) the rate is the prior rate or differs from it by a
    multiple of 25 basis points. If one is false, there is no number and no order.
    """
    try:
        d = json.loads(raw)
        rate, pub, nxt = Decimal(str(d["currentInterest"])), str(d["lastPublishedDate"]), str(d["nextInterestDate"])
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise ValueError(f"not the rate API answer: {type(exc).__name__}")
    st = rel.setdefault("_state", {})
    if pub == rel["last_published"]:
        if nxt[:10] == rel["meeting_date"] and rate == Decimal(str(rel["prior_rate"])):
            st["seen_before"] = True
        raise ValueError("not published")
    if not st.get("seen_before"):
        raise ValueError("the state before the decision was not seen in this run")
    t_pub = dt.datetime.fromisoformat(re.sub(r"\.\d+", "", pub).replace("Z", "+00:00")).timestamp()
    t_rel = dt.datetime.fromisoformat(rel["time"].replace("Z", "+00:00")).timestamp()
    if t_pub < t_rel - float(rel.get("fresh_s", 120)):
        raise ValueError("the new publish time is before the decision second")
    bps = (rate - Decimal(str(rel["prior_rate"]))) * 100
    if bps != bps.to_integral_value() or bps % 25 != 0:
        raise ValueError(f"rate change of {bps} basis points is not a multiple of 25")
    return {"rate_bps": bps}


# ---- central bank statements -> rate change in basis points (tested) ----------------------------------------------
# Each parser gives a number only from a statement that names THIS meeting date (`meeting_date` of releases.json):
# a page address with the date, a dated row, a dated item or a meeting number. A hold is 0 only if that statement says
# "unchanged" (or the same word) AND gives the level, and the level is `prior_rate`. No parser reads "the value is the
# same as before" as a hold. Before the statement the parser raises "not published". Words that the parser does not
# know, two readings that do not agree, or a change that is not a multiple of 25 basis points: no number, no order.
SNUM = r"([-−–]?\d+(?:[.,]\d+)?)"
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
WORDS = {0: ("maintain", "hold", "held", "keep", "kept", "leav", "unchanged", "mant", "sin cambio"),
         1: ("rais", "increas", "hik", "elev", "aument", "incrementa"),
         -1: ("reduc", "lower", "cut", "decreas", "reduz", "disminuye")}


def long_date(iso: str) -> str:
    """'2026-12-17' -> '17 December 2026'."""
    y, m, d = (int(x) for x in iso.split("-"))
    return f"{d} {MONTHS[m - 1]} {y}"


def direction(word: str) -> int:
    w = word.lower()
    hits = [d for d, stems in WORDS.items() if any(w.startswith(s) for s in stems)]
    if len(hits) != 1:
        raise ValueError(f"unknown decision word {word[:20]!r}")
    return hits[0]


def level(text: str) -> Decimal:
    t = text.replace("−", "-").replace("–", "-").replace(",", ".")
    for frac, dec in (("¼", ".25"), ("½", ".5"), ("¾", ".75")):
        t = t.replace(frac, dec)
    return Decimal("0" + t if t.startswith(".") else t)


def rate_change(rel: dict, way: int, new_level: Decimal | None, move=None) -> dict:
    """The change in basis points from one reading: its direction word, the new level (if given), the size (if given)."""
    prior = Decimal(str(rel["prior_rate"]))
    if way == 0:
        if move is not None or new_level is None or new_level != prior:
            raise ValueError(f"a hold must give the prior rate {prior}, the statement gives {new_level}")
        return {"rate_bps": Decimal(0)}
    if new_level is None and move is None:
        raise ValueError("a change with no level and no size")
    by_level = (new_level - prior) * 100 if new_level is not None else None
    by_move = way * Decimal(str(move)) if move is not None else None
    bps = by_level if by_level is not None else by_move
    if by_move is not None and by_move != bps:
        raise ValueError(f"the size ({by_move}) and the level ({by_level}) do not agree")
    if bps == 0 or (bps > 0) != (way > 0) or bps != bps.to_integral_value() or bps % 25 != 0:
        raise ValueError(f"rate change of {bps} basis points does not fit the decision word or is not a multiple of 25")
    return {"rate_bps": Decimal(int(bps))}


def heading(raw: str, tag: str) -> str:
    """Text of the first heading that starts with `tag` ('' if there is none). page_text also makes &nbsp; a space."""
    m = re.search(tag + r"(.*?)</h1>", raw, flags=re.S)
    return page_text(m.group(1)) if m else ""


def same(a: dict, b: dict) -> dict:
    if a != b:
        raise ValueError(f"two readings do not agree: {a['rate_bps']} and {b['rate_bps']}")
    return a


def parse_boc_page(raw: str, rel: dict) -> dict:
    """Bank of Canada press release page of the announcement date (.../fad-press-release-YYYY-MM-DD/, 404 before).
    Readings: the heading and the first sentence."""
    if f'name="publication_date" content="{rel["meeting_date"]}"' not in raw:
        raise ValueError("not published")
    h = re.search(r"Bank of Canada (\w+) (?:the )?policy rate (?:at|by (\d+) basis points to) ([\d.¼½¾]+)\s*%",
                  heading(raw, r'<h1 class="post-heading">'))
    s = re.search(rf"The Bank of Canada today (\w+) its target for the overnight rate (?:at|by (\d+) basis points to) "
                  rf"{SNUM}\s*%", page_text(raw))
    if not h or not s:
        raise ValueError("the heading or the first sentence is not understood")
    return same(*(rate_change(rel, direction(m.group(1)), level(m.group(3)), m.group(2)) for m in (h, s)))


def ecb_decision(text: str, rel: dict) -> dict:
    """ECB 'Monetary policy decisions' press release: the decision sentence and the list of the 3 rates (the first is the
    deposit facility rate, the rate of the Polymarket rules)."""
    if not re.search(rf"Monetary policy decisions {long_date(rel['meeting_date'])}", text):
        raise ValueError("the press release does not name the meeting date")
    d = re.search(r"The Governing Council today decided to (?:(keep) the three key ECB interest rates unchanged|"
                  r"(\w+) (?:the three key ECB interest rates|the deposit facility rate)[^.]*? by (\d+) basis points)", text)
    r = re.search(rf"interest rates on the deposit facility, the main refinancing operations and the marginal lending "
                  rf"facility will (remain unchanged at|be \w+ to) {SNUM}%", text)
    if not d or not r:
        raise ValueError("the decision sentence or the list of rates is not understood")
    way = direction(d.group(1) or d.group(2))
    if (way == 0) != r.group(1).startswith("remain"):
        raise ValueError("the decision sentence and the list of rates do not agree")
    return rate_change(rel, way, level(r.group(2)), d.group(3))


def parse_ecb_mopo(raw: str, rel: dict) -> dict:
    """ECB list of monetary policy decisions (index_include of the year). The press release of the meeting date has the
    address ecb.mpYYMMDD~<hash>.en.html; the hash is not known before, so the list gives it and a second request reads it."""
    y, m, d = rel["meeting_date"].split("-")
    link = re.search(rf'href="(/press/pr/date/{y}/html/ecb\.mp{y[2:]}{m}{d}~[0-9a-f]+\.en\.html)"', raw)
    if not link:
        raise ValueError("not published")
    status, body, _, _ = fetch("https://www.ecb.europa.eu" + link.group(1))
    if status != 200:
        raise ValueError(f"the press release answers {status}")
    return ecb_decision(page_text(body), rel)


def parse_boe_feed(raw: str, rel: dict) -> dict:
    """Bank of England news feed: the item of the Monetary Policy Summary of the meeting month ('Bank Rate maintained at
    4% - December 2026 ...'). Readings: the word and the level. The item must have the meeting date as publish date."""
    y, m, d = rel["meeting_date"].split("-")
    month = MONTHS[int(m) - 1]
    for item in re.findall(r"<item>.*?</item>", raw, flags=re.S):
        if f"/monetary-policy-summary-and-minutes/{y}/{month.lower()}-{y}</link>" not in item:
            continue
        t = re.search(rf"<title>Bank rate (\w+) (?:at|to) {SNUM}% [-–] {month} {y} ", html.unescape(item), flags=re.I)
        if not t or not re.search(rf"<pubDate>\w+, {int(d):02d} {month[:3]} {y} ", item):
            raise ValueError("the item of the meeting month is not understood")
        return rate_change(rel, direction(t.group(1)), level(t.group(2)))
    raise ValueError("not published")


def parse_snb_page(raw: str, rel: dict) -> dict:
    """Swiss National Bank press release page of the assessment date (.../pre_YYYYMMDD, 404 before).
    Readings: the heading and the first sentence."""
    t = page_text(raw)
    if f"Monetary policy assessment of {long_date(rel['meeting_date'])}" not in t:
        raise ValueError("not published")
    h = re.search(rf"Swiss National Bank [^.%]*?(leaves|lowers|raises|cuts|increases|reduces) (?:the )?SNB policy rate "
                  rf"(?:unchanged at|(?:by {SNUM} percentage points? )?to) {SNUM}\s*%", t)
    s = re.search(rf"is (leaving|lowering|raising|cutting|increasing|reducing) the SNB policy rate "
                  rf"(?:unchanged at|by {SNUM} percentage points? to) {SNUM}\s*%", t)
    if not h or not s:
        raise ValueError("the heading or the first sentence is not understood")
    return same(*(rate_change(rel, direction(m.group(1)), level(m.group(3)),
                              level(m.group(2)) * 100 if m.group(2) else None) for m in (h, s)))


def parse_bcb_copom(raw: str, rel: dict) -> dict:
    """Banco Central do Brasil list of Copom statements (JSON). The entry must have the number and the date of this
    meeting. Readings: the word and the level of the title ('Copom mantém a taxa Selic em 13,75% a.a.')."""
    try:
        rows = [r for r in json.loads(raw)["conteudo"] if int(r["nro_reuniao"]) == int(rel["meeting_no"])]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"not the Copom list: {type(exc).__name__}")
    if not rows:
        raise ValueError("not published")
    t = re.search(rf"Copom (\w+) a taxa Selic (?:em|para)\s+{SNUM}\s*% a\.a\.", str(rows[0].get("titulo")))
    if str(rows[0].get("dataReferencia"))[:10] != rel["meeting_date"] or not t:
        raise ValueError("the entry of the meeting is not understood")
    return rate_change(rel, direction(t.group(1)), level(t.group(2)))


def parse_banxico_list(raw: str, rel: dict) -> dict:
    """Banco de México list of monetary policy announcements: the row with the meeting date (DD/MM/YY). A hold row gives
    the level; a change row gives only the size (one reading). The page is ISO-8859-1: accents are not matched."""
    y, m, d = rel["meeting_date"].split("-")
    row = re.search(rf"{d}/{m}/{y[2:]} El objetivo para la Tasa de Inter.{{1,3}}s Interbancaria a 1 d.{{1,3}}a \(tasa objetivo\) "
                    rf"(.{{0,60}}?) Texto completo", page_text(raw))
    if not row:
        raise ValueError("not published")
    hold = re.fullmatch(rf"se mantiene sin cambio en {SNUM} por ciento", row.group(1))
    move = re.fullmatch(r"(?:se )?(disminuye|incrementa|aumenta|reduce) en (\d+) puntos base", row.group(1))
    if hold:
        return rate_change(rel, 0, level(hold.group(1)))
    if move:
        return rate_change(rel, direction(move.group(1)), None, move.group(2))
    raise ValueError("the row of the meeting date is not understood")


def parse_cbr_keypr(raw: str, rel: dict) -> dict:
    """Bank of Russia key rate press release (https://www.cbr.ru/eng/press/keypr/ shows the latest one).
    Readings: the heading and the first sentence; the first sentence must name the meeting date."""
    t = page_text(raw)
    s = re.search(rf"On {long_date(rel['meeting_date'])}, the Bank of Russia Board of Directors decided to (\w+) the key "
                  rf"rate (?:at|by (\d+) (?:basis points|bp) to) {SNUM}% per annum", t)
    if not s:
        if re.search(r"On \d+ \w+ \d{4}, the Bank of Russia Board of Directors decided", t):
            raise ValueError("not published")
        raise ValueError("the first sentence is not understood")
    h = re.search(rf"Bank of Russia (\w+) the key rate (?:at|by (\d+) (?:basis points|bp) to) {SNUM}% p\.a\.",
                  heading(raw, "<h1>"))
    if not h:
        raise ValueError("the heading is not understood")
    return same(*(rate_change(rel, direction(m.group(1)), level(m.group(3)), m.group(2)) for m in (h, s)))


PARSERS = {"bea_pio": lambda raw, rel: parse_bea_pio(raw, rel["month"], rel["year"]), "boi_api": parse_boi_api,
           "boc_page": parse_boc_page, "ecb_mopo": parse_ecb_mopo, "boe_feed": parse_boe_feed,
           "snb_page": parse_snb_page, "bcb_copom": parse_bcb_copom, "banxico_list": parse_banxico_list,
           "cbr_keypr": parse_cbr_keypr}


def fetch(url: str, timeout: float = 5.0):
    """(status, body or '', send µs, answer µs). A new query string each call: no cache answers."""
    sep = "&" if "?" in url else "?"
    t0 = now_us()
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{url}{sep}_={t0}", headers=UA), timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace"), t0, now_us()
    except urllib.error.HTTPError as exc:
        return exc.code, "", t0, now_us()
    except Exception as exc:
        return f"{type(exc).__name__}", "", t0, now_us()


def get_json(url: str, params: dict):
    import urllib.parse
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers={"User-Agent": "polymarket-profiler/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def load_event(slug: str, metric: str) -> dict:
    ev = get_json(GAMMA, {"slug": slug})
    if not ev:
        raise ValueError(f"no Gamma event {slug}")
    markets = []
    for m in ev[0].get("markets") or []:
        tokens = json.loads(m.get("clobTokenIds") or "[]")
        if len(tokens) != 2:
            continue
        markets.append(dict(cid=m["conditionId"], slug=m.get("slug"), q=m.get("question") or "", yes=str(tokens[0]),
                            no=str(tokens[1]), closed=bool(m.get("closed")), accepting=m.get("acceptingOrders", True),
                            range=(parse_bps if metric == "rate_bps" else parse_range)(m.get("question") or "")))
    ranges = [m["range"] for m in markets]
    step = Decimal(25) if metric == "rate_bps" else Decimal("0.1")
    return dict(slug=slug, metric=metric, markets=markets,
                ok=is_partition(ranges, step) and all(not m["closed"] for m in markets))


def plan_orders(events: list, values: dict, books: dict, limit: float, max_surprise: Decimal) -> list:
    """Orders in send sequence: (event slug, market, token, side label). Winner YES first, then loser NO, cheapest first."""
    first, later = [], []
    for ev in events:
        value = values.get(ev["metric"])
        ranges = [m["range"] for m in ev["markets"]]
        if not ev["ok"] or value is None or not surprise_ok(ranges, value, max_surprise):
            continue
        w = winner_index(ranges, value)
        if w is None:
            continue
        first.append((ev["slug"], ev["markets"][w], ev["markets"][w]["yes"], "YES"))
        for i, m in enumerate(ev["markets"]):
            if i == w:
                continue
            asks = sorted(float(p) for p in (books.get(m["no"]) or {}).get("a", {}))
            if asks and asks[0] <= limit + 1e-9:
                later.append((asks[0], (ev["slug"], m, m["no"], "NO")))
    return first + [x for _, x in sorted(later, key=lambda z: z[0])]


def side_won(market: dict, side: str) -> str | None:
    """'won', 'lost' or None (open) for our side of a Gamma market."""
    if not market.get("closed"):
        return None
    try:
        prices = [float(x) for x in json.loads(market.get("outcomePrices") or "[]")]
    except ValueError:
        return None
    if len(prices) != 2 or max(prices) < 0.99:
        return None
    yes = prices[0] > prices[1]
    return "won" if yes == (side == "YES") else "lost"


# ---- probe --------------------------------------------------------------------------------------------------------
class Probe:
    def __init__(self, args, release: dict, client=None):
        self.args, self.rel = args, release
        self.live = args.mode == "live"
        for name in ("limit", "max_surprise", "poll_ms", "poll_for_s"):   # a release can set its own limit, guard, polls
            if release.get(name) is not None:
                setattr(args, name, float(release[name]))
        self.t_rel = dt.datetime.fromisoformat(release["time"].replace("Z", "+00:00")).timestamp()
        if args.now_offset_s is not None:                       # dry run only: pretend the release is N seconds away
            self.t_rel = time.time() + args.now_offset_s
        self.url = args.url or release["url"]
        self.own_client = client is None and self.live
        self.client = client if client is not None else (make_live_client(args) if self.live else None)
        self.pool = ThreadPoolExecutor(max_workers=12)
        os.makedirs(args.root, exist_ok=True)
        self.state_path = os.path.join(args.root, "state.json")
        self.kill_path = os.path.join(args.root, "KILL")
        self.state = new_state()
        if os.path.exists(self.state_path):
            with open(self.state_path) as fh:
                self.state = {**new_state(), **json.load(fh)}
        run = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        self.fh = gzip.open(os.path.join(args.root, f"release_{release['key']}_{run}.jsonl.gz"), "ab")
        self.events: list = []
        self.books: dict = {}
        self.values: dict | None = None
        self.stop = asyncio.Event()
        self.done = asyncio.Event()

    def write(self, **rec) -> None:
        rec.setdefault("r", now_us())
        self.fh.write(json.dumps(rec, separators=(",", ":"), default=str).encode() + b"\n")

    def save(self) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_path)
        self.write(k="budget", left=budget_left(self.state, self.args.stop_usd), loss_usd=self.state["loss_usd"],
                   won_usd=self.state["won_usd"], held=len(self.state["held"]), unknown=len(self.state["unknown"]))
        self.fh.flush()

    # -- books ------------------------------------------------------------------------------------------------------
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
        return dict(bids=sorted(([float(p), float(s)] for p, s in b["b"].items()), reverse=True)[:20],
                    asks=sorted([float(p), float(s)] for p, s in b["a"].items())[:20])

    async def clob(self, tokens: list) -> None:
        import websockets
        backoff = 1
        while not self.stop.is_set():
            try:
                async with websockets.connect(CLOB_WS, ping_interval=20, ping_timeout=20, max_size=2**24) as ws:
                    await ws.send(json.dumps({"assets_ids": tokens, "type": "market"}))
                    self.write(k="clob_connect", tokens=len(tokens))
                    backoff = 1
                    async for raw in ws:
                        recv = now_us()
                        if raw in ("PONG", b"PONG"):
                            continue
                        try:
                            frame = json.loads(raw)
                        except ValueError:
                            continue
                        for msg in frame if isinstance(frame, list) else [frame]:
                            if isinstance(msg, dict):
                                self.apply(msg)
                                if self.t_rel - 30 <= recv / 1e6 <= self.t_rel + 120:
                                    self.write(k="f", r=recv, m=msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.write(k="clob_disconnect", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 15)

    # -- the number -------------------------------------------------------------------------------------------------
    async def poll_source(self) -> None:
        loop = asyncio.get_running_loop()
        parser = PARSERS[self.rel["parser"]]
        gap, n = self.args.poll_ms / 1000, 0
        pending: set = set()

        def one():
            status, body, t0, t1 = fetch(self.url)
            values, err = None, None
            if status == 200:
                try:
                    values = parser(body, self.rel)
                except ValueError as exc:
                    err = str(exc)
            return status, t0, t1, values, err, len(body)

        while not self.stop.is_set() and self.values is None and time.time() < self.t_rel + self.args.poll_for_s:
            fut = loop.run_in_executor(self.pool, one)
            pending.add(fut)
            n += 1
            done = {f for f in pending if f.done()}
            pending -= done
            for f in done:
                status, t0, t1, values, err, size = f.result()
                self.write(k="poll", send=t0, recv=t1, status=status, size=size, error=err,
                           s_after=round(t1 / 1e6 - self.t_rel, 3))
                if values and self.values is None:
                    self.values = values
                    self.write(k="number", values={k: str(v) for k, v in values.items()}, send=t0, recv=t1,
                               s_after_release=round(t1 / 1e6 - self.t_rel, 3), polls=n)
                    log.info("number %s at %+.3f s after the release second", values, t1 / 1e6 - self.t_rel)
            if self.values is None:
                await asyncio.sleep(gap)
        if self.values is None:
            for f in pending:
                try:
                    status, t0, t1, values, err, size = await f
                except Exception:
                    continue
                self.write(k="poll", send=t0, recv=t1, status=status, size=size, error=err)
                if values and self.values is None:
                    self.values = values
                    self.write(k="number", values={k: str(v) for k, v in values.items()}, send=t0, recv=t1,
                               s_after_release=round(t1 / 1e6 - self.t_rel, 3), polls=n)

    # -- orders -----------------------------------------------------------------------------------------------------
    def _send(self, token: str, usd: float) -> dict:
        out = dict(send=now_us())
        try:
            t0 = time.perf_counter()
            signed_order = self.client.create_market_order(asset_id=token, side="BUY", amount=usd,
                                                           cap_price=self.args.limit, max_spend=usd, order_type="FAK")
            t1 = time.perf_counter()
            out["answer"] = self.client.post_order(signed_order)
            out.update(sign_ms=round((t1 - t0) * 1e3, 2), post_ms=round((time.perf_counter() - t1) * 1e3, 2))
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        out["recv"] = now_us()
        return out

    async def trade(self) -> None:
        plan = plan_orders(self.events, self.values, self.books, self.args.limit, Decimal(str(self.args.max_surprise)))
        self.write(k="plan", n=len(plan), orders=[dict(event=e, q=m["q"], side=s) for e, m, _, s in plan],
                   skipped=[ev["slug"] for ev in self.events if not ev["ok"]])
        if os.path.exists(self.kill_path):
            self.write(k="skip", why="kill_file")
            return
        loop, jobs = asyncio.get_running_loop(), []
        for event, m, token, side in plan:
            usd = order_usd(self.state, self.args.stop_usd, self.args.cap_usd, self.args.min_usd)
            key = f"{m['cid']}:{side}"
            if usd <= 0 or key in self.state["held"] or key in self.state["done"]:
                self.write(k="skip", why="no_budget" if usd <= 0 else "already_sent", q=m["q"], side=side)
                continue
            cap_day = getattr(self.args, "max_fills_day", None)
            if cap_day is not None:                       # control 4: fills of the ET day + the orders of this burst
                from _core import market_cap
                n_day = (self.state.get("day_fills") or {}).get(market_cap.et_day(time.time()), 0) + len(jobs)
                if market_cap.day_capped(n_day, cap_day):
                    live_cap = market_cap.day_enforced()
                    self.write(k="skip", why="day_cap" if live_cap else "day_cap_dry", q=m["q"], side=side,
                               fills_today=n_day, cap=cap_day)
                    if live_cap:
                        continue
            base = dict(event=event, cid=m["cid"], q=m["q"], side=side, usd=usd, mode=self.args.mode,
                        s_after_release=round(time.time() - self.t_rel, 3))
            book = self.book_copy(token)
            if not self.live:
                self.state["orders"] += 1
                self.write(k="order", paper=paper_fill(book, None, usd, self.args.limit), book=book, **base)
                continue
            self.state["unknown"].append(dict(cid=key, usd=usd, tid=key))          # at risk until the answer is clear
            jobs.append((loop.run_in_executor(self.pool, self._send, token, usd), m, side, key, usd, base, book))
        for fut, m, side, key, usd, base, book in jobs:
            out = await fut
            self.state["orders"] += 1
            self.state["unknown"] = [u for u in self.state["unknown"] if u["tid"] != key]
            answer = out.get("answer")
            if answer is None:
                self.state["unknown"].append(dict(cid=key, usd=usd, tid=key, error=out.get("error")))
            elif answer.get("success"):
                spent, shares = answer_fill(answer)
                if shares > 0:
                    self.state["fills"] += 1
                    from _core import market_cap
                    days = self.state.setdefault("day_fills", {})
                    day = market_cap.et_day(time.time())
                    days[day] = days.get(day, 0) + 1
                    self.state["held"][key] = dict(usd=spent, shares=shares, slug=m["slug"], event=base["event"],
                                                   side=side, cid=m["cid"], t=int(time.time()))
            self.write(k="order", send=out["send"], recv=out["recv"], sign_ms=out.get("sign_ms"),
                       post_ms=out.get("post_ms"), answer=answer, error=out.get("error"), book=book, **base)
            log.info("order %s %s usd %.2f answer %s %s", side, m["q"], usd, answer, out.get("error") or "")
        self.save()

    async def check_held(self) -> None:
        loop, changed = asyncio.get_running_loop(), False
        for key, h in list(self.state["held"].items()):
            try:
                ev = await loop.run_in_executor(None, get_json, GAMMA, {"slug": h["event"]})
            except Exception:
                continue
            mk = next((x for x in (ev[0].get("markets") if ev else None) or [] if x.get("conditionId") == h["cid"]), None)
            res = side_won(mk, h["side"]) if mk else None
            if res is None:
                continue
            del self.state["held"][key]
            self.state["done"].append(key)
            if res == "won":
                self.state["won_usd"] = round(self.state["won_usd"] + h["shares"] - h["usd"], 6)
            else:
                self.state["loss_usd"] = round(self.state["loss_usd"] + h["usd"], 6)
            self.write(k="resolved", key=key, slug=h["slug"], result=res, usd=h["usd"], shares=h["shares"])
            changed = True
            if res == "won" and self.live and getattr(self.client, "relays", False):
                try:
                    self.write(k="redeem", cid=h["cid"], tx=await loop.run_in_executor(self.pool, self.client.redeem, h["cid"]))
                except Exception as exc:
                    self.write(k="redeem", cid=h["cid"], error=str(exc)[:200])
        if changed:
            self.save()

    # -- main -------------------------------------------------------------------------------------------------------
    async def sleep_until(self, t: float) -> None:
        while not self.stop.is_set() and time.time() < t:
            await asyncio.sleep(min(1.0, max(0.01, t - time.time())))

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        self.write(k="start", release=self.rel["key"], mode=self.args.mode, t_release=self.t_rel, url=self.url,
                   cap_usd=self.args.cap_usd, stop_usd=self.args.stop_usd, limit=self.args.limit,
                   left=budget_left(self.state, self.args.stop_usd), wallet=getattr(self.client, "wallet", None))
        await self.check_held()
        if time.time() > self.t_rel + self.args.late_s:           # a start after the release (a reboot): never trade late
            self.write(k="exit", why="late_start", s_after_release=round(time.time() - self.t_rel, 1))
            self.save()
            self.fh.close()
            log.info("the release second is in the past: no orders")
            return 0
        await self.sleep_until(self.t_rel - self.args.arm_s)
        if os.path.exists(self.state_path):                     # another release can share this budget: read it again
            try:
                with open(self.state_path) as fh:
                    self.state = {**new_state(), **json.load(fh)}
                self.write(k="state_reloaded", left=budget_left(self.state, self.args.stop_usd))
            except (OSError, ValueError) as exc:                 # keep the state of the start
                self.write(k="state_reload_error", error=str(exc)[:200])
            await self.check_held()
        if self.own_client and not self.stop.is_set():          # the process can wait for days: a new client at the arm time
            try:
                self.client = await loop.run_in_executor(self.pool, make_live_client, self.args)
                self.write(k="client_renewed", wallet=self.client.wallet)
            except BaseException as exc:                         # keep the client of the start
                self.write(k="client_renew_error", error=str(exc)[:200])
        for slug, metric in self.rel["events"].items():
            try:
                ev = await loop.run_in_executor(None, load_event, slug, metric)
            except Exception as exc:
                self.write(k="event_error", slug=slug, error=str(exc)[:200])
                continue
            self.events.append(ev)
            self.write(k="event", slug=slug, metric=metric, ok=ev["ok"],
                       markets=[dict(q=m["q"], range=[str(x) for x in m["range"]] if m["range"] else None, cid=m["cid"],
                                     yes=m["yes"], no=m["no"]) for m in ev["markets"]])
            log.info("event %s ok=%s markets=%d", slug, ev["ok"], len(ev["markets"]))
        tokens = [t for ev in self.events for m in ev["markets"] for t in (m["yes"], m["no"])]
        if not tokens:
            self.write(k="exit", why="no_events")
            return 1
        ws = asyncio.create_task(self.clob(tokens))
        if self.live:
            for ev in self.events:
                for m in ev["markets"]:
                    try:
                        await loop.run_in_executor(self.pool, self.client.warm_market, m["cid"])
                    except Exception as exc:
                        self.write(k="warm_error", cid=m["cid"], error=str(exc)[:200])
        while not self.stop.is_set() and time.time() < self.t_rel - 2:
            if self.live and int(time.time()) % 20 == 0:
                try:
                    await loop.run_in_executor(self.pool, self.client.ping_all)
                except Exception as exc:
                    self.write(k="ping_error", error=str(exc)[:200])
            await asyncio.sleep(1)
        await self.poll_source()
        if self.values is not None:
            await self.trade()
        else:
            self.write(k="exit", why="no_number")
        await self.sleep_until(max(time.time() + 5, self.t_rel + 125))        # the frames after the release
        self.stop.set()
        ws.cancel()
        await asyncio.gather(ws, return_exceptions=True)
        self.save()
        self.fh.close()
        return 0


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--release", required=True, help="key in releases.json")
    ap.add_argument("--mode", default="dry-run", choices=("dry-run", "live"))
    ap.add_argument("--root", required=True)
    ap.add_argument("--cap-usd", type=float, default=5.0, help="USD per order")
    ap.add_argument("--stop-usd", type=float, default=20.0, help="hard loss budget (worst case)")
    ap.add_argument("--max-fills-day", type=int, default=None,
                    help="control 4: no new order once the fills of the US Eastern day reach N (DAY_CAP_MODE=live "
                         "refuses; the default dry mode only logs day_cap_dry); default off")
    ap.add_argument("--min-usd", type=float, default=1.0)
    ap.add_argument("--limit", type=float, default=0.95, help="highest price we pay")
    ap.add_argument("--max-surprise", type=float, default=0.3, help="value at most this far outside the listed ranges")
    ap.add_argument("--poll-ms", type=float, default=150.0)
    ap.add_argument("--poll-for-s", type=float, default=900.0)
    ap.add_argument("--late-s", type=float, default=30.0, help="a start later than this after the release sends no order")
    ap.add_argument("--arm-s", type=float, default=180.0, help="load events and books this long before the release")
    ap.add_argument("--user-id", default=os.getenv("HIT_SNIPE_USER_ID", ""))
    ap.add_argument("--wallet", default=os.getenv("HIT_SNIPE_WALLET", ""), help="public address, checked")
    ap.add_argument("--url", default="", help="dry run only: another page (a past release) in place of the release page")
    ap.add_argument("--month", default="", help="dry run only: the month named on that page")
    ap.add_argument("--now-offset-s", type=float, default=None, help="dry run only: the release second is N s from now")
    args = ap.parse_args(argv)
    if args.mode == "live" and (args.url or args.month or args.now_offset_s is not None):
        ap.error("--url, --month and --now-offset-s are for dry runs only")
    return args


def main() -> int:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with open(HERE / "releases.json") as fh:
        release = dict(json.load(fh)[args.release], key=args.release)
    if args.month:
        release["month"] = args.month
    probe = Probe(args, release)
    loop = asyncio.new_event_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, probe.stop.set)
    return loop.run_until_complete(probe.run())


if __name__ == "__main__":
    sys.exit(main())
