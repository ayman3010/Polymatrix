import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useLocation } from "wouter";
import { BadgeCheck, RefreshCw } from "lucide-react";
import CopyButton from "@/components/CopyButton";
import PolymarketProfileLink from "@/components/PolymarketProfileLink";
import FavoriteButton from "@/components/FavoriteButton";
import apiClient from "@/lib/apiClient";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { describeError } from "@/lib/errors";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/classNames";

type Lookback = "1d" | "7d" | "30d";
type Frame = "all" | "5m" | "15m" | "hourly";
type Sort = "pnl" | "pnlPerDay" | "roi" | "winRate" | "markets" | "consistency" | "record";
type Style = "two-sided" | "late-favorite" | "longshot" | "directional";
type LeaderboardPeriod = "DAY" | "WEEK" | "MONTH" | "ALL";

type Stats = {
  pnl: number;
  pnlPerDay: number | null;
  fees: number;
  roi: number | null;
  markets: number;
  marketsPerDay: number | null;
  winRate: number;
  profitFactor: number | null;
  tStat: number | null;
  avgEntry: number | null;
  lateShare: number | null;
  bothSides: number;
  bestWin: number;
  worstLoss: number;
  maxDrawdown: number;
  blocks: number[] | null;
  positiveBlocks: number | null;
  coveredDays: number;
  partial: boolean;
  style: Style;
};

// Polymarket's own daily PnL for the wallet (all markets, after fees, with rebates and rewards).
type Daily = {
  days: number;
  pnl: number;
  pnlAfterFees: number;
  rebates: number;
  positiveDays: number;
  bestDay: number;
  worstDay: number;
  maxDrawdown: number;
  tStat: number | null;
  volume: number;
  trades: number;
  series: number[];
  endMs: number;
};

type Leader = {
  wallet: string;
  userName: string;
  profileImage: string | null;
  verifiedBadge: boolean;
  lb: Partial<Record<LeaderboardPeriod, { rank: number | null; pnl: number; vol: number }>>;
  role: "maker" | "taker" | "mixed" | null;
  takerShare: number | null;
  lastActiveMs: number | null;
  stats: Stats;
  daily?: Daily | null;
};

type Response = {
  window: Lookback;
  frame: Frame;
  total: number;
  scan: { running: boolean; done: number; total: number; finishedAt: number | null; error: string | null };
  leaders: Leader[];
};

const WINDOWS: Array<{ value: Lookback; label: string }> = [
  { value: "1d", label: "24h" },
  { value: "7d", label: "7d" },
  { value: "30d", label: "30d" },
];

const FRAMES: Array<{ value: Frame; label: string }> = [
  { value: "all", label: "All Up/Down" },
  { value: "5m", label: "5 min" },
  { value: "15m", label: "15 min" },
  { value: "hourly", label: "Hourly+" },
];

const MIN_MARKETS = [1, 20, 50, 100];

// Markets settled per day. Nobody sustains this many Up/Down markets around the clock by hand, so the higher
// steps leave systematic wallets, whose results also rest on far more trades than a lucky human streak.
const PACE_STEPS = [
  { value: 0, label: "Any" },
  { value: 50, label: "50+/day" },
  { value: 150, label: "150+/day" },
  { value: 500, label: "500+/day" },
];

const STYLES: Record<Style, { label: string; hint: string }> = {
  "two-sided": {
    label: "Two-sided",
    hint: "Holds both Up and Down in most markets: a market-maker or pair-arbitrage pattern.",
  },
  "late-favorite": {
    label: "Late favorite",
    hint: "Over 40% of the money goes into tokens bought at 90¢ or more: near-certain outcomes, small payoffs, rare big losses.",
  },
  longshot: { label: "Longshot", hint: "Average entry price of 35¢ or less." },
  directional: { label: "Directional", hint: "Mostly one side per market, at mid-range prices." },
};

const PERIOD_LABELS: Array<{ key: LeaderboardPeriod; label: string }> = [
  { key: "DAY", label: "24h" },
  { key: "WEEK", label: "7d" },
  { key: "MONTH", label: "30d" },
  { key: "ALL", label: "All" },
];

