"""Order POSTs over libcurl (pycurl): the SDK's body, auth headers, errors and answer, on a native HTTP/1.1 sender.

Measured on the box (2026-11-01, 200 signed POST /order each, fake key, 401): pycurl HTTP/1.1 p50 27.7 ms, p99
36.9 ms; httpx HTTP/2 (the SDK's transport) p50 29.7 ms, p99 55.4 ms. Only the send changes:
- the body is the SDK's compact JSON, and the SDK's header resolver signs that exact string (L2 HMAC);
- a 4xx/5xx answer raises the SDK's own errors (RequestRejectedError, RateLimitError) from an httpx.Response
  built from the curl answer, so callers handle it exactly as before;
- a curl failure raises the SDK's TransportError; its cause is httpx.ConnectError / ConnectTimeout only when
  the connection never opened (nothing was sent), else httpx.ReadError (the order may have landed).
One curl handle per concurrent post (a LIFO stack, so the warmest connection goes first); each keeps its own
keep-alive connection. warm() sends GET /time on the idle handles, on the bots' keep-warm timer.
Cloudflare refuses (403) a request with no User-Agent: the handles send httpx's.
"""

from __future__ import annotations

import io
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional

import httpx
import pycurl
from polymarket.clients._transport import _notify_rate_limit_update, _raise_for_response_status, _read_json
from polymarket.errors import TransportError

logger = logging.getLogger(__name__)

USER_AGENT = f"python-httpx/{httpx.__version__}"
CONNECT_TIMEOUT_MS = 5000
TOTAL_TIMEOUT_MS = 11000            # the SDK's read timeout is 10 s; the longest exchange hold seen is 3.5 s
WARM_HANDLES = 2                    # handles kept open and warm before the first order
MAX_IDLE_HANDLES = 4                # more idle handles are closed (the oldest first)
# Curl errors that come before any byte of the request is sent: the exchange surely did not get the order.
_NOT_SENT = {
    pycurl.E_COULDNT_RESOLVE_HOST: httpx.ConnectError,
    pycurl.E_COULDNT_CONNECT: httpx.ConnectError,
    pycurl.E_SSL_CONNECT_ERROR: httpx.ConnectError,
}


