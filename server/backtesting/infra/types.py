from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol

SECOND = 1_000_000
DAY = 86400 * SECOND
ZERO = Decimal(0)
ONE = Decimal(1)


def dec(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"Invalid decimal {value!r}") from error
    if not result.is_finite():
        raise ValueError("Nonfinite decimal")
    return result


def utc_us(value: str) -> int:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Explicit UTC offset required")
    delta = dt.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * SECOND + delta.microseconds


def json_value(value):
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "__dataclass_fields__"):
        return asdict(value)
    raise TypeError(type(value).__name__)


@dataclass(frozen=True)
class Market:
    slug: str
    asset: str
    start_us: int
    end_us: int
    tick: Decimal = Decimal("0.01")
    min_size: Decimal = Decimal("5")
    rule: str = "chainlink_twap60_both_boundaries_up_on_tie"

    def __post_init__(self):
        if self.end_us <= self.start_us or not ZERO < self.tick < ONE or self.min_size <= 0:
            raise ValueError("Invalid market configuration")


@dataclass(frozen=True)
class Event:
    """Allowlisted public data only. Resolution labels use a separate file/type."""

    receipt_us: int
    exchange_us: int
    source: str
    row: int
    kind: str
    market: str = ""
    asset: str = ""
    bids: tuple[tuple[Decimal, Decimal], ...] = ()
    asks: tuple[tuple[Decimal, Decimal], ...] = ()
    side: str = ""
    price: Decimal | None = None
    size: Decimal | None = None
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    version: str = ""
    expires_us: int | None = None
    valid_from_us: int | None = None
    mode: str = ""
    notice_us: int | None = None

    def __post_init__(self):
        if self.kind not in {"book", "delta", "trade", "tick", "spot", "twap60", "venue", "binance"}:
            raise ValueError(f"Not a public research event: {self.kind}")

    @property
    def key(self):
        return self.receipt_us, self.source, self.row


@dataclass(frozen=True)
class Label:
    market: str
    winner_up: bool
    published_us: int | None
    source: str


@dataclass(frozen=True)
class BookView:
    bids: tuple[tuple[Decimal, Decimal], ...]
    asks: tuple[tuple[Decimal, Decimal], ...]
    receipt_us: int
    valid: bool
    reason: str
    tick: Decimal
    mismatch: bool = False
    bid_error: Decimal = ZERO
    ask_error: Decimal = ZERO

    reported_bid: Decimal | None = None
    reported_ask: Decimal | None = None
    # How long the best level of each side has rested (since it was last empty), and the level changes of the
    # book in the last 500 ms (config.HOLD_ACTIVITY_WINDOW_US): the stale-ask filters and the hold by activity.
    best_bid_age_us: int | None = None
    best_ask_age_us: int | None = None
    changes_500ms: int = 0

    def can_trade(self, side: str):
        return self.valid and bool(self.asks if side == "BUY" else self.bids)


@dataclass(frozen=True)
class PricePoint:
    observation_us: int
    receipt_us: int
    available_us: int
    price: Decimal
    source: str
    estimated: bool = False
    error_bound: Decimal | None = None
    expires_us: int | None = None


@dataclass(frozen=True)
class OrderIntent:
    market: str
    side: str
    size: Decimal
    limit: Decimal
    tif: str = "FAK"
    post_only: bool = False
    expires_us: int | None = None
    tag: str = ""
    outcome: str = "Up"


@dataclass(frozen=True)
class Cancel:
    order_id: str


@dataclass(frozen=True)
class Forecast:
    market: str
    probability_up: Decimal
    tag: str = "primary"


@dataclass(frozen=True)
class OrderView:
    order_id: str
    intent: OrderIntent
    status: str
    filled: Decimal


@dataclass(frozen=True)
class View:
    """Detached immutable copies: no future iterator, labels, broker or source path."""

    now_us: int
    markets: tuple[Market, ...]
    books: tuple[tuple[str, BookView], ...]
    prices: tuple[tuple[str, str, tuple[PricePoint, ...]], ...]
    trades: tuple[Event, ...]
    cash: Decimal
    available_cash: Decimal
    positions: tuple[tuple[str, Decimal], ...]
    orders: tuple[OrderView, ...]
    notices: tuple[tuple[str, str], ...]
    report_fresh_us: int = 5 * SECOND

    down_positions: tuple[tuple[str, Decimal], ...] = ()

    def book(self, slug: str, outcome: str = "Up") -> BookView | None:
        if outcome != "Up" and outcome != "Down":
            raise ValueError("Outcome must be Up or Down")
        books = self.books
        if len(books) == 1:
            name, found = books[0]
            found = found if name == slug else None
        else:
            found = next((book for name, book in books if name == slug), None)
        if found is None or outcome == "Up":
            return found
        # The complementary quote references the SAME liquidity, not a new book.
        # Cache it: a decision reads the Down side more than once.
        cache = getattr(self, "_down", None)
        if cache is None:
            cache = {}
            object.__setattr__(self, "_down", cache)
        complemented = cache.get(slug)
        if complemented is None:
            complemented = BookView(tuple((ONE-price, size) for price, size in found.asks),
                                    tuple((ONE-price, size) for price, size in found.bids),
                                    found.receipt_us, found.valid, found.reason, found.tick,
                                    found.mismatch, -found.ask_error, -found.bid_error,
                                    ONE-found.reported_ask if found.reported_ask is not None else None,
                                    ONE-found.reported_bid if found.reported_bid is not None else None,
                                    found.best_ask_age_us, found.best_bid_age_us, found.changes_500ms)
            cache[slug] = complemented
        return complemented

    def history(self, asset: str, feed: str) -> tuple[PricePoint, ...]:
        return next((points for a, f, points in self.prices if a == asset and f == feed), ())

    def opening(self, market: Market) -> PricePoint | None:
        return next((p for p in self.history(market.asset, "twap60")
                     if p.observation_us == market.start_us and not p.estimated), None)

    def latest_price(self, asset: str, feed: str, max_age_us: int | None = None) -> PricePoint | None:
        max_age_us = self.report_fresh_us if max_age_us is None else max_age_us
        points = [p for p in self.history(asset, feed)
                  if 0 <= self.now_us - p.observation_us <= max_age_us and p.available_us <= self.now_us
                  and (p.expires_us is None or self.now_us <= p.expires_us)]
        return max(points, key=lambda p: p.observation_us, default=None)


class Strategy(Protocol):
    def on_decision(self, view: View) -> list[OrderIntent | Cancel | Forecast]: ...


class NoTrade:
    """Infrastructure smoke benchmark; never places an order."""

    def on_decision(self, view: View):
        return []
