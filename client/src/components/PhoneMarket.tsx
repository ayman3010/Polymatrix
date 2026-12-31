import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import apiClient from "@/lib/apiClient";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/classNames";

type Level = { price: number; quantity: number; total: number };
const RANGES = [
  { key: "1d", label: "1D", fidelity: "10" },
  { key: "1w", label: "1W", fidelity: "60" },
  { key: "1m", label: "1M", fidelity: "180" },
  { key: "max", label: "All", fidelity: "720" },
] as const;

const cents = (v: number | null | undefined) => (v == null || Number.isNaN(v) ? "—" : `${v.toFixed(1)}¢`);

// Phone market screen: price, a minimal line, key facts, and the order book folded away.
export default function PhoneMarket({
  marketId,
  yesPrice,
  noPrice,
  yesBook,
  holders,
}: {
  marketId: string;
  yesPrice: number | null;
  noPrice: number | null;
  yesBook: { bids: Level[]; asks: Level[] };
  holders: number;
}) {
  const [range, setRange] = useState<(typeof RANGES)[number]>(RANGES[1]);
  const [bookOpen, setBookOpen] = useState(false);
  const history = useQuery<any>({
    queryKey: ["marketPriceHistory", marketId, range.key],
    queryFn: () => apiClient.getMarketPricesHistory(marketId, { interval: range.key, fidelity: range.fidelity }),
    staleTime: 60_000,
  });
  const points = useMemo(
    () => (history.data?.yes_price_history ?? []).map((p: any) => ({ t: p.t * 1000, price: parseFloat(p.p) * 100 })),
    [history.data],
  );
  const change = points.length > 1 ? points[points.length - 1].price - points[0].price : null;
  const up = (change ?? 0) >= 0;
  const bestBid = yesBook.bids[0]?.price ?? null;
  const bestAsk = yesBook.asks[0]?.price ?? null;
  const spread = bestBid != null && bestAsk != null ? bestAsk - bestBid : null;
  const mid = bestBid != null && bestAsk != null ? (bestBid + bestAsk) / 2 : null;

  return (
    <div className="pb-6" data-testid="phone-market">
      <section className="px-4 pt-3 flex items-end gap-3">
        <div>
          <p className="text-[13px] text-muted-foreground">Yes</p>
          <p className="font-mono text-[34px] font-bold leading-none tabular-nums">{cents(yesPrice)}</p>
        </div>
        {change != null && (
          <p className={cn("font-mono text-[15px] font-semibold pb-1", up ? "text-emerald-500" : "text-rose-500")}>
            {up ? "+" : "−"}{Math.abs(change).toFixed(1)}¢
          </p>
        )}
        <p className="ml-auto pb-1 font-mono text-[15px] text-muted-foreground">No {cents(noPrice)}</p>
      </section>

      <div className="h-[180px] mt-2">
        {history.isPending ? (
          <Skeleton className="h-full mx-4" />
        ) : points.length > 1 ? (
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={points} margin={{ top: 28, right: 0, bottom: 4, left: 0 }}>
              <XAxis dataKey="t" type="number" domain={["dataMin", "dataMax"]} hide />
              <YAxis hide domain={["dataMin - 1", "dataMax + 1"]} />
              <Tooltip
                content={({ active, payload }) => {
                  const p = active && (payload?.[0]?.payload as { t: number; price: number } | undefined);
                  if (!p) return null;
                  return (
                    <div className="whitespace-nowrap rounded-full border border-border bg-popover px-2.5 py-0.5 font-mono text-[12px] shadow-sm">
                      <span className="text-muted-foreground">
                        {new Date(p.t).toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3, hourCycle: "h23" })}
                      </span>{" "}
                      <span className="font-semibold">{cents(p.price)}</span>
                    </div>
                  );
                }}
              />
              <Line type="monotone" dataKey="price" dot={false} strokeWidth={2} stroke={up ? "#10b981" : "#f43f5e"} isAnimationActive={false} />
            </LineChart>
          </ResponsiveContainer>
        ) : (
          <p className="px-4 pt-14 text-[15px] text-muted-foreground">No price history for this range.</p>
        )}
      </div>

      <div className="flex gap-2 px-4 py-3">
        {RANGES.map((r) => (
          <button
            key={r.key}
            onClick={() => setRange(r)}
            className={cn(
              "h-8 px-3.5 rounded-full text-[13px] font-semibold",
              range.key === r.key ? "bg-foreground text-background" : "bg-muted text-muted-foreground",
            )}
          >
            {r.label}
          </button>
        ))}
      </div>

      <div className="grid grid-cols-4 border-y border-border">
        {[
          ["Mid", cents(mid)],
          ["Spread", cents(spread)],
          ["Levels", String(yesBook.bids.length + yesBook.asks.length)],
          ["Holders", String(holders)],
        ].map(([label, value]) => (
          <div key={label} className="px-3 py-2.5 text-center">
            <p className="text-[12px] text-muted-foreground">{label}</p>
            <p className="font-mono text-[15px] font-semibold">{value}</p>
          </div>
        ))}
      </div>

      <button
        onClick={() => setBookOpen((open) => !open)}
        className="w-full flex items-center justify-between px-4 h-12 border-b border-border text-[15px] font-semibold"
        aria-expanded={bookOpen}
      >
        Order book
        <span className="flex items-center gap-2 font-mono text-[13px] font-normal text-muted-foreground">
          {cents(bestBid)} / {cents(bestAsk)}
          <ChevronDown className={cn("h-4 w-4 transition-transform", bookOpen && "rotate-180")} />
        </span>
      </button>
      {bookOpen && (
        <div className="grid grid-cols-2 border-b border-border font-mono text-[13px]">
          <ul className="border-r border-border">
            <li className="px-4 py-1.5 text-[12px] text-muted-foreground font-sans">Bids</li>
            {yesBook.bids.slice(0, 3).map((l) => (
              <li key={`b-${l.price}`} className="flex justify-between px-4 py-1.5">
                <span className="text-emerald-500">{cents(l.price)}</span>
                <span>{Math.round(l.quantity).toLocaleString()}</span>
              </li>
            ))}
          </ul>
          <ul>
            <li className="px-4 py-1.5 text-[12px] text-muted-foreground font-sans">Asks</li>
            {yesBook.asks.slice(0, 3).map((l) => (
              <li key={`a-${l.price}`} className="flex justify-between px-4 py-1.5">
                <span className="text-rose-500">{cents(l.price)}</span>
                <span>{Math.round(l.quantity).toLocaleString()}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