const usd = (value: number) =>
  `${value < 0 ? "−" : ""}$${Math.abs(value).toLocaleString(undefined, { maximumFractionDigits: 0 })}`;
const signedUsd = (value: number) => `${value > 0 ? "+" : ""}${usd(value)}`;
const pct = (value: number | null, digits = 0) => (value == null ? "—" : `${(value * 100).toFixed(digits)}%`);
const compactUsd = (value: number) => {
  const abs = Math.abs(value);
  const text =
    abs >= 1e6 ? `${(abs / 1e6).toFixed(1)}M` : abs >= 1e3 ? `${(abs / 1e3).toFixed(abs >= 1e5 ? 0 : 1)}K` : abs.toFixed(0);
  return `${value < 0 ? "−" : value > 0 ? "+" : ""}$${text}`;
};

function formatAddress(wallet: string): string {
  return wallet.length < 12 ? wallet : `${wallet.slice(0, 6)}…${wallet.slice(-4)}`;
}

function ago(ms: number | null): string {
  if (!ms) return "—";
  const minutes = Math.max(0, Math.round((Date.now() - ms) / 60_000));
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

function SortHead({
  label,
  sort,
  active,
  onSort,
  className,
}: {
  label: string;
  sort: Sort;
  active: Sort;
  onSort: (sort: Sort) => void;
  className?: string;
}) {
  return (
    <TableHead
      className={cn(
        "text-muted-foreground font-bold uppercase tracking-wider text-[10px] whitespace-nowrap",
        className,
      )}
    >
      <button
        type="button"
        onClick={() => onSort(sort)}
        className={cn("uppercase tracking-wider hover:text-foreground", active === sort && "text-foreground")}
        data-testid={`sort-updown-${sort}`}
      >
        {label}
        {active === sort ? " ↓" : ""}
      </button>
    </TableHead>
  );
}

function PlainHead({ children, className }: { children: React.ReactNode; className?: string }) {
  return (
    <TableHead
      className={cn(
        "text-muted-foreground font-bold uppercase tracking-wider text-[10px] whitespace-nowrap",
        className,
      )}
    >
      {children}
    </TableHead>
  );
}

function Consistency({ stats }: { stats: Stats }) {
  const { blocks, positiveBlocks, tStat } = stats;
  if (!blocks) return <span className="text-xs text-muted-foreground">too few markets</span>;
  const peak = Math.max(...blocks.map((b) => Math.abs(b)), 1);
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <div className="flex items-center gap-2">
          <div className="flex h-6 items-end gap-0.5">
            {blocks.map((block, index) => (
              <div
                key={index}
                className={cn("w-1.5 rounded-sm", block > 0 ? "bg-emerald-500" : "bg-rose-500")}
                style={{ height: `${Math.max(15, (Math.abs(block) / peak) * 100)}%` }}
              />
            ))}
          </div>
          <div className="text-[11px] leading-tight font-mono">
            <div>{positiveBlocks}/4</div>
            <div className={cn("text-muted-foreground", tStat != null && tStat >= 3 && "text-emerald-500")}>
              {tStat == null ? "t —" : `t ${tStat.toFixed(1)}`}
            </div>
          </div>
        </div>
      </TooltipTrigger>
      <TooltipContent className="max-w-xs text-xs">
        The window's markets split into 4 equal chronological blocks; bars are each block's PnL
        ({blocks.map(usd).join(" · ")}). The t value is the average PnL per market divided by its standard
        error: above about 3 means profit was steady, below about 2 could be luck.
      </TooltipContent>
    </Tooltip>
  );
}

