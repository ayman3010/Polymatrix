"""Step 4: what a taker that knows the released number can take, by arrival time (L1 from public fills).

Inputs: OUT/fills.parquet, OUT/markets.parquet, OUT/releases.csv (find_release.py).
A release = one release second R (events with the same R are one release = one cluster).
Stale take = a taker fill on the side that wins, with block time in [R, R+60 s]: the maker sold the winner below 1 (or bought the
loser above 0) after the number was public. Profit = size x (1 - price paid) - taker fee (rate x p x (1-p) per share, rate per market).
Arrival: our order matches at R + a. The block time of a fill is about LAG = 2.2 s after its match (top-traders-nov), so the
fills that are still there for us are those with block time >= R + a + LAG. Sensitivity: LAG 1.0 and 3.1 s.
Our size: at most CAP USD of stake per release, the cheapest stale fills first, only fills with block time <= R + a + LAG + 10 s
(quotes that a rival really took in the 10 s after our arrival).
Outputs: OUT/release_table.csv, OUT/arrival_table.csv, OUT/stale_by_second.csv, OUT/wallets_takers.csv, OUT/wallets_makers.csv.
Run: python analyze.py [--cache] [--all]   (--all: also the events with no scheduled time of day, R from the fill burst)
"""
import sys
import numpy as np
import pandas as pd
from lib import LAG, OUT, load, load_cache

CAP = 400.0
ARR = [0.0, 0.5, 1.0, 1.2, 2.0, 4.0, 10.0]
W = 60

f, m = load_cache() if "--cache" in sys.argv else load()
DAYS = 92.0
rel = pd.read_csv(f"{OUT}/releases.csv")
NOW = 1794590000                                          # 2026-11-13 about 17:13 UTC, the time of the event pull
rel = rel[rel.R >= NOW - DAYS * 86400]
if "--all" not in sys.argv:
    rel = rel[rel.how == "schedule"]                      # only a release second from the official time of day
f = f.merge(rel[["event", "R"]], on="event")
f["d"] = f.ts - f.R
first_ts = f.groupby("cid").ts.transform("min")
cutm = set(m[m.cut].cid)
bad = f[f.cid.isin(cutm) & (first_ts > f.R - 60)].cid.unique()          # cut pull that does not reach back to the release
print("markets with a cut pull that does not cover the release (dropped):", len(bad), "of", f.cid.nunique())
f = f[~f.cid.isin(bad)]
f["rid"] = f.klass.str.split("_").str[0] + "@" + f.R.astype(str)       # one release = one country + one second
win = f[(f.d >= 0) & (f.d <= W)]
tk = win[win.taker & win.w & (win.pp < 0.995)]            # stale takes
mk = win[~win.taker & ~win.w]                            # makers on the losing side

def cl_t(net, stake):
    """Ratio edge = sum(net)/sum(stake) and its t, clustered by release."""
    e = net.sum() / stake.sum() if stake.sum() else np.nan
    n = len(net)
    if n < 2 or not stake.sum():
        return e, np.nan
    se = np.sqrt(((net - e * stake) ** 2).sum() * n / (n - 1)) / stake.sum()
    return e, e / se if se else np.nan

def ours(g, a, lag=LAG, cap=CAP, horizon=10, order=("pp", "d")):
    g = g[(g.d >= a + lag) & (g.d <= a + lag + horizon)].sort_values(list(order))
    left, net, stake = cap, 0.0, 0.0
    for pp, stk, nt in zip(g.pp.to_numpy(), g.stake.to_numpy(), g.net.to_numpy()):
        if left <= 0:
            break
        k = min(1.0, left / stk) if stk > 0 else 0.0
        net += k * nt; stake += k * stk; left -= k * stk
    return net, stake

