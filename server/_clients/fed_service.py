"""Fed decision context: FOMC calendar, rate expectations, data releases, Fed news.

All sources are free and need no login:
  - FOMC calendar: federalreserve.gov (scraped, with a built-in fallback list)
  - Fed funds target range: NY Fed reference-rate API
  - 3-month and 2-year Treasury yields: US Treasury daily yield curve CSV (FRED CSV as fallback)
  - CPI and jobs report dates: BLS release calendar (iCalendar); BLS can refuse scripted requests
  - News: Federal Reserve RSS feeds and Google News RSS
"""

from __future__ import annotations

import csv
import io
import logging
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import requests

logger = logging.getLogger(__name__)

OUTLOOK_TTL_SECONDS = 30 * 60
NEWS_TTL_SECONDS = 4 * 60

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], start=1)}

# Fallback if the Fed calendar page cannot be read. Second day of each meeting
# (the statement day). Source: federalreserve.gov/monetarypolicy/fomccalendars.htm
FALLBACK_FOMC_DATES = [
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
]
# Meetings with a Summary of Economic Projections (dot plot).
FALLBACK_SEP_DATES = {"2026-03-18", "2026-06-17", "2026-09-16", "2026-12-09"}

# BLS release calendar entries worth tracking for Fed decisions.
BLS_RELEASES = {
    "Consumer Price Index": "CPI",
    "Employment Situation": "Jobs report",
    "Producer Price Index": "PPI",
}


FED_HEADLINE = re.compile(
    r"\b(fed|federal reserve|fomc|fed chair|warsh|rate cuts?|rate hikes?|interest rates?|treasury yields?|inflation)\b",
    re.I,
)


