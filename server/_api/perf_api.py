"""Performance of the trading box for the Bots page: the 5-minute snapshots of deploy/box/perf_collector.py, by hour."""

import logging
import math
from collections import defaultdict
from datetime import timedelta, timezone

from flask import Blueprint, jsonify, request
from _middleware.auth_middleware import require_auth
from _core.database_service import database_service

perf_bp = Blueprint("perf", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)

# What the page marks green, and the limit after which it marks red (between the two: amber).
TARGETS = {
    "stale_ask_p50_ms": [150, 300],
    "stale_ask_p99_ms": [250, 1000],
    "closes_per_hour": [20, 60],
    "seconds_without_data_per_hour": [5, 30],
    "loop_pause_max_ms": [100, 500],
    "order_p50_ms": [100, 300],
    "clob_check_p50_ms": [40, 100],
    "monitor_cpu_pct": [40, 80],
    "box_steal_pct": [2, 10],
}

ROWS = """
    SELECT bucket_end, data FROM perf_snapshots
    WHERE bucket_end > NOW() - make_interval(hours => %s)
    ORDER BY bucket_end
"""


def _pct(values, q):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def _mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def _loop(parts):
    """Loop pauses of the hour: the longest, the median of the 5-minute p99s, and the count of pauses of 50 ms+."""
    parts = [p for p in parts if p and p.get("n")]
    if not parts:
        return None
    return {"max": max(p.get("max") or 0 for p in parts), "p99": _pct([p.get("p99") or 0 for p in parts], .5),
            "pauses": sum(p.get("pauses") or 0 for p in parts)}


def _times(parts):
    values = [v for p in parts if p for v in p.get("values") or []]
    return {"n": len(values), "p50": _pct(values, .5), "p90": _pct(values, .9),
            "max": max(values) if values else None}


LATENCY_STAGES = (
    "executor_queue_ms", "create_ms", "request_prepare_ms", "connection_acquire_ms",
    "connection_setup_ms", "request_upload_ms", "upload_to_response_headers_ms",
    "response_download_parse_ms", "post_ms", "post_to_notice_ms", "upload_to_notice_ms",
    "notice_to_http_return_ms",
)


def _latency(snaps):
    parts = [s.get("latency") or {} for s in snaps]
    states = defaultdict(int)
    for part in parts:
        for state, count in (part.get("stream_states") or {}).items():
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                states[state] += count
    stages = {}
    for key in LATENCY_STAGES:
        values = [v for part in parts for v in ((part.get("stages") or {}).get(key) or {}).get("values") or []
                  if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                  and (v >= 0 or key == "notice_to_http_return_ms")]
        stages[key] = _times([{"values": values}])
    return {
        **{key: sum(p.get(key) or 0 for p in parts)
           for key in ("post_count", "traced_count", "failed_count", "fill_notice_count")},
        "stream_states": dict(states), "stages": stages,
    }


def summarize(rows):
    """Hourly rows from 5-minute snapshots: delay percentiles over all decisions of the hour, sums and means."""
    hours = defaultdict(list)
    for row in rows:
        start = row["bucket_end"].astimezone(timezone.utc) - timedelta(minutes=5)
        hours[start.replace(minute=0, second=0, microsecond=0)].append(row)
    out = []
    for hour in sorted(hours):
        snaps = [r["data"] for r in hours[hour]]
        delays = [d for s in snaps for d in (s.get("stale_ask_ms") or {}).get("delays") or []]
        channel = [s.get("market_channel") or {} for s in snaps]
        codes = defaultdict(int)
        for c in channel:
            for code, n in (c.get("codes") or {}).items():
                codes[code] += n
        out.append({
            "hour": hour.isoformat(),
            "buckets": len(snaps),
            "stale_ask": {"n": len(delays), "sent": sum((s.get("stale_ask_ms") or {}).get("sent") or 0 for s in snaps),
                          "p50": _pct(delays, .5), "p90": _pct(delays, .9), "p99": _pct(delays, .99),
                          "max": max(delays) if delays else None},
            "closes": sum(c.get("closes") or 0 for c in channel),
            "codes": dict(codes),
            "seconds_without_data": round(sum(c.get("seconds_without_data") or 0 for c in channel), 1),
            "market_seconds_without_data": round(sum(c.get("market_seconds_without_data") or 0 for c in channel), 1),
            "error_lines": sum(c.get("error_lines") or 0 for c in channel),
            "loop": _loop([s.get("loop_lag_ms") for s in snaps]),
            "order_ms": _times([s.get("order_ms") for s in snaps]),
            "latency": _latency(snaps),
            "clob_check_ms": _times([s.get("clob_check_ms") for s in snaps]),
            # Exchange hold of the live taker orders (post to answer): all, filled, killed.
            "hold_ms": {
                "all": _times([(s.get("hold_ms") or {}).get(k) for s in snaps for k in ("fill", "kill")]),
                "fill": _times([(s.get("hold_ms") or {}).get("fill") for s in snaps]),
                "kill": _times([(s.get("hold_ms") or {}).get("kill") for s in snaps]),
            },
            "monitor_cpu_pct": _mean([(s.get("monitor") or {}).get("cpu_pct") for s in snaps]),
            "box_cpu_pct": _mean([(s.get("box") or {}).get("cpu_pct") for s in snaps]),
            "box_steal_pct": _mean([(s.get("box") or {}).get("steal_pct") for s in snaps]),
        })
    return out


@perf_bp.route("/perf", methods=["GET"])
@require_auth
def get_perf():
    """Hourly performance of the last `hours` hours (default 24) and the latest 5-minute snapshot."""
    try:
        hours = min(max(int(request.args.get("hours", 24)), 1), 24 * 7)
        try:
            rows = database_service.execute_query(ROWS, (hours,), fetch_all=True) or []
        except Exception as e:  # the collector creates the table on its first run
            if "perf_snapshots" not in str(e):
                raise
            rows = []
        latest = rows[-1] if rows else None
        return jsonify({
            "latest": {"bucket_end": latest["bucket_end"].astimezone(timezone.utc).isoformat(),
                       **latest["data"],
                       "latency": latest["data"].get("latency") or _latency([])} if latest else None,
            "hours": summarize(rows),
            "targets": TARGETS,
        })
    except Exception as e:
        logger.error(f"Error reading performance snapshots: {e}", exc_info=True)
        return jsonify({"error": "Failed to read performance snapshots"}), 500
