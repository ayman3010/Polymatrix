import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useLocation, useSearch } from "wouter";
import { BadgeCheck, Bot, ChevronLeft, ChevronRight, TrendingDown, TrendingUp } from "lucide-react";
import Navbar from "@/components/Navbar";
import CopyButton from "@/components/CopyButton";
import PolymarketProfileLink from "@/components/PolymarketProfileLink";
import FavoriteButton from "@/components/FavoriteButton";
import UpDownLeaders from "@/components/UpDownLeaders";
import DataSource from "@/components/DataSource";
import { describeError } from "@/lib/errors";
import { useFavoriteTraders } from "@/hooks/useFavoriteTraders";
import apiClient from "@/lib/apiClient";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/classNames";
import SwipePages from "@/components/SwipePages";

type LeaderboardPeriod = "DAY" | "WEEK" | "MONTH" | "ALL";
type LeaderboardCategory =
  | "OVERALL"
  | "POLITICS"
  | "SPORTS"
  | "ESPORTS"
  | "CRYPTO"
  | "CULTURE"
  | "MENTIONS"
  | "WEATHER"
  | "ECONOMICS"
  | "TECH"
  | "FINANCE";

type LeaderboardTrader = {
  rank: number | null;
  wallet: string;
  userName: string;
  pnl: number;
  vol: number;
  profileImage: string | null;
  xUsername: string | null;
  verifiedBadge: boolean;
  potentialBot: boolean;
};

type LeaderboardResponse = {
  period: LeaderboardPeriod;
  orderBy: string;
  category: string;
  traders: LeaderboardTrader[];
  hasMore: boolean;
};

const PERIODS: Array<{ value: LeaderboardPeriod; label: string }> = [
  { value: "DAY", label: "24h" },
  { value: "WEEK", label: "Week" },
  { value: "MONTH", label: "Month" },
  { value: "ALL", label: "All" },
];

const CATEGORIES: Array<{ value: LeaderboardCategory; label: string }> = [
  { value: "OVERALL", label: "Overall" },
  { value: "POLITICS", label: "Politics" },
  { value: "SPORTS", label: "Sports" },
  { value: "ESPORTS", label: "Esports" },
  { value: "CRYPTO", label: "Crypto" },
  { value: "CULTURE", label: "Culture" },
  { value: "MENTIONS", label: "Mentions" },
  { value: "WEATHER", label: "Weather" },
  { value: "ECONOMICS", label: "Economics" },
  { value: "TECH", label: "Tech" },
  { value: "FINANCE", label: "Finance" },
];

const PAGE_SIZE = 50;
const MAX_OFFSET = 1000;
const MAX_PAGES = Math.floor(MAX_OFFSET / PAGE_SIZE);
const CATEGORY_VALUES = new Set(CATEGORIES.map((option) => option.value));
const PERIOD_VALUES = new Set(PERIODS.map((option) => option.value));

function parseCategory(raw: string | null): LeaderboardCategory {
  const value = (raw || "").toUpperCase() as LeaderboardCategory;
  return CATEGORY_VALUES.has(value) ? value : "OVERALL";
}

function parsePeriod(raw: string | null): LeaderboardPeriod {
  const value = (raw || "").toUpperCase() as LeaderboardPeriod;
  return PERIOD_VALUES.has(value) ? value : "DAY";
}

function parsePage(raw: string | null): number {
  const value = Number(raw);
  if (!Number.isInteger(value) || value < 1) return 0;
  return Math.min(MAX_PAGES - 1, value - 1);
}

function tradersHref(
  category: LeaderboardCategory,
  page: number,
  period: LeaderboardPeriod,
  onlyBots: boolean,
): string {
  const params = new URLSearchParams();
  if (period !== "DAY") params.set("period", period);
  if (category !== "OVERALL") params.set("category", category);
  if (page > 0) params.set("page", String(page + 1));
  if (onlyBots) params.set("bots", "only");
  const query = params.toString();
  return query ? `/traders?${query}` : "/traders";
}

function formatUsd(value: number, signed = false): string {
  const formatted = Math.abs(value).toLocaleString(undefined, {
    maximumFractionDigits: 0,
  });
  if (!signed) return `$${formatted}`;
  return `${value >= 0 ? "+" : "-"}$${formatted}`;
}

function formatAddress(wallet: string): string {
  if (!wallet) return "Unknown";
  if (wallet.length < 12) return wallet;
  return `${wallet.slice(0, 6)}…${wallet.slice(-4)}`;
}

function traderLabel(trader: LeaderboardTrader): string {
  return trader.userName || formatAddress(trader.wallet);
}