function DailyRecord({ daily }: { daily?: Daily | null }) {
  if (!daily) return <span className="text-xs text-muted-foreground">—</span>;
  const peak = Math.max(...daily.series.map((value) => Math.abs(value)), 1);
  const steady = daily.positiveDays / daily.days >= 0.8;
  const through = new Date(daily.endMs - 1).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <div className="flex items-center gap-2" data-testid="updown-daily-record">
          <div className="flex h-7 items-center gap-px">
            {daily.series.map((value, index) => {
              // Square-root scale, so one huge day doesn't flatten every other bar.
              const height = Math.max(1, Math.round(Math.sqrt(Math.abs(value) / peak) * 13));
              return (
                <div key={index} className="flex h-full w-0.5 flex-col">
                  <div className="flex flex-1 items-end">
                    {value > 0 && <div className="w-full bg-emerald-500" style={{ height }} />}
                  </div>
                  <div className="flex flex-1 items-start">
                    {value < 0 && <div className="w-full bg-rose-500" style={{ height }} />}
                  </div>
                </div>
              );
            })}
          </div>
          <div className="text-[11px] leading-tight font-mono">
            <div className={cn(steady && "text-emerald-500")}>
              {daily.positiveDays}/{daily.days}d
            </div>
            <div className={cn(daily.pnl < 0 ? "text-rose-500" : "text-muted-foreground")}>{compactUsd(daily.pnl)}</div>
          </div>
        </div>
      </TooltipTrigger>
      <TooltipContent className="max-w-xs space-y-1.5 text-xs">
        <p>
          Polymarket's own daily PnL for this wallet over its last {daily.days} complete UTC days (through {through}),
          across all its markets, not only Up/Down.
        </p>
        <p className="font-mono">
          {signedUsd(daily.pnlAfterFees)} after fees + {usd(daily.rebates)} rebates and rewards = {signedUsd(daily.pnl)}
        </p>
        <p>
          Profitable on {daily.positiveDays} of {daily.days} days. Best day {signedUsd(daily.bestDay)}, worst{" "}
          {signedUsd(daily.worstDay)}, deepest drawdown {usd(daily.maxDrawdown)}.
        </p>
        <p>
          Traded {usd(daily.volume)} over {daily.trades.toLocaleString()} trades
          {daily.volume > 0 ? ` (PnL is ${((daily.pnl / daily.volume) * 100).toFixed(2)}% of volume)` : ""}.
          {daily.tStat != null && ` t ${daily.tStat.toFixed(1)}: above about 3 means profit arrives most days.`}
        </p>
      </TooltipContent>
    </Tooltip>
  );
}

function LeaderboardPresence({ lb }: { lb: Leader["lb"] }) {
  return (
    <div className="flex gap-1">
      {PERIOD_LABELS.map(({ key, label }) => {
        const entry = lb[key];
        return (
          <Tooltip key={key}>
            <TooltipTrigger asChild>
              <span
                className={cn(
                  "rounded px-1 py-0.5 text-[10px] font-mono",
                  entry ? "bg-primary/15 text-primary" : "bg-muted text-muted-foreground/50",
                )}
              >
                {label}
              </span>
            </TooltipTrigger>
            <TooltipContent className="text-xs">
              {entry
                ? `#${entry.rank ?? "?"} on the crypto leaderboard (${label}), ${signedUsd(entry.pnl)} on all crypto markets`
                : `Not in the top 100 of the crypto leaderboard (${label})`}
            </TooltipContent>
          </Tooltip>
        );
      })}
    </div>
  );
}

