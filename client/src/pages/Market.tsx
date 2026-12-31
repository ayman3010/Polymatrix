import { useMemo, useState, useEffect, useCallback } from "react";
import {
  AreaChart,
  Area,
  ResponsiveContainer,
  CartesianGrid,
  XAxis,
  YAxis,
  Tooltip,
} from "recharts";
import { useQuery } from "@tanstack/react-query";
import apiClient from "@/lib/apiClient";
import { useSignedIn } from "@/lib/authSession";
import { useLocation, useRoute } from "wouter";
import { Loader2, CheckCircle2 } from "lucide-react";
import Navbar from "@/components/Navbar";
import PhoneMarket from "@/components/PhoneMarket";
import { Skeleton } from "@/components/ui/skeleton";
import { useIsPhone } from "@/lib/native";
import { FedStrip } from "@/components/FedOutlook";
import { isFedText } from "@/lib/fed";
import { Button } from "@/components/ui/button";
import { useToast } from "@/hooks/use-toast";
import {
  ExternalLink,
  TrendingUp,
  TrendingDown,
  Users,
  Activity,
} from "lucide-react";

/* ─── helpers ─────────────────────────────────────────────── */
const fmtQty = (v: number) =>
  v >= 1_000_000
    ? `${(v / 1_000_000).toFixed(1)}M`
    : v >= 1_000
    ? `${(v / 1_000).toFixed(0)}K`
    : v.toFixed(0);

