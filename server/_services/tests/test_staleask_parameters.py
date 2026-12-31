"""Template settings (stale-ask margin, lab families, budget) and the coin and window choice of a template."""
import os
import sys

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _services import market_choice as mc  # noqa: E402
from _services import updown_parameters as up  # noqa: E402


ONE_BUY = {"buys": 1, "buy_gap_s": 60, "min_gap_cents": 0, "min_gap_pct": 0, "alternate": 0,         # one buy per side and window unless the bot says more
           "min_ask_age_s": 0, "min_book_events": 0, "vol_scale": 1,                 # no ask-age or quiet-book filter, fair as measured
           "retry_at_fair": 0,                                                       # one shot: no retry at the fair value
           "feed": 0,                                                                # Binance moves
           "event_move_bp": 0}                                                       # the 5c fair-value event


def test_only_the_one_template_has_the_setting():
    assert up.parameter_strategy_id("btc_lab_staleask_5m") == up.STALEASK_ID
    assert up.parameter_strategy_id("btc_lab_staleaskm2_5m") is None        # old names keep the margin in the name
    assert [f["key"] for f in up.parameter_schema(up.STALEASK_ID)] == ["margin_cents", "sizing", "budget_usdc", "shares",
                                                                   "buys", "buy_gap_s", "min_gap_cents", "min_gap_pct", "alternate",
                                                                   "min_ask_age_s", "min_book_events", "vol_scale",
                                                                   "retry_at_fair", "feed", "event_move_bp"]


def test_a_request_is_checked_and_defaults_to_3c():
    assert up.parameters_from_request(up.STALEASK_ID, {}) == {"margin_cents": 3, "sizing": 0, "budget_usdc": 5, "shares": 10, **ONE_BUY}
    assert up.parameters_from_request(up.STALEASK_ID, {"parameters": {"margin_cents": -2, "budget_usdc": 2.5}}) == {"margin_cents": -2, "sizing": 0, "budget_usdc": 2.5, "shares": 10, **ONE_BUY}
    assert up.parameters_from_request(up.STALEASK_ID, {"order_size_usdc": 5}) == {"margin_cents": 3, "sizing": 0, "budget_usdc": 5, "shares": 10, **ONE_BUY}
    assert up.parameters_from_request(up.STALEASK_ID, {"parameters": {"buys": 5}})["buys"] == 5
    assert up.parameters_from_request(up.STALEASK_ID, {"parameters": {"min_ask_age_s": 1.5, "min_book_events": 150}})["min_ask_age_s"] == 1.5
    assert up.parameters_from_request(up.STALEASK_ID, {"parameters": {"vol_scale": 1.4}})["vol_scale"] == 1.4
    assert up.parameters_from_request(up.STALEASK_ID, {"parameters": {"min_gap_pct": 30}})["min_gap_pct"] == 30
    assert up.parameters_from_request(up.STALEASK_ID, {"parameters": {"retry_at_fair": 1}})["retry_at_fair"] == 1
    for bad in ({"margin_cents": 0.5}, {"margin_cents": 99}, {"slippage_cents": 1}, {"buys": 0}, {"buys": 1.5}, {"alternate": 2}, {"min_gap_cents": -1}, {"min_gap_pct": -5}, {"min_gap_pct": 501},
                {"min_ask_age_s": -1}, {"min_ask_age_s": 0.15}, {"min_book_events": 2.5}, {"vol_scale": 0}, {"vol_scale": 1.45}, {"retry_at_fair": 2}):
        with pytest.raises(ValueError):
            up.parameters_from_request(up.STALEASK_ID, {"parameters": bad})


def test_a_bot_row_shows_its_saved_margin_else_the_default():
    row = {"strat_name": "btc_lab_staleask_5m", "updown_parameters": '{"margin_cents": 1}'}
    assert up.parameters_for_row(row) == {"margin_cents": 1}
    assert up.parameters_for_row({"strat_name": "btc_lab_staleask_5m"}) == {"margin_cents": 3, "sizing": 0, "budget_usdc": 5, "shares": 10, **ONE_BUY}