export default function UpDownLeaders() {
  const [, navigate] = useLocation();
  const queryClient = useQueryClient();
  const [lookback, setLookback] = useState<Lookback>("7d");
  const [frame, setFrame] = useState<Frame>("all");
  const [sort, setSort] = useState<Sort>("pnl");
  const [minMarkets, setMinMarkets] = useState(20);
  const [pace, setPace] = useState(150);

  const { data, isLoading, isFetching, error, refetch } = useQuery<Response>({
    queryKey: ["updownLeaders", lookback, frame, sort, minMarkets, pace],
    queryFn: () =>
      apiClient.getUpDownLeaders({ window: lookback, frame, sort, minMarkets, minPerDay: pace, limit: 100 }),
    placeholderData: (previous) => previous,
    refetchInterval: (query) => (query.state.data?.scan.running ? 5000 : false),
    staleTime: 30_000,
  });

  const scan = data?.scan;
  const leaders = data?.leaders ?? [];
  const progress = scan && scan.total > 0 ? Math.min(100, Math.round((scan.done / scan.total) * 100)) : 0;

  const rescan = async () => {
    await apiClient.getUpDownLeaders({ limit: 1, refresh: true });
    await queryClient.invalidateQueries({ queryKey: ["updownLeaders"] });
  };

  return (
    <div className="space-y-4" data-testid="updown-leaders">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div className="space-y-1">
          <h1 className="max-sm:hidden text-2xl font-bold tracking-tight">Up/Down Leaders</h1>
        </div>
        <Tabs value={lookback} onValueChange={(value) => setLookback(value as Lookback)}>
          <TabsList>
            {WINDOWS.map((option) => (
              <TabsTrigger key={option.value} value={option.value} data-testid={`tab-updown-window-${option.value}`}>
                {option.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <Tabs value={frame} onValueChange={(value) => setFrame(value as Frame)}>
          <TabsList>
            {FRAMES.map((option) => (
              <TabsTrigger
                key={option.value}
                value={option.value}
                className="px-2.5 py-1 text-xs sm:text-sm"
                data-testid={`tab-updown-frame-${option.value}`}
              >
                {option.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </Tabs>
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          Min markets
          <Select value={String(minMarkets)} onValueChange={(value) => setMinMarkets(Number(value))}>
            <SelectTrigger className="h-8 w-20" data-testid="select-updown-min-markets">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {MIN_MARKETS.map((value) => (
                <SelectItem key={value} value={String(value)}>
                  {value === 1 ? "Any" : `${value}+`}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="cursor-help underline decoration-dotted underline-offset-4">Pace</span>
            </TooltipTrigger>
            <TooltipContent className="max-w-xs text-xs">
              Up/Down markets settled per day, averaged over the scanned part of the window. Hundreds a day, around
              the clock, can't be done by hand, so those wallets are systematic and their results rest on far more
              trades than a human's lucky streak.
            </TooltipContent>
          </Tooltip>
          <Select value={String(pace)} onValueChange={(value) => setPace(Number(value))}>
            <SelectTrigger className="h-8 w-28" data-testid="select-updown-pace">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {PACE_STEPS.map((step) => (
                <SelectItem key={step.value} value={String(step.value)}>
                  {step.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="ml-auto flex items-center gap-3 text-xs text-muted-foreground" data-testid="updown-scan-status">
          {scan?.running ? (
            <>
              <div className="h-1.5 w-28 overflow-hidden rounded-full bg-muted">
                <div className="h-full bg-primary transition-all" style={{ width: `${progress}%` }} />
              </div>
              <span className="font-mono">
                Scanning wallets {scan.done}/{scan.total || "…"}
              </span>
            </>
          ) : (
            <>
              <span>
                {scan?.error
                  ? "Last scan failed"
                  : scan?.finishedAt
                    ? `Scanned ${ago(scan.finishedAt)}`
                    : "Results saved from an earlier scan"}
              </span>
              <Button size="sm" variant="outline" className="h-7 gap-1.5" onClick={rescan} data-testid="button-updown-rescan">
                <RefreshCw className="h-3 w-3" />
                Rescan
              </Button>
            </>
          )}
        </div>
      </div>

      <div
        className={cn(
          "feed overflow-x-auto rounded-lg border border-border bg-card",
          isFetching && !isLoading && "opacity-60",
        )}
      >
        <Table>
          <TableHeader>
            <TableRow className="border-border hover:bg-transparent">
              <PlainHead className="w-12 py-3">#</PlainHead>
              <PlainHead>Trader</PlainHead>
              <SortHead label="PnL" sort="pnl" active={sort} onSort={setSort} className="text-right" />
              <SortHead label="ROI" sort="roi" active={sort} onSort={setSort} className="text-right" />
              <SortHead label="Win rate" sort="winRate" active={sort} onSort={setSort} className="text-right" />
              <SortHead label="Markets" sort="markets" active={sort} onSort={setSort} className="text-right" />
              <PlainHead className="text-right">Avg entry</PlainHead>
              <SortHead label="Consistency" sort="consistency" active={sort} onSort={setSort} />
              <SortHead label="30d record" sort="record" active={sort} onSort={setSort} />
              <PlainHead>Crypto top 100</PlainHead>
              <PlainHead className="text-right pr-6">Last trade</PlainHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoading &&
              Array.from({ length: 8 }).map((_, index) => (
                <TableRow key={`skeleton-${index}`} className="border-border">
                  {Array.from({ length: 11 }).map((__, cell) => (
                    <TableCell key={cell}>
                      <Skeleton className="h-4 w-full min-w-8" />
                    </TableCell>
                  ))}
                </TableRow>
              ))}

            {!isLoading && error && (
              <TableRow className="border-border hover:bg-transparent">
                <TableCell colSpan={11} className="py-10 text-center">
                  <p className="text-sm text-muted-foreground">{describeError(error, "the Up/Down leaders")}</p>
                  <Button variant="outline" size="sm" className="mt-3" onClick={() => refetch()}>
                    Retry
                  </Button>
                </TableCell>
              </TableRow>
            )}

            {!isLoading && !error && leaders.length === 0 && (
              <TableRow className="border-border hover:bg-transparent">
                <TableCell colSpan={11} className="py-10 text-center text-sm text-muted-foreground">
                  {scan?.running
                    ? "Scanning wallets. The first results appear within a minute or two."
                    : "No wallets match. Try a longer window, a lower pace or a lower minimum."}
                </TableCell>
              </TableRow>
            )}

            {!error &&
              leaders.map((leader, index) => {
                const { stats } = leader;
                const label = leader.userName || formatAddress(leader.wallet);
                const href = `/trader/${leader.wallet}`;
                const stale = leader.lastActiveMs != null && Date.now() - leader.lastActiveMs > 7 * 86_400_000;
                return (
                  <TableRow
                    key={leader.wallet}
                    className="border-border cursor-pointer"
                    data-testid={`row-updown-${leader.wallet}`}
                    onClick={() => navigate(href)}
                  >
                    <TableCell className="font-mono text-sm text-muted-foreground">{index + 1}</TableCell>
                    <TableCell className="py-3">
                      <div className="flex items-center gap-2 min-w-0">
                        <Link
                          href={href}
                          className="flex items-center gap-3 min-w-0"
                          onClick={(event) => event.stopPropagation()}
                        >
                          <Avatar className="w-9 h-9 border border-border">
                            <AvatarImage src={leader.profileImage || undefined} alt={label} />
                            <AvatarFallback className="text-xs font-mono">
                              {label.replace(/^0x/, "").slice(0, 2).toUpperCase()}
                            </AvatarFallback>
                          </Avatar>
                          <div className="min-w-0">
                            <div className="flex items-center gap-1.5 min-w-0">
                              <span className="font-semibold text-sm text-foreground truncate max-w-40">{label}</span>
                              {leader.verifiedBadge && <BadgeCheck className="w-3.5 h-3.5 text-primary shrink-0" />}
                            </div>
                            <div className="flex flex-wrap items-center gap-1 pt-0.5">
                              <Tooltip>
                                <TooltipTrigger asChild>
                                  <span className="rounded border border-border px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
                                    {STYLES[stats.style].label}
                                  </span>
                                </TooltipTrigger>
                                <TooltipContent className="max-w-xs text-xs">
                                  {STYLES[stats.style].hint} (A rough label from entry prices and how often both sides are held:{" "}
                                  {pct(stats.bothSides)} of markets two-sided, {pct(stats.lateShare)} of money at 90¢+.)
                                </TooltipContent>
                              </Tooltip>
                              {leader.role && (
                                <Tooltip>
                                  <TooltipTrigger asChild>
                                    <span className="rounded border border-border px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
                                      {leader.role}
                                    </span>
                                  </TooltipTrigger>
                                  <TooltipContent className="max-w-xs text-xs">
                                    {pct(leader.takerShare)} of this wallet's recent fills (all markets) were taker fills.
                                    Makers rest orders and earn rebates, which are not in the PnL shown here.
                                  </TooltipContent>
                                </Tooltip>
                              )}
                            </div>
                          </div>
                        </Link>
                        <div className="hidden items-center sm:flex">
                          <FavoriteButton
                            trader={{ wallet: leader.wallet, name: label, avatar: leader.profileImage }}
                          />
                          <CopyButton value={leader.wallet} label="Copy wallet address" />
                          <PolymarketProfileLink wallet={leader.wallet} />
                        </div>
                      </div>
                    </TableCell>
                    <TableCell className="text-right">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <div
                            className={cn(
                              "font-mono text-sm font-bold",
                              stats.pnl >= 0 ? "text-emerald-500" : "text-rose-500",
                            )}
                          >
                            {signedUsd(stats.pnl)}
                          </div>
                        </TooltipTrigger>
                        <TooltipContent className="max-w-xs text-xs">
                          Net of about {usd(stats.fees)} in taker fees. Fees are exact for tokens still held and
                          estimated for redeemed ones (7% × price × (1 − price) per share, scaled by the wallet's taker
                          share). Maker rebates are not included.
                        </TooltipContent>
                      </Tooltip>
                      <div className="font-mono text-[11px] text-muted-foreground">
                        {stats.pnlPerDay == null ? "" : `${signedUsd(stats.pnlPerDay)}/day`}
                      </div>
                      {stats.partial && (
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <div className="text-[10px] text-amber-500">only last {stats.coveredDays.toFixed(1)}d</div>
                          </TooltipTrigger>
                          <TooltipContent className="max-w-xs text-xs">
                            This wallet trades so often that only its newest ~2,000 closed positions were scanned, so
                            the window is cut short. Compare it by PnL per day and ROI, not by total.
                          </TooltipContent>
                        </Tooltip>
                      )}
                    </TableCell>
                    <TableCell className="text-right font-mono text-sm">
                      <div className={cn(stats.roi != null && stats.roi < 0 && "text-rose-500")}>
                        {pct(stats.roi, 1)}
                      </div>
                      <div className="whitespace-nowrap text-[11px] text-muted-foreground">
                        PF {stats.profitFactor == null ? "—" : stats.profitFactor.toFixed(2)}
                      </div>
                    </TableCell>
                    <TableCell className="text-right font-mono text-sm">{pct(stats.winRate)}</TableCell>
                    <TableCell className="text-right font-mono text-sm">
                      <div>{stats.markets.toLocaleString()}</div>
                      <div className="text-[11px] text-muted-foreground">
                        {stats.marketsPerDay == null ? "" : `${stats.marketsPerDay.toLocaleString()}/day`}
                      </div>
                    </TableCell>
                    <TableCell className="text-right font-mono text-sm">
                      {stats.avgEntry == null ? "—" : `${Math.round(stats.avgEntry * 100)}¢`}
                    </TableCell>
                    <TableCell>
                      <Consistency stats={stats} />
                    </TableCell>
                    <TableCell>
                      <DailyRecord daily={leader.daily} />
                    </TableCell>
                    <TableCell>
                      <LeaderboardPresence lb={leader.lb} />
                    </TableCell>
                    <TableCell
                      className={cn("text-right pr-6 text-xs text-muted-foreground", stale && "text-amber-500")}
                    >
                      {ago(leader.lastActiveMs)}
                    </TableCell>
                  </TableRow>
                );
              })}
          </TableBody>
        </Table>
      </div>

      <p className="text-xs text-muted-foreground">
        Results of settled Up/Down tokens (5m, 15m, hourly, 4h, daily) that ended inside the window, net of taker fees
        (estimated for redeemed tokens). Maker rebates and rewards are paid separately and are not included. Profit here
        is not proof of an edge: speed, rebates and settlement quirks can all produce it, so read the wallet's Stats tab
        before copying anything. The 30d record is Polymarket's own daily PnL for the wallet (all markets, after fees,
        with rebates and rewards), so it isn't limited to Up/Down or to the newest 2,000 positions.
      </p>
    </div>
  );
}
