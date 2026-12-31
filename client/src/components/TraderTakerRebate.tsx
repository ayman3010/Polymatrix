import { useQuery } from "@tanstack/react-query";
import { Bar, BarChart, CartesianGrid, XAxis, YAxis } from "recharts";
import apiClient from "@/lib/apiClient";
import { ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart";
import { Skeleton } from "@/components/ui/skeleton";

// Taker rebate program (docs.polymarket.com/programs/taker-rebates):
// wV = trade size × (1 − entry price) × category weight, on fee-paying taker trades, last 30 days.
type Tier = { tier: number; name: string; rate: number; nextName: string | null; nextThreshold: number | null };

export type TakerRebateData = {
  windowDays: number;
  wv: number;
  tradeSize: number;
  tier: Tier;
  trades: { counted: number; free: number; unknown: number; total: number };
  categories: { category: string; weight: number; wv: number; tradeSize: number; trades: number }[];
  days: { date: string; wv: number }[];
  // Polymarket's own weightedVolume and taker tier from the public profile.
  polymarket: { wv: number | null; tier: number | null; tierName: string | null; rate: number | null };
};

const usd = (v: number) => `$${v.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
const WV_COLOR = "#f59e0b";

function Stat({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="bg-muted/30 px-3 sm:px-4 py-2.5 border border-border">
      <div className="text-[9px] sm:text-[10px] font-bold text-muted-foreground uppercase tracking-wide sm:tracking-widest">{label}</div>
      <div className="font-mono text-sm sm:text-base tracking-tight">{value}</div>
      {sub && <div className="text-[10px] font-mono text-muted-foreground">{sub}</div>}
    </div>
  );
}

export default function TraderTakerRebate({ wallet }: { wallet: string }) {
  const { data, isPending, error } = useQuery<TakerRebateData>({
    queryKey: ["traderTakerRebate", wallet],
    queryFn: () => apiClient.getTraderTakerRebate(wallet),
    enabled: !!wallet,
    staleTime: 300_000,
  });

  if (isPending) {
    return (
      <div className="border border-border bg-card">
        <div className="px-4 sm:px-6 py-3 border-b border-border text-sm font-semibold">Taker rebate volume</div>
        <div className="p-6"><Skeleton className="h-24" /></div>
      </div>
    );
  }
  if (error || !data) {
    return (
      <div className="border border-border bg-card px-4 sm:px-6 py-8 text-center text-sm text-muted-foreground">
        Taker rebate volume could not be loaded.
      </div>
    );
  }

  const official = data.polymarket;
  const tierName = official.tierName ?? data.tier.name;
  const tierRate = official.tierName ? official.rate : data.tier.rate;
  const categories = data.categories.map((c) => `${c.category} ×${c.weight} ${usd(c.wv)}`).join(" · ");

  return (
    <div className="border border-border bg-card overflow-hidden" data-testid="trader-taker-rebate">
      <div className="px-4 sm:px-6 py-3 border-b border-border text-sm font-semibold">Taker rebate volume</div>
      <div className="px-3 sm:px-6 py-3 grid grid-cols-2 lg:grid-cols-4 gap-2 sm:gap-3 border-b border-border">
        <Stat label={`wV ${data.windowDays}D`} value={usd(data.wv)} sub={categories || undefined} />
        <Stat label="Polymarket wV" value={official.wv == null ? "—" : usd(official.wv)} />
        <Stat
          label="Taker tier"
          value={`${tierName}${tierRate == null ? "" : ` ${Math.round(tierRate * 100)}%`}`}
          sub={!official.tierName && data.tier.nextThreshold != null ? `${data.tier.nextName} at ${usd(data.tier.nextThreshold)}` : undefined}
        />
        <Stat
          label="Fee-paying taker fills"
          value={data.trades.counted.toLocaleString()}
          sub={`trade size ${usd(data.tradeSize)}`}
        />
      </div>
      {data.days.length > 1 && (
        <div className="px-1 sm:px-4 pt-3 pb-2">
          <div className="px-3 sm:px-2 mb-1 text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Daily wV (UTC)</div>
          <ChartContainer config={{ wv: { label: "wV", color: WV_COLOR } }} className="h-[160px] w-full">
            <BarChart data={data.days} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
              <CartesianGrid vertical={false} />
              <XAxis dataKey="date" tickLine={false} axisLine={false} tickMargin={8} fontSize={10} minTickGap={24} tickFormatter={(v: string) => v.slice(5)} />
              <YAxis tickLine={false} axisLine={false} width={56} tickMargin={6} fontSize={11} tickFormatter={(v) => usd(Number(v))} />
              <ChartTooltip
                content={
                  <ChartTooltipContent
                    formatter={(value) => (
                      <div className="flex w-full justify-between gap-4 font-mono text-xs">
                        <span className="text-muted-foreground">wV</span>
                        <span>{usd(Number(value))}</span>
                      </div>
                    )}
                  />
                }
              />
              <Bar dataKey="wv" fill={WV_COLOR} radius={[2, 2, 0, 0]} maxBarSize={24} isAnimationActive={false} />
            </BarChart>
          </ChartContainer>
        </div>
      )}
    </div>
  );
}
