import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { Bar, BarChart, CartesianGrid, ReferenceLine, XAxis, YAxis } from "recharts";
import apiClient from "@/lib/apiClient";
import { ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/classNames";

type Day = { date: string; trading: number; makerRebate: number; takerRebate: number; reward: number };

export type PnlBreakdownData = {
  // When Polymarket computed the PnL figures (ms).
  asOf: number | null;
  trading: { realized: number | null; unrealized: number | null; total: number | null };
  income: { makerRebate: number; takerRebate: number; reward: number; total: number; payouts: number; since: number | null };
  total: number | null;
  // Polymarket's profile PnL: before trading fees, without rebates.
  polymarket: number | null;
  // Trading fees paid (after refunds), as Polymarket reports them; polymarket − fees = trading.total.
  fees: number | null;
  // Fees Polymarket refunded; already netted out of `fees`.
  feesRefunded: number | null;
  incomeShare: number | null;
  days: Day[];
  windowDays: number;
};

const usd = (v: number) =>
  `${v < 0 ? "−" : ""}$${Math.abs(v).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
const signedUsd = (v: number) => `${v > 0 ? "+" : ""}${usd(v)}`;
const tone = (v: number | null) => (v == null ? undefined : v >= 0 ? "text-emerald-500" : "text-rose-500");

const TRADING_COLOR = "#6366f1";
const INCOME_COLOR = "#f59e0b";

function Stat({ label, value, sub, className }: { label: string; value: string; sub?: string; className?: string }) {
  return (
    <div className="bg-muted/30 px-3 sm:px-4 py-2.5 border border-border">
      <div className="text-[9px] sm:text-[10px] font-bold text-muted-foreground uppercase tracking-wide sm:tracking-widest">{label}</div>
      <div className={cn("font-mono text-sm sm:text-base tracking-tight", className)}>{value}</div>
      {sub && <div className="text-[10px] font-mono text-muted-foreground">{sub}</div>}
    </div>
  );
}

function readout(d: PnlBreakdownData): string | null {
  const t = d.trading.total;
  const i = d.income.total;
  if (t == null || i <= 0) return null;
  if (t <= 0) return `Trading is net ${signedUsd(t)}; rebates of ${usd(i)} are what keep this wallet ${t + i >= 0 ? "profitable" : "afloat"}.`;
  if (d.incomeShare != null && d.incomeShare >= 0.5)
    return `Rebates are ${Math.round(d.incomeShare * 100)}% of total profit. This looks like a liquidity provider farming maker rebates.`;
  if (d.incomeShare != null && d.incomeShare >= 0.1)
    return `Rebates add ${Math.round(d.incomeShare * 100)}% on top of trading profit, which is a meaningful maker-rebate stream.`;
  return null;
}

export default function TraderPnlBreakdown({ wallet }: { wallet: string }) {
  const { data, isPending, error } = useQuery<PnlBreakdownData>({
    queryKey: ["traderPnlBreakdown", wallet],
    queryFn: () => apiClient.getTraderPnlBreakdown(wallet),
    enabled: !!wallet,
    staleTime: 300_000,
  });
  const days = useMemo(
    () => (data?.days ?? []).map((d) => ({ ...d, income: d.makerRebate + d.takerRebate + d.reward })),
    [data],
  );

  if (isPending) {
    return (
      <div className="border border-border bg-card">
        <div className="px-4 sm:px-6 py-3 border-b border-border text-sm font-semibold">PnL breakdown</div>
        <div className="p-6"><Skeleton className="h-32" /></div>
      </div>
    );
  }
  if (error || !data) {
    return (
      <div className="border border-border bg-card px-4 sm:px-6 py-8 text-center text-sm text-muted-foreground">
        PnL breakdown could not be loaded.
      </div>
    );
  }
  // Nothing to split for wallets that paid no fees and earned no rebates or rewards.
  if (data.income.payouts === 0 && !data.fees) return null;

  const { trading: t, income: i } = data;
  const line = readout(data);
  const showFees = data.polymarket != null && data.fees != null && t.total != null;
  const asOf = data.asOf ? new Date(data.asOf).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : null;
  const since = i.since ? new Date(i.since).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }) : null;
  const incomeParts = [
    i.makerRebate ? `maker ${usd(i.makerRebate)}` : null,
    i.takerRebate ? `taker ${usd(i.takerRebate)}` : null,
    i.reward ? `rewards ${usd(i.reward)}` : null,
  ].filter(Boolean).join(" · ");

  return (
    <div className="border border-border bg-card overflow-hidden" data-testid="trader-pnl-breakdown">
      <div className="px-4 sm:px-6 py-3 border-b border-border">
        <div className="text-sm font-semibold">PnL breakdown: fees, trading and rebates</div>
        <div className="text-[11px] text-muted-foreground">
          Polymarket's profile PnL is before trading fees and leaves out rebates and rewards, which are paid
          separately in USDC.
          {since ? ` ${i.payouts} payouts since ${since}.` : ""}
        </div>
      </div>

      {line && <div className="px-4 sm:px-6 py-3 border-b border-border text-[13px]">{line}</div>}

      <div
        className={cn(
          "px-3 sm:px-6 py-3 grid gap-2 sm:gap-3 border-b border-border",
          showFees ? "grid-cols-2 sm:grid-cols-3 lg:grid-cols-5" : "grid-cols-1 sm:grid-cols-3",
        )}
      >
        {showFees && (
          <>
            <Stat label="Polymarket PnL" value={signedUsd(data.polymarket!)} sub="before fees" className={tone(data.polymarket)} />
            <Stat
              label="Fees paid"
              value={signedUsd(-data.fees!)}
              sub={data.feesRefunded ? `after ${usd(data.feesRefunded)} refunded` : "trading fees"}
              className={tone(-data.fees!)}
            />
          </>
        )}
        <Stat
          label="Trading PnL"
          value={t.total == null ? "—" : signedUsd(t.total)}
          sub={t.realized == null || t.unrealized == null ? undefined : `realized ${signedUsd(t.realized)} · open ${signedUsd(t.unrealized)}`}
          className={tone(t.total)}
        />
        <Stat label="Rebates & rewards" value={signedUsd(i.total)} sub={incomeParts || undefined} className={tone(i.total)} />
        <Stat
          label="Net PnL"
          value={data.total == null ? "—" : signedUsd(data.total)}
          sub={data.incomeShare == null ? undefined : `${Math.round(data.incomeShare * 100)}% from rebates`}
          className={tone(data.total)}
        />
      </div>
      {showFees && (
        <div className="px-4 sm:px-6 py-2 border-b border-border text-[11px] text-muted-foreground">
          Polymarket PnL less {usd(data.fees!)} fees = trading PnL; trading PnL plus {usd(i.total)} rebates = net PnL.
          PnL and fees are Polymarket's own figures{asOf ? ` as of ${asOf}` : ""}; rebates are summed from the
          wallet's payouts. Fees are net of refunds. Totals are rounded to the dollar, so sums can be off by $1.
        </div>
      )}

      {days.length > 1 && (
        <div className="px-1 sm:px-4 pt-3 pb-2">
          <div className="px-3 sm:px-2 mb-1 flex items-baseline justify-between gap-3">
            <span className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">Daily PnL (UTC)</span>
            <span className="flex items-center gap-3 text-[10px] text-muted-foreground">
              <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-sm" style={{ background: TRADING_COLOR }} />Trading</span>
              <span className="flex items-center gap-1"><span className="h-2 w-2 rounded-sm" style={{ background: INCOME_COLOR }} />Rebates</span>
            </span>
          </div>
          <ChartContainer
            config={{ trading: { label: "Trading", color: TRADING_COLOR }, income: { label: "Rebates", color: INCOME_COLOR } }}
            className="h-[200px] w-full"
          >
            <BarChart data={days} stackOffset="sign" margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
              <CartesianGrid vertical={false} />
              <XAxis dataKey="date" tickLine={false} axisLine={false} tickMargin={8} fontSize={10} minTickGap={24} tickFormatter={(v: string) => v.slice(5)} />
              <YAxis tickLine={false} axisLine={false} width={48} tickMargin={6} fontSize={11} tickFormatter={(v) => usd(Number(v))} />
              <ReferenceLine y={0} stroke="hsl(var(--border))" />
              <ChartTooltip
                content={
                  <ChartTooltipContent
                    formatter={(value, name) => (
                      <div className="flex w-full justify-between gap-4 font-mono text-xs">
                        <span className="text-muted-foreground">{name === "income" ? "Rebates" : "Trading"}</span>
                        <span>{signedUsd(Number(value))}</span>
                      </div>
                    )}
                  />
                }
              />
              <Bar dataKey="trading" stackId="pnl" fill={TRADING_COLOR} maxBarSize={24} isAnimationActive={false} />
              <Bar dataKey="income" stackId="pnl" fill={INCOME_COLOR} radius={[2, 2, 0, 0]} maxBarSize={24} isAnimationActive={false} />
            </BarChart>
          </ChartContainer>
          <div className="px-3 sm:px-2 pb-1 text-[10px] text-muted-foreground">
            Last {data.windowDays} days. Trading is the day's change in Polymarket's after-fee PnL, open positions included.
          </div>
        </div>
      )}
    </div>
  );
}
