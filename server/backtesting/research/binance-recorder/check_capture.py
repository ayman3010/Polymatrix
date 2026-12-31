"""Audit recorded Binance data for gaps and book-rebuild coverage.

    python check_capture.py "./data/sources/binance-recorder/raw/2026-10-05"

For every (market, symbol) it recomputes, independently of the recorder's own
event log:
  * trade-id breaks (spot and perp trade ids must increase by exactly 1),
  * depth-diff breaks (spot: U == previous u + 1; perp: pu == previous u),
  * whether each REST snapshot bridges into the diff stream, i.e. the book can
    be rebuilt from it (spot: U <= lastUpdateId+1 <= u; perp: U <= lastUpdateId <= u),
and from the meta event files it lists disconnects, stalls, disk pauses and
heartbeat holes (> 90 s without a heartbeat means the recorder was down).
Stdlib only.
"""

import argparse
import bisect
import collections
import glob
import gzip
import json
import os
import zlib


def read_lines(path):
    """Yield parsed lines; tolerates a truncated tail from a crash."""
    try:
        with gzip.open(path, "rb") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    return
    except (EOFError, zlib.error, OSError):
        return


def fmt_us(us):
    import time
    return time.strftime("%H:%M:%S", time.gmtime(us / 1e6))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("day_dir")
    p.add_argument("--max-list", type=int, default=10)
    args = p.parse_args()

    groups = collections.defaultdict(list)
    for path in glob.glob(os.path.join(args.day_dir, "*.jsonl.gz")):
        name = os.path.basename(path)
        if name.startswith("meta_events"):
            groups["meta"].append(path)
        else:
            market, symbol, kind = name.split("_")[:3]
            groups[(market, symbol, kind)].append(path)

    # ---- meta events ----
    events = sorted((r for f in groups.pop("meta", []) for r in read_lines(f)), key=lambda r: r["r"])
    beats = [r["r"] for r in events if r["d"]["event"] == "heartbeat"]
    holes = [(a, b) for a, b in zip(beats, beats[1:]) if b - a > 90e6]
    print(f"== recorder events: {len(events)} ({len(beats)} heartbeats)")
    for kind, n in collections.Counter(r["d"]["event"] for r in events).most_common():
        if kind != "heartbeat":
            print(f"   {kind}: {n}")
    for a, b in holes[: args.max_list]:
        print(f"   HEARTBEAT HOLE {fmt_us(a)} -> {fmt_us(b)} ({(b - a) / 60e6:.1f} min)")

    # ---- per stream ----
    for market, symbol, kind in sorted(k for k in groups if k[2] == "trade"):
        rows = sorted((r for f in groups[(market, symbol, kind)] for r in read_lines(f)), key=lambda r: r["d"]["t"])
        ids = [r["d"]["t"] for r in rows]
        breaks = [(a, b) for a, b in zip(ids, ids[1:]) if b != a + 1]
        missing = sum(b - a - 1 for a, b in breaks if b > a)
        print(f"== {market} {symbol} trades: {len(ids)} rows, {len(breaks)} id breaks, ~{missing} trades missing")

    for market, symbol in sorted({(k[0], k[1]) for k in groups if k[2] == "depth"}):
        diffs = sorted((r for f in groups[(market, symbol, "depth")] for r in read_lines(f)), key=lambda r: r["d"]["u"])
        snaps = [r for f in groups.get((market, symbol, "snapshot"), []) for r in read_lines(f)]
        breaks = []
        for prev, cur in zip(diffs, diffs[1:]):
            ok = cur["d"]["pu"] == prev["d"]["u"] if market == "perp" else cur["d"]["U"] == prev["d"]["u"] + 1
            if not ok:
                breaks.append((prev["r"], cur["r"]))
        us = [d["d"]["u"] for d in diffs]
        bridged = 0
        for s in snaps:
            last = s["d"]["book"]["lastUpdateId"]
            target = last if market == "perp" else last + 1
            i = bisect.bisect_left(us, target)
            if i < len(diffs) and diffs[i]["d"]["U"] <= target:
                bridged += 1
        print(f"== {market} {symbol} depth: {len(diffs)} diffs, {len(breaks)} sequence breaks, "
              f"{bridged}/{len(snaps)} snapshots bridge into the diff stream")
        for a, b in breaks[: args.max_list]:
            print(f"   BREAK {fmt_us(a)} -> {fmt_us(b)}")


if __name__ == "__main__":
    main()
