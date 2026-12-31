"""Per-call timings on the SDK's existing synchronous HTTP connection pool."""

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import perf_counter
from typing import Any

import httpx

_active: ContextVar[Any] = ContextVar("order_http_timing", default=None)
_hook_lock = Lock()


class _Timing:
    def __init__(self):
        self.started = perf_counter()
        self.marks: dict[str, float] = {}
        self.connect_started: dict[str, float] = {}
        self.connect_seconds = 0.0
        self.trace_available = False
        self.http_version: str | None = None

    def trace(self, event: str, info: dict) -> None:
        # Trace info contains requests, headers and streams. Never retain or log it.
        now = perf_counter()
        operation, _, state = event.rpartition(".")
        name = operation.rsplit(".", 1)[-1]
        self.trace_available = True
        if name in ("connect_tcp", "connect_unix_socket", "start_tls"):
            if state == "started":
                self.connect_started[operation] = now
            elif state in ("complete", "failed"):
                start = self.connect_started.pop(operation, None)
                if start is not None:
                    self.connect_seconds += now - start
        if name == "send_request_headers" and state == "started":
            self.marks.setdefault("upload_started_at", now)
        elif name == "send_request_body" and state == "complete":
            self.marks["upload_complete_at"] = now
        elif name == "receive_response_headers" and state == "complete":
            self.marks["response_headers_at"] = now
        elif name == "receive_response_body" and state == "complete":
            self.marks["response_body_at"] = now
        if state == "failed":
            self.marks.setdefault("http_failed_at", now)

    def finish(self, output: dict[str, Any], error_type: str | None) -> None:
        ended = perf_counter()
        marks = self.marks

        def span(start: str, end: str) -> float | None:
            if start not in marks or end not in marks:
                return None
            return round(max(0.0, marks[end] - marks[start]) * 1000, 3)

        marks["post_finished_at"] = ended
        # The answer is parsed when the post returns, or when the SDK raises after the whole body came in
        # (a 4xx kill or a 5xx: the SDK raises on the status code, the download is not cut).
        if "response_headers_at" in marks and (error_type is None or "response_body_at" in marks):
            marks["parse_complete_at"] = ended
        # Failed stages report elapsed time up to failure, with explicit completion flags.
        boundary = marks.get("http_failed_at", ended)
        for start, end in (("request_started_at", "upload_started_at"),
                           ("upload_started_at", "upload_complete_at"),
                           ("upload_complete_at", "response_headers_at"),
                           ("response_headers_at", "parse_complete_at")):
            if error_type and self.trace_available and start in marks and end not in marks:
                marks["partial_stage_end_at"] = boundary
                break
        output.update(marks)
        output.update(
            trace_available=self.trace_available,
            http_total_ms=round((ended - self.started) * 1000, 3),
            request_prepare_ms=round((marks["request_started_at"] - self.started) * 1000, 3)
            if "request_started_at" in marks else None,
            # Includes pool acquisition, DNS/TCP/TLS and protocol setup. httpcore
            # has no pool acquisition or DNS boundary: those exact splits are unavailable.
            connection_acquire_ms=span("request_started_at", "upload_started_at"),
            connection_setup_ms=round(self.connect_seconds * 1000, 3) if self.trace_available else None,
            pool_wait_ms=None,
            dns_ms=None,
            request_upload_ms=span("upload_started_at", "upload_complete_at"),
            upload_to_response_headers_ms=span("upload_complete_at", "response_headers_at"),
            response_download_parse_ms=span("response_headers_at", "post_finished_at"),
            upload_complete="upload_complete_at" in marks,
            response_headers_complete="response_headers_at" in marks,
            response_download_parse_complete="parse_complete_at" in marks,
            http_version=self.http_version,
            post_complete=error_type is None,
            error_type=error_type,
        )
        if "partial_stage_end_at" in marks:
            output["partial_stage_ms"] = span(start, "partial_stage_end_at")
            output["partial_stage"] = {"request_started_at": "connection_acquire",
                                       "upload_started_at": "request_upload",
                                       "upload_complete_at": "upload_to_response_headers",
                                       "response_headers_at": "response_download_parse"}[start]


def _request_hook(request: httpx.Request) -> None:
    active = _active.get()
    if active is None or request.method != "POST" or request.url.path != "/order":
        return
    timing = active
    timing.marks["request_started_at"] = perf_counter()
    previous = request.extensions.get("trace")

    def trace(event: str, info: dict) -> None:
        # Preserve any pre-existing trace callback and its error semantics.
        if previous is not None:
            previous(event, info)
        try:
            timing.trace(event, info)
        except Exception:
            pass  # Observability must never interrupt sending or receiving an order.

    request.extensions["trace"] = trace


def _response_hook(response: httpx.Response) -> None:
    active = _active.get()
    if active is None:
        return
    try:
        request = response.request
        if request.method == "POST" and request.url.path == "/order":
            active.http_version = response.http_version
    except Exception:
        pass  # Observability must never interrupt receiving an order answer.


def install_order_http_hooks(sdk: Any) -> None:
    """Install the hooks once on the existing authenticated SDK HTTP client (also before the first order)."""
    try:
        client = sdk._ctx.secure_clob._client
        with _hook_lock:
            hooks = client.event_hooks
            for name, hook in (("request", _request_hook), ("response", _response_hook)):
                if hook not in hooks[name]:
                    hooks[name].append(hook)
    except Exception:
        pass  # An unsupported/instrumented transport must still post normally.


@contextmanager
def capture_order_http(sdk: Any, output: dict[str, Any]):
    """Populate output even when SDK posting/parsing raises; never replace its transport."""
    output.clear()
    timing = _Timing()
    install_order_http_hooks(sdk)
    token = _active.set(timing)
    error_type = None
    try:
        yield
    except BaseException as error:
        error_type = type(error).__name__
        raise
    finally:
        _active.reset(token)
        try:
            timing.finish(output, error_type)
        except Exception:
            pass  # Preserve the SDK result or exception if timing collection fails.
