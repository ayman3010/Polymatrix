"""The fill totals a maker window keeps are bit for bit the sums the per-call scans gave."""

import math
import os
import random
import re
import sys

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab_strategy import LabStrategy, _Window as LabWindow  # noqa: E402
from _workers.services.strategies.resting_maker_strategy import MakerWindow, Placement  # noqa: E402
from _workers.services.strategies.updown_maker_strategy import _Window as UpDownWindow  # noqa: E402


def _bits(x):
    return None if x is None else (type(x).__name__, repr(x))


def _old(window):
    """filled(), cost() and Lab _paid() as they were: one scan per call."""
    placements = window.placements
    filled = {tok: sum(p.filled for p in placements if tok is None or p.tok == tok) for tok in (None, "U", "D")}
    cost = {tok: sum(p.filled * p.price for p in placements if p.tok == tok) for tok in "UD"}
    paid = {tok: None if filled[tok] <= 0 else cost[tok] / filled[tok] for tok in "UD"}
    return filled, cost, paid


def _new(window):
    filled = {tok: window.filled(tok) for tok in (None, "U", "D")}
    cost = {tok: window.cost(tok) for tok in "UD"}
    paid = {tok: LabStrategy._paid(filled[tok], cost[tok]) for tok in "UD"}
    return filled, cost, paid


def _value(rng):
    r = rng.random()
    if r < 0.5:
        return round(rng.uniform(0, 50), 2)
    if r < 0.7:
        return rng.choice([0.1, 0.2, 0.3, 1e16, -1e16, 3.0, 1e-17])     # sums where the order matters
    return rng.uniform(-1, 1) * 10 ** rng.randrange(-8, 9)


def _run(seed, steps=1500):
    rng = random.Random(seed)
    windows = [MakerWindow(start=0, end=300, coin="btc", rows={}),
               LabWindow(start=0, end=300, coin="btc", rows={}),
               UpDownWindow(start=0, end=300, coin="btc", rows={})]
    checked = 0
    for _ in range(steps):
        window = rng.choice(windows)
        op = rng.random()
        if op < 0.25 or not window.placements:
            window.placements.append(Placement(key=f"k{rng.random()}", tok=rng.choice("UUDDX"),
                                               price=rng.choice([0.5, 0.33, 0.07, _value(rng)]), shares=10.0,
                                               filled=rng.choice([0.0, _value(rng)])))
        else:
            p = rng.choice(window.placements)
            kind = rng.random()
            if kind < 0.35:
                p.filled = p.filled                                   # the per-turn poll: same value
            elif kind < 0.6:
                p.filled = _value(rng)
            elif kind < 0.68:
                p.filled = int(p.filled) if p.filled == p.filled and abs(p.filled) < 1e15 else 0   # int, same value
            elif kind < 0.74:
                p.filled = -0.0 if p.filled == 0 else p.filled * 1.0  # signed zero
            elif kind < 0.78:
                p.filled = float("nan")
            elif kind < 0.82:
                p.filled = float("inf")
            elif kind < 0.9:
                p.price = _value(rng)
            else:
                p.tok = rng.choice("UDX")
        for w in windows:
            old, new = _old(w), _new(w)
            for o, n in zip(old, new):
                assert {k: _bits(v) for k, v in o.items()} == {k: _bits(v) for k, v in n.items()}
            checked += 1
    return checked


def test_totals_match_the_scans_under_random_fills():
    for seed in range(4):
        assert _run(seed) > 4000


def test_other_sides_are_still_scanned():
    window = MakerWindow(start=0, end=300, coin="btc", rows={})
    window.placements.append(Placement(key="a", tok="X", price=0.5, shares=10.0, filled=2.0))
    assert window.filled("X") == 2.0 and window.cost("X") == 1.0 and window.filled() == 2.0
    assert window.filled("U") == 0 and type(window.filled("U")) is int      # an empty sum stays int 0
    assert math.isnan(Placement(key="b", tok="U", price=0.5, shares=1.0, filled=float("nan")).filled)


def test_placements_only_grow_by_append():
    """The totals key on the list length: no code may replace, remove or reorder placements."""
    pattern = re.compile(r"\.placements\s*(\[[^\]]*\]\s*=(?!=)|=(?!=)|\.(pop|remove|insert|clear|extend|sort|reverse)\b)"
                         r"|del\s+[\w.]*placements|setattr\(|__dict__\[")
    found = []
    for root, _, files in os.walk(os.path.join(SERVER_DIR, "_workers", "services", "strategies")):
        if os.sep + "tests" in root:
            continue
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as fh:
                    for no, line in enumerate(fh, 1):
                        if pattern.search(line) and "object.__setattr__(self, name, value)" not in line:
                            found.append(f"{path}:{no}: {line.strip()}")
    assert found == []
