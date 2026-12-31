"""One rule per family (Oct 24): an old twin name is its base rule with the twin's settings (rules.LEGACY_RULES)."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from _workers.services.strategies.lab import rules
from _workers.services.strategies.lab_strategy import LabStrategy
from _workers.services.strategies.lab.tests.test_lab_batch3 import _moved, _view
from _workers.services.streams.order_book_state import OrderBookState


def _strategy():
    monitor = SimpleNamespace(active_orders={}, websocket_service=SimpleNamespace(order_books=OrderBookState()),
                              _as_utc=lambda dt: dt)
    return LabStrategy(monitor)


def _window(strat_name, parameters=None, minutes=5):
    start = 1_700_000_100
    end = start + 60 * minutes
    rows = {tok: {"id": tok, "token_id": f"t{tok}", "outcome": outcome, "strat_name": strat_name,
                  "market_slug": f"btc-updown-{minutes}m-{start}", "order_size_usdc": 5.0,
                  "updown_parameters": None if parameters is None else json.dumps(parameters),
                  "expires_at": datetime.fromtimestamp(end, timezone.utc)}
            for tok, outcome in (("U", "up"), ("D", "down"))}
    return _strategy()._make_window(start, end, "btc", rows)


@pytest.mark.parametrize("old", sorted(rules.LEGACY_RULES))
def test_a_moved_bot_gets_the_window_of_its_old_name(old):
    base, settings = rules.LEGACY_RULES[old]
    legacy = _window(f"btc_lab_{old}_15m", minutes=15)
    moved = _window(f"btc_lab_{base}_15m", {**settings, "budget_usdc": 5.0}, minutes=15)
    assert legacy.rule == moved.rule == base and not legacy.done and not moved.done
    assert legacy.maker == moved.maker                       # same quote, scratch, times and inputs
    assert moved.maker.scratch is rules.SCRATCHES[settings.get("scratch", 0)]
    assert (legacy.begin, legacy.stop, legacy.view_inputs) == (moved.begin, moved.stop, moved.view_inputs)
    assert {k: moved.params[k] for k in settings} == settings == legacy.params


def test_a_base_bot_without_settings_keeps_its_base_rule():
    for base in ("spot10", "deepmaker", "spotbid", "trailbid", "microbid"):
        window = _window(f"btc_lab_{base}_15m", minutes=15)
        assert window.maker is rules.MAKER_RULES[base] or window.maker == rules.MAKER_RULES[base]
        assert window.maker.scratch is None and window.params == {}


def test_saved_settings_win_over_the_old_name():
    _, _, maker, settings = rules.resolve("spot10sig", {"scratch": 1, "min_bid_cents": 20})
    assert maker.scratch is rules._scratch and settings == {"scratch": 1, "min_bid_cents": 20}
    _, _, maker, _ = rules.resolve("spot10", {"scratch": 2})
    assert maker.scratch is rules._scratch_sig and maker.quote is rules._spot10
    _, _, maker, _ = rules.resolve("trailbid", {"scratch": 2})       # no scratch setting on this rule
    assert maker.scratch is None


def test_the_view_carries_the_settings_to_the_rule():
    strat = _strategy()
    window = _window("btc_lab_spot10_5m", {"min_bid_cents": 55, "scratch": 0, "budget_usdc": 5})
    assert strat._view(window).params is window.params
    assert rules._spot10(_moved(3.0, 0.54, 0.55, params=window.params)) == {}
    assert rules._spot10(_moved(3.0, 0.55, 0.56, params=window.params)) == {"U": (0.55, 9.09)}
    band = {"band_low_cents": 20, "band_high_cents": 25}
    assert set(rules._trailbid(_view(0.22, 0.23, params=band))) == {"U"}
    assert rules._trailbid(_view(0.26, 0.27, params=band)) == {}
