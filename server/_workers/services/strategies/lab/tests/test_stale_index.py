"""The staleask window index lists the windows the full scan found, in the same order, as windows come and go."""

import os
import random
import re
import sys

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 5))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _workers.services.strategies.lab_strategy import LabStrategy, _Window  # noqa: E402
from _workers.services.strategies.resting_maker_strategy import MakerWindow, WindowMap  # noqa: E402


def _old(strat, coin):
    return [w for w in strat._windows.values()
            if isinstance(w, _Window) and w.rule == "staleask" and w.coin == coin and not w.done]


def test_index_matches_the_scan():
    rng = random.Random(2)
    strat = LabStrategy(None)
    assert isinstance(strat._windows, WindowMap)
    keys = [(f"s{i}", f"c{j}") for i in range(4) for j in range(6)]
    checked = 0
    for _ in range(6000):
        r = rng.random()
        key = rng.choice(keys)
        if r < 0.3:
            coin = rng.choice(["btc", "eth", "sol"])
            rule = rng.choice(["staleask", "staleask", "hourend", "spot10", "nope"])
            rows = {tok: {"token_id": f"{key}{tok}", "strat_name": f"{coin}_lab_{rule}_5m"} for tok in "UD"}
            strat._windows[key] = strat._make_window(0, 300, coin, rows)
        elif r < 0.35:
            strat._windows[key] = MakerWindow(start=0, end=300, coin="btc", rows={})    # not a Lab window
        elif r < 0.5:
            strat._windows.pop(key, None)
        elif r < 0.55 and key in strat._windows:
            del strat._windows[key]
        elif r < 0.57:
            strat._windows.setdefault(key, strat._make_window(0, 300, "btc", {
                tok: {"token_id": tok, "strat_name": "btc_lab_staleask_5m"} for tok in "UD"}))
        elif r < 0.58:
            strat._windows.clear()
        elif r < 0.59 and strat._windows:
            strat._windows.popitem()
        elif r < 0.6:
            strat._windows.update({key: strat._make_window(0, 300, "eth", {
                tok: {"token_id": tok, "strat_name": "eth_lab_staleask_5m"} for tok in "UD"})})
        elif r < 0.61:
            strat._windows |= {key: strat._make_window(0, 300, "sol", {
                tok: {"token_id": tok, "strat_name": "sol_lab_staleask_5m"} for tok in "UD"})}
        elif r < 0.75 and strat._windows:
            window = rng.choice(list(strat._windows.values()))
            window.done = not window.done
        for coin in ("btc", "eth", "sol", "doge"):
            new = [w for w in strat._stale_windows(coin) if not w.done]
            old = _old(strat, coin)
            assert len(new) == len(old) and all(a is b for a, b in zip(new, old))
            checked += bool(old)
    assert checked > 5000


def test_window_rule_and_coin_are_set_once():
    """The index keys on a window's rule and coin and on the map's version: neither field is written after
    the window is made, and the map is never replaced."""
    found = []
    pattern = re.compile(r"\.(rule|coin)\s*=(?!=)|\b_windows\s*=(?!=)|\b_windows\s*:\s*[^=]*=")
    for root, _, files in os.walk(os.path.join(SERVER_DIR, "_workers")):
        if os.sep + "tests" in root:
            continue
        for name in files:
            if name.endswith(".py"):
                path = os.path.join(root, name)
                with open(path, encoding="utf-8") as fh:
                    for no, line in enumerate(fh, 1):
                        if pattern.search(line):
                            found.append(f"{os.path.relpath(path, SERVER_DIR)}:{no}: {line.strip()}")
    assert len(found) == 1, found
    assert found[0].startswith(os.path.join("_workers", "services", "strategies", "resting_maker_strategy.py"))
    assert found[0].endswith("self._windows: Dict[Tuple[str, str], MakerWindow] = WindowMap()")
