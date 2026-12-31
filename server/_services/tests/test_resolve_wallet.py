"""A trader route id that is a user name resolves to the wallet through the Gamma profile search."""
from _services import trader_service
from _services.trader_service import TraderService

WALLET = "0x2222222222222222222222222222222222222222"


class FakeApi:
    def __init__(self):
        self.searches = []

    def public_search(self, query, **kwargs):
        self.searches.append(query)
        return {"profiles": [
            {"name": "sampletrader-2", "proxyWallet": "0x2222222222222222222222222222222222222222"},
            {"name": "sampletrader", "pseudonym": "Example-Trader-Name", "proxyWallet": WALLET},
        ]}


def _service():
    trader_service._ttl_cache.clear()
    return TraderService(polymarket_api=FakeApi())


def test_wallet_is_kept():
    service = _service()
    assert service.resolve_wallet(WALLET) == WALLET
    assert service.polymarket.searches == []


def test_name_and_pseudonym_resolve_exactly():
    service = _service()
    assert service.resolve_wallet("SampleTrader") == WALLET
    assert service.resolve_wallet("@sampletrader") == WALLET
    assert service.resolve_wallet("Example-Trader-Name") == WALLET
    assert service.resolve_wallet("sample") is None


def test_result_is_cached():
    service = _service()
    service.resolve_wallet("sampletrader")
    service.resolve_wallet("sampletrader")
    assert service.polymarket.searches == ["sampletrader"]
