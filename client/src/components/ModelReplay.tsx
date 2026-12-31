import { memo, useEffect, useMemo, useRef, useState, type PointerEvent } from "react";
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

import { downsamplePlot, extendUsdThrough } from "@/lib/chartSampling";
import { cn } from "@/lib/classNames";
import { useIsPhone } from "@/lib/native";
import { Skeleton } from "@/components/ui/skeleton";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { FieldLabel } from "@/components/StrategyParameterFields";

type Outcome = "up" | "down";
type Split = "walk" | "final" | "any";

type MarketsResponse = {
  split: Split;
  splits: { key: Split; label: string; source: string }[];
  days: { day: string; markets: { slug: string; label: string; rows: number; upRate: number | null; downRate: number | null }[] }[];
};

type Quote = { t: number; bestBid: number | null; bestAsk: number | null };
type Prediction = { t: number; tau: number; pUp: number | null; pDown: number | null; yUp: number | null; yDown: number | null; group: "early" | "late" };
type Trade = { t: number; outcome: string; price: number; size: number; side: string };
type UsdPoint = { t: number; price: number | null };

type ModelReplayResponse = {
  market: { slug: string; title: string; startMs: number; endMs: number; chartStartMs: number; chartEndMs: number; openPrice: number | null; closePrice: number | null };
  split: Split;
  modelSource: string;
  role: "training" | "final_test" | "unseen" | null;
  roleNote: string | null;
  featureSource: string | null;
  horizonMs: number;
  quotes: Quote[];
  trades: Trade[];
  twap: UsdPoint[];
  spot: UsdPoint[];
  binance: UsdPoint[];
  coinbase?: UsdPoint[];
  predictions: Prediction[];
  clock: string;
};

type Row = { t: number; bid: number | null; ask: number | null };

const SPLITS: { key: Split; label: string }[] = [
  { key: "walk", label: "Walk-forward · Sep 1–27" },
  { key: "final", label: "Final week · Sep 28–Oct 4" },
  { key: "any", label: "Any market" },
];
const AXIS_TICK = { fontSize: 10, fill: "hsl(var(--muted-foreground))", fontFamily: "monospace" } as const;
const USD_TICK = { fontSize: 10, fill: "hsl(var(--muted-foreground))", fontFamily: "monospace" } as const;
const MIN_ZOOM_MS = 2_000;
const PLOT_POINTS = 1600;
const HIGHLIGHT = "#dc2626";
const BID_COLOR = "#10b981";
const ASK_COLOR = "#f43f5e";

async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url);
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.error || `Request failed (${res.status})`);
  return body as T;
}

function cents(value: number | null | undefined) {
  return value == null || !Number.isFinite(value) ? null : value * 100;
}

function fmtCents(value: number | null | undefined) {
  return value == null ? "—" : `${value.toFixed(1)}¢`;
}

function fmtProb(value: number | null | undefined) {
  return value == null ? "—" : `${(value * 100).toFixed(1)}%`;
}

