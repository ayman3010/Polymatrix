import { useEffect, useId, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Area, AreaChart, CartesianGrid, ReferenceDot, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Maximize2 } from "lucide-react";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import apiClient, { type BotLivePnl } from "@/lib/apiClient";
import { NumberTicker } from "@/components/beui/number-ticker";
import { type BotData, botDisplayName, formatPnl, openPnlTitle } from "@/components/BotCard";

const HOUR = 3_600_000;
// Range chips, shortest first. null = the whole history.
export const RANGES = [
  ["1H", HOUR],
  ["2H", 2 * HOUR],
  ["6H", 6 * HOUR],
  ["12H", 12 * HOUR],
  ["1D", 24 * HOUR],
  ["1W", 7 * 24 * HOUR],
  ["All", null],
] as const;
export type Range = (typeof RANGES)[number][0];
type Split = { pnl: number; trading: number; fees: number; rebates: number };
type HistoryPoint = Split & { time: number; estimated?: boolean };
// pnl/trading/fees/rebates are the plotted values (rebased to $0 at the start of a short range).
// solid is the line while the bot is running. gap is the same value drawn dashed across a pause.
// cum keeps the all-time cumulative values up to the point, for the tooltip.
type PlotPoint = HistoryPoint & { solid: number | null; gap: number | null; cum?: Split };
type RunInterval = { start: number; stop: number | null };

function segmentIsActive(runs: RunInterval[], from: number, to: number) {
  return runs.some((run) => run.start <= from && (run.stop == null || run.stop >= to));
}

function valueAt(history: HistoryPoint[], time: number): HistoryPoint {
  let found: HistoryPoint | undefined;
  for (const point of history) {
    if (point.time <= time) found = point;
    else break;
  }
  if (!found) return { time, pnl: 0, trading: 0, fees: 0, rebates: 0, estimated: false };
  return {
    time,
    pnl: found.pnl,
    trading: found.trading,
    fees: found.fees,
    rebates: found.rebates,
    estimated: found.time === time ? found.estimated : false,
  };
}

