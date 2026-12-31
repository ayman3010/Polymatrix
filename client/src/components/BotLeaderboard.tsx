import { useEffect, useMemo, useState } from "react";
import { useLocation, useSearch } from "wouter";
import { ArrowDown, ArrowUp, ArrowUpDown, Bot, ChevronRight, Link2 } from "lucide-react";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { RANGES } from "@/components/BotPnlChart";
import { type BotData, botDisplayName, openPnlTitle, formatCreatedFull, formatLogVol, formatPnl, formatRoi, formatRunningFor, formatT, runningForMs } from "@/components/BotCard";
import type { BotLivePnl, BotRangeStats } from "@/lib/apiClient";
import { useBots, useBotsLivePnl } from "@/hooks/useBots";
import { LiveValue } from "@/components/LiveValue";

type Range = (typeof RANGES)[number][0];
type SortKey = "name" | "status" | "running" | "roi" | "pnl" | "open" | "trades" | "wins" | "fees" | "t" | "vol";
type Row = { entry: BotData; stats: BotRangeStats; open: BotLivePnl | null };

const EMPTY_STATS: BotRangeStats = {
  trades: 0, wins: 0, losses: 0, pnl: null, cost: null, fees: null, rebates: null, roi_pct: null,
};

function tone(value: number | null) {
  if (value == null) return "text-muted-foreground";
  return value >= 0 ? "text-emerald-500" : "text-rose-500";
}

function botName(entry: BotData) {
  return botDisplayName(entry);
}

function feesNet(stats: BotRangeStats) {
  return stats.fees == null && stats.rebates == null ? null : (stats.fees ?? 0) + (stats.rebates ?? 0);
}

// activated_at is the current run. Until the API records it, a running bot falls back to create_dt.
function runningSince(entry: BotData): string | null | undefined {
  if (entry.is_active !== 1) return null;
  return entry.activated_at || entry.create_dt;
}

// The value a column sorts by; null sorts last in both directions.
function sortValue(row: Row, key: SortKey, now: number): number | string | null {
  switch (key) {
    case "name": return botName(row.entry).toLowerCase();
    case "status": return row.entry.is_active === 1 ? 1 : 0;
    case "running": return runningForMs(runningSince(row.entry), now);
    case "roi": return row.stats.roi_pct;
    case "pnl": return row.stats.pnl;
    case "open": return row.open?.unrealized ?? null;
    case "trades": return row.stats.trades;
    case "wins": return row.stats.wins;
    case "fees": return feesNet(row.stats);
    case "t": return row.entry.edge_test?.t ?? null;
    case "vol": return row.entry.edge_test?.daily_vol ?? null;
  }
}

function tClass(value: number | null | undefined) {
  if (value == null) return "text-muted-foreground";
  if (value >= 2) return "text-emerald-500";
  return value < 0 ? "text-rose-500" : "text-foreground";
}

// t on all settled markets since the bot's start, whatever the range: N / N needed and the
// t corrected for the number of bots tried.
function EdgeT({ entry }: { entry: BotData }) {
  const test = entry.edge_test;
  if (!test || test.t == null) return <span className="text-muted-foreground">—</span>;
  return (
    <span
      className="font-mono leading-tight"
      title={`Markets ${test.n} of ${test.n_needed ?? "—"} needed · corrected t ${formatT(test.deflated_t)} for ${test.trials} bots`}
      data-testid={`text-leaderboard-t-${entry.strat_instance_id}`}
    >
      <span className={`block font-semibold ${tClass(test.t)}`}>{formatT(test.t)}</span>
      <span className="block text-[10px] text-muted-foreground">
        {test.n}/{test.n_needed ?? "—"} · adj {formatT(test.deflated_t)}
      </span>
    </span>
  );
}

function RunningFor({ entry, now }: { entry: BotData; now: number }) {
  const since = runningSince(entry);
  const label = formatRunningFor(since, now);
  if (!label) return <span className="text-muted-foreground">—</span>;
  const started = formatCreatedFull(since);
  return (
    <span
      className="font-mono text-muted-foreground"
      title={started ? `Running since ${started}` : undefined}
      data-testid={`text-leaderboard-running-for-${entry.strat_instance_id}`}
    >
      {label}
    </span>
  );
}

