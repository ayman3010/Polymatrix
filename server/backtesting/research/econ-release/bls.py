"""BLS release pages: a polite fetch, the parsers of the numbers that the Polymarket markets resolve on, and the
bracket ranges of the market questions. Shared by `bls_probe.py` (live probe) and `bls_recorder.py` (read only).

Rules: docs/research/strategy-lab/mechanism_econ_release_v2.md (frozen in commit 1ed9b2ae).

BLS robot policy (bls.gov/bls/pss.htm): BLS blocks robots with no contact address in the User-Agent, and robots that
access the site many times per second. So:
- every request to a BLS host carries `release-timing-recorder/1.0 (contact: <BLS_CONTACT>)`; if the
  environment variable BLS_CONTACT is empty, no request goes to BLS (status "no_contact");
- one address at most once per MIN_PATH_GAP_S (1 s), one host at most once per MIN_HOST_GAP_S (0.5 s). The floors
  are constants: a caller cannot set a faster rate;
- official host names only (no IP addresses), keep-alive connections, gzip, no cache-control request headers;
- a refusal stops: after HTTP 403 or 429 the host gets no more requests in this process (status "blocked"); after
  HTTP 503 the address waits for Retry-After (5 s when the header is missing, at most 60 s) (status "backoff").

Parsers (strict): a metric gets a number only if the page title names the target month and year, each table column
that is used names the target month, and two fields agree (table + table, or table + headline sentence). Any
doubt gives no number for that metric (the caller sends no order on its events).
"""
from __future__ import annotations

import gzip
import hashlib
import html
import http.client
import json
import os
import re
import threading
import time
import urllib.parse
from decimal import Decimal, InvalidOperation
from pathlib import Path

BLS_HOSTS = ("www.bls.gov", "api.bls.gov", "data.bls.gov")
MIN_PATH_GAP_S = 1.0          # one address at most once per second
MIN_HOST_GAP_S = 0.5          # at most 2 requests per second to one host
UA_NAME = "release-timing-recorder/1.0"
INF = Decimal("Infinity")
KEEP_HEADERS = ("date", "age", "last-modified", "etag", "cache-control", "expires", "content-length",
                "content-encoding", "content-type", "server-timing", "via", "pragma", "retry-after")
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")


def now_us() -> int:
    return time.time_ns() // 1000


def is_bls(host: str | None) -> bool:
    host = (host or "").lower()
    return host == "bls.gov" or host.endswith(".bls.gov")


def user_agent(contact: str | None = None) -> str | None:
    """The BLS User-Agent with the owner's contact address; None when no contact is set (then no BLS request)."""
    contact = (os.getenv("BLS_CONTACT", "") if contact is None else contact).strip()
    return f"{UA_NAME} (contact: {contact})" if contact else None


# ---- polite fetch -------------------------------------------------------------------------------------------------
class HostGate:
    """At most one request per `gap` seconds to one host, across threads."""

    def __init__(self, gap: float = MIN_HOST_GAP_S):
        self.gap = max(float(gap), MIN_HOST_GAP_S)
        self.lock = threading.Lock()
        self.next_t = 0.0
        self.blocked: str | None = None          # "http_403" / "http_429": no more requests to this host

    def wait(self) -> float:
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next_t)
            self.next_t = t + self.gap
        if t > now:
            time.sleep(t - now)
        return t - now


_GATES: dict = {}
_GATES_LOCK = threading.Lock()


def host_gate(host: str) -> HostGate:
    with _GATES_LOCK:
        if host not in _GATES:
            _GATES[host] = HostGate()
        return _GATES[host]


def body_hash(raw: bytes) -> str:
    return hashlib.sha1(raw).hexdigest()[:16]