rids = sorted(f.rid.unique(), key=lambda r: int(r.split("@")[1]))
rows = []
for rid in rids:
    g = tk[tk.rid == rid]
    R = int(rid.split("@")[1])
    ev = f[f.rid == rid]
    pre = ev[(ev.d >= -W) & (ev.d < 0) & ev.taker & ev.w & (ev.pp < 0.995)]
    r = dict(rid=rid, klass=",".join(sorted(ev.klass.unique())), utc=pd.to_datetime(R, unit="s").strftime("%Y-%m-%d %H:%M"),
             events=ev.event.nunique(), fills=len(g), stale_stake=g.stake.sum(), stale_net=g.net.sum(),
             placebo_net_60s_before=pre.net.sum(), first_d=g[g.net > 0.5].d.min() if (g.net > 0.5).any() else np.nan,
             p50_d=np.nan, makers_lose=mk[mk.rid == rid].net.sum(), wrong_way_takers=win[win.taker & ~win.w & (win.rid == rid)].net.sum())
    if len(g) and g.net.sum() > 0:
        gs = g.sort_values("d")
        r["p50_d"] = gs.d.to_numpy()[np.searchsorted(gs.net.cumsum().to_numpy(), 0.5 * gs.net.sum())]
        top = g.groupby("name").net.sum().sort_values(ascending=False)
        r["top_wallet"], r["top_share"] = top.index[0][:18], top.iloc[0] / g.net.sum()
    for a in ARR:
        r[f"left_{a}"] = g[g.d >= a + LAG].net.sum()
        r[f"us_{a}"], r[f"us_stake_{a}"] = ours(g, a)
    r["us_1.2_lag1.0"], _ = ours(g, 1.2, lag=1.0)
    r["us_1.2_lag3.1"], _ = ours(g, 1.2, lag=3.1)
    r["us_1.2_60s"], r["us_stake_1.2_60s"] = ours(g, 1.2, horizon=W)
    r["us_1.2_timeorder"], r["us_stake_1.2_timeorder"] = ours(g, 1.2, order=("d", "pp"))     # the first fills in time, not the cheapest
    r["us_1.2_cap100"], _ = ours(g, 1.2, cap=100.0)
    r["us_4.0_timeorder"], _ = ours(g, 4.0, order=("d", "pp"))
    r["markets_stale"] = g.cid.nunique()
    rows.append(r)
T = pd.DataFrame(rows)
T.to_csv(f"{OUT}/release_table.csv", index=False)
pd.set_option("display.width", 260, "display.max_rows", 400, "display.max_columns", 40, "display.float_format", lambda x: f"{x:,.1f}")
print(T[["klass", "utc", "events", "fills", "stale_stake", "stale_net", "placebo_net_60s_before", "first_d", "p50_d",
         "left_1.2", "us_1.2", "us_stake_1.2", "makers_lose"] + [c for c in ["top_wallet", "top_share"] if c in T]].to_string(index=False))

days = DAYS
months = days / 30.4
print(f"\nreleases {len(T)}  with stale fills {int((T.fills > 0).sum())}  with stale net > 20 USD {int((T.stale_net > 20).sum())}"
      f"  span {days:.0f} days = {months:.2f} months  releases/month {len(T) / months:.1f}")
A = []
for a in ARR:
    e, t = cl_t(T[f"us_{a}"], T[f"us_stake_{a}"])
    A.append(dict(arrival_s=a, all_left_usd=T[f"left_{a}"].sum(), all_left_per_release=T[f"left_{a}"].mean(),
                  us_usd=T[f"us_{a}"].sum(), us_stake=T[f"us_stake_{a}"].sum(), us_per_release=T[f"us_{a}"].mean(),
                  us_median_release=T[f"us_{a}"].median(), us_per_month=T[f"us_{a}"].sum() / months,
                  us_per_day=T[f"us_{a}"].sum() / days, edge_per_usd=e, t_clustered=t,
                  releases_us_gt0=int((T[f"us_{a}"] > 1).sum())))
