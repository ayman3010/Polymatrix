import { useEffect, useState } from "react";
import { Link } from "wouter";
import { useQuery } from "@tanstack/react-query";
import { ArrowRight } from "lucide-react";
import Navbar from "@/components/Navbar";
import CoinIcon, { type CoinSymbol } from "@/components/CoinIcon";
import DataSource from "@/components/DataSource";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useIsPhone } from "@/lib/native";
import apiClient from "@/lib/apiClient";
import { NumberTicker } from "@/components/beui/number-ticker";
import { describeError } from "@/lib/errors";
import { CryptoHistory } from "@/components/CryptoHistory";

// Crypto Up/Down markets use ticker slugs: '<coin>-updown-<frame>-<window start, unix seconds>'.
const FRAMES = { "5m": 300, "15m": 900 } as const;
type Frame = keyof typeof FRAMES;
const COINS: { coin: CoinSymbol; slug: string; binance: string }[] = [
  { coin: "BTC", slug: "btc", binance: "BTCUSDT" },
  { coin: "ETH", slug: "eth", binance: "ETHUSDT" },
  { coin: "SOL", slug: "sol", binance: "SOLUSDT" },
  { coin: "XRP", slug: "xrp", binance: "XRPUSDT" },
];
// Public market-data mirror of the Binance spot API (no account, no geo block).
const BINANCE_API = "https://data-api.binance.vision/api/v3";

type Level = { price: string; size: string };
type Book = { bids?: Level[]; asks?: Level[] };
type Quote = { bid: number | null; ask: number | null; bidSize: number; askSize: number };

function topOfBook(book: Book | undefined): Quote {
  const bids = (book?.bids ?? []).map((l) => ({ p: Number(l.price), s: Number(l.size) }));
  const asks = (book?.asks ?? []).map((l) => ({ p: Number(l.price), s: Number(l.size) }));
  const bestBid = bids.reduce<{ p: number; s: number } | null>((b, l) => (!b || l.p > b.p ? l : b), null);
  const bestAsk = asks.reduce<{ p: number; s: number } | null>((b, l) => (!b || l.p < b.p ? l : b), null);
  return { bid: bestBid?.p ?? null, ask: bestAsk?.p ?? null, bidSize: bestBid?.s ?? 0, askSize: bestAsk?.s ?? 0 };
}

const cents = (p: number | null) => (p == null ? "–" : `${(p * 100).toFixed(1)}¢`);
const shares = (s: number) => (s >= 1000 ? `${(s / 1000).toFixed(1)}k` : s.toFixed(0));

function useNow(intervalMs: number) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [intervalMs]);
  return now;
}

async function binanceJson(path: string) {
  const res = await fetch(`${BINANCE_API}${path}`);
  if (!res.ok) throw new Error(`${res.status}: Binance`);
  return res.json();
}