def test_the_lab_families_have_their_settings():
    """spot10, deepmaker, spotbid, trailbid and microbid: the twins of each are settings of the one rule."""
    assert up.parameter_strategy_id("btc_lab_spot10_15m") == "spot10"
    assert up.parameter_strategy_id("btc_lab_trailbid_15m") == "trailbid"
    for old in ("btc_lab_spot10fav_5m", "btc_lab_trailbid30_15m", "btc_lab_deepsig_15m"):
        assert up.parameter_strategy_id(old) is None          # old twins keep their settings in the name
    assert up.parameter_strategy_id("btc_lab_fairvalue_5m") == up.LAB_ID      # a rule with its budget only
    assert up.parameters_from_request("spot10", {}) == {"min_bid_cents": 0, "scratch": 0, "budget_usdc": 5}
    assert up.parameters_from_request("microbid", {"parameters": {"fav_only": 1}}) == {"fav_only": 1, "budget_usdc": 5}
    assert up.parameters_from_request("trailbid", {"parameters": {"band_low_cents": 30}}) == {
        "band_low_cents": 30, "band_high_cents": 45, "budget_usdc": 5}
    for strategy_id, bad in (("trailbid", {"band_low_cents": 50}), ("spot10", {"scratch": 3}),
                             ("deepmaker", {"min_bid_cents": 10}), ("microbid", {"fav_only": 2})):
        with pytest.raises(ValueError):
            up.parameters_from_request(strategy_id, {"parameters": bad})


def test_a_flat_request_keeps_its_clip():
    assert up.parameters_from_request("spot10", {"order_size_usdc": 12.5}) == {"min_bid_cents": 0, "scratch": 0, "budget_usdc": 12.5}
    assert up.parameters_from_request(up.STALEASK_ID, {"order_size_usdc": "7"})["budget_usdc"] == 7


# One template per family: the coin and the window are chosen when a bot is made (_services/market_choice.py).

def _t(name, title, monitor=300, **extra):
    return {"strat_name": name, "user_id": None, "title": title, "default_monitor_interval": monitor, **extra}


TEMPLATES = [
    _t("btc_lab_afterbell_15m", "Lab M18 after-the-end winner bid — BTC 15m", 900),
    _t("btc_lab_afterbell_5m", "Lab M18 after-the-end winner bid — BTC 5m"),
    _t("btc_lab_spot10_5m", "Lab M6 10 s spot-move bid — BTC 5m"),
    _t("btc_lab_prewindow_15m", "Lab M1 pre-window bids — BTC 15m", 1200),
    _t("btc_lab_prewindow_1h", "Lab M1 pre-window bids — BTC 1h", 3900),
    _t("btcusdt_crypto_model_5m", "BTC Model – 5 min", 60, artifact_storage_key="models/btc5"),
    _t("btcusdt_crypto_updown_15m", "BTC UpDown – 15 min", 60),
    _t("btcusdt_crypto_updown_5m", "BTC UpDown – 5 min", 30),
    _t("eth_lab_afterbell_5m", "Lab M18 after-the-end winner bid — ETH 5m"),
    _t("eth_lab_btclead_5m", "Lab M11 alt bid on a BTC move — ETH 5m"),
    _t("ethusdt_crypto_updown_15m", "ETH UpDown – 15 min", 60),
    _t("sol_lab_btclead_5m", "Lab M11 alt bid on a BTC move — SOL 5m"),
    {"strat_name": "btc_lab_afterbell_5m_mine", "user_id": "u1", "title": "Mine"},
]


def test_names_and_titles():
    assert mc.split_name("btcusdt_crypto_updown_v2_15m") == ("btc", "crypto_updown_v2", "15m", "usdt")
    assert mc.split_name("xrp_lab_fav90_15m") == ("xrp", "lab_fav90", "15m", "")
    assert mc.split_name("5min_crypto_model_btcusdt") is None and mc.split_name("doge_lab_x_5m") is None
    assert mc.family_title("Lab M11 alt bid on a BTC move — ETH 5m") == "Lab M11 alt bid on a BTC move"
    assert mc.family_title("UpDownV2 — BTC UpDown – 15 min") == "UpDownV2 — UpDown"
    assert mc.family_title("BTC Model – 1 hour") == "Model"


