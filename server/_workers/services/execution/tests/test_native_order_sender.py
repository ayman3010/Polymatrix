"""The native (libcurl) order sender sends the SDK's exact request and raises the SDK's errors.

A local HTTP server stands in for the CLOB; the same requests also go through the SDK's own transport, and the
two recorded requests must agree (body bytes, auth headers that sign that body)."""

import base64
import hashlib
import hmac
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

pycurl = pytest.importorskip("pycurl")

from polymarket.clients._transport import SyncTransport, TransportOptions  # noqa: E402
from polymarket.errors import RateLimitError, RequestRejectedError, TransportError  # noqa: E402

from _clients.native_order_sender import NativeOrderSender  # noqa: E402

SECRET = base64.urlsafe_b64encode(b"k" * 32).decode()
PAYLOAD = {"deferExec": False, "order": {"maker": "0xabc", "salt": 12345, "makerAmount": "1000000",
                                         "side": "BUY", "signature": "0x" + "ab" * 65}, "orderType": "FAK",
           "owner": "owner-key"}


def _resolver(method, path, body):
    ts = 1793500000
    message = f"{ts}{method}{path}" + (body or "")
    sig = base64.urlsafe_b64encode(hmac.new(base64.urlsafe_b64decode(SECRET), message.encode(),
                                            hashlib.sha256).digest()).decode()
    return {"POLY_ADDRESS": "0x1", "POLY_API_KEY": "key", "POLY_PASSPHRASE": "pass",
            "POLY_SIGNATURE": sig, "POLY_TIMESTAMP": str(ts)}


class _Server:
    def __init__(self):
        self.requests = []
        self.answer = (200, {"success": True, "orderID": "0x1", "status": "matched"}, {})
        self.connections = set()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _reply(self):
                outer.connections.add(self.client_address)
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append({"method": self.command, "path": self.path, "body": body,
                                       "headers": {k.lower(): v for k, v in self.headers.items()}})
                status, data, extra = outer.answer if self.command == "POST" else (200, {"t": 1}, {})
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            do_POST = _reply
            do_GET = _reply

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def server():
    s = _Server()
    yield s
    s.close()


def _transport(url):
    return SyncTransport(base_url=url, header_resolver=_resolver, options=TransportOptions(http2=False))


def test_the_native_post_sends_the_sdk_request_byte_for_byte(server):
    sdk = _transport(server.url)
    native = NativeOrderSender(sdk)
    assert sdk.post_json("/order", json=PAYLOAD) == native.post_json("/order", PAYLOAD)
    via_sdk, via_native = server.requests
    assert via_native["body"] == via_sdk["body"]
    for name in ("poly_address", "poly_api_key", "poly_passphrase", "poly_signature", "poly_timestamp",
                 "content-type"):
        assert via_native["headers"][name] == via_sdk["headers"][name]
    assert via_native["headers"]["user-agent"] == via_sdk["headers"]["user-agent"]  # Cloudflare needs one
    assert "expect" not in via_native["headers"]
    # The signature signs exactly the bytes sent.
    assert _resolver("POST", "/order", via_native["body"].decode())["POLY_SIGNATURE"] == \
        via_native["headers"]["poly_signature"]


def test_the_native_post_reuses_its_connection_and_fills_the_timing_fields(server):
    native = NativeOrderSender(_transport(server.url))
    first, second = {}, {}
    native.post_json("/order", PAYLOAD, http_timings=first)
    native.post_json("/order", PAYLOAD, http_timings=second)
    assert len(server.connections) == 1
    assert first["new_connections"] == 1 and second["new_connections"] == 0
    for key in ("request_started_at", "upload_started_at", "upload_complete_at", "response_headers_at",
                "post_finished_at", "http_total_ms", "upload_to_response_headers_ms"):
        assert second[key] is not None
    assert second["post_complete"] is True and second["error_type"] is None and second["sender"] == "native"


@pytest.mark.parametrize("status,error", [(400, RequestRejectedError), (500, RequestRejectedError),
                                          (429, RateLimitError)])
def test_an_error_answer_raises_the_sdk_error(server, status, error):
    server.answer = (status, {"error": "no orders found to match with FAK order"}, {})
    sdk, native = _transport(server.url), NativeOrderSender(_transport(server.url))
    with pytest.raises(error) as by_sdk:
        sdk.post_json("/order", json=PAYLOAD)
    timings = {}
    with pytest.raises(error) as by_native:
        native.post_json("/order", PAYLOAD, http_timings=timings)
    assert str(by_native.value) == str(by_sdk.value)
    if error is RequestRejectedError:
        assert by_native.value.status == status
    assert timings["post_complete"] is False and timings["error_type"] == error.__name__
    # The connection stays usable after an error answer.
    server.answer = (200, {"success": True}, {})
    assert native.post_json("/order", PAYLOAD) == {"success": True}


def test_a_connection_that_never_opens_is_a_connect_error():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]                  # closed: nothing listens
    native = NativeOrderSender(_transport(f"http://127.0.0.1:{port}"))
    with pytest.raises(TransportError) as raised:
        native.post_json("/order", PAYLOAD)
    assert isinstance(raised.value.__cause__, httpx.ConnectError)


def test_a_connection_cut_after_the_send_may_have_landed():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def cut():
        conn, _ = listener.accept()
        conn.recv(65536)                           # the request arrived
        conn.close()                               # no answer

    threading.Thread(target=cut, daemon=True).start()
    native = NativeOrderSender(_transport(f"http://127.0.0.1:{listener.getsockname()[1]}"))
    with pytest.raises(TransportError) as raised:
        native.post_json("/order", PAYLOAD)
    assert not isinstance(raised.value.__cause__, (httpx.ConnectError, httpx.ConnectTimeout))
    listener.close()


