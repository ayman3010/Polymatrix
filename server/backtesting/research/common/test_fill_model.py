"""Tests of the shared fill model (research/common/fill_model.py).

Run: server/.venv/bin/python -m pytest -q server/backtesting/research/common/test_fill_model.py
"""
import random
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from backtesting.research.common import fill_model as fm  # noqa: E402


def _prints(rows):
    t, d, p, s = zip(*rows)
    return np.array(t, np.int64), np.array(d), np.array(p, float), np.array(s, float)


def test_quantile_tables_are_sorted_and_have_21_points():
    for table in list(fm.POST_MS.values()) + list(fm.CANCEL_MS.values()):
        assert len(table) == 21 and list(table) == sorted(table)
    assert 0.0 <= fm.QUEUE_SHARE["crypto"] <= 1.0 and fm.QUEUE_SHARE["sports"] == 1.0


def test_delays_draw_from_the_path_table_less_the_return_leg():
    rng = random.Random(1)
    draws = [fm.post_ms("signalbid", rng) for _ in range(4000)]
    lo, hi = fm.POST_MS["signalbid"][0], fm.POST_MS["signalbid"][-1]
    assert lo - fm.RETURN_LEG_MS - 1e-9 <= min(draws) and max(draws) <= hi - fm.RETURN_LEG_MS + 1e-9
    assert abs(np.median(draws) - (fm.POST_MS["signalbid"][10] - fm.RETURN_LEG_MS)) < 40
    assert np.median([fm.post_ms("thinmk", rng) for _ in range(2000)]) < 60          # a fast path stays fast
    assert np.median([fm.post_ms("no-such-rule", rng) for _ in range(2000)]) < 40    # unknown: the default table
    assert np.median([fm.fak_ms("no-such-rule", rng) for _ in range(2000)]) > 500     # unknown FAK: the staleask table
    assert np.median([fm.cancel_ms("touchprobe", rng) for _ in range(2000)]) < 30


def test_queue_share_and_family():
    assert fm.ahead(100.0, "crypto") == 100.0 * fm.QUEUE_SHARE["crypto"]
    assert fm.ahead(100.0, "sports") == 100.0
    assert fm.ahead(None) == float("inf")
    assert fm.family_of(0.48, 0.47) == "maker_improve" and fm.family_of(0.47, 0.47) == "maker_join"
    assert fm.family_of(0.40, 0.47) == "maker_join"


def test_print_step_queue_then_fill_and_the_sweep_cap():
    assert fm.print_step(0.40, 0.41, 50, 10, 5) == (0.0, 10, None)            # above our bid: nothing
    assert fm.print_step(0.40, 0.40, 4, 10, 5) == (0.0, 6, None)              # takes the queue ahead
    assert fm.print_step(0.40, 0.40, 8, 6, 5) == (2.0, 0.0, "queue")          # then fills us
    assert fm.print_step(0.40, 0.39, 1, 6, 5) == (1.0, 6, "through")          # through: capped by the print
    assert fm.print_step(0.40, 0.39, 1, 6, 5, sweep_cap=False) == (5, 6, "through")


def test_maker_fills_up_bid_with_mint_prints():
    # Up bid at 0.40, 10 ahead. Up-space prints: dir -1 at 0.40 hit Up bids (an Up SELL or a Down BUY at 0.60).
    pts, pdir, pup, psz = _prints([(1000, -1, 0.40, 4), (1500, 1, 0.40, 50), (2000, -1, 0.40, 8),
                                   (3000, -1, 0.39, 2), (4000, -1, 0.38, 9)])
    f = fm.maker_fills(1, 0.40, 5.0, 500, 10_000, 10.0, pts, pdir, pup, psz)
    assert [(x.t_ms, x.shares, x.kind) for x in f] == [(2000, 2.0, "queue"), (3000, 2.0, "through"),
                                                        (4000, 1.0, "through")]
    assert fm.maker_fills(1, 0.40, 5.0, 2500, 10_000, 10.0, pts, pdir, pup, psz)[0].t_ms == 3000   # rests late
    assert fm.maker_fills(1, 0.40, 5.0, 500, 1800, 10.0, pts, pdir, pup, psz) == []                 # cancelled early


def test_maker_fills_down_bid_and_the_own_token_check():
    # Down bid at 0.55 = Up ask 0.45: reached by dir +1 prints at price_up >= 0.45.
    pts, pdir, pup, psz = _prints([(1000, 1, 0.45, 3), (2000, 1, 0.47, 10), (2500, -1, 0.45, 99)])
    is_up = np.array([True, False, False])
    f = fm.maker_fills(-1, 0.55, 5.0, 0, 9_000, 0.0, pts, pdir, pup, psz)
    assert [(x.shares, x.kind) for x in f] == [(3.0, "queue"), (2.0, "through")]
    # own-token only (the old paper model): the Up-token print does not reach a Down bid
    f = fm.maker_fills(-1, 0.55, 5.0, 0, 9_000, 0.0, pts, pdir, pup, psz, is_up=is_up, mint=False)
    assert [(x.shares, x.kind) for x in f] == [(5.0, "through")]


