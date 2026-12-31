"""Measure how many seconds after a release second a BEA news release page is readable. Read only, no orders.

    python page_speed.py --time 2026-11-20T13:30:00Z --out ~/release-speed/bea_20261120.jsonl

From 5 s before the release second it polls https://www.bea.gov/news/current-releases (a new query string each time)
until a link appears that was not there before, then it polls that link until HTTP 200. Each poll is one JSON line
(send and answer time in µs, status). The last line is the summary: seconds from the release second to the new link
and to the readable page.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from release_probe import fetch  # noqa: E402

LIST = "https://www.bea.gov/news/current-releases"
LINK = re.compile(r'href="(/news/20\d\d/[^"#?]+)"')


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--time", required=True, help="release second, ISO UTC")
    ap.add_argument("--out", required=True)
    ap.add_argument("--poll-ms", type=float, default=300.0)
    ap.add_argument("--for-s", type=float, default=900.0)
    a = ap.parse_args()
    t_rel = dt.datetime.fromisoformat(a.time.replace("Z", "+00:00")).timestamp()
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "a") as fh:
        def rec(**r):
            fh.write(json.dumps(r) + "\n")
            fh.flush()
        status, body, _, _ = fetch(LIST)
        before = set(LINK.findall(body))
        rec(k="start", t_release=t_rel, status=status, links=len(before))
        if not before:
            rec(k="exit", why="the list page is not readable")
            return 1
        while time.time() < t_rel - 5:
            time.sleep(min(30, max(0.05, t_rel - 5 - time.time())))
        new, t_link, t_page = None, None, None
        while time.time() < t_rel + a.for_s and t_page is None:
            if new is None:
                status, body, t0, t1 = fetch(LIST)
                fresh = [x for x in LINK.findall(body) if x not in before]
                rec(k="list", send=t0, recv=t1, status=status, new=fresh)
                if fresh:
                    new, t_link = "https://www.bea.gov" + fresh[0], t1 / 1e6 - t_rel
            if new is not None:
                status, body, t0, t1 = fetch(new)
                rec(k="page", send=t0, recv=t1, status=status, size=len(body), url=new)
                if status == 200:
                    t_page = t1 / 1e6 - t_rel
            time.sleep(a.poll_ms / 1000)
        rec(k="summary", url=new, s_to_link=t_link, s_to_page=t_page)
    return 0


if __name__ == "__main__":
    sys.exit(main())