class Page:
    """One address on one keep-alive connection. get() -> dict(status, body, headers, send, ttfb, recv, reused).

    status is the HTTP status (int) or a short error name (str). Times are local µs. A file:// address reads a
    local file (200, or 404 when the file does not exist): for dry runs and tests.
    """

    def __init__(self, url: str, ua: str | None, *, method: str = "GET", body: bytes | None = None,
                 content_type: str | None = None, timeout: float = 5.0, min_gap: float = MIN_PATH_GAP_S,
                 gate: HostGate | None = None):
        u = urllib.parse.urlsplit(url)
        self.url, self.scheme, self.host, self.port = url, u.scheme, u.hostname, u.port
        self.path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        self.bls = is_bls(self.host)
        self.ua, self.method, self.body, self.timeout = ua, method, body, timeout
        self.min_gap = max(float(min_gap), MIN_PATH_GAP_S) if self.bls else float(min_gap)
        self.gate = gate if gate is not None else (host_gate(self.host) if self.bls else None)
        self.headers = {"User-Agent": ua or UA_NAME, "Accept-Encoding": "gzip", "Connection": "keep-alive",
                        "Accept": "application/json" if method == "POST" else "text/html,application/xhtml+xml,*/*"}
        if content_type:
            self.headers["Content-Type"] = content_type
        self.conn = None
        self.uses = 0
        self.last_send = -1e9
        self.retry_at = -1e9                     # monotonic time before which a 503 Retry-After holds this address
        self.blocked: str | None = None
        self.lock = threading.Lock()

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn, self.uses = None, 0

    def _file(self) -> dict:
        send = now_us()
        p = Path(urllib.parse.unquote(self.path))
        if not p.exists():
            return dict(status=404, body=b"", headers={}, send=send, ttfb=now_us(), recv=now_us(), reused=False)
        raw = p.read_bytes()
        if p.suffix == ".gz":
            raw = gzip.decompress(raw)
        return dict(status=200, body=raw, headers={}, send=send, ttfb=now_us(), recv=now_us(), reused=False)

    def _once(self) -> dict:
        reused = self.conn is not None and self.uses > 0
        if self.conn is None:
            cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
            self.conn = cls(self.host, self.port, timeout=self.timeout)
        send = now_us()
        self.conn.request(self.method, self.path, body=self.body, headers=self.headers)
        resp = self.conn.getresponse()
        ttfb = now_us()
        raw = resp.read()
        recv = now_us()
        self.uses += 1
        hdr = {k.lower(): v for k, v in resp.getheaders()
               if k.lower() in KEEP_HEADERS or k.lower().startswith(("x-", "akamai"))}
        if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
        if resp.will_close:
            self.close()
        return dict(status=resp.status, body=raw, headers=hdr, send=send, ttfb=ttfb, recv=recv, reused=reused)

    def get(self) -> dict:
        with self.lock:
            if self.scheme == "file":
                return self._file()
            if self.bls and not self.ua:
                t = now_us()
                return dict(status="no_contact", body=b"", headers={}, send=t, ttfb=None, recv=t, reused=False)
            blocked = self.blocked or (self.gate.blocked if self.gate is not None else None)
            if blocked or time.monotonic() < self.retry_at:
                t = now_us()
                return dict(status="blocked" if blocked else "backoff", body=b"", headers={}, send=t, ttfb=None,
                            recv=t, reused=False, error=blocked or f"retry_after {self.retry_at - time.monotonic():.1f} s")
            wait = self.last_send + self.min_gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            if self.gate is not None:
                self.gate.wait()
            self.last_send = time.monotonic()
            for attempt in (0, 1):
                was_reused = self.conn is not None and self.uses > 0
                try:
                    res = self._once()
                    self._refusal(res)
                    return res
                except Exception as exc:                 # one new connection if a kept connection was closed
                    self.close()
                    if attempt == 0 and was_reused:
                        continue
                    t = now_us()
                    return dict(status=type(exc).__name__, body=b"", headers={}, send=t, ttfb=None, recv=t,
                                reused=was_reused, error=str(exc)[:200])
            raise AssertionError("unreachable")

    def _refusal(self, res: dict) -> None:
        """HTTP 403 or 429: stop this host for the process. HTTP 503: wait for Retry-After at this address."""
        if not self.bls:
            return
        if res["status"] in (403, 429):
            self.blocked = f"http_{res['status']}"
            if self.gate is not None:
                self.gate.blocked = self.blocked
            self.close()
        elif res["status"] == 503:
            self.retry_at = time.monotonic() + retry_after_s(res["headers"].get("retry-after"))


