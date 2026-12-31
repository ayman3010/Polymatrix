"""Macro indicators the Fed watches when setting rates."""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any

import requests

logger = logging.getLogger(__name__)

# BLS: CPI-U SA, CPI-U less food & energy SA, civilian unemployment rate SA.
BLS_CPI = "CUSR0000SA0"
BLS_CORE_CPI = "CUSR0000SA0L1E"
BLS_UNRATE = "LNS14000000"

CACHE_TTL_SECONDS = 30 * 60


def _round(value: float, digits: int = 2) -> float:
    return round(float(value), digits)


def _format_pct(value: float, digits: int = 1) -> str:
    return f"{_round(value, digits):.{digits}f}%"


def _trend_meta(delta: float | None, *, digits: int = 1, unit: str = "pp") -> dict[str, Any]:
    if delta is None:
        return {
            "trend": None,
            "trendDisplay": "—",
            "direction": "flat",
        }
    rounded = _round(delta, digits)
    if abs(rounded) < 10 ** (-digits) / 2:
        return {
            "trend": 0.0,
            "trendDisplay": "→ stable",
            "direction": "flat",
        }
    sign = "+" if rounded > 0 else ""
    suffix = "pp" if unit == "pp" else "%"
    return {
        "trend": rounded,
        "trendDisplay": f"{sign}{rounded:.{digits}f}{suffix}",
        "direction": "up" if rounded > 0 else "down",
    }