function initials(trader: LeaderboardTrader): string {
  const label = traderLabel(trader);
  if (label.startsWith("0x")) return label.slice(2, 4).toUpperCase();
  return label.slice(0, 2).toUpperCase();
}

function pageItems(current: number, total: number): Array<number | "ellipsis"> {
  if (total <= 7) return Array.from({ length: total }, (_, index) => index + 1);
  const pages: Array<number | "ellipsis"> = [1];
  const start = Math.max(2, current - 1);
  const end = Math.min(total - 1, current + 1);
  if (start > 2) pages.push("ellipsis");
  for (let page = start; page <= end; page += 1) pages.push(page);
  if (end < total - 1) pages.push("ellipsis");
  pages.push(total);
  return pages;
}

export default function Traders() {
  const [location, navigate] = useLocation();
  const { favorites, signedIn } = useFavoriteTraders();
  // Up/Down leaders has its own URL (/traders/updown); the other two tabs share /traders.
  // ?view=favorites opens the Favorites tab (the phone menu links there).
  const [tab, setTab] = useState<"leaderboard" | "favorites">(() =>
    new URLSearchParams(window.location.search).get("view") === "favorites" ? "favorites" : "leaderboard",
  );
  const view = location.startsWith("/traders/updown") ? "updown" : tab;
  const TRADER_VIEWS = ["leaderboard", "updown", "favorites"] as const;
  const changeView = (value: string) => {
    if (value === "updown") {
      navigate("/traders/updown");
      return;
    }
    setTab(value as "leaderboard" | "favorites");
    if (view === "updown") navigate("/traders");
  };
  const search = useSearch();
  const params = new URLSearchParams(search.startsWith("?") ? search.slice(1) : search);
  const period = parsePeriod(params.get("period"));
  const category = parseCategory(params.get("category"));
  const page = parsePage(params.get("page"));
  const onlyBots = params.get("bots") === "only";
  const categoryLabel = CATEGORIES.find((option) => option.value === category)?.label ?? "Overall";
  const goTo = (next: {
    category?: LeaderboardCategory;
    page?: number;
    period?: LeaderboardPeriod;
    onlyBots?: boolean;
  }) => {
    const href = tradersHref(
      next.category ?? category,
      next.page ?? page,
      next.period ?? period,
      next.onlyBots ?? onlyBots,
    );
    if (href === tradersHref(category, page, period, onlyBots)) return;
    navigate(href, { replace: true });
  };
  const {
    data,
    isLoading,
    isFetching,
    error,
    refetch,
    dataUpdatedAt,
  } = useQuery<LeaderboardResponse>({
    queryKey: ["traderLeaderboard", period, category, page],
    queryFn: () =>
      apiClient.getTraderLeaderboard({
        period,
        orderBy: "PNL",
        category,
        limit: PAGE_SIZE,
        offset: page * PAGE_SIZE,
      }),
    placeholderData: (previousData, previousQuery) =>
      previousQuery?.queryKey[1] === period && previousQuery?.queryKey[2] === category
        ? previousData
        : undefined,
    staleTime: 60_000,
    // The other tabs hide this table, so don't spend ~50 API calls on it behind them.
    enabled: view === "leaderboard",
  });

  const pageTraders = data?.traders ?? [];
  const pageWallets = pageTraders.map((trader) => trader.wallet).filter(Boolean);
  const { data: netPnl } = useQuery<Record<string, number | null>>({
    queryKey: ["traderNetPnl", pageWallets.join(",")],
    queryFn: () => apiClient.getTradersNetPnl(pageWallets),
    enabled: view === "leaderboard" && pageWallets.length > 0,
    staleTime: 5 * 60_000,
  });
  const potentialBotCount = pageTraders.filter((trader) => trader.potentialBot).length;
  const traders = onlyBots ? pageTraders.filter((trader) => trader.potentialBot) : pageTraders;
  const totalPages = !data
    ? 1
    : data.hasMore || pageTraders.length === PAGE_SIZE
      ? MAX_PAGES
      : Math.max(1, page + 1);
  const currentPage = page + 1;

  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />

      <div className="max-w-7xl mx-auto px-3 sm:px-6 pt-0 pb-4 sm:pt-3 space-y-3 sm:space-y-4">
        <Tabs value={view} onValueChange={changeView}>
          <TabsList id="traders-tabs">
            <TabsTrigger value="leaderboard" data-testid="tab-view-leaderboard">Rankings</TabsTrigger>
            <TabsTrigger value="updown" data-testid="tab-view-updown">Up or down</TabsTrigger>
            <TabsTrigger value="favorites" data-testid="tab-view-favorites">
              Favorites{favorites.length > 0 ? ` (${favorites.length})` : ""}
            </TabsTrigger>
          </TabsList>
        </Tabs>

        {/* Phones: the three views slide side by side with the finger. */}
        <SwipePages className="max-sm:!mt-0" tabsId="traders-tabs" index={TRADER_VIEWS.indexOf(view)} onIndexChange={(i) => changeView(TRADER_VIEWS[i])}>
          <div className="space-y-3 sm:space-y-4">
            <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-center">
                <h1 className="sr-only">Top Gainers</h1>
                <Tabs
                  value={period}
                  onValueChange={(value) => goTo({ period: value as LeaderboardPeriod, page: 0 })}
                >
                  <TabsList>
                    {PERIODS.map((option) => (
                      <TabsTrigger key={option.value} value={option.value} data-testid={`tab-period-${option.value}`}>
                        {option.label}
                      </TabsTrigger>
                    ))}
                  </TabsList>
                </Tabs>
              <Tabs
                value={category}
                onValueChange={(value) => goTo({ category: value as LeaderboardCategory, page: 0 })}
              >
                <TabsList
                  className="h-10 w-full justify-start overflow-x-auto flex-nowrap sm:h-9 sm:w-auto sm:max-w-full"
                  data-testid="tabs-leaderboard-category"
                >
                  {CATEGORIES.map((option) => (
                    <TabsTrigger
                      key={option.value}
                      value={option.value}
                      className="px-2.5 text-xs sm:text-sm"
                      data-testid={`tab-category-${option.value}`}
                    >
                      {option.label}
                    </TabsTrigger>
                  ))}
                </TabsList>
              </Tabs>
              <label className="flex w-fit cursor-pointer items-center gap-2 text-sm text-muted-foreground sm:ml-auto">
                <Switch
                  checked={onlyBots}
                  onCheckedChange={(checked) => goTo({ onlyBots: checked })}
                  data-testid="switch-only-bots"
                />
                <Bot className="w-4 h-4" />
                Bots only
                {data && <span className="max-sm:hidden font-mono text-xs">({potentialBotCount})</span>}
              </label>
            </div>

            <div className={cn("feed rounded-lg border border-border bg-card overflow-hidden", isFetching && !isLoading && "opacity-60")}>
              <Table className="table-fixed sm:table-auto">
                <TableHeader className="max-sm:hidden">
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="w-10 sm:w-16 px-2 sm:px-4 text-muted-foreground font-bold uppercase tracking-wider text-[10px] py-3">
                      Rank
                    </TableHead>
                    <TableHead className="px-2 sm:px-4 text-muted-foreground font-bold uppercase tracking-wider text-[10px]">
                      Trader
                    </TableHead>
                    <TableHead className="hidden sm:table-cell text-right text-muted-foreground font-bold uppercase tracking-wider text-[10px]">
                      Volume
                    </TableHead>
                    <TableHead className="hidden sm:table-cell text-right text-muted-foreground font-bold uppercase tracking-wider text-[10px]">
                      Net, all time
                    </TableHead>
                    <TableHead className="w-[112px] sm:w-auto text-right pr-3 sm:pr-6 text-muted-foreground font-bold uppercase tracking-wider text-[10px]">
                      Profit
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {isLoading &&
                    Array.from({ length: 8 }).map((_, index) => (
                      <TableRow key={`skeleton-${index}`} className="border-border">
                        <TableCell><Skeleton className="h-4 w-6" /></TableCell>
                        <TableCell>
                          <div className="flex items-center gap-3">
                            <Skeleton className="h-9 w-9 rounded-full" />
                            <div className="space-y-2">
                              <Skeleton className="h-4 w-28" />
                              <Skeleton className="h-3 w-20" />
                            </div>
                          </div>
                        </TableCell>
                        <TableCell className="hidden sm:table-cell text-right"><Skeleton className="ml-auto h-4 w-16" /></TableCell>
                        <TableCell className="hidden sm:table-cell text-right"><Skeleton className="ml-auto h-4 w-16" /></TableCell>
                        <TableCell className="w-[112px] sm:w-auto text-right pl-1 pr-3 sm:pl-4 sm:pr-6"><Skeleton className="ml-auto h-4 w-20" /></TableCell>
                      </TableRow>
                    ))}

                  {!isLoading && error && (
                    <TableRow className="border-border hover:bg-transparent">
                      <TableCell colSpan={5} className="py-10 text-center">
                        <p className="text-sm text-muted-foreground">{describeError(error, "the leaderboard")}</p>
                        <Button variant="outline" size="sm" className="mt-3" onClick={() => refetch()}>
                          Retry
                        </Button>
                      </TableCell>
                    </TableRow>
                  )}

                  {!isLoading && !error && traders.length === 0 && (
                    <TableRow className="border-border hover:bg-transparent">
                      <TableCell colSpan={5} className="py-10 text-center text-sm text-muted-foreground">
                        {onlyBots && pageTraders.length > 0
                          ? "No probable bots on this page."
                          : "No traders ranked for this category and period."}
                      </TableCell>
                    </TableRow>
                  )}

                  {!error && traders.map((trader, index) => {
                    const positive = trader.pnl >= 0;
                    const net = netPnl?.[trader.wallet?.toLowerCase()] ?? null;
                    const href = trader.wallet ? `/trader/${trader.wallet}` : undefined;
                    const RankIcon = positive ? TrendingUp : TrendingDown;
                    return (
                      <TableRow
                        key={`${trader.wallet}-${trader.rank ?? index}`}
                        className={cn("border-border", href && "cursor-pointer")}
                        data-testid={`row-leaderboard-${trader.wallet || index}`}
                        onClick={() => href && navigate(href)}
                      >
                        <TableCell className="w-10 sm:w-auto font-mono text-sm text-muted-foreground px-2 sm:px-4">
                          {trader.rank ?? index + 1}
                        </TableCell>
                        <TableCell className="py-3 px-2 sm:px-4">
                          {href ? (
                            <div className="flex items-center gap-2 min-w-0">
                              <Link
                                href={href}
                                className="flex items-center gap-3 min-w-0"
                                onClick={(event) => event.stopPropagation()}
                              >
                                <Avatar className="w-9 h-9 border border-border">
                                  <AvatarImage src={trader.profileImage || undefined} alt={traderLabel(trader)} />
                                  <AvatarFallback className="text-xs font-mono">{initials(trader)}</AvatarFallback>
                                </Avatar>
                                <div className="min-w-0">
                                  <div className="flex items-center gap-1.5 min-w-0">
                                    <span className="font-semibold text-sm text-foreground truncate sm:max-w-xs">
                                      {traderLabel(trader)}
                                    </span>
                                    {trader.verifiedBadge && (
                                      <BadgeCheck className="w-3.5 h-3.5 text-primary shrink-0" />
                                    )}
                                    {trader.potentialBot && (
                                      <Tooltip>
                                        <TooltipTrigger asChild>
                                          <span
                                            className="inline-flex items-center gap-1 shrink-0 rounded-md border border-amber-500/30 bg-amber-500/10 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-500"
                                            data-testid={`badge-potential-bot-${trader.wallet}`}
                                            onClick={(event) => event.preventDefault()}
                                          >
                                            <Bot className="w-3 h-3" />
                                            Bot?
                                          </span>
                                        </TooltipTrigger>
                                        <TooltipContent className="max-w-xs text-xs">
                                          Very high volume relative to profit, or trading sustained through most of the day (hundreds of active minutes per day). Both patterns are common for bots and market makers, not proof that this wallet is automated.
                                        </TooltipContent>
                                      </Tooltip>
                                    )}
                                  </div>
                                  <div className="text-[11px] text-muted-foreground font-mono">
                                    {formatAddress(trader.wallet)}
                                  </div>
                                </div>
                              </Link>
                              <div className="hidden sm:flex items-center gap-2">
                                <FavoriteButton
                                  trader={{
                                    wallet: trader.wallet,
                                    name: traderLabel(trader),
                                    avatar: trader.profileImage,
                                  }}
                                />
                                <CopyButton
                                  value={trader.wallet}
                                  label="Copy wallet address"
                                  data-testid={`button-copy-wallet-${trader.wallet}`}
                                />
                                <PolymarketProfileLink wallet={trader.wallet} />
                              </div>
                            </div>
                          ) : (
                            <span className="text-sm text-muted-foreground">Unknown trader</span>
                          )}
                        </TableCell>
                        <TableCell className="hidden sm:table-cell text-right font-mono text-sm text-foreground">
                          {formatUsd(trader.vol)}
                        </TableCell>
                        <TableCell className="hidden sm:table-cell text-right font-mono text-sm">
                          {net == null ? (
                            <span className="text-muted-foreground">{netPnl ? "–" : ""}</span>
                          ) : (
                            <span className={net >= 0 ? "text-emerald-500" : "text-rose-500"}>{formatUsd(net, true)}</span>
                          )}
                        </TableCell>
                        <TableCell className="w-[112px] sm:w-auto text-right pl-1 pr-3 sm:pl-4 sm:pr-6">
                          <div
                            className={cn(
                              "inline-flex items-center justify-end gap-1 font-bold font-mono text-sm",
                              positive ? "text-emerald-500" : "text-rose-500",
                            )}
                          >
                            <RankIcon className="w-3 h-3" />
                            {formatUsd(trader.pnl, true)}
                          </div>
                          {net != null && (
                            <div className={cn("sm:hidden font-mono text-[11px]", net >= 0 ? "text-emerald-500" : "text-rose-500")}>
                              net {formatUsd(net, true)}
                            </div>
                          )}
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            </div>

            <DataSource source="Polymarket leaderboard API" updatedAt={dataUpdatedAt} />

            {potentialBotCount > 0 && (
              <p className="text-xs text-muted-foreground">
                {potentialBotCount} wallet{potentialBotCount === 1 ? "" : "s"} on this page
                {potentialBotCount === 1 ? " is" : " are"} marked as a potential bot
                because of very high volume relative to profit or sustained all-day trading.
              </p>
            )}

            {totalPages > 1 && !error && (
              <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                <span className="text-xs text-muted-foreground">
                  Page {currentPage} of {totalPages}
                </span>
                <div className="flex items-center gap-1">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={page <= 0 || isFetching}
                    onClick={() => goTo({ page: Math.max(0, page - 1) })}
                    data-testid="button-prev-page"
                  >
                    <ChevronLeft className="w-3.5 h-3.5" />
                    Prev
                  </Button>
                  {pageItems(currentPage, totalPages).map((item, index) =>
                    item === "ellipsis" ? (
                      <span
                        key={`ellipsis-${index}`}
                        className="text-muted-foreground text-xs px-1 select-none"
                      >
                        …
                      </span>
                    ) : (
                      <Button
                        key={item}
                        size="sm"
                        variant={item === currentPage ? "default" : "outline"}
                        className="w-8 px-0"
                        disabled={isFetching}
                        onClick={() => goTo({ page: item - 1 })}
                        data-testid={`button-page-${item}`}
                      >
                        {item}
                      </Button>
                    ),
                  )}
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={page >= totalPages - 1 || isFetching}
                    onClick={() => goTo({ page: Math.min(totalPages - 1, page + 1) })}
                    data-testid="button-next-page"
                  >
                    Next
                    <ChevronRight className="w-3.5 h-3.5" />
                  </Button>
                </div>
              </div>
            )}
          </div>
          <UpDownLeaders />
            <div className="feed rounded-lg border border-border bg-card overflow-hidden" data-testid="favorites-list">
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="text-muted-foreground font-bold uppercase tracking-wider text-[10px] py-3">
                      Trader
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {favorites.length === 0 && (
                    <TableRow className="border-border hover:bg-transparent">
                      <TableCell className="py-10 text-center text-sm text-muted-foreground">
                        {signedIn
                          ? "No favorites yet. Click the star next to a trader to save them."
                          : "Sign in to save and see your favorite traders."}
                      </TableCell>
                    </TableRow>
                  )}
                  {favorites.map((fav) => (
                    <TableRow
                      key={fav.wallet}
                      className="border-border cursor-pointer"
                      onClick={() => navigate(`/trader/${fav.wallet}`)}
                    >
                      <TableCell className="py-3">
                        <div className="flex items-center gap-2 min-w-0">
                          <FavoriteButton trader={fav} />
                          <Link
                            href={`/trader/${fav.wallet}`}
                            className="flex items-center gap-3 min-w-0"
                            onClick={(event) => event.stopPropagation()}
                          >
                            <Avatar className="w-9 h-9 border border-border">
                              <AvatarImage src={fav.avatar || undefined} alt={fav.name} />
                              <AvatarFallback className="text-xs font-mono">
                                {fav.name.replace(/^0x/, "").slice(0, 2).toUpperCase()}
                              </AvatarFallback>
                            </Avatar>
                            <div className="min-w-0">
                              <div className="font-semibold text-sm truncate">{fav.name}</div>
                              <div className="text-[11px] text-muted-foreground font-mono">
                                {formatAddress(fav.wallet)}
                              </div>
                            </div>
                          </Link>
                          <CopyButton value={fav.wallet} label="Copy wallet address" />
                          <PolymarketProfileLink wallet={fav.wallet} />
                        </div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
        </SwipePages>
      </div>
    </div>
  );
}
