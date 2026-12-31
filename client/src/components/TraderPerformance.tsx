import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Bar, BarChart, CartesianGrid, Cell, ReferenceLine, XAxis, YAxis } from "recharts";
import { DonutChart, DonutChartCenter, DonutChartLegend, DonutChartPlot } from "@/components/beui/charts/donut-chart";
import apiClient from "@/lib/apiClient";
import { ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/classNames";

type Group = { label: string; trades: number; volume: number; winRate: number; pnl: number; roi: number | null };

export type TraderPerformanceData = {
  sample: {
    legs: number;
    markets: number;
    spanDays?: number;
    // PnL of positions still held; closed total + openPnl = trading PnL.
    openPnl?: number;
    history?: { capped: boolean; gap: { from: number; to: number } | null } | null;
    asOf?: number | null;
  };
  summary?: {
    totalPnl: number;
    roi: number | null;
    profitFactor: number | null;
    payoffRatio: number | null;
    expectancy: number;
    medianPnl: number;
    avgStake: number;
    marketsPerDay: number | null;
    sharpeLike: number | null;
  };
  risk?: {
    maxDrawdown: number;
    drawdownVsProfit: number | null;
    longestWinStreak: number;
    longestLossStreak: number;
    currentStreak: { type: "win" | "loss" | "none"; length: number };
    // Share of gross winnings from the top 10% of winning markets (0.1–1).
    topWinShare: number | null;
    worstLoss: number;
    bestWin: number;
  };
  sizing?: { afterLoss: number | null; afterWin: number | null; afterLossRatio: number | null };
  byPrice: Group[];
  bySize: Group[];
  bySeries: Group[];
  byAsset: Group[];
  byTimeframe: Group[];
  bySide: Group[];
  byHour: Group[];
  byWeekday: Group[];
};

// Markets where both sides were merged or sold early: their PnL can't be split by side or entry price.
const SPLIT_LABEL = "Merged/sold";

const usd = (v: number) =>
  `${v < 0 ? "−" : ""}$${Math.abs(v).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
const signedUsd = (v: number) => `${v > 0 ? "+" : ""}${usd(v)}`;
const pct = (v: number | null, digits = 0) => (v == null ? "—" : `${(v * 100).toFixed(digits)}%`);
const num = (v: number | null, digits = 2) => (v == null ? "—" : v.toFixed(digits));
const shortDate = (ms: number) => new Date(ms).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });

function Cell2({ label, value, tone }: { label: string; value: string; tone?: "pos" | "neg" }) {
  return (
    <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between bg-muted/30 px-3 sm:px-4 py-2 sm:py-2.5 border border-border gap-0.5 sm:gap-0">
      <span className="text-[9px] sm:text-[10px] font-bold text-muted-foreground uppercase tracking-wide sm:tracking-widest sm:mr-3 shrink-0">
        {label}
      </span>
      <span
        className={cn(
          "font-mono text-xs sm:text-sm tracking-tight",
          tone === "pos" && "text-emerald-500",
          tone === "neg" && "text-rose-500",
        )}
      >
        {value}
      </span>
    </div>
  );
}

function PnlBars({ title, rows, note }: { title: string; rows: Group[]; note?: string }) {
  if (rows.length < 2) return null;
  return (
    <div className="px-1 sm:px-4 pt-3 pb-2 border-b border-border">
      <div className="px-3 sm:px-2 mb-1 flex items-baseline justify-between gap-3">
        <span className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">{title}</span>
        {note && <span className="text-[10px] text-muted-foreground">{note}</span>}
      </div>
      <ChartContainer config={{ pnl: { label: "PnL", color: "hsl(var(--primary))" } }} className="h-[170px] w-full">
        <BarChart data={rows} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
          <CartesianGrid vertical={false} />
          <XAxis dataKey="label" tickLine={false} axisLine={false} tickMargin={8} fontSize={10} interval={0} />
          <YAxis tickLine={false} axisLine={false} width={44} tickMargin={6} fontSize={11} tickFormatter={(v) => usd(Number(v))} />
          <ReferenceLine y={0} stroke="hsl(var(--border))" />
          <ChartTooltip
            content={
              <ChartTooltipContent
                formatter={(_v, _n, item) => {
                  const g = item.payload as Group;
                  return (
                    <div className="font-mono text-xs space-y-0.5">
                      <div>{signedUsd(g.pnl)}</div>
                      <div className="text-muted-foreground">
                        {g.trades} trades · {pct(g.winRate)} win · ROI {pct(g.roi, 1)}
                      </div>
                    </div>
                  );
                }}
              />
            }
          />
          <Bar dataKey="pnl" radius={[2, 2, 0, 0]} maxBarSize={40} isAnimationActive={false}>
            {rows.map((g) => (
              <Cell key={g.label} fill={g.pnl >= 0 ? "#10b981" : "#f43f5e"} />
            ))}
          </Bar>
        </BarChart>
      </ChartContainer>
    </div>
  );
}

const ASSET_COLORS: Record<string, string> = {
  BTC: "#f7931a", ETH: "#627eea", SOL: "#14f195", XRP: "#23292f",
  BNB: "#f3ba2f", DOGE: "#c2a633", HYPE: "#50d2c1",
};
const FALLBACK_COLORS = ["#8b5cf6", "#ec4899", "#06b6d4", "#84cc16", "#f97316"];

function AssetPie({ rows }: { rows: Group[] }) {
  const [metric, setMetric] = useState<"trades" | "volume">("volume");
  const items = useMemo(
    () => rows
      .map((g, i) => ({ ...g, value: g[metric], color: ASSET_COLORS[g.label] ?? FALLBACK_COLORS[i % FALLBACK_COLORS.length] }))
      .sort((a, b) => b.value - a.value),
    [rows, metric],
  );
  const slices = items.filter((g) => g.value > 0);
  const total = slices.reduce((sum, g) => sum + g.value, 0);
  const totalPnl = items.reduce((sum, g) => sum + g.pnl, 0);
  if (slices.length < 1 || total <= 0) return null;
  const fmt = (v: number) => (metric === "volume" ? usd(v) : v.toLocaleString());
  return (
    <div className="px-3 sm:px-6 py-3 border-b border-border">
      <div className="mb-2 flex items-center justify-between gap-3">
        <span className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Asset mix</span>
        <div className="flex gap-1">
          {(["volume", "trades"] as const).map((m) => (
            <button
              key={m}
              onClick={() => setMetric(m)}
              className={cn(
                "px-2.5 py-1 text-[11px] font-semibold font-mono transition-colors",
                metric === m ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground hover:bg-muted/60",
              )}
            >
              {m === "volume" ? "Stake $" : "Trades"}
            </button>
          ))}
        </div>
      </div>
      <DonutChart
        segments={slices.map((g) => ({ id: g.label, name: g.label, color: g.color, value: g.value }))}
        formatValue={fmt}
        label="Asset mix"
      >
        <div className="grid items-center gap-4 sm:grid-cols-[12rem_1fr] sm:gap-8">
          <DonutChartPlot className="max-w-[12rem]">
            <DonutChartCenter totalLabel={<span className={cn("font-mono", totalPnl >= 0 ? "text-emerald-500" : "text-rose-500")}>PnL {signedUsd(totalPnl)}</span>} />
          </DonutChartPlot>
          <DonutChartLegend
            className="font-mono"
            renderValue={(segment) => {
              const g = slices.find((row) => row.label === segment.id);
              return (
                <>
                  <span className="text-muted-foreground">{pct(segment.share, 1)}</span>
                  <span className="ml-3">{fmt(segment.value)}</span>
                  {g && <span className={cn("ml-3 inline-block w-20", g.pnl >= 0 ? "text-emerald-500" : "text-rose-500")}>{signedUsd(g.pnl)}</span>}
                </>
              );
            }}
          />
        </div>
      </DonutChart>
    </div>
  );
}

function GroupTable({ title, rows }: { title: string; rows: Group[] }) {
  if (!rows.length) return null;
  return (
    <div className="px-4 sm:px-6 py-3 border-b border-border overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">
            <th className="text-left py-1 font-bold">{title}</th>
            <th className="text-right py-1 font-bold">Trades</th>
            <th className="text-right py-1 font-bold">Win</th>
            <th className="text-right py-1 font-bold">ROI</th>
            <th className="text-right py-1 font-bold">PnL</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((g) => (
            <tr key={g.label} className="font-mono border-t border-border/60">
              <td className="py-1.5 pr-3">{g.label}</td>
              <td className="py-1.5 text-right">{g.trades.toLocaleString()}</td>
              <td className="py-1.5 text-right">{pct(g.winRate)}</td>
              <td className="py-1.5 text-right">{pct(g.roi, 1)}</td>
              <td className={cn("py-1.5 text-right", g.pnl >= 0 ? "text-emerald-500" : "text-rose-500")}>{signedUsd(g.pnl)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function buildReadout(d: TraderPerformanceData): string[] {
  const out: string[] = [];
  const { summary: s, risk: r, sizing: z } = d;
  if (!s || !r) return out;

  if (s.payoffRatio != null) {
    out.push(
      s.payoffRatio >= 1
        ? `Wins average ${num(s.payoffRatio)}× the size of losses, so the edge does not depend on a high win rate.`
        : `Losses average ${num(1 / s.payoffRatio)}× the size of wins, so this trader needs a high win rate to stay profitable.`,
    );
  }
  if (r.topWinShare != null && r.topWinShare >= 0.6) {
    out.push(`The top 10% of winning markets made ${pct(r.topWinShare)} of all winnings, so results lean on a few big wins.`);
  } else if (r.topWinShare != null && r.topWinShare <= 0.3) {
    out.push(`Winnings are spread across many markets: the top 10% of winning markets made ${pct(r.topWinShare)} of them.`);
  }
  if (z?.afterLossRatio != null) {
    if (z.afterLossRatio > 1.25) out.push(`Stakes are ${num(z.afterLossRatio)}× larger after a loss, which is a martingale or tilt pattern.`);
    else if (z.afterLossRatio < 0.8) out.push(`Stakes shrink to ${num(z.afterLossRatio)}× after a loss, which is defensive sizing.`);
  }
  const price = d.byPrice.filter((g) => g.trades >= 5 && g.label !== SPLIT_LABEL);
  if (price.length >= 2) {
    const best = price.reduce((a, b) => ((a.roi ?? -9) >= (b.roi ?? -9) ? a : b));
    const worst = price.reduce((a, b) => ((a.roi ?? 9) <= (b.roi ?? 9) ? a : b));
    if (best.roi != null && worst.roi != null && best.label !== worst.label)
      out.push(`Best ROI at ${best.label} entries (${pct(best.roi)}); worst at ${worst.label} (${pct(worst.roi)}).`);
  }
  if (r.drawdownVsProfit != null) {
    out.push(`Max drawdown is ${usd(r.maxDrawdown)}, or ${pct(r.drawdownVsProfit)} of total profit.`);
  }
  return out;
}

export default function TraderPerformance({ wallet }: { wallet: string }) {
  const { data, isPending, error } = useQuery<TraderPerformanceData>({
    queryKey: ["traderPerformance", wallet],
    queryFn: () => apiClient.getTraderPerformance(wallet),
    enabled: !!wallet,
    staleTime: 300_000,
  });
  const readout = useMemo(() => (data ? buildReadout(data) : []), [data]);

  if (isPending) {
    return (
      <div className="border border-border bg-card" data-testid="trader-performance">
        <div className="px-4 sm:px-6 py-3 border-b border-border text-sm font-semibold">Performance analysis</div>
        <div className="p-6"><Skeleton className="h-40" /></div>
      </div>
    );
  }
  if (error || !data) {
    return (
      <div className="border border-border bg-card px-4 sm:px-6 py-8 text-center text-sm text-muted-foreground">
        Performance analysis could not be loaded.
      </div>
    );
  }
  const { summary: s, risk: r, sizing: z } = data;
  if (!s || !r) return null;

  const streak = r.currentStreak;
  return (
    <div className="border border-border bg-card overflow-hidden" data-testid="trader-performance">
      <div className="px-4 sm:px-6 py-3 border-b border-border">
        <div className="text-sm font-semibold">Performance analysis</div>
        <div className="text-[11px] text-muted-foreground">
          {data.sample.markets.toLocaleString()} closed markets ({data.sample.legs.toLocaleString()} legs)
          {data.sample.spanDays ? ` over ${Math.round(data.sample.spanDays)} days` : ""}. Each market nets both sides.
        </div>
        <div className="text-[11px] text-muted-foreground font-mono">
          Closed positions {signedUsd(s.totalPnl)}
          {data.sample.openPnl != null && (
            <>
              {" "}+ open positions {signedUsd(data.sample.openPnl)} = trading PnL{" "}
              {signedUsd(s.totalPnl + data.sample.openPnl)}
            </>
          )}
          {data.sample.asOf
            ? ` as of ${new Date(data.sample.asOf).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}`
            : ""}
          , net of fees, excluding rebates
        </div>
        {data.sample.history?.gap && (
          <div className="mt-1.5 text-[11px] text-amber-500">
            Polymarket's API returns at most 100k closed positions from each end of a wallet's history. Positions closed
            between {shortDate(data.sample.history.gap.from)} and {shortDate(data.sample.history.gap.to)} can't be fetched,
            so these totals won't match all-time PnL.
          </div>
        )}
      </div>

      {readout.length > 0 && (
        <ul className="px-4 sm:px-6 py-3 border-b border-border space-y-1 text-[13px] list-disc list-inside marker:text-muted-foreground">
          {readout.map((line) => <li key={line}>{line}</li>)}
        </ul>
      )}

      <div className="px-3 sm:px-6 py-3 grid grid-cols-2 lg:grid-cols-4 gap-2 sm:gap-3 border-b border-border">
        <Cell2 label="ROI" value={pct(s.roi, 1)} tone={(s.roi ?? 0) >= 0 ? "pos" : "neg"} />
        <Cell2 label="Profit factor" value={num(s.profitFactor)} tone={(s.profitFactor ?? 0) >= 1 ? "pos" : "neg"} />
        <Cell2 label="Payoff ratio" value={num(s.payoffRatio)} />
        <Cell2 label="Expectancy" value={`${signedUsd(s.expectancy)}/mkt`} tone={s.expectancy >= 0 ? "pos" : "neg"} />
        <Cell2 label="Median market" value={signedUsd(s.medianPnl)} tone={s.medianPnl >= 0 ? "pos" : "neg"} />
        <Cell2 label="Avg stake" value={usd(s.avgStake)} />
        <Cell2 label="Markets / day" value={num(s.marketsPerDay, 1)} />
        <Cell2 label="Consistency" value={num(s.sharpeLike, 2)} />
      </div>
      <div className="px-3 sm:px-6 py-3 grid grid-cols-2 lg:grid-cols-4 gap-2 sm:gap-3 border-b border-border">
        <Cell2 label="Max drawdown" value={usd(r.maxDrawdown)} tone="neg" />
        <Cell2 label="Worst market" value={signedUsd(r.worstLoss)} tone="neg" />
        <Cell2 label="Win streak" value={`${r.longestWinStreak}`} tone="pos" />
        <Cell2 label="Loss streak" value={`${r.longestLossStreak}`} tone="neg" />
        <Cell2
          label="Current"
          value={streak.type === "none" ? "—" : `${streak.length} ${streak.type}${streak.length === 1 ? "" : streak.type === "loss" ? "es" : "s"}`}
          tone={streak.type === "win" ? "pos" : streak.type === "loss" ? "neg" : undefined}
        />
        <Cell2 label="Top 10% of wins" value={pct(r.topWinShare)} />
        <Cell2 label="Stake after loss" value={z?.afterLoss == null ? "—" : usd(z.afterLoss)} />
        <Cell2 label="Stake after win" value={z?.afterWin == null ? "—" : usd(z.afterWin)} />
      </div>

      <AssetPie rows={data.byAsset} />
      <GroupTable title="Market" rows={data.bySeries} />
      <GroupTable title="Timeframe" rows={data.byTimeframe} />
      <GroupTable title="Side" rows={data.bySide} />
      <PnlBars title="PnL by asset" rows={data.byAsset} />
      <PnlBars title="PnL by entry price" rows={data.byPrice} note={`Longshots vs. favorites · ${SPLIT_LABEL}: both sides exited early`} />
      <PnlBars title="PnL by stake size" rows={data.bySize} note="Does edge hold at size?" />
      <PnlBars title="PnL by UTC hour" rows={data.byHour} note="By close time" />
      <PnlBars title="PnL by weekday" rows={data.byWeekday} note="By close time" />
    </div>
  );
}