function fmtUsd(value: number | null | undefined) {
  return value == null ? null : `$${value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function fmtClock(t: number, ms = false) {
  const d = new Date(t);
  const base = d.toISOString().slice(11, 19);
  return ms ? `${base}.${String(Math.round(t % 1000)).padStart(3, "0").slice(0, 3)}` : base;
}

function viewQuote(q: Quote, view: Outcome): Row {
  if (view === "up") return { t: q.t, bid: cents(q.bestBid), ask: cents(q.bestAsk) };
  return {
    t: q.t,
    bid: q.bestAsk == null ? null : cents(1 - q.bestAsk),
    ask: q.bestBid == null ? null : cents(1 - q.bestBid),
  };
}

function lowerIndex<T extends { t: number }>(rows: T[], t: number) {
  let lo = 0;
  let hi = rows.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (rows[mid].t < t) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

function nearest<T extends { t: number }>(rows: T[], t: number): T | null {
  if (!rows.length) return null;
  const i = Math.min(rows.length - 1, lowerIndex(rows, t));
  if (i > 0 && Math.abs(rows[i - 1].t - t) <= Math.abs(rows[i].t - t)) return rows[i - 1];
  return rows[i];
}

// Latest row at or before t (as-of), used for the model's decision second.
function asOf<T extends { t: number }>(rows: T[], t: number): T | null {
  const i = lowerIndex(rows, t + 1e-6);
  return i > 0 ? rows[i - 1] : null;
}

function slice<T extends { t: number }>(rows: T[], start: number, end: number) {
  const from = Math.max(0, lowerIndex(rows, start) - 1);
  const to = Math.min(rows.length, lowerIndex(rows, end) + 1);
  return rows.slice(from, to);
}

function clampZoom(start: number, end: number, fullStart: number, fullEnd: number) {
  let s = Math.max(fullStart, Math.min(start, end));
  let e = Math.min(fullEnd, Math.max(start, end));
  if (e - s < MIN_ZOOM_MS) {
    const mid = (s + e) / 2;
    s = Math.max(fullStart, mid - MIN_ZOOM_MS / 2);
    e = Math.min(fullEnd, s + MIN_ZOOM_MS);
  }
  if (e - s > (fullEnd - fullStart) * 0.97) return null;
  return { startMs: s, endMs: e };
}

// Plot rectangle (recharts grid) relative to the chart container.
function plotBox(container: HTMLElement) {
  const box = container.getBoundingClientRect();
  const grid = container.querySelector<SVGGraphicsElement>(".recharts-cartesian-grid");
  const r = grid?.getBoundingClientRect();
  if (r && r.width > 1) return { left: r.left - box.left, top: r.top - box.top, width: r.width, height: r.height };
  return { left: 52, top: 22, width: Math.max(1, box.width - 120), height: Math.max(1, box.height - 50) };
}

function ToggleButton({ on, onClick, children, color, disabled, title }: {
  on: boolean; onClick: () => void; children: React.ReactNode; color: string; disabled?: boolean; title?: string;
}) {
  return (
    <button
      type="button"
      disabled={disabled}
      title={title}
      onClick={onClick}
      aria-pressed={on}
      className={cn(
        "px-2.5 py-1 text-[10px] font-bold font-mono uppercase border",
        on && !disabled ? "text-white" : "border-border text-muted-foreground hover:text-foreground",
        disabled && "cursor-not-allowed opacity-40 hover:text-muted-foreground",
      )}
      style={on && !disabled ? { background: color, borderColor: color } : undefined}
    >
      {children}
    </button>
  );
}

type Hover = { t: number; x: number; y: number };

const COINBASE_COLOR = "hsl(var(--coinbase))";

const ModelPlot = memo(function ModelPlot({
  rows, trades, spot, twap, binance, coinbase, xStart, xEnd, yDomain, usdDomain, showBid, showAsk, showSpot, showTwap, showBinance, showCoinbase, startMs, endMs,
  brush, showUsd,
}: {
  rows: Row[]; trades: Array<Trade & { y: number | null }>; spot: UsdPoint[]; twap: UsdPoint[]; binance: UsdPoint[]; coinbase: UsdPoint[];
  xStart: number; xEnd: number; yDomain: [number, number]; usdDomain: [number | "auto", number | "auto"];
  showBid: boolean; showAsk: boolean; showSpot: boolean; showTwap: boolean; showBinance: boolean; showCoinbase: boolean; startMs: number; endMs: number;
  brush: { start: number; end: number } | null; showUsd: boolean;
}) {
  const ticks = useMemo(() => Array.from({ length: 5 }, (_, i) => xStart + (i * (xEnd - xStart)) / 4), [xStart, xEnd]);
  return (
    <ResponsiveContainer width="100%" height="100%">
      <ComposedChart data={rows} margin={{ top: 10, right: showUsd ? 4 : 16, left: 0, bottom: 4 }}>
        <CartesianGrid vertical={false} strokeDasharray="2 4" stroke="hsl(var(--border) / 0.3)" fill="transparent" />
        <XAxis dataKey="t" type="number" scale="linear" domain={[xStart, xEnd]} ticks={ticks} interval={0}
          allowDataOverflow tickFormatter={(v) => fmtClock(Number(v))} tick={AXIS_TICK} />
        <YAxis yAxisId="option" domain={yDomain} tickFormatter={(v) => `${v}¢`} tick={AXIS_TICK} width={40} allowDataOverflow />
        {showUsd && (
          <YAxis yAxisId="usd" orientation="right" domain={usdDomain} width={56} allowDataOverflow tick={USD_TICK}
            tickFormatter={(v) => `$${Math.round(Number(v)).toLocaleString("en-US")}`} />
        )}
        <ReferenceLine yAxisId="option" x={startMs} stroke="hsl(var(--foreground))" strokeOpacity={0.45} strokeDasharray="4 4" />
        <ReferenceLine yAxisId="option" x={endMs} stroke="hsl(var(--foreground))" strokeOpacity={0.45} strokeDasharray="4 4" />
        <ReferenceLine yAxisId="option" x={endMs - 60_000} stroke="hsl(var(--muted-foreground))" strokeOpacity={0.5}
          strokeDasharray="2 4" label={{ value: "model window ends (60 s)", fill: "hsl(var(--muted-foreground))", fontSize: 10, position: "insideBottomLeft" }} />
        {showBid && (
          <Line yAxisId="option" type="stepAfter" dataKey="bid" stroke={BID_COLOR} strokeWidth={1.5} dot={false}
            activeDot={false} connectNulls={false} isAnimationActive={false} name="bid" />
        )}
        {showAsk && (
          <Line yAxisId="option" type="stepAfter" dataKey="ask" stroke={ASK_COLOR} strokeWidth={1.5} dot={false}
            activeDot={false} connectNulls={false} isAnimationActive={false} name="ask" />
        )}
        {showSpot && spot.length > 0 && (
          <Line yAxisId="usd" type="linear" data={spot} dataKey="price" stroke="#7c3aed" strokeWidth={1.5} dot={false}
            activeDot={false} isAnimationActive={false} name="spot" />
        )}
        {showBinance && binance.length > 0 && (
          <Line yAxisId="usd" type="linear" data={binance} dataKey="price" stroke="#d97706" strokeWidth={1.5} dot={false}
            activeDot={false} isAnimationActive={false} name="binance" />
        )}
        {showCoinbase && coinbase.length > 0 && (
          <Line yAxisId="usd" type="linear" data={coinbase} dataKey="price" stroke={COINBASE_COLOR} strokeWidth={1.5} dot={false}
            activeDot={false} isAnimationActive={false} name="coinbase" />
        )}
        {showTwap && twap.length > 0 && (
          <Line yAxisId="usd" type="linear" data={twap} dataKey="price" stroke="#0284c7" strokeWidth={1.5} dot={false}
            activeDot={false} isAnimationActive={false} name="twap" />
        )}
        {trades.length > 0 && (
          <Scatter yAxisId="option" data={trades} dataKey="y" isAnimationActive={false} name="trades"
            shape={(props: any) => (
              <circle cx={props.cx} cy={props.cy} r={1.75} fill="hsl(var(--foreground))" fillOpacity={0.3} />
            )} />
        )}
        {brush && Math.abs(brush.end - brush.start) > 0 && (
          <ReferenceArea yAxisId="option" x1={Math.min(brush.start, brush.end)} x2={Math.max(brush.start, brush.end)}
            stroke="hsl(var(--foreground))" strokeOpacity={0.2} fill="hsl(var(--foreground))" fillOpacity={0.08} />
        )}
      </ComposedChart>
    </ResponsiveContainer>
  );
});

export default function ModelReplay({ active }: { active: boolean }) {
  const isPhone = useIsPhone();
  const [split, setSplit] = useState<Split>("final");
  const [day, setDay] = useState<string>("");
  const [slug, setSlug] = useState<string>("");
  const [view, setView] = useState<Outcome>("up");
  const [showBid, setShowBid] = useState(true);
  const [showAsk, setShowAsk] = useState(true);
  const [showSpot, setShowSpot] = useState(false);
  const [showBinance, setShowBinance] = useState(false);
  const [showCoinbase, setShowCoinbase] = useState(false);
  const [showTwap, setShowTwap] = useState(false);
  const [showTrades, setShowTrades] = useState(true);
  const [zoom, setZoom] = useState<{ startMs: number; endMs: number } | null>(null);
  const [brush, setBrush] = useState<{ start: number; end: number } | null>(null);
  const [hover, setHover] = useState<Hover | null>(null);
  const chartRef = useRef<HTMLDivElement>(null);
  const brushRef = useRef<{ start: number; end: number } | null>(null);
  const dragged = useRef(false);

  const markets = useQuery<MarketsResponse>({
    queryKey: ["modelReplayMarkets", split],
    queryFn: () => getJson(`/api/model-replay/markets?split=${split}`),
    enabled: active,
    staleTime: 5 * 60_000,
  });

  useEffect(() => {
    const days = markets.data?.days ?? [];
    if (!days.length) return;
    const d = days.find((x) => x.day === day) ?? (split === "any" ? days[days.length - 1] : days[0]);
    if (d.day !== day) setDay(d.day);
    if (!d.markets.some((m) => m.slug === slug)) setSlug(d.markets[Math.min(d.markets.length - 1, 144)]?.slug ?? "");
  }, [markets.data, day, slug, split]);

  const slugListed = (markets.data?.split === split) && (markets.data?.days ?? []).some((d) => d.markets.some((m) => m.slug === slug));
  const replay = useQuery<ModelReplayResponse>({
    queryKey: ["modelReplay", split, slug],
    queryFn: () => getJson(`/api/model-replay/market?split=${split}&slug=${encodeURIComponent(slug)}`),
    enabled: active && !!slug && slugListed,
    staleTime: 5 * 60_000,
  });

  useEffect(() => {
    setZoom(null);
    setHover(null);
  }, [slug, split]);

  const data = replay.data;
  const rows = useMemo(() => (data?.quotes ?? []).map((q) => viewQuote(q, view)), [data, view]);
  const preds = data?.predictions ?? [];
  const fullStart = data?.market.chartStartMs ?? 0;
  const fullEnd = data?.market.chartEndMs ?? 1;
  const xStart = zoom?.startMs ?? fullStart;
  const xEnd = zoom?.endMs ?? fullEnd;
  const hasSpot = (data?.spot.length ?? 0) > 0;
  const hasBinance = (data?.binance?.length ?? 0) > 0;
  const hasCoinbase = (data?.coinbase?.length ?? 0) > 0;
  const hasTwap = (data?.twap.length ?? 0) > 0;
  const showUsd = (showSpot && hasSpot) || (showBinance && hasBinance) || (showCoinbase && hasCoinbase) || (showTwap && hasTwap);

  const plotRows = useMemo(() => downsamplePlot(slice(rows, xStart, xEnd), PLOT_POINTS, new Set(),
    (r) => r.bid ?? r.ask), [rows, xStart, xEnd]);
  const tradePoints = useMemo(() => !showTrades ? [] : (data?.trades ?? [])
    .filter((tr) => tr.t >= xStart && tr.t <= xEnd)
    .map((tr) => ({ ...tr, y: cents(tr.outcome === view ? tr.price : 1 - tr.price) })), [data, view, xStart, xEnd, showTrades]);
  const spotPlot = useMemo(() => showSpot ? extendUsdThrough(slice(data?.spot ?? [], xStart, xEnd), xEnd) : [], [data, showSpot, xStart, xEnd]);
  const binancePlot = useMemo(() => showBinance ? extendUsdThrough(slice(data?.binance ?? [], xStart, xEnd), xEnd) : [], [data, showBinance, xStart, xEnd]);
  const coinbasePlot = useMemo(() => showCoinbase ? extendUsdThrough(slice(data?.coinbase ?? [], xStart, xEnd), xEnd) : [], [data, showCoinbase, xStart, xEnd]);
  const twapPlot = useMemo(() => showTwap ? extendUsdThrough(slice(data?.twap ?? [], xStart, xEnd), xEnd) : [], [data, showTwap, xStart, xEnd]);

  const yDomain = useMemo<[number, number]>(() => {
    if (!zoom) return [0, 100];
    const vals: number[] = [];
    for (const r of slice(rows, zoom.startMs, zoom.endMs)) {
      if (showBid && r.bid != null) vals.push(r.bid);
      if (showAsk && r.ask != null) vals.push(r.ask);
    }
    if (!vals.length) return [0, 100];
    let lo = Math.max(0, Math.floor(Math.min(...vals) - 3));
    let hi = Math.min(100, Math.ceil(Math.max(...vals) + 3));
    if (hi - lo < 6) { lo = Math.max(0, lo - 3); hi = Math.min(100, hi + 3); }
    return [lo, hi];
  }, [zoom, rows, showBid, showAsk]);

  const usdDomain = useMemo<[number | "auto", number | "auto"]>(() => {
    const vals = [...spotPlot, ...binancePlot, ...coinbasePlot, ...twapPlot].map((p) => p.price).filter((v): v is number => v != null && Number.isFinite(v));
    if (!vals.length) return ["auto", "auto"];
    const lo = Math.min(...vals), hi = Math.max(...vals), pad = Math.max((hi - lo) * 0.08, 1);
    return [lo - pad, hi + pad];
  }, [spotPlot, binancePlot, coinbasePlot, twapPlot]);

  useEffect(() => {
    const el = chartRef.current;
    if (!el || !data) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const box = plotBox(el);
      const rect = el.getBoundingClientRect();
      const frac = Math.min(1, Math.max(0, (event.clientX - rect.left - box.left) / box.width));
      const span = xEnd - xStart;
      const next = event.deltaY > 0 ? span * 1.25 : span / 1.25;
      const center = xStart + frac * span;
      setZoom(clampZoom(center - next * frac, center + next * (1 - frac), fullStart, fullEnd));
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [data, xStart, xEnd, fullStart, fullEnd]);

  const timeAt = (clientX: number) => {
    const el = chartRef.current!;
    const box = plotBox(el);
    const rect = el.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (clientX - rect.left - box.left) / box.width));
    return xStart + frac * (xEnd - xStart);
  };

  const onDown = (e: PointerEvent<HTMLDivElement>) => {
    // Phones: a finger scrubs the hover readout; drag-to-zoom stays for the mouse.
    if (isPhone && e.pointerType !== "mouse") {
      onMove(e);
      return;
    }
    if (e.button !== 0 || !chartRef.current) return;
    const t = timeAt(e.clientX);
    brushRef.current = { start: t, end: t };
    dragged.current = false;
    setBrush(brushRef.current);
    setHover(null);
    e.currentTarget.setPointerCapture(e.pointerId);
  };
  const onMove = (e: PointerEvent<HTMLDivElement>) => {
    if (!chartRef.current) return;
    const t = timeAt(e.clientX);
    if (brushRef.current) {
      if (Math.abs(t - brushRef.current.start) >= 300) dragged.current = true;
      brushRef.current = { start: brushRef.current.start, end: t };
      setBrush(brushRef.current);
      return;
    }
    const q = nearest(rows, t);
    if (!q) { setHover(null); return; }
    const rect = chartRef.current.getBoundingClientRect();
    setHover({ t: q.t, x: e.clientX - rect.left, y: e.clientY - rect.top });
  };
  const onUp = () => {
    const b = brushRef.current;
    brushRef.current = null;
    if (b && dragged.current && Math.abs(b.end - b.start) >= MIN_ZOOM_MS) setZoom(clampZoom(b.start, b.end, fullStart, fullEnd));
    setBrush(null);
    dragged.current = false;
  };

  const dayMarkets = markets.data?.days.find((d) => d.day === day)?.markets ?? [];

  return (
    <div className="space-y-4">
      <div className="max-w-7xl mx-auto px-3 sm:px-6 lg:px-8">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-end">
          <div className="space-y-1.5">
            <FieldLabel>Dataset split</FieldLabel>
            <div className="flex rounded overflow-hidden border border-border h-9">
              {SPLITS.map((s) => (
                <button key={s.key} type="button" onClick={() => setSplit(s.key)} aria-pressed={split === s.key}
                  className={cn("px-3 text-xs font-medium", split === s.key ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground")}>
                  {s.label}
                </button>
              ))}
            </div>
          </div>
          <div className="space-y-1.5 w-full lg:w-44">
            <FieldLabel>Day (UTC)</FieldLabel>
            <Select value={day} onValueChange={(v) => { setDay(v); setSlug(""); }}>
              <SelectTrigger className="font-mono" data-testid="select-model-day"><SelectValue placeholder="Day" /></SelectTrigger>
              <SelectContent>
                {(markets.data?.days ?? []).map((d) => <SelectItem key={d.day} value={d.day} className="font-mono">{d.day}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5 w-full lg:w-80">
            <FieldLabel>Market</FieldLabel>
            <Select value={slug} onValueChange={setSlug}>
              <SelectTrigger className="font-mono" data-testid="select-model-market"><SelectValue placeholder="Market" /></SelectTrigger>
              <SelectContent className="max-h-80">
                {dayMarkets.map((m) => (
                  <SelectItem key={m.slug} value={m.slug} className="font-mono">
                    {m.upRate == null && m.downRate == null ? m.label : `${m.label} · target hit: Up ${fmtProb(m.upRate)} · Down ${fmtProb(m.downRate)}`}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
        </div>
        {markets.error instanceof Error && <p className="mt-2 text-sm text-destructive" role="alert">{markets.error.message}</p>}
      </div>

      <div className="px-4 sm:px-6 lg:px-8 2xl:px-12">
        <div className="flex h-full min-w-0 flex-col rounded-xl border border-border bg-card">
          {replay.isFetching && !data ? (
            <div className="p-8 space-y-3">
              {split === "any" && <p className="text-sm text-muted-foreground">Building features and scoring this market…</p>}
              <Skeleton className="h-72" />
            </div>
          ) : replay.error instanceof Error ? (
            <div className="p-8 text-sm text-muted-foreground" role="alert">{replay.error.message}</div>
          ) : !data ? (
            <div className="p-8 text-sm text-muted-foreground">Select a market.</div>
          ) : (
            <>
              <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3 border-b border-border">
                <div>
                  <div className="text-sm font-medium">{data.market.title}</div>
                  <div className="font-mono text-[11px] text-muted-foreground">{data.market.slug}</div>
                  <div className="mt-1 flex flex-wrap gap-x-3 font-mono text-xs">
                    {data.market.openPrice != null && <span><span className="mr-1 text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Open</span>{fmtUsd(data.market.openPrice)}</span>}
                    {data.market.closePrice != null && <span><span className="mr-1 text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Close</span>{fmtUsd(data.market.closePrice)}</span>}
                    <span className="text-muted-foreground">{data.quotes.length.toLocaleString()} quote rows · {data.trades.length.toLocaleString()} trades</span>
                  </div>
                  {data.roleNote && (
                    <div className={cn("mt-1 inline-block rounded border px-2 py-0.5 text-[11px]",
                      data.role === "training" ? "border-amber-500/40 bg-amber-500/10 text-amber-600 dark:text-amber-400" : "border-border text-muted-foreground")}>
                      {data.roleNote}
                    </div>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <div className="flex rounded overflow-hidden border border-border">
                    {(["up", "down"] as const).map((side) => (
                      <button key={side} type="button" onClick={() => setView(side)}
                        className={cn("px-2.5 py-1 text-[10px] font-bold font-mono uppercase",
                          view === side ? (side === "up" ? "bg-emerald-500 text-white" : "bg-red-500 text-white") : "text-muted-foreground hover:text-foreground")}>
                        {side}
                      </button>
                    ))}
                  </div>
                  <ToggleButton on={showBid} onClick={() => setShowBid((v) => !v)} color={BID_COLOR}>Bid</ToggleButton>
                  <ToggleButton on={showAsk} onClick={() => setShowAsk((v) => !v)} color={ASK_COLOR}>Ask</ToggleButton>
                  <ToggleButton on={showSpot} onClick={() => setShowSpot((v) => !v)} color="#7c3aed" disabled={!hasSpot}
                    title={hasSpot ? "Overlay Chainlink spot" : "No spot data for this market"}>Spot</ToggleButton>
                  <ToggleButton on={showBinance} onClick={() => setShowBinance((v) => !v)} color="#d97706" disabled={!hasBinance}
                    title={hasBinance ? "Overlay Binance spot" : "No Binance spot for this market"}>Binance</ToggleButton>
                  <ToggleButton on={showCoinbase} onClick={() => setShowCoinbase((v) => !v)} color={COINBASE_COLOR} disabled={!hasCoinbase}
                    title={hasCoinbase ? "Overlay Coinbase spot" : "No Coinbase spot for this market"}>Coinbase</ToggleButton>
                  <ToggleButton on={showTwap} onClick={() => setShowTwap((v) => !v)} color="#0284c7" disabled={!hasTwap}
                    title={hasTwap ? "Overlay Chainlink TWAP 60s" : "No TWAP data for this market"}>TWAP 60s</ToggleButton>
                  <ToggleButton on={showTrades} onClick={() => setShowTrades((v) => !v)} color="#475569">Trades</ToggleButton>
                  {zoom && (
                    <button type="button" onClick={() => setZoom(null)}
                      className="px-2.5 py-1 text-[10px] font-bold font-mono uppercase border border-border text-muted-foreground hover:text-foreground">
                      Reset zoom
                    </button>
                  )}
                </div>
              </div>
              <div
                ref={chartRef}
                className="relative h-[300px] sm:h-[420px] p-3 select-none touch-pan-y sm:touch-none cursor-crosshair"
                onPointerDown={onDown}
                onPointerMove={onMove}
                onPointerUp={onUp}
                onPointerCancel={onUp}
                onPointerLeave={() => { if (!brushRef.current && !isPhone) setHover(null); }}
                onDoubleClick={() => { setZoom(null); setBrush(null); setHover(null); }}
              >
                <ModelPlot rows={plotRows} trades={tradePoints} spot={spotPlot} twap={twapPlot} binance={binancePlot} coinbase={coinbasePlot} xStart={xStart} xEnd={xEnd}
                  yDomain={yDomain} usdDomain={usdDomain} showBid={showBid} showAsk={showAsk} showSpot={showSpot && hasSpot}
                  showBinance={showBinance && hasBinance} showCoinbase={showCoinbase && hasCoinbase}
                  showTwap={showTwap && hasTwap} startMs={data.market.startMs} endMs={data.market.endMs} brush={brush} showUsd={showUsd} />
                {hover && !brush && chartRef.current && (
                  <HoverOverlay container={chartRef.current} hover={hover} rows={rows} preds={preds} quotes={data.quotes}
                    horizonMs={data.horizonMs} xStart={xStart} xEnd={xEnd} yDomain={yDomain} showBid={showBid} showAsk={showAsk} view={view}
                    spot={spotPlot} twap={twapPlot} binance={binancePlot} coinbase={coinbasePlot} />
                )}
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

function HoverOverlay({ container, hover, rows, preds, quotes, horizonMs, xStart, xEnd, yDomain, showBid, showAsk, view, spot, twap, binance, coinbase }: {
  container: HTMLElement; hover: Hover; rows: Row[]; preds: Prediction[]; quotes: Quote[]; horizonMs: number;
  xStart: number; xEnd: number; yDomain: [number, number]; showBid: boolean; showAsk: boolean; view: Outcome;
  spot: UsdPoint[]; twap: UsdPoint[]; binance: UsdPoint[]; coinbase: UsdPoint[];
}) {
  const box = plotBox(container);
  const X = (t: number) => box.left + ((t - xStart) / (xEnd - xStart)) * box.width;
  const Y = (v: number) => box.top + (1 - (v - yDomain[0]) / (yDomain[1] - yDomain[0])) * box.height;
  const t0 = hover.t;
  const t1 = t0 + horizonMs;
  const x0 = Math.max(box.left, X(t0));
  const x1 = Math.min(box.left + box.width, X(t1));

  // Red step segments for the 10 s after the hovered quote.
  const seg = (key: "bid" | "ask") => {
    const i0 = Math.max(0, lowerIndex(rows, t0));
    const i1 = lowerIndex(rows, t1 + 1e-6);
    const pts: string[] = [];
    let prev: number | null = null;
    for (let i = i0; i < Math.max(i1, i0 + 1) && i < rows.length; i++) {
      const v = rows[i][key];
      const xa = X(Math.max(t0, rows[i].t));
      const xb = X(Math.min(t1, i + 1 < rows.length ? rows[i + 1].t : t1));
      if (v == null) { prev = null; continue; }
      const y = Y(Math.min(yDomain[1], Math.max(yDomain[0], v)));
      pts.push(`${prev == null ? "M" : "L"}${xa.toFixed(1)},${y.toFixed(1)}L${xb.toFixed(1)},${y.toFixed(1)}`);
      prev = v;
    }
    return pts.join("");
  };

  const quote = nearest(quotes, t0);
  const spotPrice = nearest(spot, t0)?.price;
  const binancePrice = nearest(binance, t0)?.price;
  const coinbasePrice = nearest(coinbase, t0)?.price;
  const twapPrice = nearest(twap, t0)?.price;
  const up = quote ? viewQuote(quote, "up") : null;
  const down = quote ? viewQuote(quote, "down") : null;
  const pred = asOf(preds, t0);
  const inWindow = pred != null && t0 - pred.t < 1000;
  const cls = (y: number | null | undefined) => (y == null ? "—" : y === 1 ? "1 (target reached)" : "0");

  return (
    <>
      <svg className="pointer-events-none absolute inset-0 z-[6]" width="100%" height="100%">
        <rect x={x0} y={box.top} width={Math.max(0, x1 - x0)} height={box.height} fill={HIGHLIGHT} fillOpacity={0.12} />
        <line x1={X(t0)} x2={X(t0)} y1={box.top} y2={box.top + box.height} stroke={HIGHLIGHT} strokeWidth={1} />
        {showBid && <path d={seg("bid")} fill="none" stroke={HIGHLIGHT} strokeWidth={2.5} />}
        {showAsk && <path d={seg("ask")} fill="none" stroke={HIGHLIGHT} strokeWidth={2.5} />}
      </svg>
      <div className="pointer-events-none absolute z-10" style={{ left: hover.x, top: Math.max(8, hover.y - 12), transform: "translate(-100%, 0) translateX(-14px)" }}>
        <div className="rounded border border-border bg-card px-3 py-2 font-mono text-xs shadow-md min-w-[230px]">
          <div className="text-muted-foreground">{fmtClock(t0, true)} UTC</div>
          <div className="mt-1 grid grid-cols-[auto_1fr_1fr] gap-x-3 gap-y-0.5">
            <span />
            <span className="text-[10px] uppercase tracking-widest text-muted-foreground">Bid</span>
            <span className="text-[10px] uppercase tracking-widest text-muted-foreground">Ask</span>
            <span className={cn("font-bold", view === "up" && "underline")}>Up</span>
            <span>{fmtCents(up?.bid)}</span><span>{fmtCents(up?.ask)}</span>
            <span className={cn("font-bold", view === "down" && "underline")}>Down</span>
            <span>{fmtCents(down?.bid)}</span><span>{fmtCents(down?.ask)}</span>
          </div>
          {(spotPrice != null || binancePrice != null || coinbasePrice != null || twapPrice != null) && (
            <div className="mt-1">
              {spotPrice != null && <div className="text-violet-600">Spot {fmtUsd(spotPrice)}</div>}
              {binancePrice != null && <div className="text-amber-600">Binance {fmtUsd(binancePrice)}</div>}
              {coinbasePrice != null && <div className="text-[hsl(var(--coinbase))]">Coinbase {fmtUsd(coinbasePrice)}</div>}
              {twapPrice != null && <div className="text-sky-600">TWAP 60s {fmtUsd(twapPrice)}</div>}
            </div>
          )}
          <div className="mt-2 border-t border-border pt-1.5">
            {inWindow && pred ? (
              <>
                <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
                  {pred.group === "late" ? "Last-60 s model" : "First-4-min model"} at {fmtClock(pred.t, true)} · {pred.tau} s to expiry
                </div>
                <div className="mt-0.5 grid grid-cols-[auto_1fr_1fr] gap-x-3 gap-y-0.5">
                  <span />
                  <span className="text-[10px] uppercase tracking-widest text-muted-foreground">P(10 s)</span>
                  <span className="text-[10px] uppercase tracking-widest text-muted-foreground">Target</span>
                  <span className="font-bold">Up</span><span className="font-semibold">{fmtProb(pred.pUp)}</span><span>{cls(pred.yUp)}</span>
                  <span className="font-bold">Down</span><span className="font-semibold">{fmtProb(pred.pDown)}</span><span>{cls(pred.yDown)}</span>
                </div>
              </>
            ) : (
              <div className="text-muted-foreground">No model output here. The models cover 300 to 10 s before expiry{preds.some((p) => p.group === "late") ? "" : " (300 to 61 s in this split)"}, and only seconds with a fresh two-sided book.</div>
            )}
          </div>
        </div>
      </div>
    </>
  );
}