class NativeOrderSender:
    """POST JSON with the SDK transport's base URL, header resolver and rate-limit listener (`transport` is
    the SDK's SyncTransport for the authenticated CLOB)."""

    def __init__(self, transport: Any):
        self._base_url = str(transport._base_url).rstrip("/")
        self._header_resolver = transport._header_resolver
        self._on_rate_limit_update = getattr(transport, "_on_rate_limit_update", None)
        self._logger = getattr(transport, "_logger", None)
        self._idle: List[pycurl.Curl] = []
        self._lock = threading.Lock()
        self._closed = False

    def _new_handle(self) -> pycurl.Curl:
        handle = pycurl.Curl()
        handle.setopt(pycurl.NOSIGNAL, 1)
        handle.setopt(pycurl.HTTP_VERSION, pycurl.CURL_HTTP_VERSION_1_1)
        handle.setopt(pycurl.USERAGENT, USER_AGENT)
        handle.setopt(pycurl.TCP_KEEPALIVE, 1)
        handle.setopt(pycurl.CONNECTTIMEOUT_MS, CONNECT_TIMEOUT_MS)
        handle.setopt(pycurl.TIMEOUT_MS, TOTAL_TIMEOUT_MS)
        return handle

    def _take(self) -> pycurl.Curl:
        with self._lock:
            if self._idle:
                return self._idle.pop()
        return self._new_handle()

    def _give_back(self, handle: pycurl.Curl) -> None:
        extra = None
        with self._lock:
            if self._closed:
                extra = handle
            else:
                self._idle.append(handle)
                if len(self._idle) > MAX_IDLE_HANDLES:
                    extra = self._idle.pop(0)
        if extra is not None:
            extra.close()

    def post_json(self, path: str, payload: Any, *, http_timings: Optional[Dict[str, Any]] = None) -> Any:
        """The SDK's SyncTransport.post_json for one JSON body, over curl."""
        started = time.perf_counter()
        body = json.dumps(payload, separators=(",", ":"))
        headers = {"Content-Type": "application/json"}
        if self._header_resolver is not None:
            headers.update(self._header_resolver("POST", path, body))
        content = body.encode("utf-8")
        url = self._base_url + path
        handle = self._take()
        answer, lines = io.BytesIO(), []
        handle.setopt(pycurl.URL, url)
        handle.setopt(pycurl.POST, 1)
        # The body comes from a reader that cannot rewind: libcurl sends a POST again by itself when a reused
        # connection dies before the answer ("retrying a fresh connect"), and a signed order must go out once
        # only. With no rewind, that case fails with E_SEND_FAIL_REWIND (a ReadError: the order may have landed).
        handle.setopt(pycurl.READFUNCTION, io.BytesIO(content).read)
        handle.setopt(pycurl.SEEKFUNCTION, _no_rewind)
        handle.setopt(pycurl.POSTFIELDSIZE, len(content))
        handle.setopt(pycurl.HTTPHEADER, [f"{k}: {v}" for k, v in headers.items()] + ["Expect:"])
        handle.setopt(pycurl.WRITEFUNCTION, answer.write)
        handle.setopt(pycurl.HEADERFUNCTION, lines.append)
        if http_timings is not None:
            http_timings.clear()
        performed = time.perf_counter()
        try:
            handle.perform()
        except pycurl.error as error:
            code = error.args[0] if error.args else None
            sent_bytes = _info(handle, pycurl.SIZE_UPLOAD_T, 0) or 0
            cause_type = _NOT_SENT.get(code)
            if cause_type is None and code == pycurl.E_OPERATION_TIMEDOUT and sent_bytes == 0 \
                    and not _info(handle, pycurl.APPCONNECT_TIME, 0):
                cause_type = httpx.ConnectTimeout          # timed out before the TLS connection opened
            message = str(error.args[1] if len(error.args) > 1 else error) or "Request failed"
            if http_timings is not None:
                _fill_timings(http_timings, handle, started, performed, error_type=type(error).__name__,
                              curl_error=code)
            handle.close()                                  # its connection state is not known: never reuse it
            logger.warning("native POST %s failed (curl %s, %s): %s", path, code,
                           "not sent" if cause_type else "may have landed", message)
            cause = (cause_type or httpx.ReadError)(message)
            raise TransportError(message) from cause
        status = handle.getinfo(pycurl.RESPONSE_CODE)
        if http_timings is not None:
            _fill_timings(http_timings, handle, started, performed)
        self._give_back(handle)
        response = httpx.Response(status, headers=_header_pairs(lines), content=answer.getvalue(),
                                  request=httpx.Request("POST", url))
        _notify_rate_limit_update(self._on_rate_limit_update, self._logger, response)
        try:
            _raise_for_response_status(response, path=path)
            return _read_json(response)
        except Exception as error:
            if http_timings is not None:            # as order_http_timing marks a post that raised
                http_timings.update(post_complete=False, error_type=type(error).__name__)
            raise

    def warm(self) -> int:
        """GET /time on the idle handles, one at a time, the least recently used first, so the next order finds
        a warm connection. It opens WARM_HANDLES first, and never takes the last idle handle, so a concurrent
        order always finds one. Returns the number of handles warmed; a handle that fails is closed."""
        with self._lock:
            if self._closed:
                return 0
            count = len(self._idle)
        warmed = 0
        for _ in range(max(0, WARM_HANDLES - count)):
            warmed += self._warm_one(self._new_handle())
        for _ in range(count):
            with self._lock:
                if len(self._idle) < 2:
                    break
                handle = self._idle.pop(0)              # the bottom of the stack: idle the longest
            warmed += self._warm_one(handle)
        return warmed

    def _warm_one(self, handle: pycurl.Curl) -> int:
        try:
            handle.setopt(pycurl.URL, self._base_url + "/time")
            handle.setopt(pycurl.HTTPGET, 1)
            handle.setopt(pycurl.HTTPHEADER, [])
            handle.setopt(pycurl.WRITEFUNCTION, _discard)
            handle.setopt(pycurl.HEADERFUNCTION, _discard)
            handle.perform()
            if not 200 <= handle.getinfo(pycurl.RESPONSE_CODE) < 300:
                raise pycurl.error(0, f"warm-up answer {handle.getinfo(pycurl.RESPONSE_CODE)}")
        except pycurl.error as error:
            logger.warning("native sender warm-up failed: %s", error)
            handle.close()
            return 0
        self._give_back(handle)
        return 1

    def close(self) -> None:
        with self._lock:
            self._closed = True
            handles, self._idle = self._idle, []
        for handle in handles:
            handle.close()


