"""Skeptic check of the econ-release headline (own code, raw per-market cache files; no import of lib.py or analyze.py).

Inputs: OUT/cache/<cid>.parquet (raw data-api fills), OUT/markets.parquet (winner, fee rate), OUT/releases.csv (release second).
1. Recompute: stale profit of all takers R..R+60 s, and "us" (400 USD cap, first fills in time, block second >= 4).
2. Cross-check the taker rows with the maker rows of the same transactions (duplicate / wrong taker flag test).
3. Realistic arrival: our order is NOT before the first rival. It matches k blocks after the first informed fill of the release.
4. Robustness: drop the top release, the top day, the Fed; bootstrap by release; cap 300 / 400 / 500.
Run: python check_skeptic.py
"""
import glob, os
import numpy as np
import pandas as pd

OUT = "./data/research/econ-release/f14f6d"
NOW, DAYS = 1794590000, 92.0
m = pd.read_parquet(f"{OUT}/markets.parquet")[["cid", "event", "klass", "win", "rate"]]
rel = pd.read_csv(f"{OUT}/releases.csv")
rel = rel[(rel.how == "schedule") & (rel.R >= NOW - DAYS * 86400)][["event", "R"]]
m = m.merge(rel, on="event")
parts = []
for cid, R in zip(m.cid, m.R):
    p = f"{OUT}/cache/{cid}.parquet"
    if os.path.exists(p):
        d = pd.read_parquet(p)
        parts.append(d[(d.ts >= R - 120) & (d.ts <= R + 120)])
f = pd.concat(parts, ignore_index=True).merge(m, on="cid")
f["d"] = f.ts - f.R
f["rid"] = f.klass.str.split("_").str[0] + "@" + f.R.astype(str)
f["held"] = np.where(f.buy, f.oi, 1 - f.oi)
f["pp"] = np.where(f.buy, f.price, 1 - f.price)
f["won"] = f.held == f.win
f["stake"] = f["size"] * f.pp
f["fee"] = f.rate * f.pp * (1 - f.pp) * f["size"]
f["net"] = f["size"] * (f.won - f.pp) - np.where(f.taker, f.fee, 0)
NREL = f.rid.nunique()
print("releases", NREL, "events", f.event.nunique(), "markets", f.cid.nunique(), "rows +-120 s", len(f))

w = f[(f.d >= 0) & (f.d <= 60)]
tk = w[w.taker & w.won & (w.pp < 0.995)].copy()
print("\n1. RECOMPUTE")
print("stale takes: fills %d  stake %.0f  net %.0f (claim 878 / 444,890 / 32,987)" % (len(tk), tk.stake.sum(), tk.net.sum()))
print("exact duplicate rows in the stale takes:", int(tk.duplicated(["tx", "wallet", "cid", "oi", "buy", "size", "price"]).sum()),
      " net of them %.0f" % tk[tk.duplicated(["tx", "wallet", "cid", "oi", "buy", "size", "price"])].net.sum())
# cross-check with the maker rows of the same transactions: shares on the maker side must equal shares on the taker side
mk_tx = w[~w.taker & w.tx.isin(tk.tx)].groupby("tx")["size"].sum()
tk_tx = w[w.taker & w.tx.isin(tk.tx)].groupby("tx")["size"].sum()
j = pd.concat([tk_tx.rename("t"), mk_tx.rename("m")], axis=1).fillna(0)
print("taker shares %.0f vs maker shares %.0f in the same tx; tx with no maker row %d of %d; tx with taker > 1.02 x maker: %d" % (
    j.t.sum(), j.m.sum(), int((j.m == 0).sum()), len(j), int((j.t > 1.02 * j.m).sum())))
mkl = w[~w.taker & ~w.won]
print("makers on the losing side: net %.0f (claim -34,714)" % mkl.net.sum())
wrong = w[w.taker & ~w.won & (w.pp > 0.005)]
print("takers that bought the LOSER in R..R+60: stake %.0f net %.0f  (d>=4: stake %.0f net %.0f)" % (
    wrong.stake.sum(), wrong.net.sum(), wrong[wrong.d >= 4].stake.sum(), wrong[wrong.d >= 4].net.sum()))