function dateLabel(time: number) {
  return new Date(time).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

// The range can be held by the parent (the bot page sets its outcome and stat tiles to it).
// `live` adds the open fills at the market: a dashed step at now from the settled curve to the total.
export function BotPnlChart({ bot, enabled = true, range: rangeProp, onRangeChange, live = null, liveStale = false }: {
  bot: BotData;
  enabled?: boolean;
  range?: Range;
  onRangeChange?: (range: Range) => void;
  live?: BotLivePnl | null;
  liveStale?: boolean;
}) {
  const [ownRange, setOwnRange] = useState<Range>("All");
  const range = rangeProp ?? ownRange;
  const setRange = (next: Range) => {
    setOwnRange(next);
    onRangeChange?.(next);
  };
  const [expanded, setExpanded] = useState(false);
  const [hovered, setHovered] = useState<PlotPoint | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const gradientId = `bot-pnl-${useId().replace(/:/g, "")}`;
  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ["bot-pnl", bot.strat_instance_id],
    queryFn: () => apiClient.getBotPnl(bot.strat_instance_id),
    enabled,
    refetchInterval: enabled && (bot.is_active === 1 || bot.unresolved_markets > 0) ? 30_000 : false,
  });

  useEffect(() => {
    setNow(Date.now());
    if (!enabled) return;
    const timer = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, [bot.strat_instance_id, enabled]);

  const history = useMemo<HistoryPoint[]>(() => (data?.points ?? [])
    .map((point) => ({
      time: Date.parse(point.at),
      pnl: point.pnl,
      trading: point.trading ?? point.pnl,
      fees: point.fees ?? 0,
      rebates: point.rebates ?? 0,
      estimated: point.estimated,
    }))
    .filter((point) => Number.isFinite(point.time) && Number.isFinite(point.pnl))
    .sort((a, b) => a.time - b.time), [data]);
  const runs = useMemo<RunInterval[]>(() => (data?.runs ?? [])
    .map((run) => ({
      start: Date.parse(run.started_at),
      stop: run.stopped_at == null ? null : Date.parse(run.stopped_at),
    }))
    .filter((run) => Number.isFinite(run.start) && (run.stop == null || (Number.isFinite(run.stop) && run.stop >= run.start)))
    .sort((a, b) => a.start - b.start), [data]);
  const hasSettlements = history.length > 1;
  const latest = history.at(-1);
  const span = RANGES.find(([key]) => key === range)?.[1] ?? null;
  // A running bot keeps a flat line out to now. A paused bot ends at its stop, not at today.
  const extendToNow = runs.length > 0 ? runs.some((run) => run.stop == null) : bot.is_active === 1;
  const plotted = useMemo(() => {
    if (!hasSettlements) return [];
    const times = new Set(history.map((point) => point.time));
    for (const run of runs) {
      times.add(run.start);
      if (run.stop != null) times.add(run.stop);
    }
    const lastActivity = Math.max.apply(null, Array.from(times));
    // Short ranges count back from the stop while the bot is paused, and from now while it is running.
    const end = extendToNow ? Math.max(now, lastActivity) : lastActivity;
    if (extendToNow && now > lastActivity) times.add(now);
    let rows: PlotPoint[] = Array.from(times).filter((time) => Number.isFinite(time)).sort((a, b) => a - b).map((time) => ({
      ...valueAt(history, time),
      solid: null,
      gap: null,
    }));
    if (span != null) {
      const start = Math.max(end - span, history[0].time);
      rows = [{ ...valueAt(history, start), solid: null, gap: null }, ...rows.filter((point) => point.time > start && point.time <= end)];
    }
    // Each segment is its own pair of points. Sharing one point between a solid segment and a
    // dashed one would let stepAfter carry the solid stroke across the pause.
    if (rows.length === 1) {
      rows[0].solid = rows[0].pnl;
    } else {
      const segments: PlotPoint[] = [];
      for (let index = 0; index < rows.length - 1; index += 1) {
        const active = runs.length > 0 ? segmentIsActive(runs, rows[index].time, rows[index + 1].time) : true;
        const key = active ? "solid" : "gap";
        for (const point of [rows[index], rows[index + 1]]) {
          segments.push({ ...point, solid: null, gap: null, [key]: point.pnl });
        }
      }
      rows = segments;
    }
    const base = span == null ? { pnl: 0, trading: 0, fees: 0, rebates: 0 } : rows[0];
    const diff = (value: number, from: number) => Math.round((value - from) * 1e6) / 1e6;
    return rows.map((point) => ({
      ...point,
      cum: { pnl: point.pnl, trading: point.trading, fees: point.fees, rebates: point.rebates },
      pnl: diff(point.pnl, base.pnl),
      trading: diff(point.trading, base.trading),
      fees: diff(point.fees, base.fees),
      rebates: diff(point.rebates, base.rebates),
      solid: point.solid == null ? null : diff(point.solid, base.pnl),
      gap: point.gap == null ? null : diff(point.gap, base.pnl),
    }));
  }, [history, runs, hasSettlements, span, now, extendToNow]);
  const shown = span == null ? latest : plotted.at(-1);
  // On hover, the header shows the P&L from the range start to the hovered date
  // (cumulative since the bot's start when the range is All).
  const readout = hovered ?? shown;
  const open = live && live.open_fills > 0 ? live.unrealized : null;
  const settledEnd = plotted.at(-1);
  const total = (readout?.pnl ?? 0) + (hovered == null && open != null ? open : 0);
  const color = total < 0 ? "#fb7185" : "#34d399";

  const body = (large: boolean) => (
    <div className={large ? "h-[min(62vh,520px)] pt-4" : "h-[210px] pt-3"}>
      {isLoading ? (
        <div className="h-full flex items-center justify-center text-xs text-muted-foreground">Loading performance…</div>
      ) : isError ? (
        <div className="h-full flex items-center justify-center gap-1 text-xs text-muted-foreground">
          Could not load P&L history.
          <button type="button" className="text-sky-400 underline" onClick={() => refetch()}>Retry</button>
        </div>
      ) : !hasSettlements ? (
        <div className="h-full flex items-center justify-center text-center text-xs text-muted-foreground px-4">
          No resolved fills yet. The curve appears after a market resolves.
        </div>
      ) : (
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart
            data={plotted}
            margin={{ top: 12, right: 12, bottom: 0, left: -12 }}
            onMouseMove={(state) => setHovered((state?.activePayload?.[0]?.payload as PlotPoint | undefined) ?? null)}
            onMouseLeave={() => setHovered(null)}
          >
            <defs><linearGradient id={`${gradientId}-${large ? "large" : "inline"}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={color} stopOpacity={0.24} />
              <stop offset="100%" stopColor={color} stopOpacity={0} />
            </linearGradient></defs>
            <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="3 5" vertical={false} />
            <XAxis dataKey="time" type="number" domain={["dataMin", "dataMax"]} tickFormatter={(time: number) => span != null && span <= 24 * HOUR ? new Date(time).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) : dateLabel(time)} tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 10 }} axisLine={false} tickLine={false} minTickGap={28} />
            <YAxis tickFormatter={(value: number) => `$${value}`} tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 10 }} axisLine={false} tickLine={false} width={48} />
            <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" strokeDasharray="4 4" />
            <Tooltip content={({ active, payload }) => {
              const point = payload?.[0]?.payload as PlotPoint | undefined;
              return active && point ? (
                <div className="rounded-md border border-border bg-popover p-2.5 shadow-xl text-[11px] font-mono flex flex-col gap-1">
                  <strong>{new Date(point.time).toLocaleString(undefined, { month: "numeric", day: "numeric", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3, hourCycle: "h23" })}</strong>
                  <span>{range === "All" ? "P&L to date" : `P&L in ${range}`} {formatPnl(point.pnl)}</span>
                  <span className="text-muted-foreground">Trading {formatPnl(point.trading)} · Fees {formatPnl(point.fees)} · Rebates {formatPnl(point.rebates)}</span>
                  {range !== "All" && <span className="text-muted-foreground">All time {formatPnl(point.cum?.pnl ?? point.pnl)}</span>}
                  {point.gap != null && point.solid == null && <span>Paused</span>}
                  {point.estimated && <span>Settlement time estimated</span>}
                </div>
              ) : null;
            }} />
            <Area type="stepAfter" dataKey="solid" stroke={color} strokeWidth={2.5} fill={`url(#${gradientId}-${large ? "large" : "inline"})`} dot={false} activeDot={{ r: 5, fill: color }} connectNulls={false} isAnimationActive={false} />
            <Area type="stepAfter" dataKey="gap" stroke={color} strokeWidth={2} strokeDasharray="5 4" fill="transparent" dot={false} activeDot={false} connectNulls={false} isAnimationActive={false} />
            {open != null && settledEnd && (
              <>
                <ReferenceLine segment={[{ x: settledEnd.time, y: settledEnd.pnl }, { x: settledEnd.time, y: settledEnd.pnl + open }]} stroke={open < 0 ? "#fb7185" : "#34d399"} strokeWidth={2} strokeDasharray="3 3" ifOverflow="extendDomain" strokeOpacity={liveStale ? 0.4 : 1} />
                <ReferenceDot x={settledEnd.time} y={settledEnd.pnl + open} r={4} fill={open < 0 ? "#fb7185" : "#34d399"} stroke="none" ifOverflow="extendDomain" fillOpacity={liveStale ? 0.4 : 1} />
              </>
            )}
          </AreaChart>
        </ResponsiveContainer>
      )}
    </div>
  );

  return (
    <div className="rounded-xl border border-border/70 bg-muted/20 overflow-hidden" data-testid={`section-bot-pnl-${bot.strat_instance_id}`}>
      <div className="flex min-w-0 flex-col gap-3 px-3 pt-4 sm:flex-row sm:items-start sm:justify-between sm:px-4">
        <div className="min-w-0">
          <h3 className="text-base font-semibold">{range === "All" ? "Cumulative P&L" : `P&L · ${range}`} <strong className={`ml-2 font-mono text-lg ${total < 0 ? "text-rose-400" : "text-emerald-400"}`}>
            {hasSettlements || open != null ? <NumberTicker value={total} decimals={2} format={formatPnl} startOnView={false} duration={0.3} /> : "—"}
          </strong></h3>
          {open != null && live ? (
            <p className={`text-[11px] font-mono text-muted-foreground ${liveStale ? "opacity-50" : ""}`} title={openPnlTitle(live)} data-testid={`bot-pnl-live-${bot.strat_instance_id}`}>
              Settled {formatPnl(total - (hovered == null ? open : 0))} · Open {formatPnl(open)}
            </p>
          ) : bot.unresolved_markets > 0 && <p className="text-[11px] text-muted-foreground">{bot.unresolved_markets} unresolved excluded</p>}
          {hasSettlements && readout && (
            <dl className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[11px]" data-testid={`bot-pnl-split-${bot.strat_instance_id}`}>
              {([["Trading", readout.trading], ["Fees", readout.fees], ["Rebates", readout.rebates]] as const).map(([label, value]) => (
                <div key={label} className="flex items-baseline gap-1.5">
                  <dt className="text-muted-foreground">{label}</dt>
                  <dd className={`font-mono ${value < 0 ? "text-rose-400" : value > 0 ? "text-emerald-400" : "text-muted-foreground"}`}>{formatPnl(value)}</dd>
                </div>
              ))}
            </dl>
          )}
        </div>
        <div className="flex min-w-0 items-center gap-2">
          <div className="flex min-w-0 overflow-x-auto rounded-md border border-border bg-background/60 p-0.5 [scrollbar-width:none]" aria-label="P&L time range">
            {RANGES.map(([item]) => <button key={item} type="button" onClick={() => { setRange(item); setHovered(null); }} aria-pressed={range === item} className={`shrink-0 rounded px-2 py-1 text-[10px] font-mono ${range === item ? "bg-muted text-foreground" : "text-muted-foreground hover:text-foreground"}`}>{item}</button>)}
          </div>
          <button type="button" onClick={() => setExpanded(true)} aria-label="Enlarge P&L chart" title="Enlarge chart" className="grid h-7 w-7 shrink-0 place-items-center rounded-md border border-border text-muted-foreground hover:text-foreground"><Maximize2 className="h-3.5 w-3.5" /></button>
        </div>
      </div>
      {body(false)}
      <div className="flex justify-end px-4 pb-3 pt-1 text-[10px] font-mono text-muted-foreground">
        <span>USDC</span>
      </div>
      {data?.history_has_estimated_times && <p className="px-4 pb-3 text-[10px] text-muted-foreground">Some historical settlement times are estimated.</p>}
      <Dialog open={expanded} onOpenChange={setExpanded}>
        <DialogContent className="w-[94vw] max-w-[900px]">
          <DialogHeader><DialogTitle>Cumulative realized P&L · {botDisplayName(bot)}</DialogTitle></DialogHeader>
          {body(true)}
        </DialogContent>
      </Dialog>
    </div>
  );
}
