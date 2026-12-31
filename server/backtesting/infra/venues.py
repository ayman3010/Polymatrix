"""Explicit conservative incident envelopes from research/DATA_AUDIT.md.

These bounds do not assert that every instant was a full halt. They are a frozen
execution assumption. No future restart time is exposed to a strategy.
"""
from .types import Event, utc_us

INCIDENTS = (
    ("2026-09-01T22:30:00Z", "2026-09-01T23:54:00Z",
     "https://status.polymarket.com/en-us/cmtj44v7b0m6b13mv6828j2gj"),
    ("2026-09-11T16:22:00Z", "2026-09-11T17:02:00Z",
     "https://status.polymarket.com/en-us/cmtx6cifb01ob0wqofwt2bl97"),
)


def incident_events(markets):
    events = []
    for begin, end, source in INCIDENTS:
        start_us, end_us = utc_us(begin), utc_us(end)
        for market in markets:
            if market.start_us < end_us and market.end_us > start_us:
                for time, mode in ((start_us, "halt"), (end_us, "normal")):
                    events.append(Event(time, time, f"assumed_incident:{source}", len(events), "venue",
                                        market=market.slug, mode=mode))
    return sorted(events, key=lambda e: e.key)
