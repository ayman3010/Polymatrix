import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Bar, BarChart, CartesianGrid, LabelList, ReferenceLine, XAxis, YAxis } from "recharts";
import apiClient from "@/lib/apiClient";
import { ChartContainer, ChartTooltip } from "@/components/ui/chart";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { HeatCalendar } from "@/components/beui/charts/heat-calendar";
import { cn } from "@/lib/classNames";

type ActivityRange = "week" | "month" | "year" | "all";

type ActivityDay = {
  t: number;
  positions: number;
  markets: number;
  volume: number;
  pnl: number;
};

type BarPoint = ActivityDay & { profit: number; loss: number };

type ActivityChartResponse = {
  pending?: boolean;
  refreshing?: boolean;
  days: ActivityDay[];
  peak: ActivityDay | null;
  totalPositions: number;
  activeDays: number;
};

const DAY_MS = 86_400_000;
const HEAT_WEEKS = 26;
const WEEK_MS = 7 * DAY_MS;
const RANGE_MS: Record<Exclude<ActivityRange, "all">, number> = {
  week: WEEK_MS,
  month: 30 * DAY_MS,
  year: 365 * DAY_MS,
};
const RANGE_OPTIONS: Array<{ value: ActivityRange; label: string }> = [
  { value: "week", label: "Week" },
  { value: "month", label: "Month" },
  { value: "year", label: "Year" },
  { value: "all", label: "All" },
];

function utcDay(ts: number) {
  return Math.floor(ts / DAY_MS) * DAY_MS;
}

function utcWeekStart(ts: number) {
  const day = utcDay(ts);
  return day - new Date(day).getUTCDay() * DAY_MS;
}

function formatDay(ts: number) {
  return new Date(ts).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
}