def test_fak_fill_reads_the_book_at_arrival():
    tts = np.array([0, 1000, 2000], np.int64)
    bid = np.array([0.40, 0.44, 0.50])
    ask = np.array([0.42, 0.46, 0.52])
    assert fm.fak_fill(1, 0.45, 500, tts, bid, ask) == 0.42
    assert fm.fak_fill(1, 0.45, 1500, tts, bid, ask) is None                  # the ask moved above the cap
    assert abs(fm.fak_fill(-1, 0.57, 1500, tts, bid, ask) - 0.56) < 1e-9      # Down ask = 1 - Up bid
    assert fm.fak_fill(1, 0.45, -1, tts, bid, ask) is None


def test_versions_are_frozen_and_the_research_path_is_the_core_module():
    from _core.trading import fill_model as core
    assert fm.post_ms is core.post_ms and fm.VERSION == core.VERSION
    post, cancel = core.tables(core.VERSION)
    assert post is core.DELAY_TABLES[core.VERSION]["post"] and cancel is core.DELAY_TABLES[core.VERSION]["cancel"]
    for v in core.DELAY_TABLES:
        assert core.tables(v)[0]["default"] and core.tables(v)[1]["default"]
    try:
        core.tables("fm-no-such-version")
        assert False, "an unknown version must raise"
    except KeyError:
        pass
    assert core.twin_path(None) is None and core.twin_path("thinmk") == core.TWIN_PATH.get("thinmk", "thinmk")


def test_the_signalbid_twin_waits_the_live_first_post_chain():
    from _core.trading import fill_model as core
    v = "fm-2026-11-15.2"
    assert core.twin_path("signalbid", v) == "signalbid/first_post"
    rng = random.Random(3)
    draws = [core.post_ms(core.twin_path("signalbid", v), rng, v) for _ in range(3000)]
    assert 650 < np.median(draws) < 850                       # receive to ack p50 772 ms, less the return leg
    assert "signalbid/first_post" not in core.tables("fm-2026-11-15")[0]   # the old version stays as it was


def test_the_fast_path_twin_waits_send_to_book_in_the_new_version():
    from _core.trading import fill_model as core
    assert core.VERSION in ("fm-2026-11-16", "fm-2026-11-18")   # fm-2026-11-18: same tables + the confirm leg
    assert core.twin_path("signalbid") == "signalbid/fast_post"
    assert core.twin_path("signalbid", "fm-2026-11-15.3") == "signalbid/fast_post"
    rng = random.Random(4)
    draws = [core.post_ms(core.twin_path("signalbid"), rng) for _ in range(3000)]
    assert 90 < np.median(draws) < 130                        # send to book p50 120 ms, less the return leg
    assert min(draws) >= 24 - core.RETURN_LEG_MS - 1e-9
    assert "signalbid/fast_post" not in core.tables("fm-2026-11-15.2")[0]  # the older versions stay as they were
    assert core.tables("fm-2026-11-15.2")[0]["signalbid"] == core.tables("fm-2026-11-15.3")[0]["signalbid"]


def test_the_measured_fast_chain_is_a_replay_table_and_the_twin_path_does_not_change():
    from _core.trading import fill_model as core
    new, old = core.tables("fm-2026-11-16")[0], core.tables("fm-2026-11-15.3")[0]
    assert new["signalbid/fast_feed"][10] == 133.1 and new["signalbid/fast_chain"][10] == 0.6
    assert "signalbid/fast_feed" not in old and "signalbid/fast_chain" not in old     # old versions stay as they were
    assert {k: v for k, v in new.items() if not k.startswith("signalbid/fast_")} == \
        {k: v for k, v in old.items() if not k.startswith("signalbid/fast_")}
    assert new["signalbid/fast_post"] == old["signalbid/fast_post"]


def test_the_cancel_confirm_leg_is_new_in_fm_2026_11_18_and_the_tables_stay():
    from _core.trading import fill_model as core
    assert core.VERSION == "fm-2026-11-18"
    assert core.tables("fm-2026-11-18") == core.tables("fm-2026-11-16")
    assert core.cancel_confirm_leg_s() == core.RETURN_LEG_MS / 1000.0
    assert core.cancel_confirm_leg_s("fm-2026-11-16") == 0.0        # an old version never changes
