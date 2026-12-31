"""deploy/box/calibrate_maker_fills.py: the queue models on one synthetic bid."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("calibrate_maker_fills", ROOT / "deploy/box/calibrate_maker_fills.py")
cal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cal)


def _idx(events):
    return events, [e[0] for e in events]


BID = {"price": 0.40, "size": 5.0, "queue": 10.0, "join": 100, "end": 1000}


def test_back_of_queue_needs_the_whole_queue_to_trade_and_cancels_move_us_up():
    own = _idx([(50, "level", 0.40, 15.0, "BUY"),          # 10 ahead + our 5
                (200, "trade", 0.40, 4.0, "SELL"),         # 6 ahead
                (210, "level", 0.40, 11.0, "BUY"),
                (300, "level", 0.40, 5.0, "BUY"),          # the other 6 cancel: nobody ahead
                (400, "trade", 0.40, 5.0, "SELL")])
    assert cal.simulate(BID, own, ([], []), 1.0, False)["filled"] == 0.0
    m = cal.simulate(BID, own, ([], []), 1.0, True)
    assert m["filled"] == 5.0 and m["at"] == 400
    front = cal.simulate(BID, own, ([], []), 0.0, False)       # at the front: 4 at 200, the last 1 at 400
    assert front["filled"] == 5.0 and front["at"] == 400


def test_a_print_through_our_price_or_a_paired_buy_fills():
    assert cal.simulate(BID, _idx([(150, "trade", 0.39, 1.0, "SELL")]), ([], []), 1.0, False)["at"] == 150
    paired = _idx([(160, "trade", 0.62, 1.0, "BUY")])     # a buyer of the other token at 62c sells ours at 38c
    assert cal.simulate(BID, ([], []), paired, 1.0, False)["at"] == 160
