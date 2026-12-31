import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { Bar, BarChart, CartesianGrid, XAxis, YAxis } from "recharts";
import apiClient from "@/lib/apiClient";
import { ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/classNames";

type SeriesRow = { id: string; label: string; closedLegs: number; fills: number; markets: number };
type Bucket = { id?: string; label: string; fills: number };

export type TraderFingerprintData = {
  sample: { closedLegs: number; fills: number; truncated: boolean };
  series: SeriesRow[];
  sides: { up: number; down: number };
  inventory: { twoSidedMarkets: number; oneSidedMarkets: number; avgSetCost: number | null };
  flow: { buys: number; sells: number; buyShare: number | null };
  entry: { medianSeconds: number | null; meanSeconds: number | null; fills: number; buckets: Bucket[] };
  fillsPerMarket: { markets: number; median: number | null; mean: number | null; p90: number | null; max: number | null };
  fillPrices: Bucket[];
  hoursUtc: number[];
};

function formatSeconds(value: number | null) {
  if (value == null || !Number.isFinite(value)) return "—";
  const abs = Math.abs(value);
  if (abs < 60) return `${Math.round(value)}s`;
  const minutes = Math.floor(abs / 60);
  const seconds = Math.round(abs % 60);
  const sign = value < 0 ? "−" : "";
  return seconds ? `${sign}${minutes}m ${seconds}s` : `${sign}${minutes}m`;
}

function formatShare(value: number | null) {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${Math.round(value * 100)}%`;
}

function StatCell({
  label,
  value,
}: {
  label: string;
  value: string;
}) {
  return (
    <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between bg-muted/30 px-3 sm:px-4 py-2 sm:py-2.5 border border-border gap-0.5 sm:gap-0">
      <span className="text-[9px] sm:text-[10px] font-bold text-muted-foreground uppercase tracking-wide sm:tracking-widest sm:mr-3 shrink-0">
        {label}
      </span>
      <span className="font-mono text-xs sm:text-sm tracking-tight">{value}</span>
    </div>
  );
}

export default function TraderFingerprint({ wallet }: { wallet: string }) {
  const { data, isPending, error } = useQuery<TraderFingerprintData>({
    queryKey: ["traderFingerprint", wallet],
    queryFn: () => apiClient.getTraderFingerprint(wallet),
    enabled: !!wallet,
    staleTime: 300_000,
  });

  const hourSeries = useMemo(
    () => (data?.hoursUtc ?? []).map((fills, hour) => ({
      hour: String(hour).padStart(2, "0"),
      fills,
    })),
    [data?.hoursUtc],
  );

  if (isPending) {
    return (
      <div className="border border-border bg-card" data-testid="trader-fingerprint">
        <div className="px-4 sm:px-6 py-3 border-b border-border">
          <div className="text-sm font-semibold">Trading pattern</div>
          <div className="text-[11px] text-muted-foreground">Reading recent public fills…</div>
        </div>
        <div className="p-6"><Skeleton className="h-40" /></div>
      </div>
    );
  }

  if (error || !data) {
    return (
      <div className="border border-border bg-card px-4 sm:px-6 py-8 text-center text-sm text-muted-foreground">
        Trading pattern could not be loaded.
      </div>
    );
  }

  const hasPattern = data.series.length > 0 || data.sample.fills > 0;
  if (!hasPattern) {
    return (
      <div className="border border-border bg-card px-4 sm:px-6 py-8 text-center text-sm text-muted-foreground">
        Not enough public fills or closed markets to profile this wallet.
      </div>
    );
  }

  const inventoryMarkets = data.inventory.twoSidedMarkets + data.inventory.oneSidedMarkets;
  const twoSidedShare = inventoryMarkets ? data.inventory.twoSidedMarkets / inventoryMarkets : null;

  return (
    <div className="border border-border bg-card overflow-hidden" data-testid="trader-fingerprint">
      <div className="px-4 sm:px-6 py-3 border-b border-border">
        <div className="text-sm font-semibold">Trading pattern</div>
        <div className="text-[11px] text-muted-foreground">
          {data.sample.fills.toLocaleString()} recent fills
          {data.sample.closedLegs ? ` · ${data.sample.closedLegs.toLocaleString()} closed legs` : ""}
          {data.sample.truncated ? " · latest fills only" : ""}. Markets and two-sided counts use closed history; entry timing uses fill timestamps.
        </div>
      </div>

      {data.series.length > 0 && (
        <div className="px-4 sm:px-6 py-3 border-b border-border overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">
                <th className="text-left py-1 font-bold">Market</th>
                <th className="text-right py-1 font-bold">Closed legs</th>
                <th className="text-right py-1 font-bold">Markets</th>
                <th className="text-right py-1 font-bold">Recent fills</th>
              </tr>
            </thead>
            <tbody>
              {data.series.map((row) => (
                <tr key={row.id} className="font-mono border-t border-border/60">
                  <td className="py-1.5 pr-3">{row.label}</td>
                  <td className="py-1.5 text-right">{row.closedLegs.toLocaleString()}</td>
                  <td className="py-1.5 text-right">{row.markets.toLocaleString()}</td>
                  <td className="py-1.5 text-right">{row.fills.toLocaleString()}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="px-3 sm:px-6 py-3 grid grid-cols-2 lg:grid-cols-4 gap-2 sm:gap-3 border-b border-border">
        <StatCell label="Median entry" value={formatSeconds(data.entry.medianSeconds)} />
        <StatCell
          label="Fills / market"
          value={data.fillsPerMarket.median == null ? "—" : `${data.fillsPerMarket.median} median`}
        />
        <StatCell label="Buys" value={formatShare(data.flow.buyShare)} />
        <StatCell label="Both sides" value={formatShare(twoSidedShare)} />
      </div>
      <div className="px-3 sm:px-6 py-3 grid grid-cols-2 lg:grid-cols-4 gap-2 sm:gap-3 border-b border-border">
        <StatCell label="Up legs" value={data.sides.up.toLocaleString()} />
        <StatCell label="Down legs" value={data.sides.down.toLocaleString()} />
        <StatCell
          label="Avg set cost"
          value={data.inventory.avgSetCost == null ? "—" : `${(data.inventory.avgSetCost * 100).toFixed(1)}¢`}
        />
        <StatCell
          label="Sell fills"
          value={data.flow.sells.toLocaleString()}
        />
      </div>

      {data.entry.buckets.length > 0 && (
        <div className="px-1 sm:px-4 pt-3 pb-2 border-b border-border">
          <div className="px-3 sm:px-2 text-[10px] font-bold uppercase tracking-widest text-muted-foreground mb-1">
            Entry after open
          </div>
          <ChartContainer config={{ fills: { label: "Fills", color: "hsl(var(--primary))" } }} className="h-[160px] w-full">
            <BarChart data={data.entry.buckets} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
              <CartesianGrid vertical={false} />
              <XAxis dataKey="label" tickLine={false} axisLine={false} tickMargin={8} fontSize={11} />
              <YAxis tickLine={false} axisLine={false} width={36} tickMargin={6} fontSize={11} />
              <ChartTooltip content={<ChartTooltipContent />} />
              <Bar dataKey="fills" fill="var(--color-fills)" radius={[2, 2, 0, 0]} maxBarSize={48} isAnimationActive={false} />
            </BarChart>
          </ChartContainer>
        </div>
      )}

      {data.fillPrices.length > 0 && (
        <div className="px-1 sm:px-4 pt-3 pb-2 border-b border-border">
          <div className="px-3 sm:px-2 text-[10px] font-bold uppercase tracking-widest text-muted-foreground mb-1">
            Fill price
          </div>
          <ChartContainer config={{ fills: { label: "Fills", color: "hsl(var(--primary))" } }} className="h-[160px] w-full">
            <BarChart data={data.fillPrices} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
              <CartesianGrid vertical={false} />
              <XAxis dataKey="label" tickLine={false} axisLine={false} tickMargin={8} fontSize={10} interval={0} />
              <YAxis tickLine={false} axisLine={false} width={36} tickMargin={6} fontSize={11} />
              <ChartTooltip content={<ChartTooltipContent />} />
              <Bar dataKey="fills" fill="var(--color-fills)" radius={[2, 2, 0, 0]} maxBarSize={40} isAnimationActive={false} />
            </BarChart>
          </ChartContainer>
        </div>
      )}

      {hourSeries.some((row) => row.fills > 0) && (
        <div className="px-1 sm:px-4 pt-3 pb-3">
          <div className="px-3 sm:px-2 text-[10px] font-bold uppercase tracking-widest text-muted-foreground mb-1">
            Buys by UTC hour
          </div>
          <ChartContainer config={{ fills: { label: "Fills", color: "hsl(var(--primary))" } }} className="h-[140px] w-full">
            <BarChart data={hourSeries} margin={{ top: 8, right: 8, left: 0, bottom: 0 }} barCategoryGap="12%">
              <CartesianGrid vertical={false} />
              <XAxis dataKey="hour" tickLine={false} axisLine={false} tickMargin={6} fontSize={10} minTickGap={8} />
              <YAxis tickLine={false} axisLine={false} width={36} tickMargin={6} fontSize={11} />
              <ChartTooltip content={<ChartTooltipContent />} />
              <Bar dataKey="fills" fill="var(--color-fills)" radius={[2, 2, 0, 0]} maxBarSize={18} isAnimationActive={false} />
            </BarChart>
          </ChartContainer>
        </div>
      )}
      {data.fillsPerMarket.mean != null && (
        <p className={cn("px-4 sm:px-6 pb-3 text-[11px] text-muted-foreground")}>
          Mean {data.fillsPerMarket.mean} fills per market
          {data.fillsPerMarket.p90 != null ? ` · p90 ${data.fillsPerMarket.p90}` : ""}
          {data.fillsPerMarket.max != null ? ` · max ${data.fillsPerMarket.max}` : ""}.
        </p>
      )}
    </div>
  );
}
