"""Where are Kraken's servers relative to the box? Two measures, written as one JSON file.

    python net_probe.py --root ~/kraken-data [--samples 50] [--hours 1]

1. TCP connect time (SYN to SYN-ACK, about one network round trip) from this machine to uws.kraken.com:443,
   `--samples` times, 0.2 s apart, to each address of the name. The Binance and Polymarket hosts the other
   recorders use are measured the same way, as a reference.
2. Kraken message delay: box receive time minus the exchange `timestamp`, for the book and trade messages of the
   last `--hours` of finished recorder files. This mixes the one-way network time, Kraken's send time and the
   clock offset of the box. The box clock offset to its NTP source (chronyc tracking) is written next to it; the
   Kraken clock offset is not known.

Output: <root>/<YYYY-MM-DD>/net_probe_<YYYYMMDDTHHMMSS>.json (the pull job copies it with the data).
Standard library only. It opens TCP connections only; it sends no data.
"""

import argparse
import datetime as dt
import glob
import gzip
import json
import os
import socket
import statistics
import subprocess
import time

HOSTS = [("uws.kraken.com", 443), ("fstream.binance.com", 443), ("stream.binance.com", 9443),
         ("ws-subscriptions-clob.polymarket.com", 443)]


def connect_ms(ip, port, timeout=3.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    t0 = time.perf_counter_ns()
    try:
        s.connect((ip, port))
        return (time.perf_counter_ns() - t0) / 1e6
    except OSError:
        return None
    finally:
        s.close()


def quantiles(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return {"n": 0}
    q = lambda p: round(xs[min(len(xs) - 1, int(p * len(xs)))], 3)
    return {"n": len(xs), "min": round(xs[0], 3), "p10": q(0.10), "p50": q(0.50), "p90": q(0.90),
            "mean": round(statistics.fmean(xs), 3)}


def rtt(samples):
    out = {}
    for host, port in HOSTS:
        try:
            ips = sorted({a[4][0] for a in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)})
        except OSError as exc:
            out[host] = {"error": repr(exc)}
            continue
        per_ip = {}
        for ip in ips[:4]:
            ms = []
            for _ in range(samples):
                ms.append(connect_ms(ip, port))
                time.sleep(0.2)
            per_ip[ip] = quantiles(ms)
        out[host] = {"port": port, "ips": per_ip}
    return out


def exchange_us(ts):
    """'2026-11-18T23:27:37.953548667Z' -> unix µs (ns digits cut to µs)."""
    head, _, frac = ts.rstrip("Z").partition(".")
    sec = dt.datetime.fromisoformat(head).replace(tzinfo=dt.timezone.utc).timestamp()
    return int(sec) * 1_000_000 + int((frac + "000000")[:6])


def message_delay(root, hours):
    since = time.time() - hours * 3600
    files = [f for f in glob.glob(os.path.join(root, "*", "kraken_*_*.jsonl.gz"))
             if os.path.getmtime(f) >= since and any(k in f for k in ("_book_", "_trade_"))]
    out = {}
    for kind in ("book", "trade"):
        d = []
        for f in files:
            if f"_{kind}_" not in f:
                continue
            with gzip.open(f, "rt") as fh:
                for line in fh:
                    rec = json.loads(line)
                    for item in rec["d"].get("data", []):
                        if "timestamp" in item and rec["d"].get("type") == "update":
                            d.append((rec["r"] - exchange_us(item["timestamp"])) / 1000)
        out[kind] = quantiles(d)
    return out


def chrony():
    try:
        return subprocess.run(["chronyc", "tracking"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return repr(exc)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", default=os.path.expanduser("~/kraken-data"))
    p.add_argument("--samples", type=int, default=50)
    p.add_argument("--hours", type=float, default=1.0)
    args = p.parse_args()
    now = time.gmtime()
    res = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", now), "host": socket.gethostname(),
           "tcp_connect_ms": rtt(args.samples), "kraken_message_delay_ms": message_delay(args.root, args.hours),
           "chronyc_tracking": chrony()}
    day = os.path.join(args.root, time.strftime("%Y-%m-%d", now))
    os.makedirs(day, exist_ok=True)
    path = os.path.join(day, f"net_probe_{time.strftime('%Y%m%dT%H%M%S', now)}.json")
    with open(path, "w") as f:
        json.dump(res, f, indent=1)
    print(json.dumps(res, indent=1))
    print(path)


if __name__ == "__main__":
    main()
