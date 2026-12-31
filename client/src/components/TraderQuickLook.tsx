import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import apiClient from "@/lib/apiClient";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/classNames";
import type { PnlBreakdownData } from "@/components/TraderPnlBreakdown";

type PnlChart = { points: Array<{ ts: number; pnl: number }>; totalPnl: number | null };
const RANGES = [
  { key: "day", label: "1D" },
  { key: "week", label: "1W" },
  { key: "month", label: "1M" },
  { key: "all", label: "All" },
] as const;
type RangeKey = (typeof RANGES)[number]["key"];

const money = (v: number, signed = false) =>
  `${signed && v > 0 ? "+" : ""}${v < 0 ? "−" : ""}$${Math.abs(v).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
const tone = (v: number | null | undefined) => (v == null ? "" : v >= 0 ? "text-emerald-500" : "text-rose-500");

function Row({ label, value, signed = true, muted = false }: { label: string; value: number | null | undefined; signed?: boolean; muted?: boolean }) {
  return (
    <li className="flex items-baseline justify-between gap-3 px-4 py-2.5">
      <span className="text-[15px] text-muted-foreground">{label}</span>
      <span className={cn("font-mono text-[17px] font-semibold tabular-nums", muted ? "text-foreground" : tone(value))}>
        {value == null ? "—" : money(value, signed)}
      </span>
    </li>
  );
}

// Phone Profile tab: a quick look at a trader. P&L headline and a minimal line, then where the P&L comes from.
export default function TraderQuickLook({
  wallet,
  won,
  lost,
  balance,
  portfolio,
}: {
  wallet: string;
  won: number;
  lost: number;
  balance: string;
  portfolio: string;
}) {
  const [range, setRange] = useState<RangeKey>("all");
  const chart = useQuery<PnlChart>({
    queryKey: ["traderPnl", wallet, range],
    queryFn: () => apiClient.getTraderPnl(wallet, range),
    staleTime: 60_000,
  });
  const breakdown = useQuery<PnlBreakdownData>({
    queryKey: ["traderPnlBreakdown", wallet],
    queryFn: () => apiClient.getTraderPnlBreakdown(wallet),
    staleTime: 300_000,
  });

  const points = chart.data?.points ?? [];
  const change = points.length > 1 ? points[points.length - 1].pnl - points[0].pnl : null;
  const headline = range === "all" ? chart.data?.totalPnl ?? change : change;
  const up = (change ?? 0) >= 0;
  const b = breakdown.data;
  const decided = won + lost;

  return (
    <div className="-mx-3" data-testid="trader-quick-look">
      <section className="px-4 pt-1">
        <p className="text-[13px] text-muted-foreground">{range === "all" ? "All-time P&L" : "P&L change"}</p>
        <p className={cn("font-mono text-[28px] font-bold leading-tight tabular-nums", tone(headline))}>
          {headline == null ? "—" : money(headline, true)}
        </p>
      </section>

      <div className="h-[140px] mt-1">
        {chart.isPending ? (
          <Skeleton className="h-full mx-4" />
        ) : points.length > 1 ? (
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={points} margin={{ top: 28, right: 0, bottom: 0, left: 0 }}>
              <XAxis dataKey="ts" type="number" domain={["dataMin", "dataMax"]} hide />
              <YAxis hide domain={["dataMin", "dataMax"]} />
              <Tooltip
                content={({ active, payload }) => {
                  const p = active && payload?.[0]?.payload as { ts: number; pnl: number } | undefined;
                  if (!p) return null;
                  return (
                    <div className="whitespace-nowrap rounded-full border border-border bg-popover px-2.5 py-0.5 font-mono text-[12px] shadow-sm">
                      <span className="text-muted-foreground">
                        {new Date(p.ts).toLocaleDateString("en-US", { month: "short", day: "numeric" })}
                      </span>{" "}
                      <span className={cn("font-semibold", tone(p.pnl))}>{money(p.pnl, true)}</span>
                    </div>
                  );
                }}
              />
              <Line type="monotone" dataKey="pnl" dot={false} strokeWidth={2} stroke={up ? "#10b981" : "#f43f5e"} isAnimationActive={false} />
            </LineChart>
          </ResponsiveContainer>
        ) : (
          <p className="px-4 pt-10 text-[15px] text-muted-foreground">No P&L history for this range.</p>
        )}
      </div>

      <div className="flex gap-2 px-4 py-3">
        {RANGES.map((r) => (
          <button
            key={r.key}
            onClick={() => setRange(r.key)}
            className={cn(
              "h-8 px-3.5 rounded-full text-[13px] font-semibold",
              range === r.key ? "bg-foreground text-background" : "bg-muted text-muted-foreground",
            )}
            data-testid={`chip-pnl-${r.key}`}
          >
            {r.label}
          </button>
        ))}
      </div>

      <h3 className="px-4 pt-3 pb-1 text-[15px] font-bold border-t border-border">P&amp;L breakdown</h3>
      {breakdown.isPending ? (
        <div className="px-4 space-y-2 py-2">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-6" />)}</div>
      ) : b ? (
        <ul className="divide-y divide-border">
          <Row label="Trading P&L" value={b.trading.total} />
          <Row label="Realized" value={b.trading.realized} />
          <Row label="Open (unrealized)" value={b.trading.unrealized} />
          <Row label="Rebates and rewards" value={b.income.total} />
          {b.fees != null && <Row label="Fees paid" value={-Math.abs(b.fees)} />}
          <Row label="Total" value={b.total} />
          {decided > 0 && (
            <li className="flex items-baseline justify-between gap-3 px-4 py-2.5">
              <span className="text-[15px] text-muted-foreground">Win rate</span>
              <span className="font-mono text-[17px] font-semibold tabular-nums">
                {((won / decided) * 100).toFixed(1)}%{" "}
                <span className="text-[13px] font-normal">
                  <span className="text-emerald-500">{won}W</span> / <span className="text-rose-500">{lost}L</span>
                </span>
              </span>
            </li>
          )}
        </ul>
      ) : (
        <p className="px-4 py-3 text-[15px] text-muted-foreground">No breakdown for this wallet.</p>
      )}

      <div className="grid grid-cols-2 border-t border-border">
        <div className="px-4 py-3 border-r border-border">
          <p className="text-[13px] text-muted-foreground">Cash</p>
          <p className="font-mono text-[15px] font-semibold">{balance}</p>
        </div>
        <div className="px-4 py-3">
          <p className="text-[13px] text-muted-foreground">Portfolio</p>
          <p className="font-mono text-[15px] font-semibold">{portfolio}</p>
        </div>
      </div>
    </div>
  );
}