function StatusBadge({ entry }: { entry: BotData }) {
  const active = entry.is_active === 1;
  return (
    <span className="inline-flex items-center gap-1.5">
      <span className={`h-1.5 w-1.5 rounded-full ${active ? "bg-emerald-400" : "bg-amber-400"}`} />
      <span className="text-xs">{active ? "Running" : "Paused"}</span>
      <span
        className={`text-[9px] px-1 py-px rounded ${
          entry.live_trading ? "bg-emerald-500/10 text-emerald-500" : "bg-sky-500/10 text-sky-500"
        }`}
      >
        {entry.live_trading ? "Live" : "Paper"}
      </span>
      {entry.twin_id && <Link2 className="h-3 w-3 text-violet-500" aria-label="Linked twin" />}
    </span>
  );
}

// Ranks the user's bots on fills settled in the chosen range. The bot list request carries
// every range, so opening the tab, a range change or a sort change is instant.
export default function BotLeaderboard({
  enabled,
  onOpenBot,
}: {
  enabled: boolean;
  onOpenBot: (id: string) => void;
}) {
  const [location, navigate] = useLocation();
  const search = useSearch();
  const rangeParam = new URLSearchParams(search).get("range");
  const range: Range = RANGES.some(([key]) => key === rangeParam) ? (rangeParam as Range) : "All";
  const setRange = (next: Range) =>
    navigate(next === "All" ? location : `${location}?range=${next}`, { replace: true });
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean }>({ key: "pnl", desc: true });
  const [runningOnly, setRunningOnly] = useState(true);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, []);

  // Same query and cache as the bot list: no extra request, and the data is there at once.
  const { data, isLoading, isError, refetch } = useBots(enabled);
  const { live, stale: liveStale } = useBotsLivePnl(enabled);

  const rows = useMemo<Row[]>(() => {
    const list = (data ?? [])
      .filter((entry) => !runningOnly || entry.is_active === 1)
      .map((entry) => ({ entry, stats: entry.ranges?.[range] ?? EMPTY_STATS, open: live?.[entry.strat_instance_id] ?? null }));
    const dir = sort.desc ? -1 : 1;
    const byPnl = (a: Row, b: Row) => (b.stats.pnl ?? -Infinity) - (a.stats.pnl ?? -Infinity);
    return list.sort((a, b) => {
      const va = sortValue(a, sort.key, now);
      const vb = sortValue(b, sort.key, now);
      if (va == null || vb == null) {
        if (va == null && vb == null) return byPnl(a, b);
        return va == null ? 1 : -1;
      }
      if (va < vb) return -dir;
      if (va > vb) return dir;
      return byPnl(a, b);
    });
  }, [data, live, now, range, runningOnly, sort]);

  // A click on the active column flips the direction; a new column starts high to low (names A to Z).
  const toggleSort = (key: SortKey) =>
    setSort((prev) => (prev.key === key ? { key, desc: !prev.desc } : { key, desc: key !== "name" }));

  const sortHead = (key: SortKey, label: string, align: "left" | "right" = "right") => {
    const active = sort.key === key;
    const Icon = active ? (sort.desc ? ArrowDown : ArrowUp) : ArrowUpDown;
    return (
      <TableHead
        className={align === "right" ? "text-right" : undefined}
        aria-sort={active ? (sort.desc ? "descending" : "ascending") : "none"}
      >
        <button
          type="button"
          onClick={() => toggleSort(key)}
          className={`inline-flex items-center gap-1 hover:text-foreground ${active ? "text-foreground" : ""} ${
            align === "right" ? "flex-row-reverse" : ""
          }`}
          data-testid={`sort-leaderboard-${key}`}
        >
          {label}
          <Icon className={`h-3 w-3 ${active ? "" : "opacity-40"}`} />
        </button>
      </TableHead>
    );
  };

  const chip = (active: boolean) =>
    `rounded px-2 py-1 text-[10px] font-mono max-md:flex-1 max-md:py-1.5 max-md:text-[13px] ${
      active ? "bg-muted text-foreground" : "text-muted-foreground hover:text-foreground"
    }`;

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2 max-md:flex-col max-md:items-stretch">
        <label className="flex cursor-pointer items-center gap-2 text-xs text-muted-foreground">
          <Switch
            checked={runningOnly}
            onCheckedChange={setRunningOnly}
            aria-label="Running bots only"
            data-testid="switch-leaderboard-running"
          />
          Running
        </label>
        <div
          className="flex rounded-md border border-border bg-background/60 p-0.5 max-md:w-full"
          aria-label="Leaderboard time range"
        >
          {RANGES.map(([item]) => (
            <button
              key={item}
              type="button"
              onClick={() => setRange(item)}
              aria-pressed={range === item}
              className={chip(range === item)}
              data-testid={`button-leaderboard-range-${item}`}
            >
              {item}
            </button>
          ))}
        </div>
      </div>

      {/* Phones: sort by P&L, ROI or trades; a second tap flips the order. */}
      <div className="md:hidden flex items-center gap-2 text-[13px]">
        <span className="text-muted-foreground">Sort</span>
        <div className="flex flex-1 rounded-md border border-border bg-background/60 p-0.5">
          {([["pnl", "P&L"], ["roi", "ROI"], ["trades", "Trades"]] as const).map(([key, label]) => {
            const active = sort.key === key;
            const Icon = sort.desc ? ArrowDown : ArrowUp;
            return (
              <button
                key={key}
                type="button"
                onClick={() => toggleSort(key)}
                aria-pressed={active}
                className={`${chip(active)} inline-flex items-center justify-center gap-1 font-sans`}
                data-testid={`sort-leaderboard-mobile-${key}`}
              >
                {label}
                {active && <Icon className="h-3.5 w-3.5" />}
              </button>
            );
          })}
        </div>
      </div>

      {isLoading ? (
        <div className="space-y-2">
          {[1, 2, 3, 4].map((i) => (
            <Skeleton key={i} className="h-14 rounded-lg" />
          ))}
        </div>
      ) : isError ? (
        <div className="text-center py-12 text-sm text-muted-foreground">
          The leaderboard did not load.{" "}
          <button type="button" className="underline" onClick={() => refetch()}>
            Try again
          </button>
        </div>
      ) : rows.length === 0 ? (
        <div className="text-center py-12 text-sm text-muted-foreground" data-testid="text-leaderboard-empty">
          {(data ?? []).length > 0 && runningOnly ? "No running bots." : "No bots yet."}
        </div>
      ) : (
        <>
          {/* Phones: a full-width ranked list, like a native leaderboard. */}
          <div className="md:hidden -mx-3 divide-y divide-border/50 border-y border-border/50">
            {rows.map(({ entry, stats }, index) => {
              const runningLabel = formatRunningFor(runningSince(entry), now);
              return (
              <button
                key={entry.strat_instance_id}
                type="button"
                onClick={() => onOpenBot(entry.strat_instance_id)}
                className="w-full text-left px-3 py-3 flex items-center gap-3 active:bg-muted/50"
                data-testid={`row-leaderboard-${entry.strat_instance_id}`}
              >
                <span className="w-6 shrink-0 text-center text-[15px] font-mono font-bold text-muted-foreground">
                  {index + 1}
                </span>
                <span className="relative h-10 w-10 shrink-0 rounded-full bg-muted flex items-center justify-center">
                  <Bot className="h-5 w-5 text-muted-foreground" />
                  <span
                    className={`absolute bottom-0 right-0 h-3 w-3 rounded-full border-2 border-background ${
                      entry.is_active === 1 ? "bg-emerald-400" : "bg-amber-400"
                    }`}
                  />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block text-[15px] font-bold leading-snug line-clamp-2 break-words">
                    {botName(entry)}
                  </span>
                  <span className="mt-0.5 block text-[13px] text-muted-foreground">
                    {stats.trades} trade{stats.trades !== 1 ? "s" : ""} · {entry.is_active === 1 ? "Running" : "Paused"}
                    {runningLabel ? ` · ${runningLabel}` : ""}
                    {entry.edge_test?.t != null ? ` · t ${formatT(entry.edge_test.t)}` : ""}
                    {entry.edge_test?.daily_vol != null ? ` · vol ${formatLogVol(entry.edge_test.daily_vol)}/day` : ""}
                  </span>
                </span>
                <span className="shrink-0 text-right font-mono leading-tight">
                  <span className={`block text-[15px] font-semibold ${tone(stats.pnl)}`}>{formatPnl(stats.pnl)}</span>
                  <span className={`mt-0.5 block text-[13px] ${tone(stats.roi_pct)}`}>{formatRoi(stats.roi_pct)}</span>
                </span>
              </button>
              );
            })}
          </div>

          <div className="max-md:hidden rounded-xl border border-border/70 bg-card overflow-hidden">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-12">#</TableHead>
                  {sortHead("name", "Bot", "left")}
                  {sortHead("status", "Status", "left")}
                  {sortHead("running", "Running for", "left")}
                  {sortHead("pnl", "P&L")}
                  {sortHead("open", "Open P&L")}
                  {sortHead("roi", "ROI after fees")}
                  {sortHead("trades", "Trades")}
                  {sortHead("wins", "Won / lost")}
                  {sortHead("fees", "Fees & rebates")}
                  {sortHead("t", "t-stat")}
                  {sortHead("vol", "Daily vol")}
                  <TableHead className="w-6" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map(({ entry, stats, open }, index) => (
                  <TableRow
                    key={entry.strat_instance_id}
                    onClick={() => onOpenBot(entry.strat_instance_id)}
                    className="cursor-pointer"
                    data-testid={`row-leaderboard-${entry.strat_instance_id}`}
                  >
                    <TableCell className="font-mono text-muted-foreground">{index + 1}</TableCell>
                    <TableCell className="font-medium max-w-[320px]">{botName(entry)}</TableCell>
                    <TableCell>
                      <StatusBadge entry={entry} />
                    </TableCell>
                    <TableCell>
                      <RunningFor entry={entry} now={now} />
                    </TableCell>
                    <TableCell className={`text-right font-mono font-semibold ${tone(stats.pnl)}`}>
                      <LiveValue value={stats.pnl} format={formatPnl} />
                    </TableCell>
                    <TableCell
                      className={`text-right font-mono ${open && open.open_fills > 0 && !liveStale ? tone(open.unrealized) : "text-muted-foreground"}`}
                      title={open ? openPnlTitle(open) : undefined}
                    >
                      {open && open.open_fills > 0 ? <LiveValue value={open.unrealized} format={formatPnl} /> : "—"}
                    </TableCell>
                    <TableCell className={`text-right font-mono ${tone(stats.roi_pct)}`}>
                      {formatRoi(stats.roi_pct)}
                    </TableCell>
                    <TableCell className="text-right font-mono">{stats.trades}</TableCell>
                    <TableCell className="text-right font-mono text-muted-foreground">
                      {stats.wins} / {stats.losses}
                    </TableCell>
                    <TableCell className="text-right font-mono text-muted-foreground">
                      {formatPnl(feesNet(stats))}
                    </TableCell>
                    <TableCell className="text-right">
                      <EdgeT entry={entry} />
                    </TableCell>
                    <TableCell
                      className="text-right font-mono text-muted-foreground"
                      title={entry.edge_test?.vol_days ? `${entry.edge_test.vol_days} days` : undefined}
                      data-testid={`text-leaderboard-vol-${entry.strat_instance_id}`}
                    >
                      {formatLogVol(entry.edge_test?.daily_vol)}
                    </TableCell>
                    <TableCell>
                      <ChevronRight className="h-3 w-3 text-muted-foreground/50" />
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </>
      )}
    </div>
  );
}
