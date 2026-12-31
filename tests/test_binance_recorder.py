"""The Binance recorder: its fast path stores what the full JSON parse stored, one stall timer acts as wait_for did,
a break in a symbol's depth ids brings an early snapshot of it, and its websocket client reads what a websockets
server sends.

The references below are the recorder's code before these changes (Oct 16 2026), copied as they were.
"""

import asyncio
import base64
import gzip
import hashlib
import importlib.util
import json
import random
import time
import urllib.parse
from pathlib import Path

import pytest

websockets = pytest.importorskip("websockets")
from websockets.asyncio.server import serve  # noqa: E402
from websockets.extensions.permessage_deflate import ServerPerMessageDeflateFactory  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "server/backtesting/research/binance-recorder"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rec_mod = _load("binance_recorder_under_test", DIR / "recorder.py")
bench = _load("binance_recorder_bench", DIR / "bench_recorder.py")
rec_mod.log.disabled = True


# ---- references: the code before these changes --------------------------------------------------------------------

def reference_handle(self, market, raw, last_seq):
    recv = rec_mod.now_us()
    msg = json.loads(raw)
    stream, data = msg["stream"], msg["data"]
    sym = data["s"]
    if stream.endswith("@trade"):
        kind = "trade"
        seq, first = data["t"], data["t"]
        prev_ok = lambda prev: first == prev + 1
    else:
        kind = "depth"
        seq = data["u"]
        if market == "perp":
            prev_ok = lambda prev: data["pu"] == prev
        else:
            prev_ok = lambda prev: data["U"] == prev + 1
    k = (sym, kind)
    prev = last_seq.get(k)
    if prev is not None and not prev_ok(prev):
        self.event("seq_gap", market=market, symbol=sym, kind=kind, prev=prev,
                   got=data.get("t", data.get("U")), pu=data.get("pu"))
    last_seq[k] = seq
    key = f"{market}_{sym}_{kind}"
    self.writer.write(key, recv, json.dumps(data, separators=(",", ":")).encode())
    self.counts[key] = self.counts.get(key, 0) + 1
    self.last_msg[market] = recv


async def reference_read(self, market, ws, connected_at):
    """The loop inside `async with websockets.connect(...)` before the stall timer."""
    last_seq = {}
    while not self.stop.is_set():
        if time.time() - connected_at > rec_mod.RECONNECT_AFTER_SECONDS:
            self.event("planned_reconnect", market=market)
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), rec_mod.STALL_SECONDS)
        except asyncio.TimeoutError:
            self.event("stall", market=market, seconds=rec_mod.STALL_SECONDS)
            break
        self.handle(market, raw, last_seq)


def as_the_socket_gives(raw):
    """The websockets library gave text as str; the recorder's socket gives ASCII text as bytes."""
    return raw.encode() if isinstance(raw, str) and raw.isascii() else raw


# ---- frames ---------------------------------------------------------------------------------------------------------

def compact(obj):
    return json.dumps(obj, separators=(",", ":"))


def frame(stream, data):
    return compact({"stream": stream, "data": data})


def spot_trade(t, sym="BTCUSDT", **extra):
    return frame(f"{sym.lower()}@trade", {"e": "trade", "E": 1792249200001, "s": sym, "t": t, "p": "67000.01000000",
                                          "q": "0.00100000", "T": 1792249200000, "m": True, "M": True, **extra})


def perp_trade(t, sym="BTCUSDT", **extra):
    return frame(f"{sym.lower()}@trade", {"e": "trade", "E": 1792249200001, "T": 1792249200000, "s": sym, "t": t,
                                          "p": "67000.10", "q": "0.012", "X": "MARKET", "m": False, "st": 1,
                                          **extra})


def spot_depth(first, last, sym="BTCUSDT", **extra):
    return frame(f"{sym.lower()}@depth@100ms", {"e": "depthUpdate", "E": 1792249200001, "s": sym, "U": first,
                                                "u": last, "b": [["67000.00000000", "1.00000000"]],
                                                "a": [["67000.01000000", "0.00000000"]], **extra})


def perp_depth(first, last, prev, sym="BTCUSDT", **extra):
    data = {"e": "depthUpdate", "E": 1792249200001, "T": 1792249199999, "s": sym, "ps": sym, "U": first, "u": last,
            "pu": prev, "b": [["67000.00", "1.000"]], "a": [["67000.10", "0.000"]], **extra}
    if prev is None:
        del data["pu"]
    return frame(f"{sym.lower()}@depth@100ms", data)


