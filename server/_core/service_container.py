"""Singleton service container for dependency injection."""

import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING
from dotenv import load_dotenv

# Load environment variables from .dbenv or .env file
dbenv_path = Path(__file__).parent.parent / '.dbenv'
env_path = Path(__file__).parent.parent / '.env'
if dbenv_path.exists():
    load_dotenv(dotenv_path=dbenv_path)
elif env_path.exists():
    load_dotenv(dotenv_path=env_path)

if TYPE_CHECKING:
    from _clients.polymarket_api_service import PolymarketAPIService
    from _services.market_service import MarketService
    from _services.event_service import EventService
    from _services.trader_service import TraderService
    from _services.updown_leaders_service import UpDownLeadersService
    from _clients.trump_service import TrumpService
    from _clients.fedwatch_service import FedWatchService
    from _clients.macro_service import MacroService
    from _clients.fed_service import FedService


class ServiceContainer:
    """Singleton container for all application services."""
    
    _instance = None
    _lock = threading.Lock()
    _initialized = False
    _polymarket_api = None
    _market_service = None
    _event_service = None
    _trader_service = None
    _updown_leaders_service = None
    _trump_service = None
    _fedwatch_service = None
    _macro_service = None
    _fed_service = None
    
    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                # Double-check locking pattern for thread safety
                if cls._instance is None:
                    cls._instance = super(ServiceContainer, cls).__new__(cls)
                    cls._instance._initialize_services()
        return cls._instance
    
    def _initialize_services(self):
        """Initialize all services once."""
        if self._initialized:
            return
        
        from _clients.polymarket_api_service import PolymarketAPIService
        from _services.market_service import MarketService
        from _services.trader_service import TraderService
        from _services.updown_leaders_service import UpDownLeadersService
        from _clients.trump_service import TrumpService
        from _clients.fedwatch_service import FedWatchService
        from _clients.macro_service import MacroService
        from _clients.fed_service import FedService
        
        # Load Polymarket API credentials from environment variables
        private_key = os.environ.get("POLYMARKET_PRIVATE_KEY")
        api_key = os.environ.get("POLYMARKET_API_KEY")
        api_secret = os.environ.get("POLYMARKET_API_SECRET")
        api_passphrase = os.environ.get("POLYMARKET_API_PASSPHRASE")
        funder = os.environ.get("POLYMARKET_FUNDER_ADDRESS")
        signature_type = int(os.environ.get("POLYMARKET_SIGNATURE_TYPE", "2"))
        
        # Initialize PolymarketAPIService with all available credentials
        self._polymarket_api = PolymarketAPIService(
            private_key=private_key,
            api_key=api_key,
            api_secret=api_secret,
            api_passphrase=api_passphrase,
            funder=funder,
            signature_type=signature_type
        )
        
        self._market_service = MarketService(self._polymarket_api)
        self._trader_service = TraderService(self._polymarket_api)
        self._updown_leaders_service = UpDownLeadersService(self._polymarket_api, self._trader_service)
        # Trump feed service (Truth Social API, RSS fallback)
        self._trump_service = TrumpService()
        # FedWatch service (scrapes CME FedWatch Tool)
        self._fedwatch_service = FedWatchService()
        # Macro dashboard indicators (BLS / NY Fed / Treasury / optional FRED)
        self._macro_service = MacroService()
        # Fed tab context: FOMC calendar, rate expectations, data releases, news
        self._fed_service = FedService()
        
        # Initialize EventService last and pass container to avoid circular dependency
        from _services.event_service import EventService
        self._event_service = EventService(self._polymarket_api, self._market_service)
        
        self._initialized = True
    
    @property
    def polymarket_api(self) -> 'PolymarketAPIService':
        if self._polymarket_api is None:
            raise RuntimeError("PolymarketAPIService not initialized")
        return self._polymarket_api
    
    @property
    def market_service(self) -> 'MarketService':
        if self._market_service is None:
            raise RuntimeError("MarketService not initialized")
        return self._market_service
    
    @property
    def event_service(self) -> 'EventService':
        if self._event_service is None:
            raise RuntimeError("EventService not initialized")
        return self._event_service
    
    @property
    def trader_service(self) -> 'TraderService':
        if self._trader_service is None:
            raise RuntimeError("TraderService not initialized")
        return self._trader_service

    @property
    def updown_leaders_service(self) -> 'UpDownLeadersService':
        if self._updown_leaders_service is None:
            raise RuntimeError("UpDownLeadersService not initialized")
        return self._updown_leaders_service

    @property
    def trump_service(self) -> 'TrumpService':
        if self._trump_service is None:
            raise RuntimeError("TrumpService not initialized")
        return self._trump_service
    
    @property
    def fedwatch_service(self) -> 'FedWatchService':
        if self._fedwatch_service is None:
            raise RuntimeError("FedWatchService not initialized")
        return self._fedwatch_service

    @property
    def macro_service(self) -> 'MacroService':
        if self._macro_service is None:
            raise RuntimeError("MacroService not initialized")
        return self._macro_service

    @property
    def fed_service(self) -> 'FedService':
        if self._fed_service is None:
            raise RuntimeError("FedService not initialized")
        return self._fed_service


# Initialize singleton once at module load time
container = ServiceContainer()
