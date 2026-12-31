import { downsamplePlot, extendUsdThrough } from "@/lib/chartSampling";
import {
  forwardRef,
  memo,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
  type PointerEvent,
} from "react";
import { useQuery } from "@tanstack/react-query";
import {
  CartesianGrid,
  ComposedChart,
  Line,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  XAxis,
  YAxis,
} from "recharts";
import { X } from "lucide-react";

import ReplayMarketSearch, {
  parseReplaySlugs,
  toggleReplaySlug,
} from "@/components/ReplayMarketSearch";
import { cn } from "@/lib/classNames";
import { useIsPhone } from "@/lib/native";
import { shortMarketLabel } from "@/lib/marketLabel";
import OrderBook from "@/components/OrderBook";
import { Skeleton } from "@/components/ui/skeleton";

type Outcome = "up" | "down";

type ReplayQuote = {
  t: number;
  bestBid: number | null;
  bestAsk: number | null;
  mid: number | null;
  spread: number | null;
};

export type ReplayTrade = ReplayQuote & {
  id?: string;
  mismatch?: boolean;
  t: number;
  side: string;
  price: number;
  size: number;
  usdcSize: number;
  outcome: Outcome | string;
  transactionHash?: string;
  quoteDeltaMs?: number | null;
  alignedDeltaMs?: number | null;
  reportedT?: number | null;
  liquidity?: "taker" | "maker" | string | null;
  fillTimeSource?: "paper_fill" | "live_match_observed" | "booking" | null;
  fill?: number | null;
  vsMid?: string | null;
};

type ReplayTwap = {
  t: number;
  price: number | null;
};

export type ReplayResponse = {
  market: {
    slug: string;
    title: string;
    startMs: number;
    endMs: number;
    chartStartMs?: number;
    chartEndMs?: number;
    openPrice?: number | null;
    closePrice?: number | null;
  };
  quotes: ReplayQuote[];
  twap?: ReplayTwap[];
  spot?: ReplayTwap[];
  binance?: ReplayTwap[];
  coinbase?: ReplayTwap[];
  trades: ReplayTrade[];
  pnl: { up: number; down: number; total: number };
  source: string;
  preserveGaps?: boolean;
  unfilledAttempts?: {t: number; price: number; outcome: string}[];
};

type BookLevel = { price: number; size: number };
export type BookResponse = {
  t: number;
  deltaMs: number;
  bids: BookLevel[];
  asks: BookLevel[];
  outcome: string;
};

function asNumber(value: unknown) {
  const number = typeof value === "number" ? value : Number(value);
  return Number.isFinite(number) ? number : null;
}

function formatUsd(value: unknown) {
  const number = asNumber(value) ?? 0;
  const sign = number > 0 ? "+" : number < 0 ? "−" : "";
  return `${sign}$${Math.abs(number).toFixed(2)}`;
}

function formatMoney(value: unknown) {
  const number = asNumber(value) ?? 0;
  return `$${Math.abs(number).toFixed(2)}`;
}

