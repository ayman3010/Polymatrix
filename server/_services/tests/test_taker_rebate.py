from _services import taker_rebate


def _terms(category_tags, rate=0.07):
    return taker_rebate.market_terms({"tags": [{"slug": t} for t in category_tags], "feeSchedule": {"rate": rate}})


def test_docs_examples():
    now = 1_800_000_000
    terms = {"0xa": _terms(["politics"]), "0xb": _terms(["crypto", "bitcoin"])}
    trades = [
        {"conditionId": "0xA", "size": 1000, "price": 0.40, "timestamp": now},  # $400 x 0.6 x 1.3 = $312
        {"conditionId": "0xb", "size": 100, "price": 0.50, "timestamp": now},  # $50 x 0.5 x 2.3 = $57.50
        {"conditionId": "0xb", "size": 1000, "price": 0.05, "timestamp": now},  # $50 x 0.95 x 2.3 = $109.25
    ]
    out = taker_rebate.weighted_volume(trades, terms, now)
    assert round(out["wv"], 2) == 312 + 57.5 + 109.25
    assert out["trades"]["counted"] == 3


def test_free_markets_earn_nothing():
    terms = {"0xa": _terms(["geopolitics", "politics"]), "0xb": _terms(["sports"], rate=0)}
    trades = [{"conditionId": cid, "size": 10, "price": 0.5, "timestamp": 0} for cid in ("0xa", "0xb", "0xc")]
    out = taker_rebate.weighted_volume(trades, terms, 0)
    assert out["wv"] == 0
    assert out["trades"] == {"counted": 0, "free": 2, "unknown": 1, "total": 3}


def test_tiers():
    assert taker_rebate.tier_for(0)["name"] == "None"
    assert taker_rebate.tier_for(2_000)["name"] == "Bronze"
    assert taker_rebate.tier_for(19_999)["nextThreshold"] == 20_000
    assert taker_rebate.tier_for(12_000_000) == {
        "tier": 6, "name": "Obsidian", "rate": 0.5, "nextName": None, "nextThreshold": None}
    assert taker_rebate.rate_for_name("obsidian") == 0.5