function MarketCard({ coin, slug, binance, frame, windowStart, now }: {
  coin: CoinSymbol; slug: string; binance: string; frame: Frame; windowStart: number; now: number;
}) {
  const seconds = FRAMES[frame];
  const marketSlug = `${slug}-updown-${frame}-${windowStart}`;
  const left = Math.max(0, windowStart + seconds - Math.floor(now / 1000));

  const book = useQuery({
    queryKey: ["updownBook", marketSlug],
    queryFn: () => apiClient.getMarketBook(marketSlug),
    refetchInterval: 5_000,
    retry: false,
  });
  // Window-start reference: the open of the Binance 1-minute candle at the window start.
  // Polymarket settles on Chainlink, so this is a close reference, not the official start price.
  const start = useQuery({
    queryKey: ["binanceOpen", binance, windowStart],
    queryFn: async () => {
      const rows = await binanceJson(`/klines?symbol=${binance}&interval=1m&startTime=${windowStart * 1000}&limit=1`);
      return rows?.[0] ? Number(rows[0][1]) : null;
    },
    staleTime: Infinity,
    retry: 1,
  });
  const spot = useQuery({
    queryKey: ["binanceSpot", binance],
    queryFn: async () => Number((await binanceJson(`/ticker/price?symbol=${binance}`)).price),
    refetchInterval: 2_000,
    retry: 1,
  });

  const up = topOfBook(book.data?.yes_order_book);
  const down = topOfBook(book.data?.no_order_book);
  const move = spot.data && start.data ? ((spot.data - start.data) / start.data) * 100 : null;
  const decimals = (spot.data ?? 0) < 10 ? 4 : 2;

  return (
    <div className="rounded-xl border border-border bg-card p-3 sm:p-4 flex flex-col gap-3 max-sm:rounded-none max-sm:border-0 max-sm:border-b max-sm:bg-transparent max-sm:px-4 max-sm:py-4" data-testid={`card-market-${slug}`}>
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <CoinIcon coin={coin} />
          <span className="font-semibold">{coin} {frame}</span>
        </div>
        <span className={`font-mono text-sm tabular-nums ${left < 30 ? "text-amber-500" : "text-muted-foreground"}`}>
          {Math.floor(left / 60)}:{String(left % 60).padStart(2, "0")} left
        </span>
      </div>

      <div className="grid grid-cols-2 gap-2 text-sm">
        <div>
          <p className="text-[11px] uppercase tracking-wider text-muted-foreground">Price now</p>
          <p className="font-mono tabular-nums">{spot.data ? <NumberTicker value={spot.data} decimals={decimals} startOnView={false} duration={0.5} /> : "–"}</p>
        </div>
        <div>
          <p className="text-[11px] uppercase tracking-wider text-muted-foreground">From start</p>
          <p className={`font-mono tabular-nums ${move == null ? "" : move >= 0 ? "text-green-500" : "text-red-500"}`}>
            {move == null ? "–" : `${move >= 0 ? "+" : ""}${move.toFixed(3)}%`}
          </p>
        </div>
      </div>

      {book.isLoading ? (
        <Skeleton className="h-16 w-full" />
      ) : book.error ? (
        <p className="text-xs text-muted-foreground py-4">{describeError(book.error, "the order book for this window")}</p>
      ) : (
        <table className="w-full text-sm">
          <thead>
            <tr className="text-[11px] uppercase tracking-wider text-muted-foreground">
              <th className="text-left font-medium pb-1">Side</th>
              <th className="text-right font-medium pb-1">Buy</th>
              <th className="text-right font-medium pb-1">Sell</th>
              <th className="text-right font-medium pb-1">Gap</th>
            </tr>
          </thead>
          <tbody className="font-mono tabular-nums">
            {([["Goes up", up, "text-green-500"], ["Goes down", down, "text-red-500"]] as const).map(([label, q, color]) => (
              <tr key={label}>
                <td className={`font-sans ${color}`}>{label}</td>
                <td className="text-right" title={`${shares(q.bidSize)} shares at the best bid`}>{cents(q.bid)}</td>
                <td className="text-right" title={`${shares(q.askSize)} shares at the best ask`}>{cents(q.ask)}</td>
                <td className="text-right text-muted-foreground">
                  {q.bid != null && q.ask != null ? `${((q.ask - q.bid) * 100).toFixed(1)}¢` : "–"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <Link href={`/market/${marketSlug}`} className=" inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground">
        Open the market <ArrowRight className="h-3 w-3" />
      </Link>
    </div>
  );
}

// The crypto Up/Down cards with the 5 min / 15 min switch (two sections on phones). The Crypto page and the app Home tab both use it.
export function CryptoMarketsView() {
  const [frame, setFrame] = useState<Frame>("5m");
  const now = useNow(1_000);
  const isPhone = useIsPhone();
  const startOf = (f: Frame) => Math.floor(now / 1000 / FRAMES[f]) * FRAMES[f];
  const windowStart = startOf(frame);

  // Phones: no tabs inside the Home tab. The 5 min and 15 min markets are two sections of one list.
  if (isPhone) {
    return (
      <>
        {(Object.keys(FRAMES) as Frame[]).map((f) => (
          <section key={f}>
            <h2 className="pt-2 pb-1 text-[17px] font-bold">{f === "5m" ? "5 min" : "15 min"}</h2>
            <div className="feed grid grid-cols-1 gap-0">
              {COINS.map((c) => (
                <MarketCard key={`${c.slug}-${f}-${startOf(f)}`} {...c} frame={f} windowStart={startOf(f)} now={now} />
              ))}
            </div>
          </section>
        ))}
        <CryptoHistory />
      </>
    );
  }

  return (
    <>
      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
        <h1 className="sr-only">Crypto</h1>
        <Tabs value={frame} onValueChange={(v) => setFrame(v as Frame)}>
          <TabsList>
            <TabsTrigger value="5m" data-testid="tab-frame-5m">5 min</TabsTrigger>
            <TabsTrigger value="15m" data-testid="tab-frame-15m">15 min</TabsTrigger>
          </TabsList>
        </Tabs>
      </div>

      <div className="feed grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-0 sm:gap-4">
        {COINS.map((c) => (
          <MarketCard key={`${c.slug}-${frame}-${windowStart}`} {...c} frame={frame} windowStart={windowStart} now={now} />
        ))}
      </div>

      <CryptoHistory />

      <div className="space-y-1 max-sm:hidden">
        <DataSource source="Polymarket CLOB order books (every 5 s), Binance spot price (every 2 s)" />
        <p className="text-[11px] text-muted-foreground">
          "From start" uses the Binance price at the window start. Polymarket settles these markets on the Chainlink
          price, so the official result can differ when the move is small.
        </p>
      </div>
    </>
  );
}

export default function Markets() {
  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      <div className="max-w-7xl mx-auto px-3 pt-0 pb-3 sm:px-6 sm:pt-3 sm:pb-4 space-y-3 sm:space-y-4">
        <CryptoMarketsView />
      </div>
    </div>
  );
}
