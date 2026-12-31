"""Step 2: every fill (maker and taker rows) of every market of the release events (read-only).

Source: data-api /v2/trades?condition=<cid>, newest first, taker_only=true and false (the difference marks the taker rows).
At most MAX_PAGES pages of 1,000 per pull; a cut market is flagged `cut` (the newest rows are kept, the release is near the end
of the life of a market, so a cut loses the old rows only). A pull that fails (HTTP 429 after all tries) is not saved; run again.
Resumable: one cache file per market in OUT/cache/. US releases first, gas last.
Output: OUT/fills.parquet (one row per wallet fill), OUT/markets.parquet (one row per market).
Run: python fetch_fills.py
"""
import collections, gzip, json, os, sys
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "arb-scan"))
from common import DAPI, get  # noqa: E402

OUT = "./data/research/econ-release/f14f6d"
MAX_PAGES = 25
KEY = ("transaction_hash", "proxy_wallet", "token_id", "side", "size", "price")
# class of each release series (scheduled number or decision with one official source)
CLASS = {
    "fomc": "fed", "dissent-at-fed-meeting": "fed", "fed-3-parlay": "fed", "fed-rate-hike": "fed",
    "us-annual-inflation": "us_cpi", "us-monthly-inflation": "us_cpi", "core-cpi-mom": "us_cpi", "core-cpi": "us_cpi",
    "egg-prices-monthly": "us_cpi", "ppi-yoy": "us_ppi", "core-pce-yoy": "us_pce", "core-pce-mom": "us_pce",
    "jobs-added": "us_jobs", "unemployment": "us_jobs", "jolts": "us_jolts", "gdp-quarterly": "us_gdp",
    "ism-services-pmi": "us_ism", "ism-manufacturing-pmi": "us_ism", "university-of-michigan-consumer-sentiment": "us_umich",
    "inflation-china-annual": "cn_cpi", "china-gdp": "cn_gdp", "inflation-argentina-monthly": "ar_cpi",
    "inflation-uk-annual": "uk_cpi", "uk-gdp": "uk_gdp", "canada-gdp-mom": "ca_gdp", "japan-gdp": "jp_gdp",
    "euro-gdp": "eu_gdp", "germany-gdp": "de_gdp", "mexico-gdp": "mx_gdp", "south-korea-gdp": "kr_gdp", "brazil-gdp": "br_gdp",
    "us-gas-price-daily": "us_gas",
}
CB = ["bank-of-", "-decision", "ecb-interest-rates", "peoples-bank-of-china"]


def klass(e):
    s = (e.get("series") or [""])[0] or ""
    if s in CLASS:
        return CLASS[s]
    if any(k in s for k in CB):
        return "cb_" + s.replace("-decision", "").replace("-interest-rates", "")
    if e["slug"].startswith("fed-decision-in-"):
        return "fed"
    return None


def fnum(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def pull(cid, taker_only):
    rows, cur = [], None
    for k in range(MAX_PAGES):
        p = dict(condition=cid, limit=1000, taker_only=str(taker_only).lower())
        if cur:
            p["cursor"] = cur
        d = get(f"{DAPI}/trades", p)
        if not isinstance(d, dict) or "data" not in d:
            raise IOError(str(d)[:200])
        rows += d.get("data") or []
        cur = (d.get("pagination") or {}).get("next_cursor")
        if not cur:
            return rows, False
    return rows, True


def fetch(mk):
    path = f"{OUT}/cache/{mk['cid']}.parquet"
    if os.path.exists(path):
        d = pd.read_parquet(path)
        return d.to_dict("records"), bool(d.attrs.get("cut")) or len(d) >= 2 * 1000 * MAX_PAGES - 2000
    try:
        out, cut = fetch1(mk)
    except IOError as e:
        print("fail", mk["slug"][:60], e, flush=True)
        return None, True
    pd.DataFrame(out, columns=COLS).to_parquet(path)
    return out, cut


COLS = ["cid", "wallet", "taker", "buy", "oi", "size", "price", "ts", "tx", "name"]


def fetch1(mk):
    tk, c1 = pull(mk["cid"], True)
    al, c2 = pull(mk["cid"], False)
    c = collections.Counter(tuple(r[k] for k in KEY) for r in tk)
    out = []
    for r in al:
        key = tuple(r[k] for k in KEY)
        taker = c[key] > 0
        if taker:
            c[key] -= 1
        out.append(dict(cid=mk["cid"], wallet=r["proxy_wallet"], taker=taker, buy=r["side"] == "BUY",
                        oi=int(r["outcome_index"]), size=float(r["size"]), price=float(r["price"]),
                        ts=int(r["timestamp"]), tx=r["transaction_hash"], name=r.get("name") or r.get("pseudonym") or ""))
    return out, c1 or c2


def market_list():
    ms = []
    for line in gzip.open(f"{OUT}/events.jsonl.gz", "rt"):
        e = json.loads(line)
        k = klass(e)
        if not k:
            continue
        for m in e["markets"]:
            try:
                px = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
            except ValueError:
                px = []
            if len(px) != 2 or sorted(px) != [0.0, 1.0] or not m.get("conditionId"):
                continue
            fs = m.get("feeSchedule") or {}
            ms.append(dict(klass=k, cid=m["conditionId"], slug=m["slug"], event=e["slug"], q=m.get("question"),
                           series=(e.get("series") or [""])[0], win=px.index(1.0), vol=fnum(m.get("volumeNum")),
                           rate=fnum(fs.get("rate")) if m.get("feesEnabled") else 0.0,
                           rebate=fnum(fs.get("rebateRate")) if m.get("feesEnabled") else 0.0,
                           exponent=fnum(fs.get("exponent"), 1.0), created=m.get("createdAt"), end=m.get("endDate"),
                           closed_time=m.get("closedTime"), neg=bool(m.get("negRisk")), res=m.get("resolutionSource"),
                           min_size=fnum(m.get("orderMinSize"), 5), desc=(m.get("description") or "")[:1500]))
    # order of the pulls: US releases, China, the Fed, other statistics, other central banks, gas last; small markets first
    def prio(m):
        k = m["klass"]
        return (0 if k.startswith("us_") and k != "us_gas" else 1 if k in ("cn_cpi", "fed") else 3 if k.startswith("cb_")
                else 4 if k == "us_gas" else 2, m["vol"])
    ms = sorted((m for m in ms if m["vol"] > 0), key=prio)
    os.makedirs(f"{OUT}/cache", exist_ok=True)
    return ms


def main():
    ms = market_list()
    print("markets", len(ms), "events", len({m["event"] for m in ms}), flush=True)
    rows = []
    with ThreadPoolExecutor(4) as ex:
        for i, (mk, (r, cut)) in enumerate(zip(ms, ex.map(fetch, ms))):
            mk["cut"] = cut
            mk["rows"] = -1 if r is None else len(r)
            rows += r or []
            if i % 50 == 0:
                print(i, len(rows), flush=True)
    pd.DataFrame(rows).to_parquet(f"{OUT}/fills.parquet")
    pd.DataFrame(ms).to_parquet(f"{OUT}/markets.parquet")
    print("rows", len(rows), "cut", sum(m["cut"] for m in ms), "failed", sum(m["rows"] < 0 for m in ms))


if __name__ == "__main__":
    main()