A = pd.DataFrame(A)
A.to_csv(f"{OUT}/arrival_table.csv", index=False)
pd.set_option("display.float_format", lambda x: f"{x:,.3f}")
print("\nBy arrival second (match time after R; LAG %.1f s):" % LAG); print(A.to_string(index=False))
print("\nSensitivity at 1.2 s: lag 1.0 -> us %.0f USD, lag 3.1 -> us %.0f USD, 60 s horizon -> us %.0f USD on %.0f stake" % (
    T["us_1.2_lag1.0"].sum(), T["us_1.2_lag3.1"].sum(), T["us_1.2_60s"].sum(), T["us_stake_1.2_60s"].sum()))
e2, t2 = cl_t(T["us_1.2_timeorder"], T["us_stake_1.2_timeorder"])
print("Time order at 1.2 s (first fills in time, cap %d): us %.0f USD on %.0f stake, edge %.3f, t %.2f; cap 100 USD cheapest first: %.0f USD; "
      "time order at 4.0 s: %.0f USD" % (CAP, T["us_1.2_timeorder"].sum(), T["us_stake_1.2_timeorder"].sum(), e2, t2,
                                         T["us_1.2_cap100"].sum(), T["us_4.0_timeorder"].sum()))
T["month"] = T.utc.str[:7]
print(T.groupby("month").agg(releases=("rid", "size"), stale_net=("stale_net", "sum"), us_1_2=("us_1.2", "sum"),
                             us_timeorder=("us_1.2_timeorder", "sum")).to_string())
top5 = T.sort_values("us_1.2", ascending=False).head(5)
print("Top 5 releases share of us_1.2: %.0f%%" % (100 * top5["us_1.2"].sum() / max(T["us_1.2"].sum(), 1e-9)))

# stale size by block second: the stale profit and stake still to be taken at second s (fills with d >= s)
S = pd.DataFrame([dict(second=s, stale_net_left=tk[tk.d >= s].net.sum(), stale_stake_left=tk[tk.d >= s].stake.sum(),
                       net_in_second=tk[tk.d == s].net.sum(), per_release_left=tk[tk.d >= s].net.sum() / len(T),
                       releases_with_left=tk[tk.d >= s].rid.nunique()) for s in range(0, W + 1)])
S.to_csv(f"{OUT}/stale_by_second.csv", index=False)
pd.set_option("display.float_format", lambda x: f"{x:,.1f}")
print("\nStale size by block second:"); print(S[S.second.isin([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 15, 20, 30, 45, 60])].to_string(index=False))

# by class
C = T.assign(k=T.klass).groupby("k").agg(releases=("rid", "size"), stale_net=("stale_net", "sum"), left_1_2=("left_1.2", "sum"),
                                         us_1_2=("us_1.2", "sum"), us_stake=("us_stake_1.2", "sum"), first_d_med=("first_d", "median"))
C["us_per_release"] = C.us_1_2 / C.releases
print("\nBy class:"); print(C.sort_values("us_1_2", ascending=False).to_string())

# wallets
wt = tk.groupby(["wallet"]).agg(name=("name", "first"), net=("net", "sum"), stake=("stake", "sum"), fills=("net", "size"),
                                releases=("rid", "nunique"), first_d_med=("d", lambda x: x.groupby(tk.loc[x.index, "rid"]).min().median()),
                                d_med=("d", "median")).sort_values("net", ascending=False)
wt["share"] = wt.net / wt.net.sum()
wt.to_csv(f"{OUT}/wallets_takers.csv")
print("\nTaker wallets on the winner side, R to R+60 s (%d wallets, %.0f USD):" % (len(wt), wt.net.sum())); print(wt.head(12).to_string())
wm = mk.groupby("wallet").agg(name=("name", "first"), net=("net", "sum"), stake=("stake", "sum"), fills=("net", "size"),
                              releases=("rid", "nunique")).sort_values("net")
wm["share"] = wm.net / wm.net.sum()
wm.to_csv(f"{OUT}/wallets_makers.csv")
print("\nMaker wallets on the losing side (%d wallets, %.0f USD):" % (len(wm), wm.net.sum())); print(wm.head(10).to_string())