def test_the_catalogue_has_one_entry_per_family_with_its_choices():
    grouped = mc.group_templates([dict(t) for t in TEMPLATES])
    names = [g["strat_name"] for g in grouped]
    assert names == ["btc_lab_afterbell_5m", "btc_lab_spot10_5m", "btc_lab_prewindow_15m",
                     "btcusdt_crypto_model_5m", "btcusdt_crypto_updown_5m", "eth_lab_btclead_5m",
                     "btc_lab_afterbell_5m_mine"]
    by_name = {g["strat_name"]: g for g in grouped}
    assert by_name["btc_lab_afterbell_5m"]["title"] == "Lab M18 after-the-end winner bid"
    assert by_name["btc_lab_afterbell_5m"]["market_choices"] == {
        "coins": ["btc", "eth", "sol", "xrp"], "intervals": ["5m", "15m"], "coin": "btc", "interval": "5m"}
    assert by_name["eth_lab_btclead_5m"]["market_choices"]["coins"] == ["eth", "sol", "xrp"]
    assert by_name["btc_lab_spot10_5m"]["market_choices"]["coins"] == ["btc"]
    assert by_name["btc_lab_prewindow_15m"]["market_choices"]["intervals"] == ["15m", "1h"]
    assert "market_choices" not in by_name["btcusdt_crypto_model_5m"]          # one trained model
    assert "market_choices" not in by_name["btc_lab_afterbell_5m_mine"]


def test_a_bot_gets_the_chosen_market_and_the_defaults_of_its_window():
    name, tpl = mc.variant("btc_lab_afterbell_5m", TEMPLATES, "xrp", "15m")
    assert name == "xrp_lab_afterbell_15m" and tpl["default_monitor_interval"] == 900
    name, tpl = mc.variant("btc_lab_prewindow_15m", TEMPLATES, "eth", "1h")
    assert name == "eth_lab_prewindow_1h" and tpl["default_monitor_interval"] == 3900
    name, tpl = mc.variant("btcusdt_crypto_updown_5m", TEMPLATES, "eth", "15m")
    assert name == "ethusdt_crypto_updown_15m" and tpl["strat_name"] == "ethusdt_crypto_updown_15m"
    assert mc.variant("btc_lab_afterbell_5m", TEMPLATES, None, None)[0] == "btc_lab_afterbell_5m"
    assert mc.variant("btcusdt_crypto_model_5m", TEMPLATES, "eth", "5m")[0] == "btcusdt_crypto_model_5m"
    assert mc.variant("nope", TEMPLATES, "eth", "5m") == ("nope", {})
    for coin, interval in (("btc", "5m"), ("doge", "5m")):
        with pytest.raises(ValueError):
            mc.variant("eth_lab_btclead_5m", TEMPLATES, coin, interval)
    with pytest.raises(ValueError):
        mc.variant("btc_lab_afterbell_5m", TEMPLATES, "eth", "1h")             # afterbell has no 1h rule


def test_a_bot_with_no_template_of_its_own_gets_its_family_title():
    bots = [{"strat_name": "xrp_lab_afterbell_15m", "strategy_title": None},
            {"strat_name": "ethusdt_crypto_updown_5m", "strategy_title": None},
            {"strat_name": "btc_lab_afterbell_5m", "strategy_title": "Kept"}]
    mc.fill_titles(bots, TEMPLATES)
    assert [b["strategy_title"] for b in bots] == [
        "Lab M18 after-the-end winner bid — XRP 15m", "UpDown — ETH 5m", "Kept"]


def test_every_lab_rule_has_its_budget_as_a_setting():
    assert up.parameter_strategy_id("btc_lab_afterbell_5m") == "lab"
    assert up.parameter_strategy_id("btc_lab_spot10_5m") == "spot10"
    assert up.parameters_for_row({"strat_name": "btc_lab_afterbell_5m", "order_size_usdc": 7}) == {"budget_usdc": 7.0}


def test_the_old_twin_names_have_no_settings():
    from _workers.services.strategies.lab import rules, stale_ask
    # hourendtk is a rule of its own (budget settings only), not an old staleask twin name
    assert up.LAB_TWIN_RULES == set(rules.LEGACY_RULES) | (set(stale_ask.MARGINS) - {"staleask"} - set(stale_ask.ENDGAME_S))
    assert up.parameter_strategy_id("btc_lab_hourendtk_1h") == up.LAB_ID
    assert up.parameter_strategy_id("btc_lab_spot10fav_5m") is None