function formatDayFull(ts: number) {
  return new Date(ts).toLocaleDateString("en-US", {
    weekday: "short",
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

function formatSignedUsd(value: number) {
  if (!Number.isFinite(value)) return "$0";
  const sign = value > 0 ? "+" : value < 0 ? "-" : "";
  const abs = Math.abs(value);
  if (abs >= 1_000_000) return `${sign}$${(abs / 1_000_000).toFixed(1)}M`;
  if (abs >= 1_000) return `${sign}$${(abs / 1_000).toFixed(1)}k`;
  return `${sign}$${abs.toFixed(abs >= 100 ? 0 : 2)}`;
}

function longestQuietStreak(days: ActivityDay[], start: number, end: number) {
  const active = new Set(days.filter((day) => day.t >= start && day.t <= end).map((day) => day.t));
  let best = 0;
  let run = 0;
  for (let ts = utcDay(start); ts <= end; ts += DAY_MS) {
    if (active.has(ts)) {
      run = 0;
      continue;
    }
    run += 1;
    best = Math.max(best, run);
  }
  return best;
}

function MarketCountLabel({
  x,
  y,
  width,
  height,
  payload,
}: {
  x?: number;
  y?: number;
  width?: number;
  height?: number;
  payload?: BarPoint;
}) {
  if (x == null || y == null || width == null || height == null || !payload?.markets) return null;
  if (Math.abs(height) < 1) return null;
  const inside = Math.abs(height) >= 16 && width >= 12;
  const goingUp = (payload.pnl ?? 0) >= 0;
  const cx = x + width / 2;
  const cy = goingUp
    ? (inside ? y + 12 : y - 3)
    : (inside ? y + height - 4 : y + height + 11);
  return (
    <text
      x={cx}
      y={cy}
      textAnchor="middle"
      fontSize={9}
      fontFamily="ui-monospace, SFMono-Regular, Menlo, monospace"
      fill={inside ? "white" : "hsl(var(--muted-foreground))"}
    >
      {payload.markets}
    </text>
  );
}

function ActivityTooltip({
  active,
  payload,
}: {
  active?: boolean;
  payload?: Array<{ payload: BarPoint }>;
}) {
  if (!active || !payload?.[0]) return null;
  const row = payload[0].payload;
  return (
    <div className="rounded border border-border bg-popover px-3 py-2 text-xs font-mono shadow-sm">
      <div className="text-muted-foreground">{formatDayFull(row.t)}</div>
      <div className={row.pnl > 0 ? "text-emerald-500" : row.pnl < 0 ? "text-rose-500" : "text-foreground"}>
        {formatSignedUsd(row.pnl)}
      </div>
      <div>{row.markets.toLocaleString()} markets</div>
    </div>
  );
}

export default function TraderActivityChart({
  wallet,
}: {
  wallet: string;
}) {
  const [range, setRange] = useState<ActivityRange>("month");
  const { data, isPending } = useQuery<ActivityChartResponse>({
    queryKey: ["traderActivityChart", wallet],
    queryFn: () => apiClient.getTraderActivityChart(wallet),
    enabled: !!wallet,
    staleTime: 60_000,
    refetchInterval: (query) => (query.state.data?.pending ? 2_000 : false),
  });

  const days = data?.days ?? [];
  const now = utcDay(Date.now());
  const spanStart = days[0]?.t ?? now;
  const windowStart = range === "all" ? spanStart : Math.max(spanStart, now - RANGE_MS[range] + DAY_MS);
  const windowDays = useMemo(
    () => days.filter((day) => day.t >= windowStart && day.t <= now),
    [days, windowStart, now],
  );

  const barSeries = useMemo(() => {
    const step = range === "all" && now - windowStart > 180 * DAY_MS ? WEEK_MS : DAY_MS;
    const start = step === WEEK_MS ? utcWeekStart(windowStart) : utcDay(windowStart);
    const buckets = new Map<number, BarPoint>();
    for (let ts = start; ts <= now; ts += step) {
      buckets.set(ts, { t: ts, positions: 0, markets: 0, volume: 0, pnl: 0, profit: 0, loss: 0 });
    }
    for (const day of windowDays) {
      const key = step === WEEK_MS ? utcWeekStart(day.t) : day.t;
      const bucket = buckets.get(key);
      if (!bucket) continue;
      bucket.positions += day.positions;
      bucket.markets += day.markets;
      bucket.volume += day.volume;
      bucket.pnl += day.pnl ?? 0;
    }
    for (const bucket of buckets.values()) {
      bucket.profit = bucket.pnl > 0 ? bucket.pnl : 0;
      bucket.loss = bucket.pnl < 0 ? bucket.pnl : 0;
    }
    return [...buckets.values()];
  }, [windowDays, windowStart, now, range]);

  const windowPeak = useMemo(
    () => windowDays.reduce<ActivityDay | null>((best, day) => {
      if (!best || day.positions > best.positions) return day;
      return best;
    }, null),
    [windowDays],
  );
  // Closed positions per UTC day for the last HEAT_WEEKS weeks, Monday first.
  const heat = useMemo(() => {
    const monday = now - ((new Date(now).getUTCDay() + 6) % 7) * DAY_MS;
    const start = monday - (HEAT_WEEKS - 1) * WEEK_MS;
    const counts: number[][] = Array.from({ length: HEAT_WEEKS }, () => Array(7).fill(0));
    let max = 0;
    for (const day of days) {
      if (day.t < start || day.t > now) continue;
      const offset = Math.floor((day.t - start) / DAY_MS);
      const cell = counts[Math.floor(offset / 7)];
      cell[offset % 7] += day.positions;
      max = Math.max(max, cell[offset % 7]);
    }
    return { max, values: max ? counts.map((week) => week.map((n) => n / max)) : counts };
  }, [days, now]);
  const quietDays = longestQuietStreak(days, windowStart, now);
  const windowPositions = windowDays.reduce((sum, day) => sum + day.positions, 0);
  const windowPnl = windowDays.reduce((sum, day) => sum + (day.pnl ?? 0), 0);
  const windowMarkets = windowDays.reduce((sum, day) => sum + day.markets, 0);

  if (isPending || data?.pending) {
    return (
      <div className="border border-border bg-card">
        <div className="px-4 sm:px-6 py-3 border-b border-border">
          <div className="text-sm font-semibold">Activity</div>
          <div className="text-[11px] text-muted-foreground">
            {data?.pending ? "Loading closed-market history…" : "Loading activity"}
          </div>
        </div>
        <div className="p-6"><Skeleton className="h-40" /></div>
      </div>
    );
  }

  if (!days.length) {
    return (
      <div className="border border-border bg-card px-4 sm:px-6 py-8 text-center text-sm text-muted-foreground">
        No closed-market history yet, so activity over time cannot be charted.
      </div>
    );
  }

  return (
    <div className="border border-border bg-card overflow-hidden">
      <div className="flex flex-wrap items-start justify-between gap-3 px-4 sm:px-6 py-3 border-b border-border">
        <div className="text-sm font-semibold">Activity</div>
        <Tabs value={range} onValueChange={(value) => setRange(value as ActivityRange)}>
          <TabsList className="max-sm:h-9 max-sm:w-auto max-sm:rounded-lg max-sm:border max-sm:border-border/70 max-sm:bg-card max-sm:p-0.5">
            {RANGE_OPTIONS.map((option) => (
              <TabsTrigger key={option.value} value={option.value} className="font-mono text-xs max-sm:px-3 max-sm:text-xs">
                {option.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
      </div>

      <div className="grid grid-cols-2 sm:flex sm:items-center sm:gap-6 px-4 sm:px-6 py-3 border-b border-border bg-muted/20 text-sm gap-x-3 gap-y-2">
        <div className="flex items-center gap-2">
          <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">PnL</span>
          <span className={cn("font-mono font-medium", windowPnl > 0 ? "text-emerald-500" : windowPnl < 0 ? "text-rose-500" : "text-foreground")}>
            {formatSignedUsd(windowPnl)}
          </span>
        </div>
        <div className="hidden sm:block w-px h-4 bg-border" />
        <div className="flex items-center gap-2">
          <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">Markets</span>
          <span className="font-mono font-medium">{windowMarkets.toLocaleString()}</span>
        </div>
        <div className="hidden sm:block w-px h-4 bg-border" />
        <div className="flex items-center gap-2">
          <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">Closed</span>
          <span className="font-mono font-medium">{windowPositions.toLocaleString()}</span>
        </div>
        <div className="hidden sm:block w-px h-4 bg-border" />
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">Busiest</span>
          <span className="font-mono font-medium truncate">
            {windowPeak ? `${formatDay(windowPeak.t)} · ${windowPeak.markets || windowPeak.positions}` : "—"}
          </span>
        </div>
        <div className="hidden sm:block w-px h-4 bg-border" />
        <div className="flex items-center gap-2">
          <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">Longest quiet</span>
          <span className="font-mono font-medium">{quietDays}d</span>
        </div>
      </div>

      <div className="px-1 sm:px-4 pt-2 pb-3">
        <ChartContainer
          config={{
            profit: { label: "Profit", color: "#10b981" },
            loss: { label: "Loss", color: "#f43f5e" },
          }}
          className="h-[200px] sm:h-[240px] w-full"
        >
          <BarChart
            data={barSeries}
            margin={{ top: 18, right: 2, left: 0, bottom: 8 }}
            barCategoryGap="18%"
            barGap={0}
          >
            <CartesianGrid vertical={false} />
            <XAxis
              dataKey="t"
              tickLine={false}
              axisLine={false}
              minTickGap={28}
              tickMargin={8}
              tickFormatter={(value) => formatDay(Number(value))}
            />
            <YAxis
              tickLine={false}
              axisLine={false}
              width={48}
              tickMargin={8}
              tickFormatter={(value) => formatSignedUsd(Number(value))}
            />
            <ReferenceLine y={0} stroke="hsl(var(--border))" />
            <ChartTooltip cursor={{ fill: "hsl(var(--muted) / 0.35)" }} content={<ActivityTooltip />} />
            <Bar
              dataKey="profit"
              stackId="pnl"
              fill="var(--color-profit)"
              radius={[2, 2, 0, 0]}
              maxBarSize={56}
              isAnimationActive={false}
            >
              <LabelList dataKey="markets" content={MarketCountLabel} />
            </Bar>
            <Bar
              dataKey="loss"
              stackId="pnl"
              fill="var(--color-loss)"
              radius={[0, 0, 2, 2]}
              maxBarSize={56}
              isAnimationActive={false}
            >
              <LabelList dataKey="markets" content={MarketCountLabel} />
            </Bar>
          </BarChart>
        </ChartContainer>
      </div>

      {heat.max > 0 && (
        <div className="border-t border-border px-4 sm:px-6 py-3 overflow-x-auto">
          <HeatCalendar
            weeks={HEAT_WEEKS}
            values={heat.values}
            maxCount={heat.max}
            unit="closed positions"
            endDate={new Date(now)}
            color="#10b981"
          />
        </div>
      )}
    </div>
  );
}