function formatAssetUsd(value: unknown) {
  const number = asNumber(value);
  if (number == null) return null;
  return `$${number.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function formatShares(value: unknown) {
  const number = asNumber(value);
  if (number == null) return "—";
  if (Math.abs(number) >= 100) return number.toFixed(0);
  if (Math.abs(number) >= 10) return number.toFixed(1);
  return number.toFixed(2);
}

function tradeUsd(trade: { size?: number; price?: number; usdcSize?: number }) {
  const usdc = asNumber(trade.usdcSize);
  if (usdc != null && usdc > 0) return usdc;
  return (asNumber(trade.size) ?? 0) * (asNumber(trade.price) ?? 0);
}

function liquidityLabel(value: unknown) {
  const text = String(value || "").toLowerCase();
  if (text === "maker") return "Maker";
  if (text === "taker") return "Taker";
  return null;
}

function fillTimeLabel(source: ReplayTrade["fillTimeSource"]) {
  if (source === "paper_fill") return "First simulated fill";
  if (source === "live_match_observed") return "First observed match";
  if (source === "booking") return "Booked";
  return null;
}

function fillDot(
  color: string,
  selected: ReplayTrade | null | undefined,
  hovered: ReplayTrade | null | undefined,
  showLabel: boolean,
  yDomain: [number, number],
  plotHeight: number,
) {
  return function FillDot(props: unknown) {
    const { cx, cy, payload } = props as { cx?: number; cy?: number; payload?: ReplayTrade };
    if (cx == null || cy == null || !payload || asNumber(payload.size) == null) return <g />;
    const usd = tradeUsd(payload);
    const radius = Math.max(4, Math.min(16, 3.5 + Math.sqrt(Math.max(usd, 0)) * 1.15));
    const isSelected = sameFill(selected, payload);
    const isHovered = sameFill(hovered, payload);
    const markerColor = isHovered ? "#1e3a8a" : color;
    const stroke = isHovered ? "#93c5fd" : isSelected ? "white" : "hsl(222 47% 11%)";
    const isMaker = String(payload.liquidity || "").toLowerCase() === "maker";
    const role = liquidityLabel(payload.liquidity);
    const fill = asNumber(payload.fill);
    const mid = asNumber(payload.mid);
    const span = yDomain[1] - yDomain[0];
    const cyMid =
      fill != null && mid != null && span > 0 ? cy + ((fill - mid) / span) * plotHeight : null;
    const showStem = cyMid != null && Math.abs(cyMid - cy) >= 3;
    const markerRadius = isHovered ? radius + 1.5 : radius;
    return (
      <g>
        {showStem && (
          <line
            x1={cx}
            x2={cx}
            y1={cy}
            y2={cyMid}
            stroke={markerColor}
            strokeOpacity={isHovered ? 0.9 : 0.45}
            strokeWidth={isHovered ? 2 : 1}
          />
        )}
        {isMaker ? (
          <polygon
            points={`${cx},${cy - markerRadius} ${cx + markerRadius},${cy} ${cx},${cy + markerRadius} ${cx - markerRadius},${cy}`}
            fill={markerColor}
            fillOpacity={0.95}
            stroke={stroke}
            strokeWidth={isHovered || isSelected ? 2 : 1}
          />
        ) : (
          <circle
            cx={cx}
            cy={cy}
            r={markerRadius}
            fill={markerColor}
            fillOpacity={0.95}
            stroke={stroke}
            strokeWidth={isHovered || isSelected ? 2 : 1}
          />
        )}
        {showLabel && (
          <text
            x={cx}
            y={cy - radius - 5}
            textAnchor="middle"
            fontSize={10}
            fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
            fill="hsl(var(--muted-foreground))"
          >
            {formatShares(payload.size)} sh · {formatMoney(usd)}{role ? ` · ${role}` : ""}
          </text>
        )}
      </g>
    );
  };
}

function formatClock(ts: number) {
  return new Date(ts).toLocaleTimeString("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function formatClockMs(ts: number) {
  return new Date(ts).toLocaleTimeString("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    fractionalSecondDigits: 3,
    hour12: false,
  });
}

function axisTicks(start: number, end: number, count = 5) {
  if (!(end > start) || count < 2) return [start];
  const step = (end - start) / (count - 1);
  return Array.from({ length: count }, (_, i) => start + i * step);
}

const MIN_ZOOM_MS = 2_000;

function clampZoom(start: number, end: number, fullStart: number, fullEnd: number) {
  const fullSpan = fullEnd - fullStart;
  let s = Math.min(start, end);
  let e = Math.max(start, end);
  s = Math.max(fullStart, s);
  e = Math.min(fullEnd, e);
  if (e - s < MIN_ZOOM_MS) {
    const mid = (s + e) / 2;
    s = mid - MIN_ZOOM_MS / 2;
    e = mid + MIN_ZOOM_MS / 2;
  }
  if (s < fullStart) {
    e += fullStart - s;
    s = fullStart;
  }
  if (e > fullEnd) {
    s -= e - fullEnd;
    e = fullEnd;
  }
  s = Math.max(fullStart, Math.min(s, fullEnd - MIN_ZOOM_MS));
  e = Math.min(fullEnd, Math.max(e, s + MIN_ZOOM_MS));
  if (fullSpan > 0 && e - s > fullSpan * 0.97) return null;
  return { startMs: s, endMs: e };
}

const PLOT_PAD = 12;
const PLOT_Y_AXIS = 40;
const PLOT_RIGHT_PLAIN = 16;
const PLOT_RIGHT_USD = 58;

function plotArea(container: HTMLElement, showUsd = false) {
  const box = container.getBoundingClientRect();
  const grid = container.querySelector<SVGGraphicsElement>(".recharts-cartesian-grid-bg")
    || container.querySelector<SVGGraphicsElement>(".recharts-cartesian-grid");
  if (grid) {
    const plot = grid.getBoundingClientRect();
    if (plot.width > 1) {
      return { left: plot.left, width: plot.width, offsetLeft: plot.left - box.left };
    }
  }
  const left = PLOT_PAD + PLOT_Y_AXIS;
  const right = PLOT_PAD + (showUsd ? PLOT_RIGHT_USD : PLOT_RIGHT_PLAIN);
  return { left: box.left + left, width: Math.max(1, box.width - left - right), offsetLeft: left };
}

function clientXToTime(clientX: number, container: HTMLElement, start: number, end: number, showUsd = false) {
  const plot = plotArea(container, showUsd);
  const frac = Math.min(1, Math.max(0, (clientX - plot.left) / plot.width));
  return start + frac * (end - start);
}

function timeToOffsetX(t: number, container: HTMLElement, start: number, end: number, showUsd = false) {
  const plot = plotArea(container, showUsd);
  const span = Math.max(1, end - start);
  return plot.offsetLeft + ((t - start) / span) * plot.width;
}

function priceNear(points: Array<{ t: number; price: number | null }>, target?: number | null, tolerance = 1000) {
  if (target == null || !points.length) return null;
  let best: number | null = null;
  let bestDelta = tolerance + 1;
  for (const point of points) {
    if (point.price == null || !Number.isFinite(point.price)) continue;
    const delta = Math.abs(point.t - target);
    if (delta < bestDelta) {
      bestDelta = delta;
      best = point.price;
    }
  }
  return bestDelta <= tolerance ? best : null;
}

function priceBaseline(points: ReplayTwap[], startMs: number) {
  let before: number | null = null;
  let firstAfter: number | null = null;
  let beforeTime = -Infinity;
  let afterTime = Infinity;
  for (const point of points) {
    if (point.price == null || !Number.isFinite(point.price) || point.price <= 0) continue;
    if (point.t <= startMs && point.t >= beforeTime) {
      before = point.price;
      beforeTime = point.t;
    } else if (point.t > startMs && point.t < afterTime) {
      firstAfter = point.price;
      afterTime = point.t;
    }
  }
  return before ?? firstAfter;
}

function relativePrice(price: number | null, baseline: number | null) {
  return price != null && Number.isFinite(price) && price > 0 && baseline != null
    ? ((price / baseline) - 1) * 100
    : null;
}

function relativePoints(points: ReplayTwap[], baseline: number | null): ReplayTwap[] {
  return points.map((point) => ({ ...point, price: relativePrice(point.price, baseline) }));
}

function nearestByTime<T extends { t: number }>(rows: T[], target: number): T | null {
  if (!rows.length) return null;
  let lo = 0;
  let hi = rows.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (rows[mid].t < target) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(rows[lo - 1].t - target) <= Math.abs(rows[lo].t - target)) return rows[lo - 1];
  return rows[lo];
}

const POST_MARKET_MS = 60_000;
const DEFAULT_Y_DOMAIN: [number, number] = [0, 100];
const AXIS_TICK = { fontSize: 10, fill: "hsl(var(--muted-foreground))", fontFamily: "monospace" } as const;
const TWAP_TICK = { fontSize: 10, fill: "#0284c7", fontFamily: "monospace" } as const;
const SPOT_TICK = { fontSize: 10, fill: "#7c3aed", fontFamily: "monospace" } as const;
const BINANCE_TICK = { fontSize: 10, fill: "#d97706", fontFamily: "monospace" } as const;
const COINBASE_COLOR = "hsl(var(--coinbase))";
const COINBASE_TICK = { fontSize: 10, fill: COINBASE_COLOR, fontFamily: "monospace" } as const;
const USD_TICK = { fontSize: 10, fill: "hsl(var(--muted-foreground))", fontFamily: "monospace" } as const;
const EMPTY_TWAP: ReplayTwap[] = [];
const PLOT_LINE_POINTS = 1600;
const PLOT_LINE_POINTS_COMPACT = 640;
const PLOT_TWAP_POINTS = 800;
const PLOT_TWAP_POINTS_COMPACT = 320;

function sliceForWindow<T extends { t: number }>(rows: T[], start: number, end: number): T[] {
  if (!rows.length) return rows;
  let lo = 0;
  let hi = rows.length - 1;
  while (lo < rows.length && rows[lo].t < start) lo += 1;
  while (hi >= 0 && rows[hi].t > end) hi -= 1;
  const from = Math.max(0, lo - 1);
  const to = Math.min(rows.length - 1, Math.max(hi + 1, from));
  return rows.slice(from, to + 1);
}

function toCents(value: number | null | undefined) {
  if (value == null || Number.isNaN(value)) return null;
  return value * 100;
}

function withTotals(levels: BookLevel[]) {
  let running = 0;
  return levels.map((level) => {
    running += level.size;
    return { price: level.price * 100, quantity: level.size, total: running };
  });
}

function displayQuote(quote: ReplayQuote, outcome: Outcome) {
  if (outcome === "up") {
    return {
      mid: toCents(quote.mid),
      bestBid: toCents(quote.bestBid),
      bestAsk: toCents(quote.bestAsk),
      spread: toCents(quote.spread),
    };
  }
  const bid = quote.bestAsk == null ? null : 1 - quote.bestAsk;
  const ask = quote.bestBid == null ? null : 1 - quote.bestBid;
  const mid = quote.mid == null ? null : 1 - quote.mid;
  return {
    mid: toCents(mid),
    bestBid: toCents(bid),
    bestAsk: toCents(ask),
    spread: toCents(quote.spread),
  };
}

function tradeOutcome(trade: { outcome?: unknown }): Outcome {
  return String(trade.outcome || "").toLowerCase() === "down" ? "down" : "up";
}

function displayFillCents(trade: { price?: unknown; outcome?: unknown }, view: Outcome) {
  const price = asNumber(trade.price);
  if (price == null) return null;
  return tradeOutcome(trade) === view ? toCents(price) : toCents(1 - price);
}

function vsMidLabel(fill: number | null, mid: number | null) {
  if (fill == null || mid == null) return null;
  const gap = fill - mid;
  if (Math.abs(gap) < 0.5) return "at mid";
  return `${Math.abs(gap).toFixed(1)}¢ ${gap < 0 ? "below" : "above"} mid`;
}

function sameFill(left: ReplayTrade | null | undefined, right: ReplayTrade) {
  if (!left) return false;
  if (left.transactionHash && right.transactionHash) return left.transactionHash === right.transactionHash;
  return left.t === right.t && left.outcome === right.outcome && left.size === right.size;
}

type HoverQuote = {
  t: number;
  mid: number | null;
  bestBid: number | null;
  bestAsk: number | null;
  spread: number | null;
};

type HoverLayerPayload = {
  t: number;
  x: number;
  y: number;
  quote: HoverQuote;
  trade: ReplayTrade | null;
  twapPrice: number | null;
  spotPrice: number | null;
  binancePrice: number | null;
  coinbasePrice: number | null;
};

type HoverLayerHandle = {
  show: (payload: HoverLayerPayload) => void;
  hide: () => void;
};

// docked (phones): a small price label rides above the finger as it slides along the chart.
const ReplayHoverLayer = memo(forwardRef<HoverLayerHandle, { view: Outcome; hidden: boolean; docked?: boolean }>(
  function ReplayHoverLayer({ view, hidden, docked = false }, ref) {
    const [payload, setPayload] = useState<HoverLayerPayload | null>(null);

    useImperativeHandle(ref, () => ({
      show(next) {
        setPayload((prev) => {
          if (
            prev
            && prev.t === next.t
            && Math.abs(prev.x - next.x) < 0.5
            && Math.abs(prev.y - next.y) < 1
            && prev.twapPrice === next.twapPrice
            && prev.spotPrice === next.spotPrice
            && prev.binancePrice === next.binancePrice
            && prev.coinbasePrice === next.coinbasePrice
            && ((prev.trade && next.trade && sameFill(prev.trade, next.trade)) || (!prev.trade && !next.trade))
          ) {
            return prev;
          }
          return next;
        });
      },
      hide() {
        setPayload(null);
      },
    }), []);

    if (hidden || !payload) return null;
    if (docked) {
      const q = payload.quote;
      const t = payload.trade;
      const edge = payload.x < 80 ? "translateX(-8px)" : payload.x > window.innerWidth - 80 ? "translateX(-100%) translateX(8px)" : "translateX(-50%)";
      return (
        <>
          <div
            className="pointer-events-none absolute top-3 bottom-3 z-[6]"
            style={{ left: payload.x, borderLeft: "1px solid hsl(var(--foreground))", opacity: 0.5 }}
          />
          <div
            className="pointer-events-none absolute top-1 z-10 whitespace-nowrap rounded-full border border-border bg-popover px-2.5 py-0.5 font-mono text-[12px] shadow-sm"
            style={{ left: payload.x, transform: edge }}
          >
            <span className="text-muted-foreground">{formatClockMs(q.t || 0)}</span>{" "}
            <span className="font-semibold">{q.mid != null ? `${q.mid.toFixed(1)}¢` : "—"}</span>
            {t && (
              <span className={tradeOutcome(t) === "down" ? "text-rose-500" : "text-emerald-500"}>
                {" "}· {tradeOutcome(t) === "down" ? "Down" : "Up"} {String(t.side || "").toUpperCase()} @ {(Number(t.price) * 100).toFixed(1)}¢
              </span>
            )}
          </div>
        </>
      );
    }
    return (
      <>
        <div
          className="pointer-events-none absolute top-3 bottom-3 z-[6]"
          style={{
            left: payload.x,
            borderLeft: payload.trade ? "1.5px dashed #1e3a8a" : "1px dashed hsl(var(--muted-foreground))",
            opacity: payload.trade ? 0.9 : 0.55,
          }}
        />
        <div
          className="pointer-events-none absolute z-10"
          style={{
            left: payload.x,
            top: Math.max(8, payload.y - 12),
            transform: payload.x > 320 ? "translate(-100%, 0) translateX(-12px)" : "translateX(12px)",
          }}
        >
          <ReplayTooltip
            quote={payload.quote}
            view={view}
            trade={payload.trade}
            twapPrice={payload.twapPrice}
            spotPrice={payload.spotPrice}
            binancePrice={payload.binancePrice}
            coinbasePrice={payload.coinbasePrice}
          />
        </div>
      </>
    );
  },
));
ReplayHoverLayer.displayName = "ReplayHoverLayer";

const ReplayPlot = memo(function ReplayPlot({
  preserveGaps = false,
  unfilledAttempts = [],
  lineData,
  twapPoints,
  spotPoints,
  binancePoints,
  coinbasePoints,
  upTrades,
  downTrades,
  xStart,
  xEnd,
  ticks,
  yDomain,
  usdDomain,
  relativeScale,
  showTwap,
  hasTwap,
  showSpot,
  hasSpot,
  showBinance,
  hasBinance,
  showCoinbase,
  hasCoinbase,
  startMs,
  endMs,
  openPrice,
  closePrice,
  outcome,
  activeTrade,
  hoverTrade,
  brush,
  topMargin,
  plotHeight,
  onSelectFill,
  compact = false,
}: {
  compact?: boolean;
  preserveGaps?: boolean;
  unfilledAttempts?: {t: number; price: number; outcome: string}[];
  lineData: Array<{ t: number; mid: number | null; bestBid: number | null; bestAsk: number | null; spread: number | null }>;
  twapPoints: Array<{ t: number; price: number | null }>;
  spotPoints: Array<{ t: number; price: number | null }>;
  binancePoints: Array<{ t: number; price: number | null }>;
  coinbasePoints: Array<{ t: number; price: number | null }>;
  upTrades: ReplayTrade[];
  downTrades: ReplayTrade[];
  xStart: number;
  xEnd: number;
  ticks: number[];
  yDomain: [number, number];
  usdDomain: [number, number] | [number | "auto", number | "auto"];
  relativeScale: boolean;
  showTwap: boolean;
  hasTwap: boolean;
  showSpot: boolean;
  hasSpot: boolean;
  showBinance: boolean;
  hasBinance: boolean;
  showCoinbase: boolean;
  hasCoinbase: boolean;
  startMs: number;
  endMs: number;
  openPrice?: number | null;
  closePrice?: number | null;
  outcome: Outcome;
  activeTrade: ReplayTrade | null;
  hoverTrade: ReplayTrade | null;
  brush: { start: number; end: number } | null;
  topMargin: number;
  plotHeight: number;
  onSelectFill: (point: ReplayTrade) => void;
}) {
  const upShape = useMemo(
    () => fillDot("#10b981", activeTrade, hoverTrade, false, yDomain, plotHeight),
    [activeTrade, hoverTrade, yDomain, plotHeight],
  );
  const downShape = useMemo(
    () => fillDot("#f43f5e", activeTrade, hoverTrade, false, yDomain, plotHeight),
    [activeTrade, hoverTrade, yDomain, plotHeight],
  );
  const xDomain = useMemo(() => [xStart, xEnd], [xStart, xEnd]);
  const hasSettlement = showTwap && hasTwap && (openPrice != null || closePrice != null);
  const usdTicks = [
    showTwap && hasTwap ? TWAP_TICK : null,
    showSpot && hasSpot ? SPOT_TICK : null,
    showBinance && hasBinance ? BINANCE_TICK : null,
    showCoinbase && hasCoinbase ? COINBASE_TICK : null,
  ].filter((tick) => tick != null);
  const showUsd = usdTicks.length > 0;
  const usdTick = usdTicks.length === 1 ? usdTicks[0] : USD_TICK;
  const relativeSpan = typeof usdDomain[0] === "number" && typeof usdDomain[1] === "number" ? usdDomain[1] - usdDomain[0] : Infinity;
  const relativeDecimals = relativeSpan < 0.01 ? 4 : relativeSpan < 0.1 ? 3 : 2;
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart
        data={lineData}
        margin={{ top: topMargin, right: compact ? 0 : showUsd ? 4 : 16, left: 0, bottom: 4 }}
      >
        <CartesianGrid
          vertical={false}
          strokeDasharray="2 4"
          stroke="hsl(var(--border) / 0.3)"
          fill="transparent"
        />
        <XAxis
          dataKey="t"
          type="number"
          scale="linear"
          domain={xDomain}
          padding={{ left: 0, right: 0 }}
          ticks={ticks}
          interval={0}
          allowDataOverflow
          tickFormatter={formatClock}
          tick={AXIS_TICK}
        />
        <YAxis
          yAxisId="option"
          hide={compact}
          domain={yDomain}
          tickFormatter={(value) => `${value}¢`}
          tick={AXIS_TICK}
          width={40}
          allowDataOverflow
        />
        {showUsd && (
          <YAxis
            yAxisId="usd"
            orientation="right"
            hide={compact}
            domain={usdDomain}
            tickFormatter={(value) => relativeScale ? `${Number(value).toFixed(relativeDecimals)}%` : `$${Math.round(Number(value)).toLocaleString("en-US")}`}
            tick={usdTick}
            width={56}
            allowDataOverflow
          />
        )}
        <ReferenceLine
          yAxisId="option"
          x={startMs}
          stroke="hsl(var(--foreground))"
          strokeOpacity={0.45}
          strokeDasharray="4 4"
        />
        <ReferenceLine
          yAxisId="option"
          x={endMs}
          stroke="hsl(var(--foreground))"
          strokeOpacity={0.45}
          strokeDasharray="4 4"
        />
        {activeTrade?.fill != null && (
          <ReferenceLine
            yAxisId="option"
            y={activeTrade.fill}
            stroke="hsl(var(--muted-foreground))"
            strokeDasharray="2 4"
            strokeOpacity={0.7}
          />
        )}
        <Line
          yAxisId="option"
          type="stepAfter"
          dataKey="mid"
          stroke={outcome === "up" ? "hsl(160 84% 39%)" : "hsl(0 72% 51%)"}
          strokeWidth={1.5}
          dot={false}
          activeDot={false}
          connectNulls={!preserveGaps}
          isAnimationActive={false}
          name="mid"
        />
        {relativeScale && showUsd && (
          <ReferenceLine yAxisId="usd" y={0} stroke="hsl(var(--muted-foreground))" strokeOpacity={0.55} strokeDasharray="3 3" />
        )}
        {!relativeScale && hasSettlement && openPrice != null && (
          <ReferenceLine
            yAxisId="usd"
            y={openPrice}
            stroke="#f97316"
            strokeWidth={1.5}
            strokeDasharray="4 3"
            label={{ value: "Open", fill: "#f97316", fontSize: 10, position: "insideTopLeft", offset: compact ? 16 : 5 }}
          />
        )}
        {!relativeScale && hasSettlement && closePrice != null && (
          <ReferenceLine
            yAxisId="usd"
            y={closePrice}
            stroke="#0d9488"
            strokeWidth={1.5}
            strokeDasharray="4 3"
            label={{ value: "Close", fill: "#0d9488", fontSize: 10, position: "insideTopRight", offset: compact ? 16 : 5 }}
          />
        )}
        {showSpot && hasSpot && (
          <Line
            yAxisId="usd"
            type="linear"
            data={spotPoints}
            dataKey="price"
            stroke="#7c3aed"
            strokeWidth={1.5}
            dot={false}
            activeDot={false}
            connectNulls={!preserveGaps}
            isAnimationActive={false}
            name="spot"
          />
        )}
        {showBinance && hasBinance && (
          <Line
            yAxisId="usd"
            type="linear"
            data={binancePoints}
            dataKey="price"
            stroke="#d97706"
            strokeWidth={1.5}
            dot={false}
            activeDot={false}
            connectNulls={!preserveGaps}
            isAnimationActive={false}
            name="binance"
          />
        )}
        {showCoinbase && hasCoinbase && (
          <Line
            yAxisId="usd"
            type="linear"
            data={coinbasePoints}
            dataKey="price"
            stroke={COINBASE_COLOR}
            strokeWidth={1.5}
            dot={false}
            activeDot={false}
            connectNulls={!preserveGaps}
            isAnimationActive={false}
            name="coinbase"
          />
        )}
        {showTwap && hasTwap && (
          <Line
            yAxisId="usd"
            type="linear"
            data={twapPoints}
            dataKey="price"
            stroke="#0284c7"
            strokeWidth={1.5}
            dot={false}
            activeDot={false}
            connectNulls={!preserveGaps}
            isAnimationActive={false}
            name="twap"
          />
        )}
        {upTrades.length > 0 && <Scatter
          yAxisId="option"
          data={upTrades}
          dataKey="fill"
          fill="#10b981"
          name="Up fills"
          tooltipType="none"
          shape={upShape}
          onClick={(point) => onSelectFill(point as ReplayTrade)}
          cursor="pointer"
          isAnimationActive={false}
        />}
        {downTrades.length > 0 && <Scatter
          yAxisId="option"
          data={downTrades}
          dataKey="fill"
          fill="#f43f5e"
          name="Down fills"
          tooltipType="none"
          shape={downShape}
          onClick={(point) => onSelectFill(point as ReplayTrade)}
          cursor="pointer"
          isAnimationActive={false}
        />}
        {unfilledAttempts.length > 0 && <Scatter yAxisId="option"
          data={unfilledAttempts.map(a => ({...a, fill: displayFillCents(a,outcome)}))}
          dataKey="fill" fill="#d97706" shape="cross" name="Unfilled attempts (limit at submission)" isAnimationActive={false} />}
        {brush && Math.abs(brush.end - brush.start) > 0 && (
          <ReferenceArea
            yAxisId="option"
            x1={Math.min(brush.start, brush.end)}
            x2={Math.max(brush.start, brush.end)}
            stroke="hsl(var(--foreground))"
            strokeOpacity={0.2}
            fill="hsl(var(--foreground))"
            fillOpacity={0.08}
          />
        )}
      </ComposedChart>
    </ResponsiveContainer>
  );
});

export const MarketReplayChart = memo(function MarketReplayChart({
  identity: traderId, slug, onRemove, replay, loadingReplay = false, replayError,
  loadBook, simulated = false,
}: {
  identity: string; slug: string; onRemove?: () => void;
  replay?: ReplayResponse; loadingReplay?: boolean; replayError?: unknown;
  loadBook: (trade: ReplayTrade, outcome: string, mode: string) => Promise<BookResponse>;
  simulated?: boolean;
}) {
  const [bookMode, setBookMode] = useState("execution");
  const [outcome, setOutcome] = useState<Outcome>("up");
  const isPhone = useIsPhone();
  const [selectedTrade, setSelectedTrade] = useState<ReplayTrade | null>(null);
  const [zoom, setZoom] = useState<{ startMs: number; endMs: number } | null>(null);
  const [brush, setBrush] = useState<{ start: number; end: number } | null>(null);
  const [showTwap, setShowTwap] = useState(true);
  const [showSpot, setShowSpot] = useState(false);
  const [showBinance, setShowBinance] = useState(false);
  const [showCoinbase, setShowCoinbase] = useState(false);
  const [relativeScaleChoice, setRelativeScaleChoice] = useState<boolean | null>(null);
  const chartRef = useRef<HTMLDivElement>(null);
  const brushRef = useRef<{ start: number; end: number } | null>(null);
  const draggingRef = useRef(false);
  const skipFillClickRef = useRef(false);
  const viewRef = useRef({ xStart: 0, xEnd: 1, fullStart: 0, fullEnd: 1, showUsd: false });
  const hoverRafRef = useRef<number | null>(null);
  const pendingHoverRef = useRef<{ t: number; x: number; y: number } | null>(null);
  const hoverPosRef = useRef<{ t: number; x: number; y: number } | null>(null);
  const hoverLayerRef = useRef<HoverLayerHandle>(null);
  const dataRef = useRef({
    lineData: [] as Array<{ t: number; mid: number | null; bestBid: number | null; bestAsk: number | null; spread: number | null }>,
    tradePoints: [] as ReplayTrade[],
    twapPoints: EMPTY_TWAP as ReplayTwap[],
    spotPoints: EMPTY_TWAP as ReplayTwap[],
    binancePoints: EMPTY_TWAP as ReplayTwap[],
    coinbasePoints: EMPTY_TWAP as ReplayTwap[],
    showTwap: true,
    showSpot: false,
    showBinance: false,
    showCoinbase: false,
  });

  useEffect(() => {
    setSelectedTrade(null);
    setOutcome("up");
    setZoom(null);
    setBrush(null);
    hoverLayerRef.current?.hide();
  }, [traderId, slug]);

  const {
    data: book,
    isFetching: loadingBook,
    error: bookError,
  } = useQuery<BookResponse>({
    queryKey: ["sharedReplayBook", traderId, slug, selectedTrade?.id, selectedTrade?.t, outcome, bookMode],
    queryFn: () =>
      loadBook(selectedTrade!, outcome, bookMode),
    enabled: !!traderId && !!slug && !!selectedTrade,
    staleTime: 60_000,
  });

  useEffect(() => {
    const trades = replay?.trades ?? [];
    if (!trades.length) return;
    const downCount = trades.filter((trade) => tradeOutcome(trade) === "down").length;
    setOutcome(downCount > trades.length / 2 ? "down" : "up");
  }, [traderId, slug, replay?.trades]);

  const lineData = useMemo(() => {
    return (replay?.quotes ?? []).map((quote) => {
      const shown = displayQuote(quote, outcome);
      return { t: quote.t, mid: shown.mid, bestBid: shown.bestBid, bestAsk: shown.bestAsk, spread: shown.spread };
    });
  }, [replay, outcome]);

  const tradePoints = useMemo(() => {
    return (replay?.trades ?? [])
      .map((trade) => {
        const shown = displayQuote(trade, outcome);
        const fill = displayFillCents(trade, outcome);
        return {
          ...trade,
          fill,
          mid: shown.mid,
          bestBid: shown.bestBid,
          bestAsk: shown.bestAsk,
          spread: shown.spread,
          vsMid: vsMidLabel(fill, shown.mid),
          betUsd: tradeUsd(trade),
        };
      })
      .sort((a, b) => a.t - b.t || String(a.outcome).localeCompare(String(b.outcome)) || (a.size ?? 0) - (b.size ?? 0));
  }, [replay, outcome]);
  const bookingTimeCount = tradePoints.filter((trade) => trade.fillTimeSource === "booking").length;

  const twapPoints = replay?.twap?.length ? replay.twap : EMPTY_TWAP;
  const hasTwap = twapPoints.length > 0;
  const spotPoints = replay?.spot?.length ? replay.spot : EMPTY_TWAP;
  const hasSpot = spotPoints.length > 0;
  const binancePoints = replay?.binance?.length ? replay.binance : EMPTY_TWAP;
  const hasBinance = binancePoints.length > 0;
  const coinbasePoints = replay?.coinbase?.length ? replay.coinbase : EMPTY_TWAP;
  const hasCoinbase = coinbasePoints.length > 0;
  // A missing settlement price can arrive as 0: show none rather than $0.00 and an axis down to 0.
  const positive = (value: number | null | undefined) => (value != null && value > 0 ? value : null);
  const openPrice = positive(asNumber(replay?.market.openPrice)) ?? positive(priceNear(twapPoints, replay?.market.startMs));
  const closePrice = positive(asNumber(replay?.market.closePrice)) ?? positive(priceNear(twapPoints, replay?.market.endMs));
  const showSettlement = showTwap && hasTwap && (openPrice != null || closePrice != null);
  const showUsd = (showTwap && hasTwap) || (showSpot && hasSpot) || (showBinance && hasBinance) || (showCoinbase && hasCoinbase);
  const visiblePriceFeeds = Number(showTwap && hasTwap) + Number(showSpot && hasSpot) + Number(showBinance && hasBinance) + Number(showCoinbase && hasCoinbase);
  const relativeScale = relativeScaleChoice ?? visiblePriceFeeds >= 2;
  const startMs = replay?.market.startMs ?? 0;
  const twapBaseline = useMemo(() => priceBaseline(twapPoints, startMs), [twapPoints, startMs]);
  const spotBaseline = useMemo(() => priceBaseline(spotPoints, startMs), [spotPoints, startMs]);
  const binanceBaseline = useMemo(() => priceBaseline(binancePoints, startMs), [binancePoints, startMs]);
  const coinbaseBaseline = useMemo(() => priceBaseline(coinbasePoints, startMs), [coinbasePoints, startMs]);
  const displayTwap = useMemo(() => relativeScale ? relativePoints(twapPoints, twapBaseline) : twapPoints, [relativeScale, twapPoints, twapBaseline]);
  const displaySpot = useMemo(() => relativeScale ? relativePoints(spotPoints, spotBaseline) : spotPoints, [relativeScale, spotPoints, spotBaseline]);
  const displayBinance = useMemo(() => relativeScale ? relativePoints(binancePoints, binanceBaseline) : binancePoints, [relativeScale, binancePoints, binanceBaseline]);
  const displayCoinbase = useMemo(() => relativeScale ? relativePoints(coinbasePoints, coinbaseBaseline) : coinbasePoints, [relativeScale, coinbasePoints, coinbaseBaseline]);
  dataRef.current = { lineData, tradePoints: tradePoints.filter((trade) => trade.fillTimeSource !== "booking"), twapPoints, spotPoints, binancePoints, coinbasePoints, showTwap, showSpot, showBinance, showCoinbase };

  const activeTrade = useMemo(
    () => (selectedTrade ? tradePoints.find((trade) => sameFill(selectedTrade, trade)) ?? selectedTrade : null),
    [selectedTrade, tradePoints],
  );

  const fullStart = replay?.market.chartStartMs ?? (replay ? replay.market.startMs - 120_000 : 0);
  const fullEnd = replay
    ? Math.max(replay.market.chartEndMs ?? 0, replay.market.endMs + POST_MARKET_MS)
    : 1;
  const xStart = zoom?.startMs ?? fullStart;
  const xEnd = zoom?.endMs ?? fullEnd;
  viewRef.current = { xStart, xEnd, fullStart, fullEnd, showUsd };
  const yDomain = useMemo(() => {
    if (!zoom) return DEFAULT_Y_DOMAIN;
    const values: number[] = [];
    for (const quote of lineData) {
      if (quote.t >= zoom.startMs && quote.t <= zoom.endMs && quote.mid != null) values.push(quote.mid);
    }
    for (const trade of tradePoints) {
      if (trade.t < zoom.startMs || trade.t > zoom.endMs) continue;
      if (trade.fill != null) values.push(trade.fill);
      if (trade.mid != null) values.push(trade.mid);
    }
    if (!values.length) return DEFAULT_Y_DOMAIN;
    let min = Math.max(0, Math.floor(Math.min(...values) - 4));
    let max = Math.min(100, Math.ceil(Math.max(...values) + 4));
    if (max - min < 8) {
      const extra = (8 - (max - min)) / 2;
      min = Math.max(0, min - extra);
      max = Math.min(100, max + extra);
    }
    return [min, max] as [number, number];
  }, [zoom, lineData, tradePoints]);

  const usdDomain = useMemo(() => {
    const values: number[] = [];
    const addVisiblePrices = (points: ReplayTwap[], visible: boolean) => {
      if (!visible) return;
      let heldAtStart: number | null = null;
      let last: number | null = null;
      for (const point of points) {
        if (point.t > xEnd) break;
        if (point.price == null || !Number.isFinite(point.price)) continue;
        last = point.price;
        if (point.t < xStart) heldAtStart = point.price;
        else values.push(point.price);
      }
      // The plot includes the quote before the window and holds the last one through its end.
      if (heldAtStart != null) values.push(heldAtStart);
      if (last != null) values.push(last);
    };
    addVisiblePrices(displayTwap, showTwap);
    addVisiblePrices(displaySpot, showSpot);
    addVisiblePrices(displayBinance, showBinance);
    addVisiblePrices(displayCoinbase, showCoinbase);
    const open = openPrice;
    if (relativeScale) values.push(0);
    if (!relativeScale && showTwap && typeof open === "number" && Number.isFinite(open)) values.push(open);
    if (!relativeScale && showTwap && typeof closePrice === "number" && Number.isFinite(closePrice)) values.push(closePrice);
    if (!values.length) return ["auto", "auto"] as [number | "auto", number | "auto"];
    const min = Math.min(...values);
    const max = Math.max(...values);
    const pad = Math.max((max - min) * 0.08, relativeScale ? 0.0001 : 1);
    return [min - pad, max + pad] as [number, number];
  }, [displayTwap, displaySpot, displayBinance, displayCoinbase, xStart, xEnd, openPrice, closePrice, showTwap, showSpot, showBinance, showCoinbase, relativeScale]);

  const plotLineData = useMemo(() => {
    const slice = sliceForWindow(lineData, xStart, xEnd);
    const keep = new Set<number>();
    for (const trade of tradePoints) keep.add(trade.t);
    if (slice.length) {
      keep.add(slice[0].t);
      keep.add(slice[slice.length - 1].t);
    }
    return downsamplePlot(slice, simulated ? PLOT_LINE_POINTS_COMPACT : PLOT_LINE_POINTS, keep, (row) => row.mid);
  }, [lineData, tradePoints, xStart, xEnd, simulated]);

  const closeMs = replay?.market.endMs;
  const plotTwap = useMemo(() => {
    if (!showTwap) return EMPTY_TWAP;
    const slice = extendUsdThrough(sliceForWindow(displayTwap, xStart, xEnd), xEnd);
    const keep = new Set<number>();
    if (slice.length) {
      keep.add(slice[0].t);
      keep.add(slice[slice.length - 1].t);
    }
    keep.add(xEnd);
    if (closeMs != null) {
      keep.add(closeMs);
      for (const row of slice) {
        if (row.t >= closeMs) keep.add(row.t);
      }
    }
    return downsamplePlot(slice, simulated ? PLOT_TWAP_POINTS_COMPACT : PLOT_TWAP_POINTS, keep, (row) => row.price);
  }, [displayTwap, xStart, xEnd, showTwap, simulated, closeMs]);

  const plotSpot = useMemo(() => {
    if (!showSpot) return EMPTY_TWAP;
    const slice = extendUsdThrough(sliceForWindow(displaySpot, xStart, xEnd), xEnd);
    const keep = new Set<number>();
    if (slice.length) {
      keep.add(slice[0].t);
      keep.add(slice[slice.length - 1].t);
    }
    keep.add(xEnd);
    if (closeMs != null) {
      keep.add(closeMs);
      for (const row of slice) {
        if (row.t >= closeMs) keep.add(row.t);
      }
    }
    return downsamplePlot(slice, simulated ? PLOT_TWAP_POINTS_COMPACT : PLOT_TWAP_POINTS, keep, (row) => row.price);
  }, [displaySpot, xStart, xEnd, showSpot, simulated, closeMs]);

  const plotBinance = useMemo(() => {
    if (!showBinance) return EMPTY_TWAP;
    const slice = extendUsdThrough(sliceForWindow(displayBinance, xStart, xEnd), xEnd);
    const keep = new Set<number>();
    if (slice.length) {
      keep.add(slice[0].t);
      keep.add(slice[slice.length - 1].t);
    }
    keep.add(xEnd);
    if (closeMs != null) {
      keep.add(closeMs);
      for (const row of slice) {
        if (row.t >= closeMs) keep.add(row.t);
      }
    }
    return downsamplePlot(slice, simulated ? PLOT_TWAP_POINTS_COMPACT : PLOT_TWAP_POINTS, keep, (row) => row.price);
  }, [displayBinance, xStart, xEnd, showBinance, simulated, closeMs]);

  const plotCoinbase = useMemo(() => {
    if (!showCoinbase) return EMPTY_TWAP;
    const slice = extendUsdThrough(sliceForWindow(displayCoinbase, xStart, xEnd), xEnd);
    const keep = new Set<number>();
    if (slice.length) {
      keep.add(slice[0].t);
      keep.add(slice[slice.length - 1].t);
    }
    keep.add(xEnd);
    if (closeMs != null) {
      keep.add(closeMs);
      for (const row of slice) {
        if (row.t >= closeMs) keep.add(row.t);
      }
    }
    return downsamplePlot(slice, simulated ? PLOT_TWAP_POINTS_COMPACT : PLOT_TWAP_POINTS, keep, (row) => row.price);
  }, [displayCoinbase, xStart, xEnd, showCoinbase, simulated, closeMs]);

  // Phones: three labels kept away from the edges, so the full-width plot does not cut them.
  const ticks = useMemo(() => {
    if (!isPhone) return axisTicks(xStart, xEnd);
    const span = xEnd - xStart;
    return [xStart + span / 6, xStart + span / 2, xEnd - span / 6].map(Math.round);
  }, [xStart, xEnd, isPhone]);
  const upTrades = useMemo(
    () => tradePoints.filter((trade) => trade.fillTimeSource !== "booking" && trade.outcome === "up" && trade.t >= xStart && trade.t <= xEnd),
    [tradePoints, xStart, xEnd],
  );
  const downTrades = useMemo(
    () => tradePoints.filter((trade) => trade.fillTimeSource !== "booking" && trade.outcome === "down" && trade.t >= xStart && trade.t <= xEnd),
    [tradePoints, xStart, xEnd],
  );

  useEffect(() => {
    const el = chartRef.current;
    if (!el || !replay) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const current = zoom ?? { startMs: fullStart, endMs: fullEnd };
      const span = current.endMs - current.startMs;
      const nextSpan = event.deltaY > 0 ? span * 1.25 : span / 1.25;
      const centerT = clientXToTime(event.clientX, el, current.startMs, current.endMs, showUsd);
      const frac = Math.min(1, Math.max(0, (centerT - current.startMs) / Math.max(span, 1)));
      setZoom(clampZoom(centerT - nextSpan * frac, centerT + nextSpan * (1 - frac), fullStart, fullEnd));
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [zoom, replay, fullStart, fullEnd, showUsd]);

  const selectFill = useCallback((point: ReplayTrade) => {
    if (skipFillClickRef.current) return;
    setSelectedTrade(point);
  }, []);

  useEffect(() => () => {
    if (hoverRafRef.current != null) window.cancelAnimationFrame(hoverRafRef.current);
  }, []);

  const hideHover = () => {
    pendingHoverRef.current = null;
    hoverPosRef.current = null;
    if (hoverRafRef.current != null) {
      window.cancelAnimationFrame(hoverRafRef.current);
      hoverRafRef.current = null;
    }
    hoverLayerRef.current?.hide();
  };

  const applyHover = (pos: { t: number; x: number; y: number }) => {
    const latest = dataRef.current;
    const snapped = nearestByTime(latest.lineData, pos.t);
    if (!snapped) {
      hideHover();
      return;
    }
    const trade = nearestTrade(latest.tradePoints, snapped.t);
    const { xStart: start, xEnd: end, showUsd } = viewRef.current;
    const x = chartRef.current
      ? timeToOffsetX(snapped.t, chartRef.current, start, end, showUsd)
      : pos.x;
    hoverPosRef.current = { t: snapped.t, x, y: pos.y };
    hoverLayerRef.current?.show({
      t: snapped.t,
      x,
      y: pos.y,
      quote: snapped,
      trade,
      twapPrice: latest.showTwap ? nearestByTime(latest.twapPoints, snapped.t)?.price ?? null : null,
      spotPrice: latest.showSpot ? nearestByTime(latest.spotPoints, snapped.t)?.price ?? null : null,
      binancePrice: latest.showBinance ? nearestByTime(latest.binancePoints, snapped.t)?.price ?? null : null,
      coinbasePrice: latest.showCoinbase ? nearestByTime(latest.coinbasePoints, snapped.t)?.price ?? null : null,
    });
  };

  useEffect(() => {
    const pos = hoverPosRef.current;
    if (!pos || brushRef.current) return;
    applyHover(pos);
  }, [lineData, tradePoints, twapPoints, spotPoints, binancePoints, coinbasePoints, showTwap, showSpot, showBinance, showCoinbase]);

  const onChartPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    // Phones: a finger scrubs the readout; drag-to-zoom stays for the mouse.
    if (isPhone && event.pointerType !== "mouse") {
      onChartPointerMove(event);
      return;
    }
    if (event.button !== 0 || !chartRef.current) return;
    const { xStart: start, xEnd: end, showUsd } = viewRef.current;
    const t = clientXToTime(event.clientX, chartRef.current, start, end, showUsd);
    brushRef.current = { start: t, end: t };
    draggingRef.current = false;
    skipFillClickRef.current = false;
    setBrush(brushRef.current);
    hideHover();
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const onChartPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    if (!chartRef.current) return;
    const rect = chartRef.current.getBoundingClientRect();
    const { xStart: start, xEnd: end, showUsd } = viewRef.current;
    const t = clientXToTime(event.clientX, chartRef.current, start, end, showUsd);
    if (brushRef.current) {
      if (Math.abs(t - brushRef.current.start) >= 400) draggingRef.current = true;
      brushRef.current = { start: brushRef.current.start, end: t };
      setBrush(brushRef.current);
      return;
    }
    const quote = nearestByTime(dataRef.current.lineData, t);
    if (!quote) {
      hideHover();
      return;
    }
    pendingHoverRef.current = {
      t: quote.t,
      x: timeToOffsetX(quote.t, chartRef.current, start, end, showUsd),
      y: event.clientY - rect.top,
    };
    if (hoverRafRef.current != null) return;
    hoverRafRef.current = window.requestAnimationFrame(() => {
      hoverRafRef.current = null;
      const next = pendingHoverRef.current;
      if (!next) return;
      applyHover(next);
    });
  };

  const onChartPointerUp = () => {
    const current = brushRef.current;
    brushRef.current = null;
    skipFillClickRef.current = draggingRef.current;
    if (current && draggingRef.current && Math.abs(current.end - current.start) >= MIN_ZOOM_MS) {
      const { fullStart: from, fullEnd: to } = viewRef.current;
      setZoom(clampZoom(current.start, current.end, from, to));
    }
    setBrush(null);
    draggingRef.current = false;
    window.setTimeout(() => {
      skipFillClickRef.current = false;
    }, 0);
  };

  // Phones show open and close in the header only, so the plot needs no top pad for the boxes.
  const settlementPad =
    !isPhone && showSettlement && (openPrice != null || closePrice != null) ? 52 : 0;
  const topMargin = 10 + settlementPad;
  // Phones: a shorter plot (240px); the price label rides above the finger.
  const plotInner = isPhone ? (settlementPad ? 292 : 240) : (settlementPad ? 388 : 336);
  const plotHeight = plotInner - topMargin - 4;
  const replayMessage = (() => {
    if (!(replayError instanceof Error)) return null;
    const raw = replayError.message.replace(/^\d+:\s*/, "");
    try {
      const parsed = JSON.parse(raw);
      return parsed.error || raw;
    } catch {
      return raw;
    }
  })();

  return (
    // Phones: the card runs to the screen edges, whatever the page padding is.
    <div className="flex h-full min-w-0 flex-col rounded-xl border border-border bg-card max-sm:mx-[calc(50%-50vw)] max-sm:rounded-none max-sm:border-x-0">
      {loadingReplay && !replay ? (
        <div className="p-8"><Skeleton className="h-72" /></div>
      ) : replayMessage ? (
        <div className="p-8 text-sm text-muted-foreground" role="alert">{replayMessage}</div>
      ) : replay ? (
        <>
          <div
            className={cn(
              "flex flex-wrap items-center justify-between gap-3 rounded-t-xl px-4 py-3 border-b max-sm:block max-sm:rounded-none max-sm:border-b-0 max-sm:bg-transparent max-sm:pt-1 max-sm:pb-0",
              replay.trades.length === 0
                ? "border-border bg-transparent"
                : replay.pnl.total >= 0
                  ? "border-emerald-500/15 bg-emerald-500/[0.06]"
                  : "border-rose-500/15 bg-rose-500/[0.07]",
            )}
          >
            <div className="min-w-0 max-w-full">
              <div className="break-words text-sm font-medium max-sm:hidden">{replay.market.title}</div>
              {/* Phones: one thin row with the short market name and a single close button. */}
              <div className="sm:hidden flex items-center justify-between gap-2 -mr-2">
                <span className="text-[15px] font-semibold truncate">{shortMarketLabel(replay.market.slug, replay.market.title)}</span>
                {onRemove && (
                  <button
                    type="button"
                    onClick={onRemove}
                    aria-label="Close market"
                    className="h-11 w-11 shrink-0 flex items-center justify-center text-muted-foreground"
                    data-testid="button-replay-close"
                  >
                    <X className="h-5 w-5" />
                  </button>
                )}
              </div>
              <div className="break-all font-mono text-[11px] text-muted-foreground max-sm:hidden">{replay.market.slug}</div>
              {(openPrice != null || closePrice != null) && (
                <div className="mt-1 flex flex-wrap items-baseline gap-x-3 gap-y-0.5 font-mono text-xs max-sm:text-[13px]">
                  {openPrice != null && (
                    <span>
                      <span className="mr-1 text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Open</span>
                      <span className="font-medium text-foreground">{formatAssetUsd(openPrice)}</span>
                    </span>
                  )}
                  {closePrice != null && (
                    <span>
                      <span className="mr-1 text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Close</span>
                      <span className="font-medium text-foreground">{formatAssetUsd(closePrice)}</span>
                    </span>
                  )}
                  {openPrice != null && closePrice != null && (
                    <span className={cn(
                      "font-medium",
                      closePrice >= openPrice ? "text-emerald-500" : "text-rose-500",
                    )}>
                      {formatUsd(closePrice - openPrice)}
                    </span>
                  )}
                </div>
              )}
            </div>
            {/* Phones: P&L on the first line, the view buttons wrap onto the next line. */}
            <div className="flex min-w-0 max-w-full flex-wrap items-center gap-x-4 gap-y-2 text-sm [&>button]:shrink-0 [&>button]:whitespace-nowrap max-sm:mt-3 max-sm:gap-2">
              {replay.trades.length > 0 && (
                <>
                  <div className="shrink-0">
                    <div className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Market PnL</div>
                    <div className={cn("font-mono font-medium", replay.pnl.total >= 0 ? "text-emerald-500" : "text-rose-500")}>
                      {formatUsd(replay.pnl.total)}
                    </div>
                  </div>
                  <div className="text-xs font-mono text-muted-foreground shrink-0 whitespace-nowrap max-sm:ml-auto max-sm:self-end">
                    Up {formatUsd(replay.pnl.up)} · Down {formatUsd(replay.pnl.down)}
                  </div>
                  <div className="hidden max-sm:block basis-full h-0" aria-hidden />
                </>
              )}
              <div className="flex shrink-0 rounded overflow-hidden border border-border">
                {(["up", "down"] as const).map((side) => (
                  <button
                    key={side}
                    type="button"
                    onClick={() => setOutcome(side)}
                    className={cn(
                      "px-2.5 py-1 text-[10px] font-bold font-mono uppercase",
                      outcome === side
                        ? side === "up"
                          ? "bg-emerald-500 text-white"
                          : "bg-red-500 text-white"
                        : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    {side}
                  </button>
                ))}
              </div>
              <button
                type="button"
                disabled={!hasSpot}
                onClick={() => setShowSpot((value) => !value)}
                title={hasSpot ? "Overlay Chainlink spot" : "No spot data for this market"}
                className={cn(
                  "px-2.5 py-1 text-[10px] font-bold font-mono uppercase border",
                  showSpot && hasSpot
                    ? "border-violet-600 bg-violet-600 text-white"
                    : "border-border text-muted-foreground hover:text-foreground",
                  !hasSpot && "cursor-not-allowed opacity-40 hover:text-muted-foreground",
                )}
              >
                Spot
              </button>
              <button
                type="button"
                disabled={!hasBinance}
                onClick={() => setShowBinance((value) => !value)}
                title={hasBinance ? "Overlay Binance spot" : "No Binance spot for this market"}
                className={cn(
                  "px-2.5 py-1 text-[10px] font-bold font-mono uppercase border",
                  showBinance && hasBinance
                    ? "border-amber-600 bg-amber-600 text-white"
                    : "border-border text-muted-foreground hover:text-foreground",
                  !hasBinance && "cursor-not-allowed opacity-40 hover:text-muted-foreground",
                )}
              >
                Binance
              </button>
              <button
                type="button"
                disabled={!hasCoinbase}
                onClick={() => setShowCoinbase((value) => !value)}
                title={hasCoinbase ? "Overlay Coinbase spot" : "No Coinbase spot for this market"}
                className={cn(
                  "px-2.5 py-1 text-[10px] font-bold font-mono uppercase border",
                  showCoinbase && hasCoinbase
                    ? "border-[hsl(var(--coinbase))] bg-[hsl(var(--coinbase))] text-white"
                    : "border-border text-muted-foreground hover:text-foreground",
                  !hasCoinbase && "cursor-not-allowed opacity-40 hover:text-muted-foreground",
                )}
              >
                Coinbase
              </button>
              <button
                type="button"
                disabled={!hasTwap}
                onClick={() => setShowTwap((value) => !value)}
                title={hasTwap ? "Overlay Chainlink TWAP 60s" : "No TWAP 60s data for this market"}
                className={cn(
                  "px-2.5 py-1 text-[10px] font-bold font-mono uppercase border",
                  showTwap && hasTwap
                    ? "border-sky-600 bg-sky-600 text-white"
                    : "border-border text-muted-foreground hover:text-foreground",
                  !hasTwap && "cursor-not-allowed opacity-40 hover:text-muted-foreground",
                )}
              >
                TWAP 60s
              </button>
              {showUsd && (
                <button
                  type="button"
                  onClick={() => setRelativeScaleChoice(!relativeScale)}
                  title="Relative scale rebases each feed to its last price at market open. A feed that starts later uses its first available price. Hover shows actual USD prices."
                  aria-label={`Price scale: ${relativeScale ? "relative percent" : "US dollars"}. Switch to ${relativeScale ? "US dollars" : "relative percent"}`}
                  className="border border-border px-2.5 py-1 font-mono text-[10px] font-bold uppercase text-foreground"
                >
                  Price: {relativeScale ? "%" : "USD"}
                </button>
              )}
              {zoom && (
                <button
                  type="button"
                  onClick={() => setZoom(null)}
                  className="px-2.5 py-1 text-[10px] font-bold font-mono uppercase border border-border text-muted-foreground hover:text-foreground max-sm:hidden"
                >
                  Reset zoom
                </button>
              )}
              {onRemove && (
                <button
                  type="button"
                  onClick={onRemove}
                  className="px-2 py-1 text-muted-foreground hover:text-foreground max-sm:hidden"
                  title="Remove market"
                >
                  <X className="h-4 w-4" />
                </button>
              )}
            </div>
          </div>
          {bookingTimeCount > 0 && (
            <p className="border-b border-border px-4 py-2 text-xs text-muted-foreground" role="status">
              {bookingTimeCount} maker {bookingTimeCount === 1 ? "fill has" : "fills have"} only a booking time. Execution markers are hidden for {bookingTimeCount === 1 ? "it" : "them"}.
            </p>
          )}

          {showUsd && relativeScale && (
            <div className="px-4 pt-2 font-mono text-[10px] text-muted-foreground">% change · each feed rebased at market open (or its first available price)</div>
          )}

          <div
            ref={chartRef}
            className={cn(
              "relative p-3 select-none cursor-crosshair",
              "touch-none",
              isPhone && "px-0 pt-7",
              !isPhone && (settlementPad ? "h-[412px]" : "h-[360px]"),
            )}
            style={isPhone ? { height: plotInner + 40 } : undefined}
            onPointerDown={onChartPointerDown}
            onPointerMove={onChartPointerMove}
            onPointerUp={onChartPointerUp}
            onPointerCancel={onChartPointerUp}
            onPointerLeave={() => {
              if (!brushRef.current && !isPhone) hideHover();
            }}
            onDoubleClick={() => {
              setZoom(null);
              setBrush(null);
              hideHover();
              brushRef.current = null;
            }}
          >
            <ReplayPlot
              preserveGaps={simulated}
              unfilledAttempts={replay?.unfilledAttempts}
              lineData={plotLineData}
              twapPoints={plotTwap}
              spotPoints={plotSpot}
              binancePoints={plotBinance}
              coinbasePoints={plotCoinbase}
              upTrades={upTrades}
              downTrades={downTrades}
              xStart={xStart}
              xEnd={xEnd}
              ticks={ticks}
              yDomain={yDomain}
              usdDomain={usdDomain}
              relativeScale={relativeScale}
              showTwap={showTwap}
              hasTwap={hasTwap}
              showSpot={showSpot}
              hasSpot={hasSpot}
              showBinance={showBinance}
              hasBinance={hasBinance}
              showCoinbase={showCoinbase}
              hasCoinbase={hasCoinbase}
              startMs={replay.market.startMs}
              endMs={replay.market.endMs}
              openPrice={openPrice}
              closePrice={closePrice}
              outcome={outcome}
              activeTrade={activeTrade}
              hoverTrade={null}
              brush={brush}
              topMargin={topMargin}
              plotHeight={plotHeight}
              onSelectFill={selectFill}
              compact={isPhone}
            />
            <ReplayHoverLayer ref={hoverLayerRef} view={outcome} hidden={!!brush} docked={isPhone} />
            {!isPhone && showSettlement && openPrice != null && (
              <div className="pointer-events-none absolute left-14 top-2 z-[5] rounded border border-border bg-popover px-2.5 py-1.5 font-mono text-sm shadow-sm">
                <div className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Open</div>
                <div className="font-semibold text-foreground">{formatAssetUsd(openPrice)}</div>
              </div>
            )}
            {!isPhone && showSettlement && closePrice != null && (
              <div className={cn(
                "pointer-events-none absolute top-2 z-[5] rounded border border-border bg-popover px-2.5 py-1.5 text-right font-mono text-sm shadow-sm",
                showUsd ? "right-[76px]" : "right-6",
              )}>
                <div className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Close</div>
                <div className={cn(
                  "font-semibold",
                  openPrice != null && closePrice >= openPrice
                    ? "text-emerald-500"
                    : openPrice != null
                      ? "text-rose-500"
                      : "text-foreground",
                )}>
                  {formatAssetUsd(closePrice)}
                </div>
              </div>
            )}
          </div>

          {tradePoints.length > 0 && (
            <div className="border-t border-border">
              <div className="px-4 py-2 text-[10px] font-bold uppercase tracking-widest text-muted-foreground">
                Fills
              </div>
              <div className="max-h-48 overflow-y-auto divide-y divide-border">
                {tradePoints.map((trade, index) => {
                  const active = sameFill(activeTrade, trade);
                  return (
                    <button
                      key={trade.transactionHash || `${trade.t}-${trade.outcome}-${index}`}
                      type="button"
                      onClick={() => setSelectedTrade(trade)}
                      className={cn(
                        "flex w-full items-center gap-3 px-4 py-2 text-left text-xs font-mono hover:bg-muted/50 max-sm:gap-2 max-sm:text-[13px] max-sm:min-h-[44px]",
                        active && "bg-muted",
                      )}
                    >
                      <span className="text-muted-foreground w-[100px] shrink-0 max-sm:w-auto" title={fillTimeLabel(trade.fillTimeSource) ?? undefined}>{formatClockMs(trade.t)}</span>
                      {trade.fillTimeSource === "booking" && <span className="text-amber-500 text-[10px]">Booked</span>}
                      <span
                        className={cn(
                          trade.outcome === "down" ? "text-rose-500 w-10" : "text-emerald-500 w-10",
                          "max-sm:w-auto max-sm:rounded max-sm:px-1.5 max-sm:py-0.5 max-sm:font-sans max-sm:font-semibold",
                          trade.outcome === "down" ? "max-sm:bg-rose-500/15" : "max-sm:bg-emerald-500/15",
                        )}
                      >
                        {trade.outcome === "down" ? "Down" : "Up"}
                      </span>
                      <span className="w-10 uppercase text-muted-foreground max-sm:w-auto max-sm:text-[11px]">{trade.side}</span>
                      <span className="w-12 uppercase text-muted-foreground max-sm:w-auto max-sm:text-[11px]">
                        {liquidityLabel(trade.liquidity) ?? "—"}
                      </span>
                      <span className="ml-auto tabular-nums">
                        {formatShares(trade.size)} sh
                      </span>
                      <span className="w-[72px] text-right tabular-nums max-sm:hidden">{formatMoney(tradeUsd(trade))}</span>
                      <span className="w-[56px] text-right tabular-nums">
                        {((asNumber(trade.price) ?? 0) * 100).toFixed(1)}¢
                      </span>
                      <span className="w-[108px] text-right text-muted-foreground tabular-nums max-sm:hidden">
                        {trade.vsMid ?? "—"}
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          {activeTrade && (
            <div className="border-t border-border p-4 space-y-3">
              {simulated && <div className="flex gap-3 items-center text-xs">
                <label>Book at <select className="bg-background border rounded p-1" value={bookMode} onChange={e => setBookMode(e.target.value)}>
                  <option value="execution">Execution</option><option value="decision">Decision</option>
                </select></label>
                {activeTrade.mismatch && <span className="text-amber-500">Best-price mismatch flagged</span>}
              </div>}
              <div>
                <div className="text-sm font-medium">
                  {activeTrade.outcome === "down" ? "Down" : "Up"} {activeTrade.side}
                  {liquidityLabel(activeTrade.liquidity) ? ` · ${liquidityLabel(activeTrade.liquidity)}` : ""} · {formatClockMs(activeTrade.t)}
                </div>
                {fillTimeLabel(activeTrade.fillTimeSource) && (
                  <p className="text-xs text-muted-foreground mt-0.5">
                    {fillTimeLabel(activeTrade.fillTimeSource)} time
                    {activeTrade.fillTimeSource === "booking" ? "; actual execution time was not recorded" : " of this aggregate order"}.
                  </p>
                )}
                <div className="font-mono text-xs text-muted-foreground mt-0.5">
                  {formatShares(activeTrade.size)} shares · {formatMoney(tradeUsd(activeTrade))} @ {((asNumber(activeTrade.price) ?? 0) * 100).toFixed(1)}¢
                  {activeTrade.vsMid ? ` · ${activeTrade.vsMid}` : ""}
                </div>
                {asNumber(activeTrade.alignedDeltaMs) != null && Math.abs(asNumber(activeTrade.alignedDeltaMs) ?? 0) >= 1000 && (
                  <p className="text-xs text-muted-foreground mt-1">
                    Placed on the PMData tape/book {(Math.abs(asNumber(activeTrade.alignedDeltaMs) ?? 0) / 1000).toFixed(1)}s
                    {(asNumber(activeTrade.alignedDeltaMs) ?? 0) > 0 ? " before" : " after"} the Data API timestamp
                    {activeTrade.reportedT ? ` (${formatClockMs(activeTrade.reportedT)})` : ""}.
                  </p>
                )}
                {!simulated && activeTrade.vsMid && activeTrade.vsMid !== "at mid" && !(asNumber(activeTrade.alignedDeltaMs) != null && Math.abs(asNumber(activeTrade.alignedDeltaMs) ?? 0) >= 1000) && (
                  <p className="text-xs text-muted-foreground mt-1">
                    {String(activeTrade.liquidity).toLowerCase() === "maker"
                      ? "Maker fills print at the resting limit. PMData L2 is the Up book only, so Down view is 1 minus that BBO — not the Down token’s own book."
                      : "The fill crossed away from the displayed Up-book mid. That can happen when Up and Down books are not locked."}
                  </p>
                )}
              </div>
              {loadingBook ? (
                <Skeleton className="h-48" />
              ) : bookError ? (
                <p className="text-sm text-muted-foreground">No historical book near this fill.</p>
              ) : book ? (
                <>
                  <p className="text-xs text-muted-foreground font-mono">
                    Snapshot {formatClockMs(book.t)} · {book.deltaMs}ms from fill · {book.outcome.toUpperCase()}
                    {book.outcome === "down" ? " (inverted Up book)" : ""}
                  </p>
                  {displayFillCents(activeTrade, outcome) != null &&
                    ![...withTotals(book.bids), ...withTotals(book.asks)].some(
                      (level) => Math.abs(level.price - (displayFillCents(activeTrade, outcome) ?? -1)) < 0.15,
                    ) && (
                      <p className="text-xs text-amber-500">
                        Fill at {((asNumber(activeTrade.price) ?? 0) * 100).toFixed(1)}¢ is not a level on this
                        {book.outcome === "down" ? " inverted Up" : ""} book.
                      </p>
                    )}
                  <OrderBook
                    bids={withTotals(book.bids)}
                    asks={withTotals(book.asks)}
                    highlightPrice={displayFillCents(activeTrade, outcome)}
                  />
                </>
              ) : null}
            </div>
          )}
        </>
      ) : null}
    </div>
  );
});

function nearestTrade(trades: ReplayTrade[] | undefined, t: number, maxDelta = 2_000) {
  if (!trades?.length || !Number.isFinite(t)) return null;
  let best: ReplayTrade | null = null;
  let bestDelta = maxDelta;
  for (const trade of trades) {
    const delta = Math.abs(trade.t - t);
    if (delta < bestDelta) {
      best = trade;
      bestDelta = delta;
    }
  }
  return best;
}

function ReplayTooltip({
  quote,
  view,
  trade,
  twapPrice,
  spotPrice,
  binancePrice,
  coinbasePrice,
  docked = false,
}: {
  docked?: boolean;
  quote: { t: number; mid: number | null; bestBid: number | null; bestAsk: number | null; spread: number | null };
  view: Outcome;
  trade: ReplayTrade | null;
  twapPrice?: number | null;
  spotPrice?: number | null;
  binancePrice?: number | null;
  coinbasePrice?: number | null;
}) {
  const t = quote.t;
  const cents = (value: unknown) =>
    typeof value === "number" ? `${value.toFixed(1)}¢` : "—";
  const usd = trade
    ? tradeUsd({
        size: Number(trade.size),
        price: Number(trade.price),
        usdcSize: typeof trade.usdcSize === "number" ? trade.usdcSize : undefined,
      })
    : null;
  const fill = trade ? displayFillCents(trade, view) : null;
  const gap = vsMidLabel(fill, quote.mid);
  return (
    <div
      className={cn(
        "rounded border bg-popover px-3 py-2 text-xs font-mono shadow-sm",
        trade ? "border-[#1e3a8a]" : "border-border",
        docked && "flex flex-wrap gap-x-4 gap-y-0.5 py-1.5 text-[13px] shadow-none [&>div]:mt-0",
      )}
    >
      <div className="text-muted-foreground">{formatClockMs(t || 0)}</div>
      {trade && usd != null && (
        <div className="mt-1 space-y-0.5">
          {fillTimeLabel(trade.fillTimeSource) && (
            <div className="text-muted-foreground">{fillTimeLabel(trade.fillTimeSource)} time</div>
          )}
          <div>
            {(String(trade.outcome) === "down" ? "Down" : "Up")} {String(trade.side || "")}
            {liquidityLabel(trade.liquidity) ? ` · ${liquidityLabel(trade.liquidity)}` : ""}
          </div>
          <div>
            {formatShares(Number(trade.size))} shares · {formatMoney(usd)}
          </div>
          <div>@ {(Number(trade.price) * 100).toFixed(1)}¢</div>
          {fill != null && tradeOutcome(trade) !== view && (
            <div>On this chart {cents(fill)}</div>
          )}
          {typeof trade.alignedDeltaMs === "number" && Math.abs(trade.alignedDeltaMs) >= 1000 && (
            <div className="text-muted-foreground">
              Tape time {(Math.abs(trade.alignedDeltaMs) / 1000).toFixed(1)}s
              {trade.alignedDeltaMs > 0 ? " before" : " after"} Data API
            </div>
          )}
        </div>
      )}
      <div>Mid {cents(quote.mid)}{gap && gap !== "at mid" ? ` · ${gap}` : ""}</div>
      <div>Bid {cents(quote.bestBid)} · Ask {cents(quote.bestAsk)}</div>
      {quote.spread != null && <div>Spread {cents(quote.spread)}</div>}
      {spotPrice != null && (
        <div className="text-violet-600">Spot {formatAssetUsd(spotPrice)}</div>
      )}
      {binancePrice != null && (
        <div className="text-amber-600">Binance {formatAssetUsd(binancePrice)}</div>
      )}
      {coinbasePrice != null && (
        <div className="text-[hsl(var(--coinbase))]">Coinbase {formatAssetUsd(coinbasePrice)}</div>
      )}
      {twapPrice != null && (
        <div className="text-sky-600">TWAP 60s {formatAssetUsd(twapPrice)}</div>
      )}
    </div>
  );
}