class MacroService:
    """Fetch CPI, core inflation, fed funds, unemployment, and 10Y yield."""

    BLS_API = "https://api.bls.gov/publicAPI/v2/timeseries/data/"
    NY_FED_EFFR = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/10.json"
    YAHOO_TNX = "https://query1.finance.yahoo.com/v8/finance/chart/%5ETNX"
    FRED_API = "https://api.stlouisfed.org/fred/series/observations"

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "polymarket-profiler/1.0",
            }
        )
        self._cache: dict[str, Any] | None = None
        self._cache_expires_at = 0.0
        # Last good value of each stat, used when one source fails (BLS often refuses requests).
        self._last_stats: dict[str, dict[str, Any]] = {}
        self.fred_api_key = os.environ.get("FRED_API_KEY") or os.environ.get("FRED_KEY")
        self.bls_api_key = os.environ.get("BLS_API_KEY")

    def get_macro_dashboard(self, *, use_cache: bool = True) -> dict[str, Any]:
        now = time.time()
        if use_cache and self._cache is not None and now < self._cache_expires_at:
            return self._cache

        payload = self._build_dashboard()
        fresh_ids = [stat["id"] for stat in payload["stats"]]
        complete = all(stat_id in fresh_ids for stat_id in self._last_stats) and len(fresh_ids) >= 5
        if not complete and self._last_stats:
            # Keep the order of the last full set and fill each missing stat with its last good value.
            by_id = {stat["id"]: stat for stat in payload["stats"]}
            merged = [by_id.get(stat_id, stat) for stat_id, stat in self._last_stats.items()]
            merged += [stat for stat in payload["stats"] if stat["id"] not in self._last_stats]
            payload = {**payload, "stats": merged}
        for stat in payload["stats"]:
            self._last_stats[stat["id"]] = stat
        self._cache = payload
        # Retry sooner when a source failed, so a missing stat does not stay missing for the full TTL.
        self._cache_expires_at = now + (CACHE_TTL_SECONDS if complete else 5 * 60)
        return payload

    def _build_dashboard(self) -> dict[str, Any]:
        results: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {
                pool.submit(self._fetch_bls_bundle): "bls",
                pool.submit(self._fetch_fed_funds): "fed_funds",
                pool.submit(self._fetch_ten_year): "ten_year",
                pool.submit(self._fetch_core_pce): "core_pce",
            }
            for future in as_completed(futures):
                key = futures[future]
                try:
                    results[key] = future.result()
                except Exception as exc:
                    logger.error("Macro fetch failed for %s: %s", key, exc, exc_info=True)
                    results[key] = None

        bls = results.get("bls") or {}
        stats: list[dict[str, Any]] = []

        if bls.get("cpi"):
            stats.append(bls["cpi"])

        core_pce = results.get("core_pce")
        if core_pce:
            stats.append(core_pce)
        elif bls.get("core_cpi"):
            stats.append(bls["core_cpi"])

        if results.get("fed_funds"):
            stats.append(results["fed_funds"])
        if bls.get("unemployment"):
            stats.append(bls["unemployment"])
        if results.get("ten_year"):
            stats.append(results["ten_year"])

        return {
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            "stats": stats,
        }

    def _fetch_bls_bundle(self) -> dict[str, dict[str, Any]]:
        year = datetime.now(timezone.utc).year
        payload: dict[str, Any] = {
            "seriesid": [BLS_CPI, BLS_CORE_CPI, BLS_UNRATE],
            "startyear": str(year - 2),
            "endyear": str(year),
        }
        if self.bls_api_key:
            payload["registrationkey"] = self.bls_api_key

        resp = self._session.post(self.BLS_API, json=payload, timeout=25)
        resp.raise_for_status()
        body = resp.json()
        if body.get("status") != "REQUEST_SUCCEEDED":
            raise RuntimeError(f"BLS request failed: {body.get('message') or body.get('status')}")

        by_id = {
            series["seriesID"]: series.get("data") or []
            for series in (body.get("Results") or {}).get("series") or []
        }

        return {
            "cpi": self._bls_yoy_stat(
                by_id.get(BLS_CPI, []),
                category="INFLATION",
                name="CPI",
                accent="border-l-orange-500",
                href="https://www.bls.gov/cpi/",
                source="BLS",
            ),
            "core_cpi": self._bls_yoy_stat(
                by_id.get(BLS_CORE_CPI, []),
                category="INFLATION",
                name="Core CPI",
                accent="border-l-blue-500",
                href="https://www.bls.gov/cpi/",
                source="BLS",
            ),
            "unemployment": self._bls_level_stat(
                by_id.get(BLS_UNRATE, []),
                category="LABOR",
                name="Unemployment",
                accent="border-l-violet-500",
                href="https://www.bls.gov/cps/",
                source="BLS",
            ),
        }

    def _bls_rows(self, rows: list[dict[str, Any]]) -> list[tuple[str, str, float]]:
        parsed: list[tuple[str, str, float]] = []
        for row in rows:
            period = str(row.get("period") or "")
            if not period.startswith("M"):
                continue
            try:
                value = float(str(row.get("value")))
            except (TypeError, ValueError):
                continue
            parsed.append((str(row.get("year")), period, value))
        # BLS returns newest-first; keep that order.
        return parsed

    def _bls_yoy_stat(
        self,
        rows: list[dict[str, Any]],
        *,
        category: str,
        name: str,
        accent: str,
        href: str,
        source: str,
    ) -> dict[str, Any] | None:
        series = self._bls_rows(rows)
        if not series:
            return None

        yoy_points: list[tuple[str, float]] = []
        lookup = {(year, period): value for year, period, value in series}
        for year, period, value in series:
            prev = lookup.get((str(int(year) - 1), period))
            if prev is None or prev == 0:
                continue
            yoy_points.append((f"{year}-{period[1:]}", (value / prev - 1.0) * 100.0))

        if not yoy_points:
            return None

        latest_as_of, latest = yoy_points[0]
        prev_yoy = yoy_points[1][1] if len(yoy_points) > 1 else None
        trend = _trend_meta(None if prev_yoy is None else latest - prev_yoy, digits=1, unit="pp")
        return {
            "id": name.lower().replace(" ", "_"),
            "category": category,
            "name": name,
            "value": _round(latest, 1),
            "valueDisplay": _format_pct(latest, 1),
            "asOf": latest_as_of,
            "accent": accent,
            "href": href,
            "source": source,
            **trend,
        }

    def _bls_level_stat(
        self,
        rows: list[dict[str, Any]],
        *,
        category: str,
        name: str,
        accent: str,
        href: str,
        source: str,
    ) -> dict[str, Any] | None:
        series = self._bls_rows(rows)
        if not series:
            return None
        year, period, latest = series[0]
        prev = series[1][2] if len(series) > 1 else None
        trend = _trend_meta(None if prev is None else latest - prev, digits=1, unit="pp")
        return {
            "id": "unemployment",
            "category": category,
            "name": name,
            "value": _round(latest, 1),
            "valueDisplay": _format_pct(latest, 1),
            "asOf": f"{year}-{period[1:]}",
            "accent": accent,
            "href": href,
            "source": source,
            **trend,
        }

    def _fetch_fed_funds(self) -> dict[str, Any] | None:
        resp = self._session.get(self.NY_FED_EFFR, timeout=15)
        resp.raise_for_status()
        rates = [
            row
            for row in (resp.json().get("refRates") or [])
            if row.get("type") == "EFFR" and row.get("percentRate") is not None
        ]
        if not rates:
            return None

        latest = rates[0]
        previous = rates[1] if len(rates) > 1 else None
        value = float(latest["percentRate"])
        prev_value = float(previous["percentRate"]) if previous else None
        target_from = latest.get("targetRateFrom")
        target_to = latest.get("targetRateTo")
        trend = _trend_meta(None if prev_value is None else value - prev_value, digits=2, unit="pp")

        # Target range rarely moves day-to-day; prefer that signal when unchanged.
        if (
            previous
            and previous.get("targetRateFrom") == target_from
            and previous.get("targetRateTo") == target_to
            and target_from is not None
        ):
            trend = {
                "trend": 0.0,
                "trendDisplay": "→ stable",
                "direction": "flat",
            }

        return {
            "id": "fed_funds",
            "category": "RATES",
            "name": "Fed Funds",
            "value": _round(value, 2),
            "valueDisplay": _format_pct(value, 2),
            "asOf": latest.get("effectiveDate"),
            "targetFrom": target_from,
            "targetTo": target_to,
            "accent": "border-l-emerald-500",
            "href": "https://www.newyorkfed.org/markets/reference-rates/effr",
            "source": "NY Fed",
            **trend,
        }

    def _fetch_ten_year(self) -> dict[str, Any] | None:
        resp = self._session.get(
            self.YAHOO_TNX,
            params={"range": "10d", "interval": "1d"},
            timeout=15,
        )
        resp.raise_for_status()
        result = ((resp.json().get("chart") or {}).get("result") or [None])[0]
        if not result:
            return None

        meta = result.get("meta") or {}
        closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
        timestamps = result.get("timestamp") or []
        pairs = [(ts, close) for ts, close in zip(timestamps, closes) if close is not None]
        if not pairs and meta.get("regularMarketPrice") is None:
            return None

        latest = float(meta.get("regularMarketPrice") if meta.get("regularMarketPrice") is not None else pairs[-1][1])
        previous = float(pairs[-2][1]) if len(pairs) > 1 else None
        if previous is None and len(pairs) >= 1 and meta.get("regularMarketPrice") is not None:
            # Prefer prior session close when Yahoo's last point equals the live print.
            previous = float(pairs[-1][1]) if abs(float(pairs[-1][1]) - latest) > 1e-6 else (
                float(pairs[-2][1]) if len(pairs) > 1 else None
            )

        as_of_ts = meta.get("regularMarketTime") or (pairs[-1][0] if pairs else None)
        as_of = (
            datetime.fromtimestamp(int(as_of_ts), tz=timezone.utc).date().isoformat()
            if as_of_ts
            else None
        )
        trend = _trend_meta(None if previous is None else latest - previous, digits=2, unit="pp")
        return {
            "id": "ten_year",
            "category": "YIELDS",
            "name": "10Y Yield",
            "value": _round(latest, 2),
            "valueDisplay": _format_pct(latest, 2),
            "asOf": as_of,
            "accent": "border-l-amber-500",
            "href": "https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics",
            "source": "Treasury",
            **trend,
        }

    def _fetch_core_pce(self) -> dict[str, Any] | None:
        if not self.fred_api_key:
            return None

        resp = self._session.get(
            self.FRED_API,
            params={
                "series_id": "PCEPILFE",
                "api_key": self.fred_api_key,
                "file_type": "json",
                "units": "pc1",
                "sort_order": "desc",
                "limit": 6,
            },
            timeout=20,
        )
        resp.raise_for_status()
        observations = [
            row
            for row in (resp.json().get("observations") or [])
            if row.get("value") not in (None, ".", "")
        ]
        if not observations:
            return None

        latest = float(observations[0]["value"])
        previous = float(observations[1]["value"]) if len(observations) > 1 else None
        trend = _trend_meta(None if previous is None else latest - previous, digits=1, unit="pp")
        return {
            "id": "core_pce",
            "category": "INFLATION",
            "name": "Core PCE",
            "value": _round(latest, 1),
            "valueDisplay": _format_pct(latest, 1),
            "asOf": observations[0].get("date"),
            "accent": "border-l-blue-500",
            "href": "https://www.bea.gov/data/personal-consumption-expenditures-price-index-excluding-food-and-energy",
            "source": "BEA/FRED",
            **trend,
        }


macro_service = MacroService()