def canonical_frames(n, seed):
    """Frames as Binance sends them (the benchmark's feed: Binance's key order, consecutive ids)."""
    rng = random.Random(seed)
    feeds = {"spot": bench.Feed("spot", seed), "perp": bench.Feed("perp", seed + 1)}
    out = []
    for i in range(n):
        market = rng.choice(["spot", "perp"])
        sym = rng.choice(["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        now_ms = 1792249200000 + i
        feed = feeds[market]
        out.append((market, feed.trade(sym, now_ms) if rng.random() < .8 else feed.depth(sym, now_ms)))
    return out


# Frames each implementation must store byte for byte the same, or reject with the same error.
SAME_BYTES = [
    ("spot", spot_trade(8_000_000_005)),                               # trade id gap
    ("perp", perp_trade(8_000_000_123)),
    ("spot", spot_depth(5, 9)),                                        # U is not the previous u + 1
    ("perp", perp_depth(5, 9, 3)),                                     # pu is not the previous u
    ("perp", perp_depth(10, 12, None)),                                # no pu: KeyError after a first message
    ("spot", spot_depth(13, 15, pu=12)),                               # pu on spot is not read
    ("perp", frame("btcusdt@depth@100ms", {"e": "depthUpdate", "E": 1, "T": 1, "s": "BTCUSDT", "ps": "BTCUSDT",
                                           "U": 13, "u": 14, "b": [], "a": [], "pu": 12})),  # pu after the levels
    ("spot", frame("btcusdt@aggTrade", {"e": "aggTrade", "E": 1, "s": "BTCUSDT", "a": 1, "p": "1", "q": "1"})),
    ("spot", frame("btcusdt@trade", {"e": "depthUpdate", "E": 1, "s": "BTCUSDT", "U": 1, "u": 2, "b": [], "a": []})),
    ("spot", frame("btcusdt@depth@100ms", {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 1, "p": "1"})),
    ("spot", '{"result":null,"id":1}'),
    ("spot", spot_trade(8_000_000_200).encode()),                      # a binary frame
    ("spot", frame("btcusdt@trade", {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 23, "X": "É"})
     .encode()),                                                       # a binary frame, not ASCII
    ("spot", frame("btcusdt@trade", {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 41, "X": "MARKÉT"})
     .replace("\\u00c9", "É")),                                   # text not in ASCII
    ("spot", json.dumps({"stream": "btcusdt@trade", "data": {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 7}})),
    ("spot", frame("btcusdt@trade", {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 8, "X": 'A"B'})),
    ("spot", frame("btcusdt@trade", {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 9, "o": {"k": 1}})),   # an object
    ("spot", frame("btcusdt@trade", {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 10, "X": "}"})),      # "}" in text
    ("spot", compact({"stream": "btcusdt@trade", "data": {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 11},
                      "x": {}})),                                      # "data" is not the last key
    ("spot", compact({"stream": "btcusdt@trade", "data": {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 12},
                      "x": 1})),
    ("spot", spot_trade(13) + "\n"),                                   # text after the envelope
    ("spot", spot_trade(14) + '{"a":1}'),                              # two values: the parse raises
    ("spot", spot_trade(15)[:-2]),                                     # cut short: the parse raises
    ("spot", spot_trade(16).replace('"t":16', '"t":١٢')),    # not ASCII digits: the parse raises
    ("spot", spot_trade(17).replace('"t":17', '"t":017')),             # a leading zero: the parse raises
    ("spot", spot_trade(0)),
    ("spot", spot_trade(-1)),
    ("perp", perp_trade(2**70)),
    ("perp", perp_trade(2**70 + 1)),
    ("spot", spot_trade(18).replace('"E":1792249200001', '"E":1.5')),
    ("spot", spot_trade(19).replace('"btcusdt@trade"', '"btcusdt\\u0040trade"')),
    ("spot", spot_trade(20).replace('"s":"BTCUSDT"', '"s":"BTC\\u0055SDT"')),
    ("spot", frame("btcusdt@trade", {"E": 1, "e": "trade", "s": "BTCUSDT", "t": 21})),   # another key order
    ("spot", frame("btcusdt@trade", {"e": "trade", "E": 1, "s": "BTCUSDT", "p": "1"})),  # no trade id
    ("perp", frame("btcusdt@trade", {"e": "trade", "E": 1, "s": "BTCUSDT", "t": 22})),   # perp trade without T
    ("spot", spot_depth(30, 31, ps="BTCUSDT")),
    ("spot", frame("ethusdt@trade", {"e": "trade", "E": 1, "s": "ETHUSDT", "t": 8_000_001_002})),
]

# Valid JSON, in ASCII, that is not in compact form: the stored line reads as the same JSON; the bytes differ.
SAME_JSON = [
    ("spot", spot_trade(40).replace('"p":', ' "p": ')),                # spaces after the ids
    ("spot", spot_trade(42).replace('"q":"0.00100000"', '"q":"a\\/b"')),   # an escape json.dumps writes another way
    ("perp", perp_trade(43).replace('"st":1', '"st":1.10')),           # a number json.dumps writes another way
    ("perp", perp_trade(44).replace('"st":1', '"st":1e400')),
]


def _run(handle, frames, root, clock):
    """Feed the frames to a new recorder; return what it stored and did."""
    rec = rec_mod.Recorder(str(root), 0.0)
    rec.run_id = rec.writer.run_id = "1"
    last_seq = {"spot": {}, "perp": {}}
    outcomes = []
    for (market, raw), t in zip(frames, clock):
        rec_mod.now_us = lambda t=t: t
        try:
            handle(rec, market, raw, last_seq[market])
            outcomes.append(None)
        except Exception as exc:  # the reader reports it as a disconnect
            outcomes.append((type(exc).__name__, str(exc)))
    rec.writer.close_all()
    files = {}
    for path in sorted(Path(root).rglob("*.gz")):
        files[str(path.relative_to(root))] = gzip.decompress(path.read_bytes())
    return {"files": files, "outcomes": outcomes, "last_seq": last_seq, "counts": rec.counts,
            "last_msg": rec.last_msg}


def _new_handle(rec, market, raw, last_seq):
    rec.handle(market, as_the_socket_gives(raw), last_seq)


def _clock(n, seed, step_back=True):
    """Receive times: across an hour and a day, then a step back of the system clock, then two hours later.

    (A step back into an hour that was closed replaces that hour's file, in both versions, so its first lines go.)
    """
    rng = random.Random(seed)
    per = 1_000_000 // (n // 3)                  # about 1 s for each third of the frames
    t = 1792281600_000_000 - 500_000             # 0.5 s before Oct 18 2026 00:00 UTC
    out = []
    for i in range(n):
        t += rng.randrange(0, 2 * per)
        if i == n // 3 and step_back:
            t -= 3_000_000                       # the system clock steps back to the hour before
        if i == 2 * n // 3:
            t += 2 * 3600_000_000 + 1_000_001    # no message for two hours, then on into the next hour
        out.append(t)
    return out


def _mix(base, extra, seed):
    rng = random.Random(seed)
    frames = list(base)
    for f in extra:
        frames.insert(rng.randrange(len(frames) + 1), f)
    return frames


@pytest.fixture
def restore_now_us():
    real = rec_mod.now_us
    yield
    rec_mod.now_us = real


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_fast_path_stores_the_same_bytes(tmp_path, restore_now_us, seed):
    frames = _mix(canonical_frames(3000, seed), SAME_BYTES * 3, seed)
    clock = _clock(len(frames), seed)
    new = _run(_new_handle, frames, tmp_path / "new", clock)
    old = _run(reference_handle, frames, tmp_path / "old", clock)
    assert new["outcomes"] == old["outcomes"]
    assert new["files"].keys() == old["files"].keys()
    for name in old["files"]:
        assert new["files"][name] == old["files"][name], name
    assert (new["last_seq"], new["counts"], new["last_msg"]) == (old["last_seq"], old["counts"], old["last_msg"])
    # The run read gaps, errors, both kinds and both markets, over four hours.
    events = b"".join(v for k, v in old["files"].items() if "meta_events" in k)
    assert events.count(b'"seq_gap"') > 20
    assert sum(o is not None for o in old["outcomes"]) >= 10 * 3
    assert len({Path(k).name.split("_2026")[0] for k in old["files"]}) == 13
    assert {k.rsplit("_", 1)[0][-11:] for k in old["files"]} == {"20261017T23", "20261018T00", "20261018T01",
                                                                   "20261018T02"}


def test_the_fast_path_stores_the_same_json_for_other_forms(tmp_path, restore_now_us):
    frames = _mix(canonical_frames(500, 7), (SAME_BYTES + SAME_JSON) * 2, 7)
    clock = _clock(len(frames), 7, step_back=False)
    new = _run(_new_handle, frames, tmp_path / "new", clock)
    old = _run(reference_handle, frames, tmp_path / "old", clock)
    assert new["outcomes"] == old["outcomes"]
    assert new["files"].keys() == old["files"].keys()
    differ = 0
    for name in old["files"]:
        a, b = new["files"][name].splitlines(), old["files"][name].splitlines()
        assert [json.loads(x) for x in a] == [json.loads(x) for x in b], name
        differ += sum(x != y for x, y in zip(a, b))
    assert differ == len(SAME_JSON) * 2    # only those lines differ in bytes
    assert (new["last_seq"], new["counts"], new["last_msg"]) == (old["last_seq"], old["counts"], old["last_msg"])


def test_hour_names_are_the_strftime_names(tmp_path, monkeypatch):
    monkeypatch.setattr(rec_mod.Writer, "_open", lambda self, key, hour: (key, _Sink()))
    monkeypatch.setattr(rec_mod.Writer, "_close", lambda self, key: self.files.pop(key))
    w = rec_mod.Writer(str(tmp_path), "1", 0.0)
    rng = random.Random(5)
    edges = [1792281600, 1798761600, 1798758000, 1800000000 // 3600 * 3600]   # incl. Dec 31 2026 23:00 -> 2027
    times = [h * 1_000_000 + d for h in edges
             for d in (-3600_000_000, -1_000_000, -1001, -1, 0, 1, 999, 1_000_000, 3599_999_999, 3600_000_000)]
    times += [rng.randrange(1792000000_000_000, 1792200000_000_000) for _ in range(3000)]
    for order in (sorted(times), times, rng.sample(times, len(times))):
        for t in order:
            w.write("k", t, b"{}")
            assert w.files["k"][0] == time.strftime("%Y%m%dT%H", time.gmtime(t / 1e6)), t


class _Sink:
    def write(self, data):
        pass


# ---- the stall timer ------------------------------------------------------------------------------------------------

class PullSocket:
    """For the reference: recv() gives each frame after its delay; after the last one it waits for ever."""

    def __init__(self, delays):
        self.delays = list(delays)
        self.n = 0

    async def recv(self):
        if not self.delays:
            await asyncio.Future()
        await asyncio.sleep(self.delays.pop(0))
        self.n += 1
        return spot_trade(self.n)


class PushSocket:
    """For the recorder: gives each frame to on_message after its delay, as Socket's callback does."""

    def __init__(self, delays, error=None):
        self.pending = []
        self.on_message = self.pending.append
        self.closed = asyncio.get_running_loop().create_future()
        self.feeder = asyncio.ensure_future(self._feed(list(delays), error))

    async def _feed(self, delays, error):
        for n, delay in enumerate(delays, 1):
            await asyncio.sleep(delay)
            try:
                self.on_message(spot_trade(n).encode())
            except Exception as exc:          # Socket ends with the error on_message raised
                self.closed.set_result(exc)
                return
        if error is not None:
            await asyncio.sleep(0.05)
            self.closed.set_result(error)


async def _read(new, delays, stall=0.3, reconnect=None, cancel_after=None, handler=None):
    """Run one connection's loop; return how it ended, its events (kind, seconds from the start), trades handled."""
    loop = asyncio.get_running_loop()
    rec = rec_mod.Recorder.__new__(rec_mod.Recorder)
    rec.stop = asyncio.Event()
    rec.counts, rec.last_msg = {}, {}
    events = []
    t0 = loop.time()
    rec.event = lambda kind, **fields: events.append((kind, round(loop.time() - t0, 2)))
    handled = []
    rec.handle = handler or (lambda market, raw, last_seq: handled.append(json.loads(raw)["data"]["t"]))
    old = rec_mod.STALL_SECONDS, rec_mod.RECONNECT_AFTER_SECONDS
    rec_mod.STALL_SECONDS = stall
    rec_mod.RECONNECT_AFTER_SECONDS = 10**9 if reconnect is None else reconnect
    sock = None
    try:
        if new:
            sock = PushSocket(delays)
            task = asyncio.ensure_future(rec.read("spot", sock))
        else:
            task = asyncio.ensure_future(reference_read(rec, "spot", PullSocket(delays), time.time()))
        if cancel_after is not None:
            await asyncio.sleep(cancel_after)
            task.cancel()
        try:
            await task
            result = "done"
        except BaseException as exc:
            result = type(exc).__name__
        await asyncio.sleep(stall + 0.1)          # nothing rings after the loop ended
    finally:
        rec_mod.STALL_SECONDS, rec_mod.RECONNECT_AFTER_SECONDS = old
        if sock is not None:
            sock.feeder.cancel()
    return result, events, handled


CASES = {
    "quiet after ten messages": dict(delays=[0.1] * 10),
    "gaps under the stall": dict(delays=[0.2] * 6),
    "a gap over the stall": dict(delays=[0.1, 0.1, 0.45, 0.1]),
    "no message at all": dict(delays=[]),
    "planned reconnect": dict(delays=[0.1] * 30, reconnect=0.55),
    "cancelled while waiting": dict(delays=[0.1] * 5, cancel_after=0.75),
    "cancelled between messages": dict(delays=[0.1] * 30, cancel_after=0.45),
}


@pytest.mark.parametrize("case", list(CASES))
def test_the_stall_timer_acts_as_wait_for(case):
    async def both():
        return await _read(True, **CASES[case]), await _read(False, **CASES[case])

    (new_result, new_events, new_handled), (old_result, old_events, old_handled) = asyncio.run(both())
    assert new_result == old_result
    assert [k for k, _ in new_events] == [k for k, _ in old_events]
    if case == "planned reconnect":
        # The timer ends the connection at the time; the old loop at the first message after it (one more).
        assert old_handled == new_handled + [new_handled[-1] + 1]
        assert 0 <= old_events[0][1] - new_events[0][1] <= 0.1
        return
    assert new_handled == old_handled
    for (_, a), (_, b) in zip(new_events, old_events):
        assert abs(a - b) <= 0.1


def test_socket_and_handler_errors_end_the_read_and_are_not_stalls():
    async def go(error=None, handler=None):
        rec = rec_mod.Recorder.__new__(rec_mod.Recorder)
        rec.stop = asyncio.Event()
        events = []
        rec.event = lambda kind, **fields: events.append(kind)
        rec.handle = handler or (lambda market, raw, last_seq: None)
        sock = PushSocket([0.05, 0.05], error)
        with pytest.raises(Exception) as caught:
            await rec.read("spot", sock)
        await asyncio.sleep(rec_mod.STALL_SECONDS + 0.1)
        sock.feeder.cancel()
        return caught.value, events

    def bad_handler(market, raw, last_seq):
        raise KeyError("pu")

    old = rec_mod.STALL_SECONDS
    rec_mod.STALL_SECONDS = 0.2
    try:
        error = TimeoutError("socket")
        assert asyncio.run(go(error=error)) == (error, [])
        exc, events = asyncio.run(go(handler=bad_handler))
        assert repr(exc) == "KeyError('pu')" and events == []
    finally:
        rec_mod.STALL_SECONDS = old


# ---- snapshots ------------------------------------------------------------------------------------------------------

SNAPSHOT_TIMES = dict(SNAPSHOT_FIRST_SECONDS=0.05, SNAPSHOT_SPACING_SECONDS=0.05, SNAPSHOT_SECONDS=100,
                      GAP_SNAPSHOT_DELAY_SECONDS=0.2, GAP_SNAPSHOT_MIN_SECONDS=0.8)
FAST = as_the_socket_gives                       # bytes: the fast path


def PARSED(raw):                                 # str: the full parse
    return raw


def _breaks(market):
    """Message makers: the first message of a stream, then one with its ids broken."""
    if market == "spot":
        return {"depth": (lambda s: spot_depth(100, 110, s), lambda s: spot_depth(200, 210, s)),
                "trade": (lambda s: spot_trade(1000, s), lambda s: spot_trade(1005, s))}
    return {"depth": (lambda s: perp_depth(100, 110, 99, s), lambda s: perp_depth(200, 210, 150, s)),
            "trade": (lambda s: perp_trade(1000, s), lambda s: perp_trade(1005, s))}


def _snapshot_run(monkeypatch, tmp_path, market, steps, until, **times):
    """Run one connection's snapshot loop while the messages of `steps` [(seconds, raw)] arrive; return the
    snapshots taken [(symbol, seconds from the start)], the stored snapshot lines per symbol and the events."""
    for name, value in {**SNAPSHOT_TIMES, **times}.items():
        monkeypatch.setattr(rec_mod, name, value)
    fetched = []
    t0 = None

    def fetch(url):
        sym = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["symbol"][0]
        fetched.append((sym, round(time.monotonic() - t0, 2)))      # monotonic: the loop's clock
        return b'{"lastUpdateId":1}'

    monkeypatch.setattr(rec_mod, "fetch", fetch)

    async def go():
        nonlocal t0
        loop = asyncio.get_running_loop()
        rec = rec_mod.Recorder(str(tmp_path), 0.0)
        t0 = loop.time()
        task = asyncio.ensure_future(rec.snapshot_loop(market))
        last_seq = {}
        for at, raw in steps:
            await asyncio.sleep(max(0.0, t0 + at - loop.time()))
            rec.handle(market, raw, last_seq)
        await asyncio.sleep(max(0.0, t0 + until - loop.time()))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        rec.writer.close_all()

    asyncio.run(go())
    lines, events = {}, []
    for path in sorted(tmp_path.rglob("*.gz")):
        rows = [json.loads(line) for line in gzip.decompress(path.read_bytes()).splitlines()]
        if path.name.startswith("meta_events"):
            events += [(r["d"]["event"], r["d"].get("symbol"), r["d"].get("kind")) for r in rows]
        elif "_snapshot_" in path.name:
            lines[path.name.split("_")[1]] = len(rows)
    return fetched, lines, events


def _same_times(got, want, tolerance=0.1):
    assert [s for s, _ in got] == [s for s, _ in want], got
    for (_, a), (_, b) in zip(got, want):
        assert abs(a - b) <= tolerance, (got, want)


@pytest.mark.parametrize("market", ["spot", "perp"])
@pytest.mark.parametrize("path", [FAST, PARSED], ids=["fast", "parsed"])
def test_a_depth_break_brings_an_early_snapshot_of_that_symbol(monkeypatch, tmp_path, market, path):
    make = _breaks(market)
    first = [(0.01, path(make[kind][0](s))) for s in rec_mod.SYMBOLS for kind in ("depth", "trade")]
    steps = first + [
        (0.5, path(make["depth"][1]("ETHUSDT"))),     # early ETH snapshot 0.2 s later
        (1.0, path(make["trade"][1]("SOLUSDT"))),     # a trade break: no snapshot
        (1.5, path(make["depth"][1]("BTCUSDT"))),     # one early round for both, 0.8 s after the ETH one
        (1.5, path(make["depth"][1]("SOLUSDT"))),
        (1.9, path(make["depth"][1]("ETHUSDT"))),     # 0.8 s after the round before, not 0.2 s after the break
    ]
    fetched, lines, events = _snapshot_run(monkeypatch, tmp_path, market, steps, until=2.8)
    _same_times(fetched, [("BTCUSDT", 0.05), ("ETHUSDT", 0.1), ("SOLUSDT", 0.15),
                          ("ETHUSDT", 0.7),
                          ("BTCUSDT", 1.7), ("SOLUSDT", 1.75),
                          ("ETHUSDT", 2.5)])
    assert lines == {"BTCUSDT": 2, "ETHUSDT": 3, "SOLUSDT": 2}
    assert [e for e in events if e[0] == "seq_gap"] == [
        ("seq_gap", "ETHUSDT", "depth"), ("seq_gap", "SOLUSDT", "trade"), ("seq_gap", "BTCUSDT", "depth"),
        ("seq_gap", "SOLUSDT", "depth"), ("seq_gap", "ETHUSDT", "depth")]


def test_a_full_round_due_first_takes_the_place_of_the_early_one(monkeypatch, tmp_path):
    make = _breaks("perp")
    steps = [(0.01, FAST(make["depth"][0](s))) for s in rec_mod.SYMBOLS]
    steps.append((0.3, FAST(make["depth"][1]("ETHUSDT"))))
    fetched, lines, _ = _snapshot_run(monkeypatch, tmp_path, "perp", steps, until=1.65, SNAPSHOT_SECONDS=0.5,
                                      GAP_SNAPSHOT_DELAY_SECONDS=1.0, GAP_SNAPSHOT_MIN_SECONDS=0.1)
    # Rounds at 0.05, then 0.5 s after each round ends (0.2, 0.85): the break waits for the second, which also
    # clears it, so no early round follows.
    _same_times(fetched, [(s, t + k * 0.05) for t in (0.05, 0.7, 1.35) for k, s in enumerate(rec_mod.SYMBOLS)])


def test_breaks_before_the_first_round_are_left_to_it(monkeypatch, tmp_path):
    make = _breaks("perp")
    steps = [(0.0, FAST(make["depth"][0]("ETHUSDT"))), (0.0, FAST(make["depth"][1]("ETHUSDT")))]
    fetched, _, events = _snapshot_run(monkeypatch, tmp_path, "perp", steps, until=0.6,
                                       SNAPSHOT_FIRST_SECONDS=0.1)
    assert ("seq_gap", "ETHUSDT", "depth") in events
    _same_times(fetched, [("BTCUSDT", 0.1), ("ETHUSDT", 0.15), ("SOLUSDT", 0.2)])


# ---- the websocket client -------------------------------------------------------------------------------------------

DEFLATE = {
    "no compression": [],
    "deflate, no context takeover (as Binance)": [ServerPerMessageDeflateFactory(server_no_context_takeover=True)],
    "deflate with context takeover": [ServerPerMessageDeflateFactory()],
    "deflate, 9-bit window": [ServerPerMessageDeflateFactory(server_max_window_bits=9)],
}


def _messages(seed):
    rng = random.Random(seed)
    out = []
    for i in range(300):
        kind = rng.random()
        if kind < .6:
            out.append(spot_trade(i))
        elif kind < .8:
            out.append(bench.Feed("perp", i).depth("BTCUSDT", 1792249200000))
        elif kind < .85:
            out.append("x" * rng.choice([125, 126, 127, 65535, 65536, 70000]))      # every length form
        elif kind < .9:
            out.append("été € " * rng.randrange(1, 50))               # text, not ASCII
        elif kind < .95:
            out.append(bytes(rng.randrange(256) for _ in range(rng.randrange(0, 300))))   # binary
        else:
            out.append("")
    return out


async def _serve(handler, extensions, **kw):
    return await serve(handler, "127.0.0.1", 0, compression=None, extensions=extensions, max_size=2**25, **kw)


def _port(server):
    return server.sockets[0].getsockname()[1]


async def _receive(sock, n, timeout=10):
    got = []
    done = asyncio.get_running_loop().create_future()

    def on_message(raw):
        got.append(raw)
        if len(got) == n and not done.done():
            done.set_result(None)

    pending, sock.pending = sock.pending, []
    sock.on_message = on_message
    for raw in pending:
        on_message(raw)
    if n:
        await asyncio.wait_for(done, timeout)
    return got


def _expected(messages):
    return [m.encode() if isinstance(m, str) and m.isascii() else m for m in messages]


@pytest.mark.parametrize("mode", list(DEFLATE))
def test_the_socket_reads_every_message(mode):
    messages = _messages(1)

    async def handler(ws):
        for i, m in enumerate(messages):
            if i % 50 == 7:                                       # some in fragments
                await ws.send([m[:3], m[3:10], m[10:]] if len(m) > 10 else [m])
            else:
                await ws.send(m)
        await ws.wait_closed()

    async def go():
        async with await _serve(handler, DEFLATE[mode]) as server:
            sock = await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/stream?streams=a/b")
            got = await _receive(sock, len(messages))
            assert sock.inflate is not None if DEFLATE[mode] else sock.inflate is None
            sock.close()
            return got

    assert asyncio.run(go()) == _expected(messages)


def test_the_socket_answers_pings_and_the_server_close():
    async def go():
        result = {}

        async def handler(ws):
            await ws.send(spot_trade(1))
            t = time.monotonic()
            pong = await ws.ping(b"ping-data")
            await asyncio.wait_for(pong, 2)
            result["pong_s"] = time.monotonic() - t
            t = time.monotonic()
            await ws.close(1001, "going away")
            result["close_s"] = time.monotonic() - t
            result["server_close_code"] = ws.close_code

        async with await _serve(handler, DEFLATE["deflate, no context takeover (as Binance)"]) as server:
            sock = await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")
            got = await _receive(sock, 1)
            exc = await asyncio.wait_for(sock.closed, 5)
            await asyncio.sleep(0.1)
            return got, exc, result

    got, exc, result = asyncio.run(go())
    assert got == [spot_trade(1).encode()]
    assert result["pong_s"] < 1 and result["close_s"] < 1    # answered, not timed out
    assert result["server_close_code"] == 1001
    assert isinstance(exc, ConnectionError) and "code 1001 going away" in str(exc)


def test_closing_from_the_recorder_sends_a_close_frame():
    async def go():
        seen = {}

        async def handler(ws):
            try:
                await ws.wait_closed()
            finally:
                seen["code"] = ws.close_code

        async with await _serve(handler, []) as server:
            sock = await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")
            sock.close()
            await asyncio.sleep(0.3)
            return seen, sock.closed.result()

    seen, exc = asyncio.run(go())
    assert seen["code"] == 1000
    assert "closed by the recorder" in str(exc)


def test_a_lost_connection_ends_the_socket():
    async def go():
        async def handler(ws):
            await ws.send(spot_trade(1))
            ws.transport.abort()

        async with await _serve(handler, []) as server:
            sock = await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")
            got = await _receive(sock, 1)
            return got, await asyncio.wait_for(sock.closed, 5)

    got, exc = asyncio.run(go())
    assert got == [spot_trade(1).encode()]
    assert isinstance(exc, ConnectionError)


def test_a_refused_handshake_raises():
    from websockets.http11 import Response
    from websockets.datastructures import Headers

    async def go():
        def refuse(conn, request):
            return Response(403, "Forbidden", Headers(), b"no")

        async with await serve(lambda ws: None, "127.0.0.1", 0, process_request=refuse) as server:
            await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")

    with pytest.raises(rec_mod.SocketError, match="403"):
        asyncio.run(go())


def test_the_open_timeout(monkeypatch):
    monkeypatch.setattr(rec_mod, "OPEN_TIMEOUT_SECONDS", 0.3)

    async def go():
        async def silent(reader, writer):
            await reader.read()                   # no answer; ends when the client goes
            writer.close()

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        async with server:
            t = time.monotonic()
            with pytest.raises(TimeoutError):
                await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")
            return time.monotonic() - t

    assert asyncio.run(go()) < 1


def test_messages_over_the_size_limit_end_the_socket(monkeypatch):
    monkeypatch.setattr(rec_mod, "MAX_MESSAGE_BYTES", 1000)

    async def go(extensions, message):
        async def handler(ws):
            await ws.send(spot_trade(1))
            await ws.send(message)
            await ws.send(spot_trade(2))
            await ws.wait_closed()

        async with await _serve(handler, extensions) as server:
            sock = await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")
            got = await _receive(sock, 1)
            exc = await asyncio.wait_for(sock.closed, 5)
            return got, exc

    for extensions, message in [([], "x" * 1001), (DEFLATE["deflate with context takeover"], "x" * 5000),
                                ([], ["x" * 600, "x" * 600])]:
        got, exc = asyncio.run(go(extensions, message))
        assert got == [spot_trade(1).encode()]
        assert isinstance(exc, rec_mod.SocketError) and "1000 limit" in str(exc)


def test_a_handler_error_aborts_the_socket():
    async def go():
        async def handler(ws):
            await asyncio.sleep(0.2)              # on_message is set by then
            for i in range(5):
                await ws.send(spot_trade(i))
            await ws.wait_closed()

        async with await _serve(handler, []) as server:
            sock = await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")
            got = []

            def on_message(raw):
                got.append(raw)
                if len(got) == 2:
                    raise KeyError("pu")

            assert sock.pending == []
            sock.on_message = on_message
            exc = await asyncio.wait_for(sock.closed, 5)
            await asyncio.sleep(0.2)
            return got, exc

    got, exc = asyncio.run(go())
    assert len(got) == 2 and repr(exc) == "KeyError('pu')"


# A raw server: it answers the handshake with the given headers and sends the given bytes in the same write, so the
# frames come with the answer (the socket keeps them in `pending`).

def _accept(key):
    return base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())


def _frame(b0, payload, masked=False):
    n = len(payload)
    head = bytes([b0]) + (bytes([n | (0x80 if masked else 0)]) if n < 126 else
                          bytes([126 | (0x80 if masked else 0)]) + n.to_bytes(2, "big"))
    if masked:
        return head + b"\x00\x00\x00\x00" + payload
    return head + payload


async def _raw(answer, data, status=b"101 Switching Protocols", accept=None):
    async def handler(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        key = [line.split(b":", 1)[1].strip() for line in request.split(b"\r\n")
               if line.lower().startswith(b"sec-websocket-key:")][0]
        writer.write(b"HTTP/1.1 " + status + b"\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     b"Sec-WebSocket-Accept: " + (accept or _accept(key)) + b"\r\n" + answer + b"\r\n" + data)
        await writer.drain()
        try:
            await reader.read()
        finally:
            writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    async with server:
        try:
            sock = await rec_mod.open_socket(f"ws://127.0.0.1:{_port(server)}/")
        except Exception as exc:
            return "open", exc, None
        await asyncio.sleep(0.2)
        result = "read", sock.closed.result() if sock.closed.done() else None, sock.pending
        sock.close()
        return result


def _deflated(text):
    c = __import__("zlib").compressobj(wbits=-15)
    return (c.compress(text.encode()) + c.flush(__import__("zlib").Z_SYNC_FLUSH))[:-4]


RAW_CASES = {
    "frames with the answer": (b"", _frame(0x81, b"a") + _frame(0x82, b"\x00b") + _frame(0x81, "é".encode()),
                               None, [b"a", b"\x00b", "é"]),
    "deflate frames with the answer": (b"Sec-WebSocket-Extensions: permessage-deflate; server_no_context_takeover\r\n",
                                       _frame(0xC1, _deflated("hello")) + _frame(0x81, b"plain"), None,
                                       [b"hello", b"plain"]),
    "a masked frame": (b"", _frame(0x81, b"a" * 200, masked=True), "masked frame", []),
    "reserved bits": (b"", _frame(0xA1, b"a"), "reserved bits", []),
    "an unknown opcode": (b"", _frame(0x83, b"a"), "unknown opcode 3", []),
    "a control frame in fragments": (b"", _frame(0x09, b"a"), "bad control frame", []),
    "a continuation without a message": (b"", _frame(0x80, b"a"), "bad continuation", []),
    "a new message inside a fragmented one": (b"", _frame(0x01, b"a") + _frame(0x81, b"b"), "inside a fragmented",
                                              []),
    "a compressed frame without deflate": (b"", _frame(0xC1, _deflated("x")), "without permessage-deflate", []),
    "text that is not UTF-8": (b"", _frame(0x81, b"\xff\xfe"), "utf-8", []),
    "a server close": (b"", _frame(0x81, b"a") + _frame(0x88, b"\x03\xe8bye"), "code 1000 bye", [b"a"]),
}


@pytest.mark.parametrize("case", list(RAW_CASES))
def test_raw_frames(case):
    answer, data, error, messages = RAW_CASES[case]
    stage, exc, pending = asyncio.run(_raw(answer, data))
    assert stage == "read"
    assert pending == messages
    if error is None:
        assert exc is None
    else:
        assert exc is not None and error in str(exc).lower(), exc


@pytest.mark.parametrize("status, answer, accept, error", [
    (b"200 OK", b"", None, "handshake answer: HTTP/1.1 200 OK"),
    (b"101 Switching Protocols", b"", b"wrong", "Sec-WebSocket-Accept"),
    (b"101 Switching Protocols", b"Sec-WebSocket-Extensions: x-webkit-deflate-frame\r\n", None, "not asked for"),
    (b"101 Switching Protocols", b"Sec-WebSocket-Extensions: permessage-deflate; server_max_window_bits=20\r\n", None,
     "server_max_window_bits=20"),
    (b"101 Switching Protocols", b"Sec-WebSocket-Protocol: chat\r\n", None, "subprotocol"),
])
def test_bad_handshake_answers(status, answer, accept, error):
    stage, exc, _ = asyncio.run(_raw(answer, b"", status=status, accept=accept))
    assert stage == "open" and isinstance(exc, rec_mod.SocketError) and error in str(exc)


# ---- the whole recorder against a local server ----------------------------------------------------------------------

def test_the_recorder_stores_what_the_server_sends(tmp_path, monkeypatch):
    sent = {"spot": canonical_frames(400, 11), "perp": canonical_frames(400, 12)}
    sent = {m: [raw for market, raw in frames if market == m] for m, frames in sent.items()}

    async def handler(ws):
        market = "spot" if ws.request.path.startswith("/spot") else "perp"
        for raw in sent[market]:
            await ws.send(raw)
        await ws.wait_closed()

    async def go():
        deflate = DEFLATE["deflate, no context takeover (as Binance)"]
        async with await _serve(handler, deflate) as server:
            for market in rec_mod.MARKETS:
                monkeypatch.setitem(rec_mod.MARKETS[market], "ws", f"ws://127.0.0.1:{_port(server)}/{market}/s?s=")
            monkeypatch.setattr(rec_mod, "fetch", lambda url: b'{"lastUpdateId":1}')
            rec = rec_mod.Recorder(str(tmp_path), 0.0)
            task = asyncio.ensure_future(rec.main())
            await asyncio.sleep(1.5)
            rec.stop.set()
            await task

    asyncio.run(go())
    stored = {}
    events = []
    for path in sorted(tmp_path.rglob("*.gz")):
        for line in gzip.decompress(path.read_bytes()).splitlines():
            row = json.loads(line)
            if path.name.startswith("meta_events"):
                events.append(row["d"]["event"])
            else:
                stored.setdefault(path.name.split("_2026")[0], []).append(line[line.index(b'"d":') + 4:-1])
    expected = {}
    for market, frames in sent.items():
        for raw in frames:
            data = json.loads(raw)["data"]
            kind = "trade" if data["e"] == "trade" else "depth"
            expected.setdefault(f"{market}_{data['s']}_{kind}", []).append(compact(data).encode())
    assert stored == expected
    assert events.count("connect") == 2 and "disconnect" not in events and "seq_gap" not in events
    assert events[0] == "start" and events[-1] == "stop"
