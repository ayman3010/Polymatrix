"""Shared loaders and rules for the econ-release study."""
import numpy as np
import pandas as pd

OUT = "./data/research/econ-release/f14f6d"
LAG = 2.2      # s: block time minus exchange match time (median, measured in top-traders-nov)


def load(fills=None, markets=None):
    f = pd.read_parquet(fills or f"{OUT}/fills.parquet")
    m = pd.read_parquet(markets or f"{OUT}/markets.parquet")
    f = f.merge(m[["cid", "event", "klass", "win", "rate", "rebate", "slug"]], on="cid")
    f["held"] = np.where(f.buy, f.oi, 1 - f.oi)                # token the wallet holds after the fill
    f["pp"] = np.where(f.buy, f.price, 1 - f.price)            # price paid for that token
    f["w"] = f.held == f.win
    f["stake"] = f["size"] * f.pp
    f["fee"] = np.where(f.taker, f.rate * f.pp * (1 - f.pp) * f["size"], 0.0)   # taker fee = rate x p x (1-p) per share
    f["gross"] = f["size"] * (f.w.astype(float) - f.pp)
    f["net"] = f.gross - f.fee + np.where(f.taker, 0.0, f.rebate * f.rate * f.pp * (1 - f.pp) * f["size"])
    return f, m


def load_cache():
    """Same as load(), but from the per-market cache files (use it while fetch_fills.py runs)."""
    import glob, os
    from fetch_fills import market_list
    m = pd.DataFrame(market_list())
    done = {os.path.basename(p)[:-8] for p in glob.glob(f"{OUT}/cache/0x*.parquet")}
    m = m[m.cid.isin(done)].copy()
    parts = [pd.read_parquet(f"{OUT}/cache/{c}.parquet") for c in m.cid]
    m["rows"] = [len(p) for p in parts]
    m["cut"] = m.rows >= 24000
    f = pd.concat([p for p in parts if len(p)], ignore_index=True)
    f.to_parquet(f"{OUT}/fills.parquet"); m.to_parquet(f"{OUT}/markets.parquet")
    return load()
