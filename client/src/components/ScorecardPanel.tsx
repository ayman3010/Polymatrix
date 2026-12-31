import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { apiClient, type ScorecardRow } from "@/lib/apiClient";

const REFRESH_MS = 60_000;

function signed(v: number | null | undefined, digits = 2) {
  if (v == null) return "–";
  const s = Math.abs(v).toFixed(digits);
  return v > 0.004 ? `+$${s}` : v < -0.004 ? `−$${s}` : `$${Math.abs(v).toFixed(digits)}`;
}

function usd(v: number | null | undefined) {
  return v == null ? "–" : `$${v.toFixed(2)}`;
}

function tone(v: number | null | undefined) {
  if (v == null || Math.abs(v) < 0.005) return "text-muted-foreground";
  return v > 0 ? "text-emerald-500" : "text-rose-500";
}

function dayLabel(iso: string) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d, 12)).toLocaleDateString("en-US", {
    timeZone: "UTC",
    weekday: "short",
    month: "short",
    day: "numeric",
  });
}

const isBot = (r: ScorecardRow) => r.kind === "app" || r.kind === "probe";
const openPnl = (r: ScorecardRow) => (r.open_value != null && r.open_cost != null ? r.open_value - r.open_cost : null);

function WeekTable({ days, rows, day, onDay }: {
  days: string[];
  rows: ScorecardRow[];
  day: string;
  onDay: (d: string) => void;
}) {
  const bots = useMemo(() => {
    const m = new Map<string, { name: string; kind: string; by: Record<string, number> }>();
    for (const r of rows.filter(isBot)) {
      const b = m.get(r.bot_key) ?? { name: r.name, kind: r.kind, by: {} };
      b.by[r.day] = (b.by[r.day] ?? 0) + (r.settled_pnl ?? 0);
      m.set(r.bot_key, b);
    }
    return Array.from(m.entries())
      .map(([key, b]) => ({ key, ...b, total: Object.values(b.by).reduce((s: number, v: number) => s + v, 0) }))
      .sort((a, b) => b.total - a.total);
  }, [rows]);
  const cols = days;
  const dayTotal = (d: string) => bots.reduce((s, b) => s + (b.by[d] ?? 0), 0);
  const total = bots.reduce((s, b) => s + b.total, 0);

  return (
    <Card className="min-w-0">
      <CardContent className="p-0">
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="sticky left-0 z-10 bg-card">Settled P&L</TableHead>
                {cols.map((d) => (
                  <TableHead key={d} className="text-right">
                    <button
                      type="button"
                      onClick={() => onDay(d)}
                      className={`whitespace-nowrap rounded px-1.5 py-0.5 ${d === day ? "bg-primary text-primary-foreground" : "hover:bg-muted"}`}
                    >
                      {dayLabel(d)}
                    </button>
                  </TableHead>
                ))}
                <TableHead className="text-right">7 days</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {bots.map((b) => (
                <TableRow key={b.key}>
                  <TableCell className="sticky left-0 z-10 max-w-[8rem] sm:max-w-[11rem] truncate bg-card text-xs" title={b.name}>
                    {b.name}
                  </TableCell>
                  {cols.map((d) => (
                    <TableCell key={d} className={`whitespace-nowrap text-right font-mono text-xs ${tone(b.by[d])}`}>
                      {b.by[d] == null ? "" : signed(b.by[d])}
                    </TableCell>
                  ))}
                  <TableCell className={`whitespace-nowrap text-right font-mono text-xs font-medium ${tone(b.total)}`}>{signed(b.total)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
            <TableFooter>
              <TableRow>
                <TableCell className="sticky left-0 z-10 bg-muted text-xs font-medium">Total</TableCell>
                {cols.map((d) => (
                  <TableCell key={d} className={`whitespace-nowrap text-right font-mono text-xs font-medium ${tone(dayTotal(d))}`}>
                    {signed(dayTotal(d))}
                  </TableCell>
                ))}
                <TableCell className={`whitespace-nowrap text-right font-mono text-xs font-semibold ${tone(total)}`}>{signed(total)}</TableCell>
              </TableRow>
            </TableFooter>
          </Table>
        </div>
      </CardContent>
    </Card>
  );
}

function Status({ r }: { r: ScorecardRow }) {
  if (r.paused == null) return <span className="text-muted-foreground">–</span>;
  return (
    <span className="flex min-w-0 items-center gap-1.5" title={r.pause_reason ?? ""}>
      <span className={`h-2 w-2 shrink-0 rounded-full ${r.paused ? "bg-amber-400" : "bg-emerald-400"}`} />
      <span className={`truncate ${r.paused ? "text-amber-500" : "text-muted-foreground"}`}>
        {r.paused ? r.pause_reason ?? "Paused" : "Running"}
      </span>
    </span>
  );
}

function DayTable({ rows, day, isToday }: { rows: ScorecardRow[]; day: string; isToday: boolean }) {
  const bots = rows.filter((r) => r.day === day && isBot(r)).sort((a, b) => (b.settled_pnl ?? 0) - (a.settled_pnl ?? 0));
  const wallet = rows.find((r) => r.day === day && r.kind === "wallet");
  const other = rows.find((r) => r.day === day && r.kind === "other");
  const sum = (f: (r: ScorecardRow) => number | null | undefined) => bots.reduce((s, r) => s + (f(r) ?? 0), 0);
  const flags = bots.filter((r) => r.flag);

  return (
    <Card className="min-w-0">
      <CardContent className="space-y-2 p-0">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 px-3 pt-3 text-sm sm:px-4">
          <span className="font-medium">{dayLabel(day)}</span>
          {wallet ? (
            <span className="text-xs text-muted-foreground">
              Rebates and rewards paid <span className="font-mono text-emerald-500">{usd(wallet.rebate)}</span>
            </span>
          ) : null}
          {other?.wallet_staked ? (
            <span className="text-xs text-muted-foreground">
              Other wallet buys <span className="font-mono text-foreground">{usd(other.wallet_staked)}</span>
            </span>
          ) : null}
          {flags.length ? <span className="text-xs text-amber-500">{flags.length} wallet gaps</span> : null}
        </div>
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="sticky left-0 z-10 bg-card">Bot</TableHead>
                <TableHead>Status</TableHead>
                <TableHead className="text-right">Fills</TableHead>
                <TableHead className="text-right">Staked</TableHead>
                <TableHead className="text-right">Settled</TableHead>
                <TableHead className="text-right">Open</TableHead>
                <TableHead className="text-right">Rebate</TableHead>
                <TableHead className="text-right whitespace-nowrap">Markout ± SE</TableHead>
                <TableHead>Wallet</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {bots.map((r) => {
                const open = openPnl(r);
                return (
                  <TableRow key={r.bot_key}>
                    <TableCell className="sticky left-0 z-10 max-w-[8rem] sm:max-w-[11rem] truncate bg-card text-xs" title={r.name}>
                      {r.name}
                    </TableCell>
                    <TableCell className="max-w-[14rem] text-xs">
                      <Status r={r} />
                    </TableCell>
                    <TableCell className="whitespace-nowrap text-right font-mono text-xs">
                      {r.fills}
                      {isToday && r.day_cap != null ? (
                        <span className={r.fills_today != null && r.fills_today >= r.day_cap ? "text-amber-500" : "text-muted-foreground"}>
                          {" "}/ {r.day_cap}
                        </span>
                      ) : null}
                    </TableCell>
                    <TableCell className="whitespace-nowrap text-right font-mono text-xs">{usd(r.staked)}</TableCell>
                    <TableCell className={`whitespace-nowrap text-right font-mono text-xs ${tone(r.settled_pnl)}`}>{signed(r.settled_pnl)}</TableCell>
                    <TableCell className={`whitespace-nowrap text-right font-mono text-xs ${tone(open)}`} title={r.open_cost ? `cost ${usd(r.open_cost)}` : ""}>
                      {r.open_cost ? signed(open) : "–"}
                    </TableCell>
                    <TableCell className="whitespace-nowrap text-right font-mono text-xs">{r.rebate ? usd(r.rebate) : "–"}</TableCell>
                    <TableCell className={`whitespace-nowrap text-right font-mono text-xs ${tone(r.markout_mean)}`} title={r.markout_horizon ?? ""}>
                      {r.markout_mean != null && r.markout_n
                        ? `${(r.markout_mean * 100).toFixed(1)}% ± ${((r.markout_se ?? 0) * 100).toFixed(1)} (${r.markout_n})`
                        : "–"}
                    </TableCell>
                    <TableCell className="max-w-[12rem] truncate text-xs" title={r.flag ?? ""}>
                      {r.flag ? (
                        <span className="text-amber-500">{r.flag}</span>
                      ) : r.wallet_staked != null ? (
                        <span className="text-emerald-500">OK</span>
                      ) : (
                        <span className="text-muted-foreground">–</span>
                      )}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
            <TableFooter>
              <TableRow>
                <TableCell className="sticky left-0 z-10 bg-muted text-xs font-medium">Total</TableCell>
                <TableCell />
                <TableCell className="whitespace-nowrap text-right font-mono text-xs">{sum((r) => r.fills)}</TableCell>
                <TableCell className="whitespace-nowrap text-right font-mono text-xs">{usd(sum((r) => r.staked))}</TableCell>
                <TableCell className={`whitespace-nowrap text-right font-mono text-xs font-medium ${tone(sum((r) => r.settled_pnl))}`}>
                  {signed(sum((r) => r.settled_pnl))}
                </TableCell>
                <TableCell className={`whitespace-nowrap text-right font-mono text-xs ${tone(sum(openPnl))}`}>{signed(sum(openPnl))}</TableCell>
                <TableCell className="whitespace-nowrap text-right font-mono text-xs">{usd(sum((r) => r.rebate))}</TableCell>
                <TableCell />
                <TableCell />
              </TableRow>
            </TableFooter>
          </Table>
        </div>
      </CardContent>
    </Card>
  );
}

export default function ScorecardPanel({ enabled }: { enabled: boolean }) {
  const { data, isLoading, error } = useQuery({
    queryKey: ["scorecard", 7],
    queryFn: () => apiClient.getScorecard(7),
    enabled,
    refetchInterval: REFRESH_MS,
  });
  const [picked, setPicked] = useState<string | null>(null);

  if (isLoading) return <Skeleton className="h-64 w-full" />;
  if (error) return <div className="text-sm text-rose-500">{(error as Error).message}</div>;
  if (!data) return null;
  const day = picked && data.days.includes(picked) ? picked : data.days[0];

  return (
    <div className="min-w-0 space-y-3">
      <WeekTable days={data.days} rows={data.rows} day={day} onDay={setPicked} />
      <DayTable rows={data.rows} day={day} isToday={day === data.days[0]} />
    </div>
  );
}