def _no_rewind(offset: int, origin: int) -> int:
    return pycurl.SEEKFUNC_FAIL


def _discard(data: Any) -> None:
    return None


def _info(handle: pycurl.Curl, key: int, default: Any) -> Any:
    try:
        return handle.getinfo(key)
    except Exception:
        return default


def _header_pairs(lines: List[bytes]) -> List[tuple]:
    """Header pairs of the last answer block (a 1xx block before it is dropped)."""
    pairs: List[tuple] = []
    for raw in lines:
        line = raw.decode("iso-8859-1").rstrip("\r\n")
        if line.startswith("HTTP/"):
            pairs = []
        elif ":" in line:
            name, _, value = line.partition(":")
            pairs.append((name.strip(), value.strip()))
    return pairs


def _fill_timings(output: Dict[str, Any], handle: pycurl.Curl, started: float, performed: float,
                  error_type: Optional[str] = None, curl_error: Optional[int] = None) -> None:
    """The fields of order_http_timing (same names), from curl's own times (relative to `performed`; the JSON
    body and the auth headers are built from `started`, request_prepare_ms). curl has no mark for the end of the
    upload: the 744-byte body goes out in one write right after the headers, so upload_complete_at is set to
    upload_started_at (upload_complete_estimated)."""
    ended = time.perf_counter()

    def at(key: int) -> Optional[float]:
        value = _info(handle, key, 0) or 0
        return performed + value if value > 0 else None

    connects = _info(handle, pycurl.NUM_CONNECTS, 0) or 0
    upload_started = at(pycurl.PRETRANSFER_TIME)
    headers_at = at(pycurl.STARTTRANSFER_TIME)
    body_at = at(pycurl.TOTAL_TIME) if error_type is None else None
    marks = {"request_started_at": performed}
    if upload_started is not None:
        marks["upload_started_at"] = marks["upload_complete_at"] = upload_started
    if headers_at is not None:
        marks["response_headers_at"] = headers_at
    if body_at is not None:
        marks["response_body_at"] = body_at
        marks["parse_complete_at"] = ended
    marks["post_finished_at"] = ended

    def span(start: str, end: str) -> Optional[float]:
        if start not in marks or end not in marks:
            return None
        return round(max(0.0, marks[end] - marks[start]) * 1000, 3)

    setup = max(_info(handle, pycurl.APPCONNECT_TIME, 0) or 0, _info(handle, pycurl.CONNECT_TIME, 0) or 0)
    output.update(marks)
    output.update(
        sender="native",
        trace_available=True,
        http_total_ms=round((ended - started) * 1000, 3),
        request_prepare_ms=round((performed - started) * 1000, 3),
        connection_acquire_ms=span("request_started_at", "upload_started_at"),
        connection_setup_ms=round(setup * 1000, 3) if connects else 0.0,
        new_connections=connects,
        pool_wait_ms=None,
        dns_ms=round((_info(handle, pycurl.NAMELOOKUP_TIME, 0) or 0) * 1000, 3) if connects else None,
        request_upload_ms=span("upload_started_at", "upload_complete_at"),
        upload_complete_estimated=True,
        upload_to_response_headers_ms=span("upload_complete_at", "response_headers_at"),
        response_download_parse_ms=span("response_headers_at", "post_finished_at"),
        upload_complete="upload_complete_at" in marks and error_type is None,
        response_headers_complete="response_headers_at" in marks,
        response_download_parse_complete="parse_complete_at" in marks,
        http_version="HTTP/1.1",
        post_complete=error_type is None,
        error_type=error_type,
        curl_error=curl_error,
    )
