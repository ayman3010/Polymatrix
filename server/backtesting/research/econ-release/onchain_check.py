"""Step 6: raw check of the data-api prints on Polygon for chosen clusters (informed prints in [T, T+60]).

For each transaction: receipt + block. Checks: block timestamp = data-api timestamp; the transaction has OrderFilled logs;
the data-api taker wallet is the maker or taker field of one of them. Sums the informed profit of the checked prints.
Run: python onchain_check.py "2026-10-14 13:30" ["2026-07-14 12:30" ...]
"""
import sys
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

sys.path.insert(0, __file__.rsplit("/", 2)[0] + "/lost-races")
from races import ORDER_FILLED, rpc  # noqa: E402

from analyze import load  # noqa: E402


def check(tx):
    rec = rpc("eth_getTransactionReceipt", [tx])
    if rec is None:
        return None
    blk = rpc("eth_getBlockByNumber", [rec["blockNumber"], False])
    addrs = set()
    nfill = 0
    for lg in rec["logs"]:
        if lg["topics"][0] == ORDER_FILLED:
            nfill += 1
            addrs |= {"0x" + x[-40:] for x in lg["topics"][2:4]}
    return dict(tx=tx, block_ts=int(blk["timestamp"], 16) if blk else None, fills=nfill, addrs=addrs,
                exch={lg["address"].lower() for lg in rec["logs"] if lg["topics"][0] == ORDER_FILLED})


def main():
    m, t = load()
    for s in sys.argv[1:]:
        t0 = int(pd.Timestamp(s, tz="UTC").timestamp())
        g = t[(t.t0 == t0) & (t.dt >= 0) & (t.dt <= 60) & (t.profit > 0)]
        txs = sorted(set(g.tx))
        with ThreadPoolExecutor(4) as ex:
            res = {r["tx"]: r for r in ex.map(check, txs) if r}
        g = g.assign(ok_rec=g.tx.isin(res), ts_ok=[res.get(x, {}).get("block_ts") == ts for x, ts in zip(g.tx, g.ts)],
                     wallet_ok=[w.lower() in res.get(x, {}).get("addrs", set()) for x, w in zip(g.tx, g.wallet)])
        ex_ = set().union(*[r["exch"] for r in res.values()]) if res else set()
        print(s, "prints", len(g), "tx", len(txs), "receipts", len(res), "block ts = data-api ts", int(g.ts_ok.sum()),
              "wallet in OrderFilled", int(g.wallet_ok.sum()), "profit all", round(g.profit.sum(), 1),
              "profit verified", round(g[g.ts_ok & g.wallet_ok].profit.sum(), 1), "exchanges", sorted(ex_))


if __name__ == "__main__":
    main()
