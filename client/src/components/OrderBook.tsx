import {
  OrderBook as DepthBook,
  OrderBookBalance,
  OrderBookDepthSummary,
  OrderBookHeader,
  OrderBookSide,
  OrderBookSpread,
} from "@/components/beui/charts/order-book";

interface OrderBookEntry {
  price: number;
  quantity: number;
  total: number;
}

interface OrderBookProps {
  // Prices in cents (0-100), sizes in shares.
  bids: OrderBookEntry[];
  asks: OrderBookEntry[];
  highlightPrice?: number | null;
}

const cents = (value: number) => `${value.toFixed(1)}¢`;
const shares = (value: number) => value.toLocaleString(undefined, { maximumFractionDigits: 0 });

// The book level at the fill price (within 0.15¢), asks first.
function fillLevel(bids: OrderBookEntry[], asks: OrderBookEntry[], price: number | null) {
  if (price == null) return null;
  const near = (entry: OrderBookEntry) => Math.abs(entry.price - price) < 0.15;
  const ask = asks.find(near);
  if (ask) return { side: "ask" as const, price: ask.price };
  const bid = bids.find(near);
  return bid ? { side: "bid" as const, price: bid.price } : null;
}

// beUI depth ladder. The fill level and the better levels on its side start highlighted,
// and the summary shows what a fill up to the hovered level costs.
export default function OrderBook({ bids, asks, highlightPrice = null }: OrderBookProps) {
  const fill = fillLevel(bids, asks, highlightPrice);
  return (
    <DepthBook
      key={fill ? `${fill.side}-${fill.price}` : "none"}
      bids={bids.map((entry) => ({ price: entry.price, size: entry.quantity }))}
      asks={asks.map((entry) => ({ price: entry.price, size: entry.quantity }))}
      levels={12}
      quoteSymbol="¢"
      baseSymbol="shares"
      formatPrice={cents}
      formatSize={shares}
      defaultActiveLevel={fill}
      className="max-w-none"
    >
      <OrderBookHeader />
      <OrderBookSide side="ask" />
      <OrderBookSpread />
      <OrderBookSide side="bid" />
      <OrderBookDepthSummary placeholder={null}>
        {(summary) => (
          <>
            <span>
              Avg <span className="text-foreground">{cents(summary.averagePrice)}</span>
            </span>
            <span>
              <span className="text-foreground">{shares(summary.size)} shares</span>
              {" · "}${(summary.quote / 100).toFixed(2)}
            </span>
          </>
        )}
      </OrderBookDepthSummary>
      <OrderBookBalance />
    </DepthBook>
  );
}