const fmtShares = (amount: string | number) => {
  const value = parseFloat(String(amount) || "0");
  if (!Number.isFinite(value)) return "0";
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)}K`;
  return value.toLocaleString(undefined, { maximumFractionDigits: 1 });
};

/* ─── OrderBook row ────────────────────────────────────────── */
function OBRow({
  price,
  quantity,
  total,
  maxQty,
  side,
}: {
  price: number;
  quantity: number;
  total: number;
  maxQty: number;
  side: "ask" | "bid";
}) {
  const pct = maxQty > 0 ? (quantity / maxQty) * 100 : 0;
  return (
    <div
      className="relative grid grid-cols-3 px-3 font-mono text-[11px]"
      style={{ height: 24 }}
    >
      <div
        className={`absolute right-0 top-0 h-full ${
          side === "ask" ? "bg-red-900/50" : "bg-emerald-900/50"
        }`}
        style={{ width: `${pct}%` }}
      />
      <span
        className={`relative flex items-center font-bold tabular-nums ${
          side === "ask" ? "text-red-400" : "text-emerald-400"
        }`}
      >
        {price.toFixed(2)}
      </span>
      <span className="relative flex items-center justify-end text-foreground/50 tabular-nums">
        {fmtQty(quantity)}
      </span>
      <span className="relative flex items-center justify-end text-foreground/30 tabular-nums">
        {fmtQty(total)}
      </span>
    </div>
  );
}

const COIN_NAMES: Record<string, string> = { btc: "Bitcoin", eth: "Ethereum", sol: "Solana", xrp: "XRP" };

function plainMarketTitle(marketId: string) {
  const parts = marketId.split("-");
  if (parts[1] === "updown") {
    const coin = COIN_NAMES[parts[0]] || parts[0].toUpperCase();
    const frame = parts[2] === "5m" ? "5 minutes" : parts[2] === "15m" ? "15 minutes" : parts[2] || "";
    return `${coin}, up or down, ${frame}`.replace(/, $/, "");
  }
  return parts
    .filter((word) => !/^\d{8,}$/.test(word))
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

/* ─── Main page ────────────────────────────────────────────── */
export default function MarketPage() {
  const [, params] = useRoute("/market/:slug");
  const marketId = params?.slug || "";
  const [, navigate] = useLocation();
  const { toast } = useToast();
  const isPhone = useIsPhone();

  /* chart / order-book side toggle */
  const [chartOutcome, setChartOutcome] = useState<"YES" | "NO">("YES");

  /* order form state */
  const [outcome, setOutcome] = useState<"Yes" | "No">("Yes");
  const [triggerPrice, setTriggerPrice] = useState("1.5");
  const [orderSize, setOrderSize] = useState("100.00");
  const [formError, setFormError] = useState<string | null>(null);
  const [formSuccess, setFormSuccess] = useState(false);
  const [formLoading, setFormLoading] = useState(false);
  const isAuthenticated = useSignedIn();

  const isValidMarketId = marketId?.trim().length > 0;

  /* ── data queries ── */
  const processOrderBook = useCallback(
    (rawBids: any[], rawAsks: any[]) => {
      const norm = (e: any) => {
        const p = parseFloat(e?.px ?? e?.price ?? e?.p ?? 0) * 100;
        const s = parseFloat(e?.sz ?? e?.size ?? e?.quantity ?? 0);
        return { p, s };
      };
      const bids = [...(rawBids || [])]
        .sort((a, b) => norm(b).p - norm(a).p)
        .reduce(
          (acc, b) => {
            const { p, s } = norm(b);
            const running = (acc[acc.length - 1]?.total ?? 0) + s;
            acc.push({ price: p, quantity: s, total: running });
            return acc;
          },
          [] as { price: number; quantity: number; total: number }[]
        );
      const asks = [...(rawAsks || [])]
        .sort((a, b) => norm(a).p - norm(b).p)
        .reduce(
          (acc, a) => {
            const { p, s } = norm(a);
            const running = (acc[acc.length - 1]?.total ?? 0) + s;
            acc.push({ price: p, quantity: s, total: running });
            return acc;
          },
          [] as { price: number; quantity: number; total: number }[]
        );
      return { bids, asks };
    },
    []
  );

  const { data: orderBookData, isLoading: isLoadingOB, error: obError } = useQuery<any>({
    queryKey: ["marketBook", marketId],
    queryFn: () => apiClient.getMarketBook(marketId),
    enabled: isValidMarketId,
  });

  const { data: priceData, isLoading: isLoadingPrice, error: priceError } = useQuery<any>({
    queryKey: ["marketPrice", marketId, "buy"],
    queryFn: () => apiClient.getMarketPrice(marketId, "buy"),
    enabled: isValidMarketId,
  });

  const { data: priceHistoryData, isLoading: isLoadingHistory, error: histError } = useQuery<any>({
    queryKey: ["marketPriceHistory", marketId],
    queryFn: () => apiClient.getMarketPricesHistory(marketId),
    enabled: isValidMarketId,
  });

  const { data: holdersData, isLoading: isLoadingHolders, error: holdersError } = useQuery<any>({
    queryKey: ["marketHolders", marketId],
    queryFn: () => apiClient.getMarketHolders(marketId, { limit: 10 }),
    enabled: isValidMarketId,
  });

  const isLoading = isLoadingOB || isLoadingPrice || isLoadingHistory || isLoadingHolders;
  const hasError = obError || priceError || histError || holdersError;

  /* ── derived values ── */
  const currentYesPrice =
    priceData?.yes_price?.price
      ? (parseFloat(priceData.yes_price.price) * 100).toFixed(1)
      : "N/A";
  const currentNoPrice =
    priceData?.no_price?.price
      ? (parseFloat(priceData.no_price.price) * 100).toFixed(1)
      : "N/A";

  const currentPrice =
    outcome === "Yes"
      ? currentYesPrice !== "N/A"
        ? parseFloat(currentYesPrice)
        : undefined
      : currentNoPrice !== "N/A"
      ? parseFloat(currentNoPrice)
      : undefined;

  const yesDepth = useMemo(
    () =>
      (orderBookData?.yes_order_book?.bids?.length ?? 0) +
      (orderBookData?.yes_order_book?.asks?.length ?? 0) +
      (orderBookData?.no_order_book?.bids?.length ?? 0) +
      (orderBookData?.no_order_book?.asks?.length ?? 0),
    [orderBookData]
  );

  const marketTitle = plainMarketTitle(marketId);

  const yesHistory = useMemo(
    () =>
      (priceHistoryData?.yes_price_history ?? []).map((item: any) => ({
        time: new Date(item.t * 1000).toLocaleDateString(),
        price: parseFloat(item.p) * 100,
      })),
    [priceHistoryData]
  );
  const noHistory = useMemo(
    () =>
      (priceHistoryData?.no_price_history ?? []).map((item: any) => ({
        time: new Date(item.t * 1000).toLocaleDateString(),
        price: parseFloat(item.p) * 100,
      })),
    [priceHistoryData]
  );

  const chartData = chartOutcome === "YES" ? yesHistory : noHistory;
  const chartColor = chartOutcome === "YES" ? "hsl(var(--yes-color))" : "hsl(var(--no-color))";
  const chartGradId = chartOutcome === "YES" ? "gradYes" : "gradNo";

  const activeOB = processOrderBook(
    chartOutcome === "YES"
      ? orderBookData?.yes_order_book?.bids
      : orderBookData?.no_order_book?.bids,
    chartOutcome === "YES"
      ? orderBookData?.yes_order_book?.asks
      : orderBookData?.no_order_book?.asks
  );

  const activeHolders =
    chartOutcome === "YES"
      ? holdersData?.yes_holders ?? []
      : holdersData?.no_holders ?? [];

  const yesPercent = currentYesPrice !== "N/A" ? parseFloat(currentYesPrice) : 0;

  const conditionId = holdersData?.condition_id;
  const yesTokenId = holdersData?.yes_token_id;
  const noTokenId = holdersData?.no_token_id;
  const tokenId = outcome === "Yes" ? yesTokenId : noTokenId;

  /* ── order submission ── */
  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setFormError(null);

    const token = localStorage.getItem("access_token");
    if (!token) {
      setFormError("You must be logged in to create a future order.");
      return;
    }
    if (!tokenId) {
      setFormError("Token ID not available for this market.");
      return;
    }
    const tp = parseFloat(triggerPrice);
    const os = parseFloat(orderSize);
    if (isNaN(tp) || tp <= 0 || tp > 100) {
      setFormError("Trigger price must be between 0 and 100 cents.");
      return;
    }
    if (isNaN(os) || os <= 0) {
      setFormError("Order size must be greater than 0.");
      return;
    }
    if (currentPrice !== undefined && tp <= currentPrice) {
      setFormError(
        `Trigger (${tp}¢) must be above current price (${currentPrice.toFixed(1)}¢).`
      );
      return;
    }
    setFormLoading(true);
    try {
      await apiClient.createFutureOrder({
        token_id: tokenId,
        side: "BUY",
        trigger_price: tp / 100,
        order_size_usdc: os,
        condition_id: conditionId,
        market_slug: marketId,
        market_title: marketTitle,
        outcome,
        trigger_condition: "above",
        order_type: "market",
      });
      setFormSuccess(true);
      toast({ title: "Future order created" });
      setTimeout(() => setFormSuccess(false), 3000);
    } catch (err: any) {
      setFormError(err.message || "Failed to create future order.");
    } finally {
      setFormLoading(false);
    }
  };

  /* ── short market label for summary ── */
  const shortTitle = marketTitle.length > 20 ? marketTitle.slice(0, 20) + "…" : marketTitle;

  /* ── order book maxQty helpers ── */
  const askMaxQty = activeOB.asks.reduce((m, r) => Math.max(m, r.quantity), 0);
  const bidMaxQty = activeOB.bids.reduce((m, r) => Math.max(m, r.quantity), 0);

  /* ─────────────────────────────────────────── render ──── */
  // Phones: a minimal market screen (price, line, facts, folded order book); desktop keeps the full page.
  if (isPhone) {
    return (
      <div className="min-h-screen bg-background text-foreground">
        <Navbar title={marketTitle} />
        {isLoading ? (
          <div className="px-4 pt-4 space-y-3">
            <Skeleton className="h-10 w-40" />
            <Skeleton className="h-44 w-full" />
          </div>
        ) : hasError ? (
          <p className="px-4 pt-8 text-[15px] text-muted-foreground">This market could not be loaded.</p>
        ) : (
          <PhoneMarket
            marketId={marketId}
            yesPrice={currentYesPrice !== "N/A" ? parseFloat(currentYesPrice) : null}
            noPrice={currentNoPrice !== "N/A" ? parseFloat(currentNoPrice) : null}
            yesBook={processOrderBook(orderBookData?.yes_order_book?.bids, orderBookData?.yes_order_book?.asks)}
            holders={(holdersData?.yes_holders?.length ?? 0) + (holdersData?.no_holders?.length ?? 0)}
          />
        )}
      </div>
    );
  }

  return (
    <div className="h-[calc(100vh-3.5rem)] h-[calc(100dvh-3.5rem)] bg-background text-foreground flex flex-col overflow-hidden">
      <Navbar />

      {/* Loading */}
      {marketId && isLoading && (
        <div className="flex flex-col items-center justify-center flex-1 gap-3">
          <Loader2 className="h-6 w-6 animate-spin text-emerald-500" />
          <span className="text-foreground/30 text-xs font-mono tracking-widest">
            Loading market…
          </span>
        </div>
      )}

      {/* Error */}
      {marketId && hasError && (
        <div className="flex items-center justify-center flex-1">
          <div className="border border-red-500/20 bg-red-500/8 rounded p-8 text-center max-w-sm">
            <p className="text-red-400 font-mono text-sm mb-4">Market load error</p>
            <Button
              variant="outline"
              className="border-foreground/10 text-foreground/50"
              onClick={() => window.location.reload()}
            >
              Retry
            </Button>
          </div>
        </div>
      )}

      {marketId && !isLoading && !hasError && (
        <div className="flex flex-col flex-1 overflow-hidden">

          {/* ══ TOP BAR ══════════════════════════════════════════════ */}
          <div className="flex-none h-10 border-b border-foreground/8 bg-card flex items-center px-4 gap-4 font-mono text-xs shrink-0">
            <div className="flex-1 flex items-center gap-2 min-w-0">
              <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 shrink-0" />
              <span
                className="font-bold text-foreground truncate"
                data-testid="text-market-title"
              >
                {marketTitle}
              </span>
            </div>

            <div className="flex items-center gap-3 shrink-0">
              {/* YES */}
              <div className="flex items-center gap-1.5">
                <span className="text-foreground/40">YES</span>
                <span className="text-emerald-400 font-bold tabular-nums" data-testid="text-yes-price">
                  {currentYesPrice}¢
                </span>
                <TrendingDown className="w-3 h-3 text-emerald-400/60" />
                <span className="text-emerald-400/50 text-[10px]">1.2%</span>
              </div>
              <span className="text-foreground/15">|</span>
              {/* NO */}
              <div className="flex items-center gap-1.5">
                <span className="text-foreground/40">NO</span>
                <span className="text-red-400 font-bold tabular-nums" data-testid="text-no-price">
                  {currentNoPrice}¢
                </span>
                <TrendingUp className="w-3 h-3 text-red-400/60" />
                <span className="text-red-400/50 text-[10px]">0.8%</span>
              </div>
              <span className="text-foreground/15">|</span>
              {/* Holders */}
              <div className="flex items-center gap-1 text-foreground/40">
                <Users className="w-3 h-3" />
                <span>{Math.max(holdersData?.yes_holders?.length ?? 0, holdersData?.no_holders?.length ?? 0)}</span>
              </div>
              <span className="text-foreground/15">|</span>
              {/* Depth */}
              <div className="flex items-center gap-1 text-foreground/40">
                <Activity className="w-3 h-3" />
                <span>{yesDepth}</span>
              </div>
              <span className="text-foreground/15">|</span>
              {/* Polymarket */}
              <a
                href={`https://polymarket.com/market/${marketId}`}
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center gap-1 text-foreground/30 hover:text-foreground/70 transition-colors"
              >
                <ExternalLink className="w-3 h-3" />
                <span>Polymarket</span>
              </a>
            </div>
          </div>

          {/* Probability bar */}
          <div className="flex-none h-0.5 bg-red-500/30">
            <div
              className="h-full bg-emerald-500 transition-all"
              style={{ width: `${Math.min(100, Math.max(0, yesPercent))}%` }}
            />
          </div>

          {/* ══ THREE-COLUMN BODY ════════════════════════════════════ */}
          <div className="flex flex-1 overflow-hidden divide-x divide-border">

            {/* ── LEFT: Future Order panel ─────────────────────────── */}
            <div
              className="term-scroll shrink-0 flex flex-col bg-card overflow-y-auto"
              style={{ width: 220 }}
            >
              {/* Panel header */}
              <div className="px-4 py-2.5 border-b border-foreground/8">
                <span className="text-[10px] text-foreground/40 font-mono font-bold tracking-widest uppercase">
                  Future Order
                </span>
              </div>

              <form onSubmit={handleSubmit} className="flex flex-col gap-0 flex-1">

                {/* Outcome */}
                <div className="px-4 pt-4 pb-3">
                  <div className="text-[10px] text-foreground/30 font-mono mb-2">Outcome</div>
                  <div className="grid grid-cols-2 gap-1.5">
                    {(["Yes", "No"] as const).map((o) => (
                      <button
                        key={o}
                        type="button"
                        onClick={() => setOutcome(o)}
                        className={`py-1.5 rounded text-xs font-bold font-mono transition-all ${
                          outcome === o
                            ? o === "Yes"
                              ? "bg-emerald-500 text-white"
                              : "bg-red-500 text-white"
                            : "bg-foreground/6 text-foreground/30 hover:bg-foreground/10"
                        }`}
                      >
                        {o.toUpperCase()}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="w-full h-px bg-foreground/5" />

                {/* Trigger Price */}
                <div className="px-4 pt-3 pb-3">
                  <div className="flex items-center justify-between mb-1.5">
                    <span className="text-[10px] text-foreground/30 font-mono">Trigger Price</span>
                    <span className="text-[10px] text-foreground/20 font-mono">¢ cents</span>
                  </div>
                  <input
                    type="number"
                    min="0"
                    max="100"
                    step="0.1"
                    value={triggerPrice}
                    onChange={(e) => setTriggerPrice(e.target.value)}
                    disabled={formLoading}
                    className="term-input w-full px-3 py-2 text-sm tabular-nums"
                    data-testid="input-trigger-price"
                  />
                  {currentPrice !== undefined && (
                    <div className="text-[10px] text-foreground/20 font-mono mt-1">
                      Current: {currentPrice.toFixed(1)}¢
                    </div>
                  )}
                </div>

                <div className="w-full h-px bg-foreground/5" />

                {/* Order Size */}
                <div className="px-4 pt-3 pb-3">
                  <div className="flex items-center justify-between mb-1.5">
                    <span className="text-[10px] text-foreground/30 font-mono">Order Size</span>
                    <span className="text-[10px] text-foreground/20 font-mono">USDC</span>
                  </div>
                  <input
                    type="number"
                    min="0"
                    step="0.01"
                    value={orderSize}
                    onChange={(e) => setOrderSize(e.target.value)}
                    disabled={formLoading}
                    className="term-input w-full px-3 py-2 text-sm tabular-nums"
                    data-testid="input-order-size"
                  />
                </div>

                <div className="w-full h-px bg-foreground/5" />

                {/* Order Summary */}
                <div className="px-4 pt-3 pb-3">
                  <div className="text-[10px] text-foreground/30 font-mono font-bold tracking-widest uppercase mb-2">
                    Order Summary
                  </div>
                  <div className="bg-foreground/4 border border-foreground/8 rounded p-3 space-y-1.5 font-mono text-[11px]">
                    {[
                      { label: "Market", value: shortTitle, cls: "text-foreground/60" },
                      {
                        label: "Outcome",
                        value: outcome.toUpperCase(),
                        cls: outcome === "Yes" ? "text-emerald-400" : "text-red-400",
                      },
                      {
                        label: "Trigger at",
                        value: triggerPrice ? `${triggerPrice}¢` : "—",
                        cls: "text-foreground/60",
                      },
                      {
                        label: "Size",
                        value: orderSize ? `$${orderSize}` : "—",
                        cls: "text-foreground/60",
                      },
                    ].map(({ label, value, cls }) => (
                      <div key={label} className="flex justify-between gap-2">
                        <span className="text-foreground/30">{label}</span>
                        <span className={`text-right truncate ${cls}`}>{value}</span>
                      </div>
                    ))}
                  </div>
                </div>

                {/* Error / success */}
                {formError && (
                  <div className="mx-4 mb-2 px-3 py-2 bg-red-500/10 border border-red-500/20 rounded text-[10px] text-red-400 font-mono">
                    {formError}
                  </div>
                )}
                {formSuccess && (
                  <div className="mx-4 mb-2 px-3 py-2 bg-emerald-500/10 border border-emerald-500/20 rounded text-[10px] text-emerald-400 font-mono flex items-center gap-1.5">
                    <CheckCircle2 className="w-3 h-3 shrink-0" />
                    Order created!
                  </div>
                )}

                {/* Submit button */}
                <div className="px-4 pb-4">
                  {isAuthenticated ? (
                    <button
                      type="submit"
                      disabled={formLoading || !tokenId}
                      className="w-full py-2 bg-emerald-500 hover:bg-emerald-400 disabled:opacity-50 text-white font-mono font-bold text-xs tracking-widest uppercase rounded transition-colors"
                      data-testid="button-create-order"
                    >
                      {formLoading ? (
                        <span className="flex items-center justify-center gap-1.5">
                          <Loader2 className="w-3 h-3 animate-spin" />
                          Creating…
                        </span>
                      ) : (
                        "Create Order"
                      )}
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() => navigate("/")}
                      className="w-full py-2 bg-foreground/8 text-foreground/40 font-mono font-bold text-xs tracking-widest uppercase rounded hover:bg-foreground/12 transition-colors"
                    >
                      Log In to Order
                    </button>
                  )}
                </div>

                <div className="w-full h-px bg-foreground/5" />

                {/* Market IDs */}
                <div className="px-4 pt-3 pb-4 space-y-2">
                  <div className="text-[10px] text-foreground/20 font-mono font-bold tracking-widest uppercase mb-2">
                    Market IDs
                  </div>
                  {[
                    { label: "Condition", value: conditionId, cls: "text-foreground/40" },
                    { label: "YES", value: yesTokenId, cls: "text-emerald-400/70" },
                    { label: "NO", value: noTokenId, cls: "text-red-400/70" },
                  ].map(({ label, value, cls }) =>
                    value ? (
                      <div key={label} className="flex flex-col gap-0.5">
                        <span className="text-[9px] text-foreground/20 font-mono">{label}</span>
                        <code className={`text-[10px] font-mono ${cls} break-all leading-tight`}>
                          {value.slice(0, 6)}…{value.slice(-4)}
                        </code>
                      </div>
                    ) : null
                  )}
                </div>
              </form>
            </div>

            {/* ── CENTER: Price chart ───────────────────────────────── */}
            <div className="flex-1 flex flex-col overflow-hidden min-w-0">

              {/* Chart toolbar */}
              <div className="flex-none px-4 py-2 border-b border-foreground/8 bg-card flex items-center justify-between">
                <div className="flex items-center gap-3">
                  <span className="text-[10px] text-foreground/40 font-mono font-bold tracking-widest uppercase">
                    Price History
                  </span>
                  <div className="flex rounded overflow-hidden border border-foreground/10">
                    {(["YES", "NO"] as const).map((o) => (
                      <button
                        key={o}
                        onClick={() => setChartOutcome(o)}
                        className={`px-2.5 py-0.5 text-[10px] font-bold font-mono transition-all ${
                          chartOutcome === o
                            ? o === "YES"
                              ? "bg-emerald-500 text-white"
                              : "bg-red-500 text-white"
                            : "bg-transparent text-foreground/30 hover:text-foreground/60"
                        }`}
                      >
                        {o}
                      </button>
                    ))}
                  </div>
                </div>
                <span className="text-[10px] text-foreground/20 font-mono">Last 2 hours</span>
              </div>

              {/* Chart */}
              <div className="flex-1 min-h-0 p-3">
                {chartData.length > 0 ? (
                  <ResponsiveContainer width="100%" height="100%">
                    <AreaChart
                      data={chartData}
                      margin={{ top: 8, right: 8, left: -12, bottom: 0 }}
                    >
                      <defs>
                        <linearGradient id={chartGradId} x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%" stopColor={chartColor} stopOpacity={0.25} />
                          <stop offset="95%" stopColor={chartColor} stopOpacity={0} />
                        </linearGradient>
                      </defs>
                      <CartesianGrid strokeDasharray="2 4" stroke="hsl(var(--border) / 0.3)" />
                      <XAxis
                        dataKey="time"
                        tick={{ fontSize: 9, fill: "hsl(var(--muted-foreground))", fontFamily: "monospace" }}
                        tickLine={false}
                        axisLine={false}
                        interval="preserveStartEnd"
                      />
                      <YAxis
                        tick={{ fontSize: 9, fill: "hsl(var(--muted-foreground))", fontFamily: "monospace" }}
                        tickLine={false}
                        axisLine={false}
                        tickFormatter={(v) => `${v.toFixed(0)}¢`}
                        width={32}
                      />
                      <Tooltip
                        contentStyle={{
                          background: "hsl(var(--popover))",
                          border: "1px solid hsl(var(--border))",
                          borderRadius: 4,
                          fontSize: 11,
                          color: "hsl(var(--popover-foreground))",
                          fontFamily: "monospace",
                          padding: "4px 10px",
                        }}
                        formatter={(v: any) => [`${parseFloat(v).toFixed(2)}¢`, chartOutcome]}
                        labelStyle={{ color: "hsl(var(--muted-foreground))" }}
                      />
                      <Area
                        type="monotone"
                        dataKey="price"
                        stroke={chartColor}
                        strokeWidth={1.5}
                        fill={`url(#${chartGradId})`}
                        dot={false}
                        activeDot={{ r: 3, fill: chartColor }}
                      />
                    </AreaChart>
                  </ResponsiveContainer>
                ) : (
                  <div className="flex items-center justify-center h-full text-foreground/20 text-xs font-mono">
                    No price history available
                  </div>
                )}
              </div>
              {isFedText(marketId) && <FedStrip />}
            </div>

            {/* ── RIGHT: Order Book + Top Holders ──────────────────── */}
            <div
              className="shrink-0 flex flex-col bg-card overflow-hidden"
              style={{ width: 220 }}
            >

              {/* ─ ORDER BOOK header ─ */}
              <div className="flex-none px-3 py-2.5 border-b border-foreground/8">
                <span className="text-[10px] text-foreground font-mono font-bold tracking-widest uppercase">
                  Order Book
                </span>
              </div>

              {/* Column headers */}
              <div className="flex-none grid grid-cols-3 px-3 py-1 text-[10px] text-foreground/30 font-mono border-b border-foreground/5">
                <span>Price</span>
                <span className="text-right">Qty</span>
                <span className="text-right">Total</span>
              </div>

              {/* Asks: highest first, max 6 visible, scrollable */}
              <div
                className="term-scroll overflow-y-auto"
                style={{ maxHeight: "calc(6 * 24px)" }}
              >
                {[...activeOB.asks].reverse().map((row, i) => (
                  <OBRow
                    key={i}
                    {...row}
                    maxQty={askMaxQty}
                    side="ask"
                  />
                ))}
              </div>

              {/* Spread */}
              {activeOB.bids.length > 0 && activeOB.asks.length > 0 && (
                <div className="flex-none grid grid-cols-3 px-3 py-1.5 bg-foreground/4 border-y border-foreground/8 font-mono text-[10px] text-foreground/30">
                  <span>Spread</span>
                  <span className="text-right text-foreground/40">
                    {Math.abs(activeOB.asks[0].price - activeOB.bids[0].price).toFixed(2)}¢
                  </span>
                  <span className="text-right text-foreground/25">
                    {activeOB.asks[0].price > 0
                      ? (
                          (Math.abs(activeOB.asks[0].price - activeOB.bids[0].price) /
                            activeOB.asks[0].price) *
                          100
                        ).toFixed(2)
                      : "0.00"}
                    %
                  </span>
                </div>
              )}

              {/* Bids: highest first, max 6 visible, scrollable */}
              <div
                className="term-scroll overflow-y-auto"
                style={{ maxHeight: "calc(6 * 24px)" }}
              >
                {activeOB.bids.map((row, i) => (
                  <OBRow
                    key={i}
                    {...row}
                    maxQty={bidMaxQty}
                    side="bid"
                  />
                ))}
              </div>

              {activeOB.bids.length === 0 && activeOB.asks.length === 0 && (
                <div className="px-3 py-6 text-center text-foreground/20 text-[10px] font-mono">
                  No order book data
                </div>
              )}

              {/* ─ TOP HOLDERS ─ */}
              <div className="flex-none border-t border-foreground/8 mt-auto">
                <div className="px-3 py-2 border-b border-foreground/5">
                  <span className="text-[10px] text-foreground font-mono font-bold tracking-widest uppercase">
                    Top Holders
                  </span>
                </div>

                {activeHolders.length > 0 ? (
                  <div className="term-scroll overflow-y-auto" style={{ maxHeight: "calc(4 * 32px)" }}>
                    {activeHolders.slice(0, 10).map((holder: any, idx: number) => {
                      const addr =
                        holder.pseudonym ||
                        holder.name ||
                        (holder.proxyWallet
                          ? `${holder.proxyWallet.slice(0, 6)}…${holder.proxyWallet.slice(-4)}`
                          : "Unknown");
                      const shares = fmtShares(holder.amount);
                      const side = chartOutcome;
                      return (
                        <div
                          key={holder.proxyWallet || idx}
                          className="grid px-3 font-mono text-[10px] cursor-pointer hover:bg-foreground/3 transition-colors"
                          style={{
                            height: 32,
                            gridTemplateColumns: "1fr auto auto",
                            alignItems: "center",
                          }}
                          onClick={() =>
                            holder.proxyWallet && navigate(`/trader/${holder.proxyWallet}`)
                          }
                        >
                          <span className="text-foreground/40 truncate">{addr}</span>
                          <span className="text-foreground/50 tabular-nums ml-2">{shares}</span>
                          <span
                            className={`ml-2 font-bold ${
                              side === "YES" ? "text-emerald-400" : "text-red-400"
                            }`}
                          >
                            {side}
                          </span>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <div className="px-3 py-4 text-center text-foreground/20 text-[10px] font-mono">
                    No holders data
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
