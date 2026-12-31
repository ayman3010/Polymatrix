"""kraken_recorder: messages go to the right file as they came; the book checksum and the trade ids are checked."""
import gzip
import json
import os
import sys
import zlib

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server", "backtesting", "research", "kraken-recorder"))

import kraken_recorder as K  # noqa: E402


def _checksum(asks, bids):
    s = "".join(K._digits(p) + K._digits(q) for p, q in asks) + "".join(K._digits(p) + K._digits(q) for p, q in bids)
    return zlib.crc32(s.encode())


SNAP = ('{"channel":"book","type":"snapshot","data":[{"symbol":"PF_XBTUSD",'
        '"bids":[{"price":62604,"qty":0.1002},{"price":62603.5,"qty":0.0160}],'
        '"asks":[{"price":62605,"qty":0.2395},{"price":62607,"qty":0.0001}],'
        '"checksum":%d,"timestamp":"2026-11-18T23:27:37.900000000Z"}]}')


def _update(bids, asks, checksum):
    lv = lambda xs: ",".join('{"price":%s,"qty":%s}' % x for x in xs)
    return ('{"channel":"book","type":"update","data":[{"symbol":"PF_XBTUSD","checksum":%d,'
            '"timestamp":"2026-11-18T23:27:37.953548667Z","bids":[%s],"asks":[%s]}]}' % (checksum, lv(bids), lv(asks)))


@pytest.fixture
def rec(tmp_path):
    r = K.Recorder(str(tmp_path), 0.0)
    yield r
    r.writer.close_all()


def _lines(root, kind):
    out = []
    for dirpath, _, names in os.walk(root):
        for n in sorted(names):
            if f"_{kind}_" in n:
                with gzip.open(os.path.join(dirpath, n), "rt") as f:
                    out += [json.loads(x) for x in f]
    return out


def test_subscribes_are_derivatives_book_trade_ticker():
    subs = K.subscribes(["PF_XBTUSD"])
    assert [s["params"]["channel"] for s in subs] == ["book", "trade", "ticker"]
    assert all(s["params"]["asset_class"] == "derivatives" and s["params"]["symbol"] == ["PF_XBTUSD"] for s in subs)
    assert subs[0]["params"]["depth"] == 10


def test_digits_form():
    assert K._digits("0.0160") == "160"
    assert K._digits("62603.5") == "626035"
    assert K._digits("62604") == "62604"


def test_book_checksum_and_raw_payload_kept(rec, tmp_path):
    ck = _checksum([("62605", "0.2395"), ("62607", "0.0001")], [("62604", "0.1002"), ("62603.5", "0.0160")])
    raw = (SNAP % ck).encode()
    rec.handle(raw)
    # level removed (qty 0.0000) and a new bid
    ck2 = _checksum([("62605", "0.2395"), ("62607", "0.0001")], [("62604", "0.1002"), ("62600", "1.5000")])
    up = _update([("62603.5", "0.0000"), ("62600", "1.5000")], [], ck2).encode()
    rec.handle(up)
    assert rec.books["PF_XBTUSD"].best() == (62604.0, 62605.0)
    rec.writer.close_all()
    lines = _lines(str(tmp_path), "book")
    assert [json.dumps(x["d"], separators=(",", ":")).encode() for x in lines] == \
        [json.dumps(json.loads(raw), separators=(",", ":")).encode(), json.dumps(json.loads(up), separators=(",", ":")).encode()]
    assert all(isinstance(x["r"], int) for x in lines)


def test_book_keeps_only_top_depth(rec):
    b = K.Book(depth=2)
    b.apply({"bids": [{"price": "3", "qty": "1"}, {"price": "2", "qty": "1"}, {"price": "1", "qty": "1"}],
             "asks": [{"price": "4", "qty": "1"}]}, snapshot=True)
    assert sorted(b.bids) == ["2", "3"]


def test_checksum_mismatch_raises_and_logs(rec, tmp_path):
    ck = _checksum([("62605", "0.2395"), ("62607", "0.0001")], [("62604", "0.1002"), ("62603.5", "0.0160")])
    rec.handle((SNAP % ck).encode())
    with pytest.raises(K.BookChecksumError):
        rec.handle(_update([("62600", "1.5000")], [], 12345).encode())
    assert "PF_XBTUSD" not in rec.books
    rec.writer.close_all()
    events = [x["d"]["event"] for x in _lines(str(tmp_path), "events")]
    assert "book_checksum_mismatch" in events


def test_update_before_snapshot_is_written_not_checked(rec, tmp_path):
    rec.handle(_update([("1", "1")], [], 999).encode())
    rec.writer.close_all()
    assert len(_lines(str(tmp_path), "book")) == 1


def _trade(tid):
    return ('{"channel":"trade","type":"update","data":[{"symbol":"PF_XBTUSD","side":"sell","price":62604,'
            '"qty":0.0968,"ord_type":"limit","trade_id":%d,"timestamp":"2026-11-18T23:27:38.407634161Z"}]}' % tid).encode()


def test_trade_gap_logged(rec, tmp_path):
    for tid in (10, 11, 14):
        rec.handle(_trade(tid))
    rec.writer.close_all()
    assert len(_lines(str(tmp_path), "trade")) == 3
    gaps = [x["d"] for x in _lines(str(tmp_path), "events") if x["d"]["event"] == "seq_gap"]
    assert len(gaps) == 1 and gaps[0]["after"] == 11 and gaps[0]["next"] == 14


def test_heartbeat_counted_not_written_and_acks_to_meta(rec, tmp_path):
    rec.handle(b'{"channel":"heartbeat"}')
    rec.handle(b'{"method":"subscribe","req_id":1,"result":{"channel":"book","symbol":"PF_XBTUSD"},"success":true}')
    rec.handle(b'not json')
    rec.writer.close_all()
    assert rec.counts["heartbeat"] == 1
    events = [x["d"]["event"] for x in _lines(str(tmp_path), "events")]
    assert events.count("feed_message") == 1 and events.count("bad_message") == 1
    assert not _lines(str(tmp_path), "book")


def test_two_symbols_split(rec, tmp_path):
    raw = (b'{"channel":"ticker","type":"update","data":[{"symbol":"PF_XBTUSD","bid":1.5},'
           b'{"symbol":"PF_ETHUSD","bid":2}]}')
    rec.handle(raw)
    rec.writer.close_all()
    lines = _lines(str(tmp_path), "ticker")
    assert sorted(x["d"]["data"][0]["symbol"] for x in lines) == ["PF_ETHUSD", "PF_XBTUSD"]
    assert {x["d"]["data"][0]["bid"] for x in lines} == {1.5, 2}