pre = f[(f.d >= -60) & (f.d < 0) & f.taker & f.won & (f.pp < 0.995)]
prel = f[(f.d >= -60) & (f.d < 0) & f.taker & ~f.won & (f.pp > 0.005)]
print("placebo 60 s before R: winner-side takers net %.0f, loser-side takers net %.0f" % (pre.net.sum(), prel.net.sum()))


def ours(g, dmin, cap=400.0, horizon=10, cheapest=False):
    g = g[(g.d >= dmin) & (g.d <= dmin + horizon)].sort_values(["pp", "d"] if cheapest else ["d", "pp"])
    left, net, stake = cap, 0.0, 0.0
    for stk, nt in zip(g.stake.to_numpy(), g.net.to_numpy()):
        if left <= 0:
            break
        k = min(1.0, left / stk) if stk > 0 else 0.0
        net += k * nt; stake += k * stk; left -= k * stk
    return net, stake


def table(fn, rids=None):
    rids = rids if rids is not None else sorted(f.rid.unique())
    return pd.DataFrame([dict(rid=r, **dict(zip(("net", "stake"), fn(tk[tk.rid == r])))) for r in rids]).set_index("rid")


def summ(T, label, n=None):
    n = n or len(T)
    e = T.net.sum() / T.stake.sum() if T.stake.sum() else np.nan
    se = np.sqrt(((T.net - e * T.stake) ** 2).sum() * len(T) / (len(T) - 1)) / T.stake.sum() if T.stake.sum() else np.nan
    x = T.net.to_numpy()
    tm = x.mean() / (x.std(ddof=1) / np.sqrt(len(x))) if x.std() else np.nan         # t of the mean USD per release
    rng = np.random.default_rng(1)
    bs = np.array([x[rng.integers(0, len(x), len(x))].sum() for _ in range(4000)])
    print("%-58s net %6.0f  stake %6.0f  edge %5.1f%%  t_ratio %4.2f  t_mean %4.2f  /release %5.1f  median %4.1f  >1USD %2d of %d  /day %5.1f  boot 5-95%% %5.0f..%5.0f" % (
        label, T.net.sum(), T.stake.sum(), 100 * e, e / se if se else np.nan, tm, T.net.sum() / n, np.median(x), int((x > 1).sum()), len(T), T.net.sum() / DAYS,
        np.percentile(bs, 5), np.percentile(bs, 95)))
    return T.net.sum()


H = table(lambda g: ours(g, 4))
summ(H, "claim: block s >= 4, time order, cap 400 (3,242; t 3.49)")
summ(table(lambda g: ours(g, 4, cheapest=True)), "claim: block s >= 4, cheapest first (4,487)")

print("\n2. WHO CARRIES THE HEADLINE (time order, cap 400, block s >= 4)")
H2 = H.copy(); H2["utc"] = pd.to_datetime([int(r.split("@")[1]) for r in H2.index], unit="s"); H2["k"] = [r.split("@")[0] for r in H2.index]
H2["klass"] = [",".join(sorted(f[f.rid == r].klass.unique())) for r in H2.index]
print(H2.sort_values("net", ascending=False).head(8)[["klass", "utc", "net", "stake"]].to_string())
top = H.net.idxmax()
summ(H.drop(top), "drop the top release")
day = H2.groupby(H2.utc.dt.date).net.sum().idxmax()
summ(H[(H2.utc.dt.date != day).to_numpy()], "drop the top day (%s)" % day)
summ(H.sort_values("net").iloc[:-5], "drop the top 5 releases")
summ(H[~H2.klass.str.contains("fed").to_numpy()], "without the Fed")
us0830 = H2.klass.str.contains("us_cpi|us_pce|us_jobs|us_ppi|us_gdp|us_jolts").to_numpy()
summ(H[us0830], "only US CPI, PCE, jobs, PPI, GDP, JOLTS (the probe list)")
summ(H[H2.utc.to_numpy() < np.datetime64("2026-10-01")], "first half (before 2026-10-01)")
summ(H[H2.utc.to_numpy() >= np.datetime64("2026-10-01")], "second half (from 2026-10-01)")