def test_warm_opens_two_connections_and_the_next_order_uses_one(server):
    native = NativeOrderSender(_transport(server.url))
    assert native.warm() == 2
    assert [r["path"] for r in server.requests] == ["/time", "/time"]
    timings = {}
    native.post_json("/order", PAYLOAD, http_timings=timings)
    assert timings["new_connections"] == 0 and server.requests[-1]["method"] == "POST"
    assert server.requests[-1]["body"] == json.dumps(PAYLOAD, separators=(",", ":")).encode()
    native.close()
    assert native.warm() == 0


def test_the_trading_client_posts_through_the_native_sender(server):
    from eth_account import Account
    from _clients.clob_trading_client import TradingClient
    client = TradingClient.offline(private_key=Account.create().key.hex())
    assert not client.native_sender                # tests make clients with the SDK sender (conftest)
    token = "91844443486030156542344452588457846475720684888861443594430528050641451389454"
    client.preload_market(condition_id="0x" + "11" * 32, asset_ids=[token], tick_size=0.01)
    signed = client.create_market_order(asset_id=token, side="BUY", amount=1.0, cap_price=0.5)
    client._native = NativeOrderSender(_transport(server.url))
    assert client.native_sender
    server.answer = (200, {"success": True, "orderID": "0xabc", "status": "matched", "makingAmount": "1",
                           "takingAmount": "2", "tradeIDs": ["t1"], "transactionsHashes": [], "errorMsg": ""}, {})
    timings = {}
    answer = client.post_order(signed, http_timings=timings)
    assert answer["success"] and answer["orderID"] == "0xabc" and answer["tradeIDs"] == ["t1"]
    sent = json.loads(server.requests[-1]["body"])
    assert sent["orderType"] == "FAK" and sent["deferExec"] is False and sent["order"]["signature"] == signed.signature
    assert timings["sender"] == "native"


def test_a_client_gets_the_native_sender_unless_it_is_switched_off(monkeypatch):
    from eth_account import Account
    import _clients.clob_trading_client as module
    monkeypatch.setattr(module, "NATIVE_ORDER_SENDER", True)
    assert module.TradingClient.offline(private_key=Account.create().key.hex()).native_sender
    monkeypatch.setattr(module, "NATIVE_ORDER_SENDER", False)
    assert not module.TradingClient.offline(private_key=Account.create().key.hex()).native_sender


def _read_request(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    while len(rest) < length:
        rest += conn.recv(65536)
    return head.split(b"\r\n")[0]


@pytest.mark.parametrize("second", ["reject", "refuse"])
def test_a_post_cut_on_a_reused_connection_is_sent_once_and_may_have_landed(monkeypatch, second):
    """libcurl sends a POST again on a fresh connection when a reused one dies before the answer. A signed order
    must go out once: the body cannot rewind, so the post fails as 'may have landed' (never 'surely refused')."""
    import _clients.native_order_sender as module
    from _workers.services.execution.order_execution_service import OrderExecutionService
    monkeypatch.setattr(module, "WARM_HANDLES", 1)
    monkeypatch.setattr(module, "TOTAL_TIMEOUT_MS", 1500)
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    posts = []

    def serve():
        conn, _ = listener.accept()
        _read_request(conn)                                      # the warm-up GET
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 7\r\n\r\n{\"t\":1}")
        posts.append(_read_request(conn))                        # the order arrives in full, then the cut
        conn.close()
        if second == "refuse":
            listener.close()
            return
        listener.settimeout(2)
        try:
            again, _ = listener.accept()
        except OSError:
            return
        posts.append(_read_request(again))
        body = b'{"error":"duplicate order"}'
        again.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n"
                      % len(body) + body)

    threading.Thread(target=serve, daemon=True).start()
    native = NativeOrderSender(_transport(f"http://127.0.0.1:{listener.getsockname()[1]}"))
    assert native.warm() == 1
    with pytest.raises(Exception) as raised:
        native.post_json("/order", PAYLOAD)
    time.sleep(0.3)
    assert len(posts) == 1                                       # never sent a second time
    assert OrderExecutionService._post_may_have_landed(raised.value) is True


def test_warm_never_takes_the_last_idle_handle_and_the_stack_is_capped(server, monkeypatch):
    import _clients.native_order_sender as module
    native = NativeOrderSender(_transport(server.url))
    handles = [native._new_handle() for _ in range(module.MAX_IDLE_HANDLES + 2)]
    for handle in handles:
        native._give_back(handle)
    assert len(native._idle) == module.MAX_IDLE_HANDLES      # the oldest were closed
    seen = []
    real = native._warm_one

    def spy(handle):
        seen.append(len(native._idle))                       # idle handles left while this one warms
        return real(handle)

    monkeypatch.setattr(native, "_warm_one", spy)
    assert native.warm() == module.MAX_IDLE_HANDLES
    assert min(seen) >= 1                                    # a concurrent order always finds an idle handle
    assert len(native._idle) == module.MAX_IDLE_HANDLES


def test_a_warm_up_with_an_error_answer_does_not_count(server, monkeypatch):
    native = NativeOrderSender(_transport(server.url))
    monkeypatch.setattr(server, "answer", server.answer)
    original = server.httpd.RequestHandlerClass.do_GET

    def forbidden(handler):
        handler.send_response(403)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    monkeypatch.setattr(server.httpd.RequestHandlerClass, "do_GET", forbidden)
    assert native.warm() == 0 and native._idle == []
    monkeypatch.setattr(server.httpd.RequestHandlerClass, "do_GET", original)