def retry_after_s(value: str | None, default: float = 5.0, most: float = 60.0) -> float:
    """Seconds of a Retry-After header (seconds or an HTTP date), inside [1, most]."""
    if not value:
        return default
    try:
        sec = float(value)
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            sec = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            return default
    return min(max(sec, 1.0), most)


# ---- claims: one process polls www.bls.gov at one release ----------------------------------------------------------
def proc_start(pid: int) -> str | None:
    """Start time of a process (field 22 of /proc/<pid>/stat, clock ticks since boot); None without /proc."""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text()
    except (OSError, ValueError):
        return None
    return raw.rsplit(")", 1)[-1].split()[19]


def claim_alive(claim: dict) -> bool:
    """True when the process of a claim runs: its pid exists and (with /proc) its start time is the one of the claim,
    so a claim of a killed process whose pid was used again is stale."""
    try:
        pid = int(claim["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    start = claim.get("start")
    return start is None or proc_start(pid) in (None, start)


def read_claim(path: Path) -> dict | None:
    """The claim at `path` when its process runs, else None."""
    try:
        c = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return c if isinstance(c, dict) and claim_alive(c) else None


# ---- text ---------------------------------------------------------------------------------------------------------
DASHES = str.maketrans({"–": "-", "—": "-", "−": "-", "‒": "-", " ": " ", " ": " "})


def decode_body(raw: bytes) -> str:
    """UTF-8, else Windows-1252 (the JOLTS pages hold cp1252 bytes)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


def page_text(raw_html: str) -> str:
    t = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", raw_html)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t).translate(DASHES)
    return re.sub(r"\s+", " ", t)


HTML_TAG = re.compile(r"<(?:!doctype|html|head|body|div|table|p|span)\b", re.I)


def as_text(raw_or_text: str) -> str:
    """The parsers take a raw HTML page or its text (page_text): a page with HTML tags is converted once."""
    return page_text(raw_or_text) if HTML_TAG.search(raw_or_text[:20000]) else raw_or_text


def month_index(token: str) -> int | None:
    """1..12 from a month word or abbreviation (Sept., Sep., June, Jun.)."""
    key = token.strip(". ").lower()[:3]
    for i, m in enumerate(MONTHS):
        if m.lower().startswith(key) and len(key) == 3:
            return i + 1
    return None


MON_YR = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? ?(\d{4})\b")


def months_in(segment: str) -> list:
    """(year, month) of each month-year token in a table header, in text order."""
    return [(int(y), month_index(m)) for m, y in MON_YR.findall(segment)]


def target(month: str, year: int) -> tuple:
    m = month_index(month)
    if m is None:
        raise ValueError(f"not a month: {month}")
    return int(year), m


def title_ok(text: str, title: str, month: str, year: int) -> bool:
    """The release title, for example 'CONSUMER PRICE INDEX - NOVEMBER 2026' (dashes are normalized)."""
    return re.search(rf"{re.escape(title)} ?- ?{month.upper()} {year}\b", text) is not None


GENERIC_TITLES = {"cpi": "CONSUMER PRICE INDEX", "empsit": "THE EMPLOYMENT SITUATION",
                  "jolts": "JOB OPENINGS AND LABOR TURNOVER", "ppi": "PRODUCER PRICE INDEXES",
                  "ximpim": "U.S. IMPORT AND EXPORT PRICE INDEXES", "laus": "STATE EMPLOYMENT AND UNEMPLOYMENT"}


def names_month(text: str, month: str, year: int) -> bool:
    """True if the page has '<TITLE WORDS> - MONTH YEAR' in capitals (any release): the page is the new release."""
    return re.search(rf"[A-Z][A-Z .,&']{{6,}} ?- ?{month.upper()} {year}\b", text) is not None


VAL = r"(-?\d+\.\d|-)"
INT = r"(-?\d{1,3}(?:,\d{3})*|-)"


def dec(s: str | None):
    if s is None or s == "-":
        return None
    try:
        return Decimal(s.replace(",", ""))
    except InvalidOperation:
        return None


def segment(text: str, start: str, ends: tuple = (), need: str | None = None, size: int = 6000) -> str | None:
    """Text from the first `start` (that is followed by `need` within 600 characters) to the first `ends` marker."""
    pos = 0
    while True:
        i = text.find(start, pos)
        if i < 0:
            return None
        if need is None or need in text[i:i + 600]:
            break
        pos = i + len(start)
    seg = text[i:i + size]
    cut = [seg.find(e, len(start)) for e in ends]
    cut = [c for c in cut if c > 0]
    return seg[:min(cut)] if cut else seg


def first_sentence(text: str, title: str, month: str, year: int) -> str:
    m = re.search(rf"{re.escape(title)} ?- ?{month.upper()} {year}\b(.{{0,700}}?reported today\.)", text)
    return m.group(1) if m else ""


def signed(verb: str, number: str | None):
    if re.match(r"(was )?unchanged", verb):
        return Decimal("0.0")
    if number is None:
        return None
    v = Decimal(number)
    return -v if re.match(r"(fell|decreased|declined|edged down)", verb) else v


VERB = r"(increased|rose|edged up|decreased|fell|declined|edged down|was unchanged)"


def agree(field1, others: list, tol: Decimal = Decimal(0)):
    """field1 when it exists, at least one other field exists, and every other field is within tol of it."""
    found = [x for x in others if x is not None]
    if field1 is None or not found:
        return None
    return field1 if all(abs(x - field1) <= tol for x in found) else None


# ---- CPI ----------------------------------------------------------------------------------------------------------
def parse_cpi(raw_or_text: str, month: str, year: int) -> dict:
    """Consumer Price Index release -> cpi_mom, cpi_yoy, core_mom, core_yoy (Decimal, percent, one decimal).

    Field 1: Table A (the 7th seasonally adjusted column = the target month; the unadjusted 12-month column).
    Field 2: Table 1 (the last seasonally adjusted change and the 12-month change), and the headline sentences.
    Raises ValueError when the page is not the target release. Returns {"values": {...}, "fields": {...}}:
    a metric is in "values" only when field 1 and at least one field 2 exist and agree.
    """
    text = as_text(raw_or_text)
    tgt = target(month, year)
    if not title_ok(text, "CONSUMER PRICE INDEX", month, year):
        raise ValueError("the page title does not name the target month")
    fields: dict = {k: {} for k in ("cpi_mom", "cpi_yoy", "core_mom", "core_yoy")}
    a = segment(text, "Table A. Percent changes in CPI for All Urban Consumers", ("Footnotes", "Table 1."))
    if a:
        head = a[:a.find(" All items ")] if " All items " in a else ""
        ms = months_in(head)
        if len(ms) == 8 and ms[0] == tgt and ms[-1] == tgt:
            for key, label in (("cpi", "All items"), ("core", "All items less food and energy")):
                m = re.search(rf" {re.escape(label)} {VAL} {VAL} {VAL} {VAL} {VAL} {VAL} {VAL} {VAL}", a)
                if m:
                    fields[f"{key}_mom"]["table_a"] = dec(m.group(7))
                    fields[f"{key}_yoy"]["table_a"] = dec(m.group(8))
    t1 = segment(text, "Table 1. Consumer Price Index for All Urban Consumers (CPI-U): U.S. city average, by expenditure",
                 ("Table 2.",), need="Expenditure category", size=40000)
    if t1 and re.search(rf"by expenditure category, {month} {year}", t1):
        head = t1[t1.find("Expenditure category"):t1.find(" All items ")] if " All items " in t1 else ""
        ms = months_in(head)
        if len(ms) == 14 and ms[-1] == tgt and ms[5] == tgt:
            idx = r"(\d+\.\d{3}|-)"
            for key, label in (("cpi", "All items"), ("core", "All items less food and energy")):
                m = re.search(rf" {re.escape(label)} (\d+\.\d{{3}}) {idx} {idx} {idx} {VAL} {VAL} {VAL} {VAL} {VAL}", t1)
                if m:
                    fields[f"{key}_yoy"]["table_1"] = dec(m.group(5))
                    fields[f"{key}_mom"]["table_1"] = dec(m.group(9))
    s = text[:60000]
    m = re.search(rf"\(CPI-U\) {VERB}(?: (\d+\.\d) percent)? on a seasonally adjusted basis in {month}\b", s)
    if m:
        fields["cpi_mom"]["sentence"] = signed(m.group(1), m.group(2))
    m = (re.search(r"Over the last 12 months, the all items index (increased|rose|decreased|fell|declined) (\d+\.\d) percent "
                   r"before seasonal adjustment", s)
         or re.search(rf"The all items index (increased|rose|decreased|fell|declined) (\d+\.\d) percent for the 12 months "
                      rf"ending {month}\b", s))
    if m:
        fields["cpi_yoy"]["sentence"] = signed(m.group(1), m.group(2))
    m = re.search(rf"The index for all items less food and energy {VERB}(?: (\d+\.\d) percent)? in {month}\b", s)
    if m:
        fields["core_mom"]["sentence"] = signed(m.group(1), m.group(2))
    m = re.search(r"The all items less food and energy index (increased|rose|decreased|fell|declined) (\d+\.\d) percent "
                  r"over the (?:last 12 months|past 12 months|past year|last year|year)", s)
    if m:
        fields["core_yoy"]["sentence"] = signed(m.group(1), m.group(2))
    values = {}
    for k, f in fields.items():
        v = agree(f.get("table_a"), [f.get("table_1"), f.get("sentence")])
        if v is not None:
            values[k] = v
    return dict(values=values, fields=fields)


# ---- Employment Situation -----------------------------------------------------------------------------------------
def parse_empsit(raw_or_text: str, month: str, year: int) -> dict:
    """Employment Situation -> nfp_k (change of total nonfarm payrolls, thousands) and u3 (percent, one decimal).

    nfp_k: field 1 Summary table B "Total nonfarm" (target month); field 2 Table B-1 "Total nonfarm" change (its
    seasonally adjusted level difference must be within 1 thousand of it) and the headline number.
    u3: field 1 Table A-15 U-3 seasonally adjusted (target month); field 2 Summary table A "Unemployment rate"
    (target month) and the headline rate.
    """
    text = as_text(raw_or_text)
    tgt = target(month, year)
    if not title_ok(text, "THE EMPLOYMENT SITUATION", month, year):
        raise ValueError("the page title does not name the target month")
    fields: dict = {"nfp_k": {}, "u3": {}}
    b = segment(text, "Summary table B. Establishment data, seasonally adjusted", ("Summary table", "Footnotes"),
                need="Total nonfarm")
    if b:
        head = b[:b.find(" Total nonfarm ")]
        ms = months_in(head)
        m = re.search(rf" Total nonfarm {INT} {INT} {INT} {INT}", b)
        if len(ms) == 4 and ms[-1] == tgt and m:
            fields["nfp_k"]["summary_b"] = dec(m.group(4))
    b1 = segment(text, "Table B-1. Employees on nonfarm payrolls by industry sector and selected industry detail",
                 ("Total private",), need="Total nonfarm")
    if b1:
        head = b1[:b1.find(" Total nonfarm ")]
        ms = months_in(head)
        m = re.search(rf" Total nonfarm {INT} {INT} {INT} {INT} {INT} {INT} {INT} {INT} {INT}", b1)
        if len(ms) == 10 and ms[7] == tgt and ms[9] == tgt and m:
            chg, s3, s4 = dec(m.group(9)), dec(m.group(7)), dec(m.group(8))
            if chg is not None and s3 is not None and s4 is not None and abs((s4 - s3) - chg) <= 1:
                fields["nfp_k"]["table_b1"] = chg
            else:
                fields["nfp_k"]["table_b1_bad"] = str(chg)
    a = segment(text, "Summary table A. Household data, seasonally adjusted", ("Summary table B", "Footnotes"),
                need="Category")
    if a:
        head = a[:a.find(" Employment status ")] if " Employment status " in a else a[:400]
        ms = months_in(head)
        m = re.search(rf" Unemployment rate {VAL} {VAL} {VAL} {VAL} {VAL}", a)
        if len(ms) == 6 and ms[3] == tgt and ms[5] == tgt and m:
            fields["u3"]["summary_a"] = dec(m.group(4))
    a15 = segment(text, "Table A-15. Alternative measures of labor underutilization", ("U-4 ",), need="Measure")
    if a15:
        head = a15[:a15.find(" U-1 ")] if " U-1 " in a15 else ""
        ms = months_in(head)
        m = re.search(rf"\(official unemployment rate\) {VAL} {VAL} {VAL} {VAL} {VAL} {VAL} {VAL} {VAL} {VAL}", a15)
        if len(ms) == 9 and ms[2] == tgt and ms[8] == tgt and m:
            fields["u3"]["table_a15"] = dec(m.group(9))
    s = first_sentence(text, "THE EMPLOYMENT SITUATION", month, year)
    m = re.search(r"nonfarm payroll employment[^.]{0,60}?\(?([+-]?\d{1,3}(?:,\d{3})+)\)?", s)
    if m:
        n = Decimal(m.group(1).replace(",", "").replace("+", ""))
        pre = s[max(0, m.start(1) - 40):m.start(1)]
        if re.search(r"(declined|decreased|fell|edged down|lost)", pre) and n > 0:
            n = -n
        if n % 1000 == 0:
            fields["nfp_k"]["sentence"] = n / 1000
    m = re.search(r"unemployment rate[^.]{0,40}?(\d+\.\d) percent", s)
    if m:
        fields["u3"]["sentence"] = Decimal(m.group(1))
    values = {}
    v = agree(fields["nfp_k"].get("summary_b"), [fields["nfp_k"].get("table_b1"), fields["nfp_k"].get("sentence")])
    if v is not None and "table_b1_bad" not in fields["nfp_k"]:
        values["nfp_k"] = v
    v = agree(fields["u3"].get("table_a15"), [fields["u3"].get("summary_a"), fields["u3"].get("sentence")])
    if v is not None:
        values["u3"] = v
    return dict(values=values, fields=fields)


# ---- JOLTS --------------------------------------------------------------------------------------------------------
def parse_jolts(raw_or_text: str, month: str, year: int) -> dict:
    """JOLTS -> jolts_k (seasonally adjusted total nonfarm job openings, thousands).

    Field 1: Table 1 "Total" level of the target month; the level less the prior month level must equal the
    "Change from" column (within 1). Field 2: Table A "Total" job openings of the target month (equal), and the
    headline "X.X million" (within 50 thousand).
    """
    text = as_text(raw_or_text)
    tgt = target(month, year)
    if not title_ok(text, "JOB OPENINGS AND LABOR TURNOVER", month, year):
        raise ValueError("the page title does not name the target month")
    f: dict = {}
    t1 = segment(text, "Table 1. Job openings levels and rates by industry and region, seasonally adjusted",
                 ("INDUSTRY",), need="Levels (in thousands)")
    if t1:
        head = t1[:t1.find(" Total ")] if " Total " in t1 else ""
        ms = months_in(head)
        m = re.search(rf" Total {INT} {INT} {INT} {INT} {INT} {INT}", t1)
        if len(ms) >= 7 and ms[4] == tgt and ms[6] == tgt and m:
            lvl, prior, chg = dec(m.group(5)), dec(m.group(4)), dec(m.group(6))
            if lvl is not None and prior is not None and chg is not None and abs((lvl - prior) - chg) <= 1:
                f["table_1"] = lvl
            else:
                f["table_1_bad"] = str(lvl)
    ta = segment(text, "Table A. Job openings, hires, and total separations by industry, seasonally adjusted",
                 ("Total private",), need="Category")
    if ta:
        head = ta[:ta.find("LEVELS BY INDUSTRY")] if "LEVELS BY INDUSTRY" in ta else ""
        ms = months_in(head)
        m = re.search(rf"LEVELS BY INDUSTRY \(in thousands\) Total {INT} {INT} {INT}", ta)
        if len(ms) == 9 and ms[2] == tgt and m:
            f["table_a"] = dec(m.group(3))
    s = first_sentence(text, "JOB OPENINGS AND LABOR TURNOVER", month, year)
    m = re.search(r"job openings[^.]{0,80}? (\d+\.\d) million", s)
    if m:
        f["headline_m"] = Decimal(m.group(1))
    values = {}
    lvl = f.get("table_1")
    if lvl is not None and "table_1_bad" not in f:
        ok_a = f.get("table_a") is None or f["table_a"] == lvl
        ok_h = f.get("headline_m") is None or abs(f["headline_m"] * 1000 - lvl) <= 50
        if ok_a and ok_h and (f.get("table_a") is not None or f.get("headline_m") is not None):
            values["jolts_k"] = lvl
    return dict(values=values, fields={"jolts_k": f})


PARSERS = {"bls_cpi": parse_cpi, "bls_empsit": parse_empsit, "bls_jolts": parse_jolts}
PERCENT_METRICS = {"cpi_mom", "cpi_yoy", "core_mom", "core_yoy", "u3"}
COUNT_METRICS = {"nfp_k", "jolts_k"}
MAX_SURPRISE = {"cpi_mom": Decimal("0.3"), "cpi_yoy": Decimal("0.3"), "core_mom": Decimal("0.3"),
                "core_yoy": Decimal("0.3"), "u3": Decimal("0.3"), "nfp_k": Decimal(400), "jolts_k": Decimal(600)}


# ---- market questions -> ranges -----------------------------------------------------------------------------------
TIE_HIGH = re.compile(r"exactly between two brackets[^.]{0,120}higher", re.I | re.S)
CNUM = r"(-?\d+(?:\.\d+)?) ?([kKmM])\b"


def count_k(num: str, unit: str) -> Decimal:
    v = Decimal(num) * (1000 if unit in "mM" else 1)
    if v != v.to_integral_value():
        raise ValueError(f"not a whole number of thousands: {num}{unit}")
    return v.to_integral_value()


def parse_count_range(question: str, tie_high: bool):
    """(lo, hi) inclusive in thousands on the integer grid, for a jobs or JOLTS bracket question. None if not understood.

    'between a and b' is [a, b - 1] only when the event text sends a value on a bound to the higher bracket (tie_high);
    without that rule it is [a, b], so two neighbours overlap and the event fails the partition check (no order)."""
    q = question.replace("−", "-").replace("–", "-")
    try:
        m = re.search(rf"between {CNUM} and {CNUM}", q)
        if m:
            lo, hi = count_k(m.group(1), m.group(2)), count_k(m.group(3), m.group(4))
            return (lo, hi - 1) if tie_high else (lo, hi)
        m = re.search(rf"(?:less than|fewer than|below|under) {CNUM}", q)
        if m:
            return -INF, count_k(m.group(1), m.group(2)) - 1
        m = re.search(rf"(?:at least) {CNUM}", q) or re.search(rf"{CNUM} or more", q)
        if m:
            return count_k(m.group(1), m.group(2)), INF
        m = re.search(rf"(?:more than|greater than|above|over) {CNUM}", q)
        if m:
            return count_k(m.group(1), m.group(2)) + 1, INF
    except (ValueError, InvalidOperation):
        return None
    return None


# ---- prices and orders --------------------------------------------------------------------------------------------
def fee_per_share(p: float, rate: float) -> float:
    return rate * p * (1 - p)


def net_edge(ask: float, rate: float) -> float:
    """Per-share profit of a buy at `ask` of a token that pays 1, after the taker fee."""
    return 1 - ask - fee_per_share(ask, rate)


def ceil_cent(x: float) -> float:
    return int(-(-round(x * 100, 6) // 1)) / 100


def round_up_tick(p: float, tick: float) -> float:
    n = -(-round(p / tick, 6) // 1)
    return round(n * tick, 6)


def order_size(ask: float, *, cap: float, slip: float, tick: float, min_shares: float, rate: float,
               min_usd: float = 1.0) -> dict:
    """The minimum-size FAK BUY for a best ask: limit L = min(cap, ask + slip) on the tick grid; amount = the USD of
    `min_shares` at L (at least min_usd), rounded up to the cent; worst = amount + the fee at L (USD at risk)."""
    limit = min(cap, round_up_tick(ask + slip, tick))
    amount = max(min_usd, ceil_cent(min_shares * limit))
    worst = ceil_cent(amount * (1 + rate * (1 - limit)))
    return dict(limit=round(limit, 6), amount=amount, worst=worst, shares_at_limit=round(amount / limit, 4))


# ---- schedule -----------------------------------------------------------------------------------------------------
def archive_url(code: str, t_iso: str) -> str:
    d = t_iso[:10]
    return f"https://www.bls.gov/news.release/archives/{code}_{d[5:7]}{d[8:10]}{d[:4]}.htm"
