"""Step 3: the release second of each event, from the fills (no outside host).

Class with a known time of day (SCHED): R = the scheduled second, on the day with the largest taker stake in [R, R+120 s);
only days in the 3 days before the markets closed; accepted (sched = True) if that stake is 100 USD or more and above 3 x the stake of the 120 s before.
Other classes (central banks with no fixed time, gas): the 60 s bin with the largest taker stake burst; R = the 5-minute grid
time of that burst ("grid" = True) or not known ("grid" = False, kept out of the main result).
Output: OUT/releases.csv (one row per event). The time of day is then checked by eye against the official schedule.
Run: python find_release.py
"""
import sys
import pandas as pd
from lib import OUT, load, load_cache

# official release time of day (local). From memory of the public calendars = a guess, used only as a check on the fills.
SCHED = {"us_cpi": ("America/New_York", ["08:30"]), "us_ppi": ("America/New_York", ["08:30"]),
         "us_pce": ("America/New_York", ["08:30", "10:00"]), "us_jobs": ("America/New_York", ["08:30"]),
         "us_gdp": ("America/New_York", ["08:30"]), "us_jolts": ("America/New_York", ["10:00"]),
         "us_ism": ("America/New_York", ["10:00"]), "us_umich": ("America/New_York", ["10:00"]),
         "fed": ("America/New_York", ["14:00"]), "cn_cpi": ("Asia/Shanghai", ["09:30"]), "cn_gdp": ("Asia/Shanghai", ["10:00"]),
         "ca_gdp": ("America/New_York", ["08:30"]), "uk_cpi": ("Europe/London", ["07:00"]), "uk_gdp": ("Europe/London", ["07:00"]),
         "jp_gdp": ("Asia/Tokyo", ["08:50"]), "ar_cpi": ("America/Argentina/Buenos_Aires", ["16:00"]),
         "eu_gdp": ("Europe/Brussels", ["11:00"]), "de_gdp": ("Europe/Berlin", ["10:00"]),
         "cb_ecb": ("Europe/Berlin", ["14:15"]), "cb_bank-of-england": ("Europe/London", ["12:00"]),
         "cb_bank-of-canada": ("America/New_York", ["09:45"])}

f, m = load_cache() if "--cache" in sys.argv else load()
tk = f[f.taker]
rows = []
for ev, g in tk.groupby("event"):
    s = g.groupby(g.ts // 60 * 60).stake.sum()
    s2 = s.add(s.reindex(s.index - 60).set_axis(s.index).fillna(0) * 0, fill_value=0)   # keep index
    nxt = s.reindex(s.index + 60).fillna(0).to_numpy()
    burst = (s.to_numpy() + nxt)
    b = int(s.index[burst.argmax()])
    # the burst can start in the bin before (fills in the last seconds); look 60 s back for a grid time
    w = g[(g.ts >= b - 60) & (g.ts < b + 120)]
    grid_t = None
    for cand in sorted({(b // 300) * 300, ((b + 60) // 300) * 300, ((b + 119) // 300) * 300}):
        a = w[(w.ts >= cand) & (w.ts < cand + 120)].stake.sum()
        pre = g[(g.ts >= cand - 120) & (g.ts < cand)].stake.sum()
        if a > 0.5 * burst.max() and a > 3 * pre:
            grid_t = cand
            break
    k = m[m.event == ev].klass.iloc[0]
    sched, how = None, "burst"
    if k in SCHED:
        # the schedule gives the time of day; the fills give the day: the scheduled second with the largest 120 s taker stake
        tz, hhmm = SCHED[k]
        days = pd.date_range(pd.Timestamp(g.ts.min(), unit="s").floor("D") - pd.Timedelta(days=1),
                             pd.Timestamp(g.ts.max(), unit="s").floor("D") + pd.Timedelta(days=1))
        cands = [int(pd.Timestamp(f"{d.date()} {h}", tz=tz).timestamp()) for d in days for h in hhmm]
        close = pd.to_datetime(m[m.event == ev].closed_time, utc=True, format="mixed").max().timestamp()     # the markets close soon after R
        cands = [c for c in cands if close - 3 * 86400 <= c <= close]
        ts, st = g.ts.to_numpy(), g.stake.to_numpy()
        if not cands:
            cands = [0]
        best = max(cands, key=lambda c: st[(ts >= c) & (ts < c + 120)].sum())
        a = st[(ts >= best) & (ts < best + 120)].sum()
        pre = st[(ts >= best - 120) & (ts < best)].sum()
        sched = bool(a >= 100 and a > 3 * pre)
        if sched:
            grid_t, how = best, "schedule"
    R = grid_t if grid_t is not None else b
    rows.append(dict(event=ev, klass=k, R=R, grid=grid_t is not None, sched=sched, how=how, burst_120=round(float(g[(g.ts >= R) & (g.ts < R + 120)].stake.sum())), utc=pd.to_datetime(R, unit="s").strftime("%Y-%m-%d %H:%M:%S"),
                     burst_stake=round(float(burst.max())), stake_pre_10m=round(float(g[(g.ts >= R - 600) & (g.ts < R)].stake.sum())),
                     event_stake=round(float(g.stake.sum())), first_fill_after=int(g[g.ts >= R].ts.min() - R),
                     markets=g.cid.nunique(), cut=int(m[m.event == ev].cut.sum())))
r = pd.DataFrame(rows).sort_values("R")
r.to_csv(f"{OUT}/releases.csv", index=False)
pd.set_option("display.width", 250, "display.max_rows", 300, "display.max_colwidth", 60)
print(r.to_string(index=False))