class FedService:
    FOMC_CALENDAR = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
    NY_FED_EFFR = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json"
    TREASURY_CSV = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
                    "daily-treasury-rates.csv/{year}/all")
    FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv"
    BLS_ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
    # Monetary policy releases first (FOMC statements, minutes); all releases as a fallback.
    FED_PRESS_RSS = ("https://www.federalreserve.gov/feeds/press_monetary.xml",
                     "https://www.federalreserve.gov/feeds/press_all.xml")
    FED_SPEECHES_RSS = "https://www.federalreserve.gov/feeds/speeches.xml"
    GOOGLE_NEWS_RSS = "https://news.google.com/rss/search"

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        })
        self._outlook: dict[str, Any] | None = None
        self._outlook_expires = 0.0
        self._news: dict[str, Any] | None = None
        self._news_expires = 0.0

    # ----- public -----

    def get_outlook(self) -> dict[str, Any]:
        now = time.time()
        if self._outlook is not None and now < self._outlook_expires:
            return self._outlook
        with ThreadPoolExecutor(max_workers=3) as pool:
            fomc = pool.submit(self._safe, self._fomc_meetings)
            rates = pool.submit(self._safe, self._rates)
            releases = pool.submit(self._safe, self._releases)
            payload = {
                "updatedAt": datetime.now(timezone.utc).isoformat(),
                "fomc": fomc.result(),
                "rates": rates.result(),
                "releases": releases.result() or [],
            }
        self._outlook = payload
        # Retry sooner when a source failed.
        complete = payload["fomc"] and payload["rates"] and payload["releases"]
        self._outlook_expires = now + (OUTLOOK_TTL_SECONDS if complete else 5 * 60)
        return payload

    def get_news(self, limit: int = 12) -> dict[str, Any]:
        now = time.time()
        if self._news is not None and now < self._news_expires:
            return self._news
        with ThreadPoolExecutor(max_workers=3) as pool:
            press = pool.submit(self._safe, self._fed_press)
            speeches = pool.submit(self._safe, self._rss, self.FED_SPEECHES_RSS, "Fed speech")
            news = pool.submit(self._safe, self._google_news)
            fed_items = (press.result() or []) + (speeches.result() or [])
        fed_items.sort(key=lambda i: i.get("publishedAt") or "", reverse=True)
        payload = {
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            "fed": fed_items[:limit],
            "news": (news.result() or [])[:limit],
        }
        self._news = payload
        self._news_expires = now + (NEWS_TTL_SECONDS if payload["fed"] and payload["news"] else 2 * 60)
        return payload

    # ----- helpers -----

    @staticmethod
    def _safe(fn, *args):
        try:
            return fn(*args)
        except Exception as exc:  # one failed source must not break the panel
            logger.warning("Fed source failed (%s): %s", getattr(fn, "__name__", fn), exc)
            return None

    def _fomc_meetings(self) -> dict[str, Any]:
        source = "federalreserve.gov"
        try:
            meetings = self._scrape_fomc()
        except Exception as exc:
            logger.warning("FOMC calendar scrape failed: %s", exc)
            meetings = []
        if not meetings:
            source = "built-in 2026 calendar"
            meetings = [{"date": d, "sep": d in FALLBACK_SEP_DATES} for d in FALLBACK_FOMC_DATES]
        today = datetime.now(timezone.utc).date().isoformat()
        upcoming = [m for m in meetings if m["date"] >= today]
        return {"upcoming": upcoming[:3], "source": source, "href": self.FOMC_CALENDAR}

    def _scrape_fomc(self) -> list[dict[str, Any]]:
        resp = self._session.get(self.FOMC_CALENDAR, timeout=20)
        resp.raise_for_status()
        html = resp.text
        meetings: list[dict[str, Any]] = []
        # The page has one panel per year: "<year> FOMC Meetings", then rows of month + days.
        for year_match in re.finditer(r"(\d{4}) FOMC Meetings", html):
            year = int(year_match.group(1))
            end = html.find("FOMC Meetings", year_match.end())
            block = html[year_match.end(): end if end != -1 else len(html)]
            for month_txt, days_txt in re.findall(
                r'fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>.*?fomc-meeting__date[^>]*>([^<]+)<',
                block, flags=re.S,
            ):
                months = [m.strip().lower() for m in month_txt.split("/")]
                days = re.findall(r"\d+", days_txt)
                if not days or months[-1] not in MONTHS:
                    continue
                # The statement comes on the last day of the meeting (e.g. "Apr/May 30-1" -> May 1).
                day = int(days[-1])
                meetings.append({
                    "date": date(year, MONTHS[months[-1]], day).isoformat(),
                    "sep": "*" in days_txt,
                })
        meetings.sort(key=lambda m: m["date"])
        return meetings

    def _treasury_latest(self) -> dict[str, tuple[str, float]]:
        """Latest 3-month and 2-year par yields from the Treasury daily yield curve."""
        year = datetime.now(timezone.utc).year
        for y in (year, year - 1):  # early January can have no rows yet
            resp = self._session.get(
                self.TREASURY_CSV.format(year=y),
                params={"type": "daily_treasury_yield_curve", "field_tdr_date_value": str(y), "_format": "csv"},
                timeout=15,
            )
            resp.raise_for_status()
            rows = list(csv.DictReader(io.StringIO(resp.text)))
            if not rows:
                continue
            # Rows are newest first; dates are MM/DD/YYYY.
            row = max(rows, key=lambda r: datetime.strptime(r["Date"], "%m/%d/%Y"))
            as_of = datetime.strptime(row["Date"], "%m/%d/%Y").date().isoformat()
            out = {}
            for key, col in (("bill3m", "3 Mo"), ("yield2y", "2 Yr")):
                if row.get(col) not in (None, ""):
                    out[key] = (as_of, float(row[col]))
            return out
        return {}

    def _fred_latest(self, series_id: str) -> tuple[str, float] | None:
        start = (datetime.now(timezone.utc).date() - timedelta(days=30)).isoformat()
        resp = self._session.get(self.FRED_CSV, params={"id": series_id, "cosd": start}, timeout=8)
        resp.raise_for_status()
        rows = [line.split(",") for line in resp.text.strip().splitlines()[1:]]
        values = [(d, float(v)) for d, v in rows if v not in (".", "")]
        return values[-1] if values else None

    def _rates(self) -> dict[str, Any]:
        with ThreadPoolExecutor(max_workers=2) as pool:
            effr = pool.submit(self._safe, self._effr)
            treasury = pool.submit(self._safe, self._treasury_latest)
            effr_row, yields = effr.result(), treasury.result() or {}
        bill_row = yields.get("bill3m") or self._safe(self._fred_latest, "DGS3MO")
        two_row = yields.get("yield2y") or self._safe(self._fred_latest, "DGS2")
        out: dict[str, Any] = {"sources": "NY Fed, US Treasury"}
        if effr_row:
            out.update(effr_row)
        if bill_row:
            out["bill3m"], out["bill3mAsOf"] = bill_row[1], bill_row[0]
        if two_row:
            out["yield2y"], out["yield2yAsOf"] = two_row[1], two_row[0]
        if effr_row and bill_row:
            # T-bill yields are quoted on a different basis than EFFR; use as a rough gauge only.
            out["billSpread"] = round(bill_row[1] - effr_row["effr"], 2)
        return out

    def _effr(self) -> dict[str, Any] | None:
        resp = self._session.get(self.NY_FED_EFFR, timeout=15)
        resp.raise_for_status()
        rows = [r for r in resp.json().get("refRates") or [] if r.get("type") == "EFFR"]
        if not rows:
            return None
        r = rows[0]
        return {
            "effr": float(r["percentRate"]),
            "effrAsOf": r.get("effectiveDate"),
            "targetFrom": r.get("targetRateFrom"),
            "targetTo": r.get("targetRateTo"),
        }

    def _releases(self) -> list[dict[str, Any]]:
        resp = None
        # BLS often refuses scripted requests (403); try a full browser header set, then a plain identified client.
        for headers in (
            {"Accept": "text/calendar,text/html,application/xhtml+xml,*/*;q=0.8", "Accept-Encoding": "gzip, deflate",
             "Referer": "https://www.bls.gov/schedule/news_release/", "Sec-Fetch-Mode": "navigate",
             "Sec-Fetch-Site": "same-origin", "Upgrade-Insecure-Requests": "1"},
            {"User-Agent": "polymarket-profiler/1.0", "Accept": "*/*"},
        ):
            resp = self._session.get(self.BLS_ICS, timeout=15, headers=headers)
            if resp.status_code != 403:
                break
        resp.raise_for_status()
        text = resp.text.replace("\r\n ", "").replace("\n ", "")
        today = datetime.now(timezone.utc).date()
        found: dict[str, dict[str, Any]] = {}
        for block in text.split("BEGIN:VEVENT")[1:]:
            summary = re.search(r"^SUMMARY[^:]*:(.+)$", block, flags=re.M)
            start = re.search(r"^DTSTART[^:]*:(\d{8})(?:T(\d{4}))?", block, flags=re.M)
            if not summary or not start:
                continue
            name = next((label for key, label in BLS_RELEASES.items()
                         if summary.group(1).strip().startswith(key)), None)
            if not name:
                continue
            day = datetime.strptime(start.group(1), "%Y%m%d").date()
            if day < today:
                continue
            if name not in found or day.isoformat() < found[name]["date"]:
                found[name] = {
                    "name": name,
                    "date": day.isoformat(),
                    "time": f"{start.group(2)[:2]}:{start.group(2)[2:]} ET" if start.group(2) else None,
                    "source": "BLS",
                    "href": "https://www.bls.gov/schedule/news_release/",
                }
        return sorted(found.values(), key=lambda r: r["date"])

    def _rss(self, url: str, kind: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        resp = self._session.get(url, params=params, timeout=20)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        items = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if not title or not link:
                continue
            published = None
            raw = item.findtext("pubDate")
            if raw:
                try:
                    published = parsedate_to_datetime(raw).astimezone(timezone.utc).isoformat()
                except (TypeError, ValueError):
                    published = None
            source_el = item.find("source")
            source = (source_el.text or "").strip() if source_el is not None and source_el.text else ""
            # Publisher home page, for its icon (Google News gives it as <source url=...>).
            source_url = source_el.get("url") if source_el is not None else None
            if "federalreserve.gov" in url:
                source, source_url = source or "Federal Reserve", "https://www.federalreserve.gov"
            items.append({"title": title, "url": link, "publishedAt": published, "kind": kind,
                          "source": source or None, "sourceUrl": source_url})
        return items

    def _fed_press(self) -> list[dict[str, Any]]:
        for url in self.FED_PRESS_RSS:
            items = self._safe(self._rss, url, "Fed press release")
            if items:
                return items
        return []

    def _google_news(self) -> list[dict[str, Any]]:
        items = self._rss(
            self.GOOGLE_NEWS_RSS,
            "News",
            {"q": '"Federal Reserve" OR FOMC OR "Fed chair" OR "Fed rate" when:2d',
             "hl": "en-US", "gl": "US", "ceid": "US:en"},
        )
        # Keep only headlines that are about the Fed or US rates.
        items = [i for i in items if FED_HEADLINE.search(i["title"])]
        for item in items:
            # Google News titles end with " - <publisher>"; keep the publisher separately.
            if item["source"] and item["title"].endswith(f" - {item['source']}"):
                item["title"] = item["title"][: -len(item["source"]) - 3]
        items.sort(key=lambda i: i.get("publishedAt") or "", reverse=True)
        return items