print("\n3. REALISTIC ARRIVAL: not before the first rival")
# first informed fill of a release: the first block second d >= 1 in which stale takes with profit > 0.5 USD exist
big = tk[(tk.net > 0.5) & (tk.d >= 1)]
fd = big.groupby("rid").d.min()
# stricter: the first second in which one of the 6 top rival wallets fills
TOP = tk.groupby("wallet").net.sum().sort_values(ascending=False).head(6).index
fr = tk[tk.wallet.isin(TOP) & (tk.d >= 1)].groupby("rid").d.min()
print("first informed block second, by release: median %.1f; first top-6 rival second: median %.1f (%d releases with a top-6 rival)" % (
    fd.median(), fr.median(), len(fr)))
print("share of the stale profit in the first informed block second: %.0f%%; in that second + the next 2 s: %.0f%%" % (
    100 * sum(tk[(tk.rid == r) & (tk.d == d)].net.sum() for r, d in fd.items()) / tk.net.sum(),
    100 * sum(tk[(tk.rid == r) & (tk.d >= d) & (tk.d <= d + 2)].net.sum() for r, d in fd.items()) / tk.net.sum()))
res = {}
for k in (0, 1, 2, 4, 6):
    T = table(lambda g: ours(g, fd.get(g.rid.iloc[0], 999) + k) if len(g) else (0.0, 0.0))
    res[k] = summ(T, "match %d s after the first informed block second, cap 400" % k)
for cap in (300, 500):
    summ(table(lambda g: ours(g, fd.get(g.rid.iloc[0], 999) + 2, cap=cap) if len(g) else (0.0, 0.0)), "  same, +2 s, cap %d" % cap)
T2 = table(lambda g: ours(g, fd.get(g.rid.iloc[0], 999) + 2) if len(g) else (0.0, 0.0))
T2u = T2[us0830]
summ(T2u, "  +2 s, cap 400, only the US 08:30 + JOLTS list")
summ(T2.drop(T2.net.idxmax()), "  +2 s, cap 400, drop the top release")
summ(T2.sort_values("net").iloc[:-3], "  +2 s, cap 400, drop the top 3 releases")
# equal split: in each release we are one of (rivals + 1) wallets that take the fills from the first informed second on
def split(g, cap=400.0):
    if not len(g):
        return 0.0, 0.0
    d0 = fd.get(g.rid.iloc[0], 999)
    h = g[(g.d >= d0) & (g.d <= d0 + 10)]
    if not len(h):
        return 0.0, 0.0
    n = h[h.net > 0.5].wallet.nunique() + 1
    k = min(1.0 / n, cap / h.stake.sum())
    return k * h.net.sum(), k * h.stake.sum()
summ(table(split), "tie with the rivals: 1/(n+1) of the 10 s after the first second")
print("rivals with a fill > 0.5 USD in those 10 s, per release: median %.0f" % np.median(
    [tk[(tk.rid == r) & (tk.d >= d) & (tk.d <= d + 10) & (tk.net > 0.5)].wallet.nunique() for r, d in fd.items()]))

print("\n4. PRICE PATH: what the first informed takers paid, and what the later ones paid (winner side, by seconds after the first informed second)")
tk["k"] = tk.d - tk.rid.map(fd)
g = tk[tk.k >= 0].assign(b=lambda x: pd.cut(x.k, [-1, 0, 1, 2, 4, 6, 10, 60]))
print(g.groupby("b", observed=True).apply(lambda x: pd.Series(dict(stake=x.stake.sum(), net=x.net.sum(), edge=x.net.sum() / x.stake.sum(),
                                                               avg_pp=x.stake.sum() / x["size"].sum(), releases=x.rid.nunique()))).to_string())
