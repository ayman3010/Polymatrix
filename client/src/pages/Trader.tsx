import { startTransition, useDeferredValue, useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import apiClient from "@/lib/apiClient";
import { useLocation } from "wouter";
import TraderProfileHeader from "@/components/TraderProfileHeader";
import StatCard from "@/components/StatCard";
import TraderQuickLook from "@/components/TraderQuickLook";
import PositionsTable, { type Position } from "@/components/PositionsTable";
import SimulateDialog from "@/components/SimulateDialog";
import { Skeleton } from "@/components/ui/skeleton";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";

import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import PolymarketProfileLink from "@/components/PolymarketProfileLink";
import FavoriteButton from "@/components/FavoriteButton";
import { Calculator, Activity, Download, ExternalLink, ArrowDownLeft, ArrowUpRight } from "lucide-react";
import Navbar from "@/components/Navbar";
import { describeError } from "@/lib/errors";
import {
  ChartContainer,
  ChartTooltip,
  ChartTooltipContent,
} from "@/components/ui/chart";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Badge } from "@/components/ui/badge";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import TraderMarketReplay from "@/components/TraderMarketReplay";
import TraderActivityChart from "@/components/TraderActivityChart";
import TraderFingerprint from "@/components/TraderFingerprint";
import TraderPerformance from "@/components/TraderPerformance";
import TraderPnlBreakdown from "@/components/TraderPnlBreakdown";
import TraderTakerRebate from "@/components/TraderTakerRebate";
import { Slider } from "@/components/ui/slider";
import { Area, AreaChart, CartesianGrid, XAxis, YAxis } from "recharts";
import { cn } from "@/lib/classNames";
import { useIsPhone } from "@/lib/native";
import SwipePages from "@/components/SwipePages";
import { queryClient } from "@/lib/queryClient";
import { samplePnlChart, rebasePnlSeries } from "@/utils/pnlChart";

interface TraderData {
  [x: string]: any;
  id: string;
  walletAddress?: string | null;
  name: string;
  username: string;
  avatar: string | null;
  joinedDate: string;
  views: number;
  verified: number;
  positionsValue: number;
  biggestWin: number;
  totalPredictions: number;
  winRate: number;
  tStat?: number | null;
  tStatMarkets?: number;
  returnPerDollar?: number | null;
  realizedPnl: number;
  avgEntryPrice?: number;
  weightedAvgEntryPrice?: number;
  tradeStyle?: {
    role: "taker" | "maker" | "mixed" | string;
    takerShare?: number;
    sampleSize?: number;
    takerFills?: number;
    makerFills?: number;
  } | null;
  cumulativePnls?: Array<{
    pnl: number;
    date: number | string | null;
  }>;
  // [closedAt ms, realized PnL] per market.
  marketPnls?: Array<[number, number]>;
}

interface StatsSnapshot {
  stats?: Partial<TraderData>;
  updatedAt: number | null;
  refreshing: boolean;
  pending: boolean;
  partial?: boolean;
  recordsProcessed: number;
  error?: string | null;
}

interface PnlChartSnapshot {
  points: Array<{ ts: number; pnl: number }>;
  totalPnl: number | null;
}

type PnlRange =
  | "1h"
  | "2h"
  | "6h"
  | "12h"
  | "day"
  | "week"
  | "month"
  | "year"
  | "all";
type PnlIndexRange = { startIndex: number; endIndex: number };
// "profile" is the phone-only first tab that holds the profile header and totals.
type TraderTab = "profile" | "positions" | "stats" | "replay" | "activity" | "transactions";
// Old private tabs. They now live on their own pages, so old links redirect there.
const MOVED_TABS: Record<string, string> = { "future-orders": "/me", strategies: "/bots" };
type PositionsTab = "active" | "closing" | "closed";

const TRADER_TABS = new Set<TraderTab>([
  "profile",
  "positions",
  "stats",
  "replay",
  "activity",
  "transactions",
]);
const POSITIONS_TABS = new Set<PositionsTab>(["active", "closing", "closed"]);

function parseTraderPath(location: string): {
  traderId: string;
  tab: TraderTab;
  positionsTab: PositionsTab;
} {
  const parts = location.split("?")[0].split("/").filter(Boolean);
  const traderId = parts[1] ? decodeURIComponent(parts[1]) : "";
  const segment = parts[2];
  if (!segment || !TRADER_TABS.has(segment as TraderTab)) {
    return { traderId, tab: "positions", positionsTab: "active" };
  }
  const tab = segment as TraderTab;
  if (tab !== "positions") {
    return { traderId, tab, positionsTab: "active" };
  }
  const positionsSegment = parts[3];
  const positionsTab =
    positionsSegment && POSITIONS_TABS.has(positionsSegment as PositionsTab)
      ? (positionsSegment as PositionsTab)
      : "active";
  return { traderId, tab, positionsTab };
}

function traderTabHref(
  traderId: string,
  tab: TraderTab,
  positionsTab: PositionsTab = "active",
): string {
  const base = `/trader/${encodeURIComponent(traderId)}`;
  if (tab === "positions") {
    return positionsTab === "active"
      ? `${base}/positions`
      : `${base}/positions/${positionsTab}`;
  }
  return `${base}/${tab}`;
}

const PNL_RANGE_MS: Record<Exclude<PnlRange, "all">, number> = {
  "1h": 60 * 60 * 1000,
  "2h": 2 * 60 * 60 * 1000,
  "6h": 6 * 60 * 60 * 1000,
  "12h": 12 * 60 * 60 * 1000,
  day: 24 * 60 * 60 * 1000,
  week: 7 * 24 * 60 * 60 * 1000,
  month: 30 * 24 * 60 * 60 * 1000,
  year: 365 * 24 * 60 * 60 * 1000,
};

const PNL_RANGE_OPTIONS: Array<{ value: PnlRange; label: string }> = [
  { value: "1h", label: "1h" },
  { value: "2h", label: "2h" },
  { value: "6h", label: "6h" },
  { value: "12h", label: "12h" },
  { value: "day", label: "Day" },
  { value: "week", label: "Week" },
  { value: "month", label: "Month" },
  { value: "year", label: "Year" },
  { value: "all", label: "All" },
];

interface PositionData {
  id: string;
  traderId: string;
  market: string;
  slug?: string | null;
  eventSlug?: string | null;
  thumbnail: string | null;
  conditionId: string;
  outcome: "Yes" | "No";
  shares: number;
  avgPrice: number;
  currentPrice: number;
  exitPrice: number;
  value: number;
  profitLoss: number;
  profitLossPercent: number;
  status: "active" | "closed";
  marketUrl: string;
  closedAt?: string | number | null;
}

interface ActivityData {
  id: string;
  type: string;
  side: string;
  market: string;
  slug: string;
  thumbnail: string | null;
  outcome: string;
  size: string;
  usdcSize: string;
  price: string;
  timestamp: number;
  date: string;
  transactionHash: string;
  conditionId: string;
  marketUrl: string;
}

interface TransactionData {
  hash: string;
  blockNumber: number;
  logIndex: number;
  from: string;
  to: string;
  amount: number;
  type: "deposit" | "withdrawal";
  timestamp: number;
  explorerUrl: string;
}

interface TransactionSummary {
  totalDeposited: number;
  totalWithdrawn: number;
  netFlow: number;
  hasMore: boolean;
}

interface TransactionResponse {
  transactions: TransactionData[];
  summary: TransactionSummary;
  error?: string | null;
}

// Helper function to format relative time
function formatRelativeTime(timestamp: number): string {
  if (!timestamp || timestamp === 0) {
    return "unknown";
  }

  // Handle both milliseconds and seconds timestamps
  const ts = timestamp > 1000000000000 ? timestamp : timestamp * 1000;
  const now = Date.now();
  const diff = now - ts;

  if (diff < 0) {
    return "just now";
  }

  const seconds = Math.floor(diff / 1000);
  const minutes = Math.floor(seconds / 60);
  const hours = Math.floor(minutes / 60);
  const days = Math.floor(hours / 24);

  if (days > 0) {
    return `${days}d ago`;
  } else if (hours > 0) {
    return `${hours}h ago`;
  } else if (minutes > 0) {
    return `${minutes}m ago`;
  } else {
    return "just now";
  }
}

// Helper function to format full timestamp
function formatFullTimestamp(timestamp: number): string {
  if (!timestamp || timestamp === 0) {
    return "Unknown";
  }

  // Handle both milliseconds and seconds timestamps
  const ts = timestamp > 1000000000000 ? timestamp : timestamp * 1000;
  const date = new Date(ts);

  return date.toLocaleString("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    fractionalSecondDigits: 3,
    hour12: true,
  });
}

// Helper function to get activity type display name
function getActivityTypeDisplay(type: string, side?: string): string {
  if (type === "TRADE") {
    return side === "BUY" ? "Buy" : side === "SELL" ? "Sell" : "Trade";
  }
  return type.charAt(0) + type.slice(1).toLowerCase();
}

function normalizeTimestampMs(
  value: number | string | null | undefined,
): number | null {
  if (value === null || value === undefined) {
    return null;
  }

  if (typeof value === "number") {
    if (!Number.isFinite(value) || value <= 0) {
      return null;
    }
    return value > 1000000000000 ? value : value * 1000;
  }

  const numericValue = Number(value);
  if (Number.isFinite(numericValue) && numericValue > 0) {
    return numericValue > 1000000000000 ? numericValue : numericValue * 1000;
  }

  const parsed = Date.parse(value);
  return Number.isNaN(parsed) ? null : parsed;
}

function formatShortDate(ts: number): string {
  if (!ts) return "";
  return new Date(ts).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

function formatSignedUsd(value: number): string {
  const sign = value >= 0 ? "+" : "-";
  return `${sign}$${Math.abs(value).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function formatUsd(value: number): string {
  const sign = value < 0 ? "-" : "";
  return `${sign}$${Math.abs(value).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function formatAddress(value: string): string {
  if (!value) return "Unknown";
  return `${value.slice(0, 6)}...${value.slice(-4)}`;
}

function sanitizeFilenameSegment(value: string): string {
  return value.trim().replace(/[^a-z0-9_-]+/gi, "-").replace(/^-+|-+$/g, "");
}

function trimTrailingZeros(value: string): string {
  return value.replace(/\.0+$/, "").replace(/(\.\d*[1-9])0+$/, "$1");
}

function formatCompactAxisMagnitude(value: number): string {
  const absValue = Math.abs(value);

  if (absValue >= 100_000) {
    return `${trimTrailingZeros((absValue / 1_000_000).toFixed(1))}M`;
  }

  if (absValue >= 1_000) {
    return `${trimTrailingZeros((absValue / 1_000).toFixed(1))}K`;
  }

  if (absValue >= 100) {
    return Math.trunc(absValue).toString();
  }

  if (absValue >= 10) {
    return trimTrailingZeros(absValue.toFixed(1));
  }

  return trimTrailingZeros(absValue.toFixed(2));
}

function formatCompactSignedNumber(value: number): string {
  if (!Number.isFinite(value)) {
    return "";
  }

  const sign = value > 0 ? "+" : value < 0 ? "-" : "";
  return `${sign}${formatCompactAxisMagnitude(value)}`;
}

function StatCell({
  label,
  value,
  valueColor = "text-foreground",
}: {
  label: string;
  value: string;
  valueColor?: string;
}) {
  return (
    <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between bg-muted/30 px-3 sm:px-4 py-2 sm:py-2.5 border border-border gap-0.5 sm:gap-0">
      <span className="text-[9px] sm:text-[10px] font-bold text-muted-foreground uppercase tracking-wide sm:tracking-widest sm:mr-3 shrink-0">
        {label}
      </span>
      <span className={cn("font-mono text-xs sm:text-sm tracking-tight", valueColor)}>
        {value}
      </span>
    </div>
  );
}

const SM_QUERY = "(min-width: 640px)";
function subscribeSm(cb: () => void) {
  const mql = window.matchMedia(SM_QUERY);
  mql.addEventListener("change", cb);
  return () => mql.removeEventListener("change", cb);
}
// Matches Tailwind's `sm:` so only one of the mobile/desktop layouts is mounted.
function useIsSmUp() {
  return useSyncExternalStore(subscribeSm, () => window.matchMedia(SM_QUERY).matches, () => true);
}

export default function Trader() {
  const [simulateDialogOpen, setSimulateDialogOpen] = useState(false);
  const isSmUp = useIsSmUp();
  const [pnlRange, setPnlRange] = useState<PnlRange>("all");
  const [selectedPnlRange, setSelectedPnlRange] =
    useState<PnlIndexRange | null>(null);
  const [location, navigate] = useLocation();
  const {
    traderId,
    tab: routeTab,
    positionsTab,
  } = parseTraderPath(location);
  const [isDownloadingTrades, setIsDownloadingTrades] = useState(false);

  const movedTarget = MOVED_TABS[location.split("?")[0].split("/").filter(Boolean)[2] ?? ""];
  useEffect(() => {
    if (movedTarget) navigate(movedTarget, { replace: true });
  }, [movedTarget, navigate]);

  // Get selected trader
  const {
    data: profile,
    isLoading: traderLoading,
    error: traderError,
    refetch: refetchTrader,
  } = useQuery<TraderData>({
    queryKey: ["traderProfile", traderId],
    queryFn: () => apiClient.getTraderProfile(traderId),
    staleTime: 300_000,
    enabled: !!traderId,
  });

  const statsWallet = profile?.walletAddress ?? (traderId.startsWith("0x") ? traderId : null);
  const statsKey = ["traderStats", statsWallet];
  const { data: statsSnapshot, error: statsError, refetch: retryStats } = useQuery<StatsSnapshot>({
    queryKey: statsKey,
    queryFn: async () => {
      const previous = queryClient.getQueryData<StatsSnapshot>(statsKey);
      const next = await apiClient.getTraderStats(statsWallet!, previous?.updatedAt ?? undefined);
      return { ...next, stats: next.stats ?? previous?.stats };
    },
    enabled: !!statsWallet,
    staleTime: 0,
    refetchOnMount: "always",
    refetchInterval: (query) => query.state.data?.pending || query.state.data?.refreshing ? 2_000 : 30_000,
  });
  const trader = useMemo(() => profile ? { ...profile, ...statsSnapshot?.stats } : undefined,
    [profile, statsSnapshot?.stats]);
  const statsReady = !!statsSnapshot?.stats;

  const { data: allTimePnlChart } = useQuery<PnlChartSnapshot>({
    queryKey: ["traderPnl", statsWallet, "all"],
    queryFn: () => apiClient.getTraderPnl(statsWallet!, "all"),
    enabled: !!statsWallet,
    staleTime: 60_000,
  });
  const { data: netPnlData } = useQuery<Record<string, number | null>>({
    queryKey: ["traderNetPnl", statsWallet],
    queryFn: () => apiClient.getTradersNetPnl([statsWallet!]),
    enabled: !!statsWallet,
    staleTime: 5 * 60_000,
  });
  const netTradingPnl = statsWallet ? netPnlData?.[statsWallet.toLowerCase()] ?? null : null;
  const { data: pnlChart, isPending: pnlChartPending } = useQuery<PnlChartSnapshot>({
    queryKey: ["traderPnl", statsWallet, pnlRange],
    queryFn: () => apiClient.getTraderPnl(statsWallet!, pnlRange),
    enabled: !!statsWallet,
    staleTime: 60_000,
  });

  // Get trader active positions
  const { data: activePositionsData = [], isLoading: activePositionsLoading, error: activePositionsError } =
    useQuery<PositionData[]>({
      queryKey: ["traderPositions", traderId, "active"],
      queryFn: () =>
        apiClient.getTraderPositions(traderId, "active"),
      enabled: !!traderId,
      staleTime: 300_000,
    });

  // Get trader activity
  const {
    data: activityPages,
    isLoading: activityLoading,
    isFetchingNextPage: activityLoadingMore,
    hasNextPage: hasMoreActivity,
    fetchNextPage: fetchMoreActivity,
  } = useInfiniteQuery<ActivityData[]>({
    queryKey: ["traderActivity", traderId],
    queryFn: ({ pageParam = 0 }) =>
      apiClient.getTraderActivity(traderId, {
        limit: 100,
        offset: Number(pageParam),
      }),
    initialPageParam: 0,
    getNextPageParam: (lastPage, allPages) =>
      lastPage.length === 100 ? allPages.length * 100 : undefined,
    enabled: !!traderId && routeTab === "activity",
  });
  const activityData = useMemo(
    () => activityPages?.pages.flat() ?? [],
    [activityPages],
  );

  // Prefer the resolved wallet from trader metadata when the route uses a username.
  const traderWalletAddress =
    trader?.walletAddress ??
    (trader?.id?.startsWith("0x") ? trader.id : null) ??
    (traderId.startsWith("0x") ? traderId : null);
  const { data: balanceData, isLoading: balanceLoading } = useQuery<{
    balance: number | null;
    wallet_address: string;
  }>({
    queryKey: ["traderBalance", traderWalletAddress],
    queryFn: () => apiClient.getTraderBalance(traderWalletAddress!),
    enabled: !!traderWalletAddress && traderWalletAddress.startsWith("0x"),
  });

  const { data: transactionsData, isLoading: transactionsLoading } = useQuery<TransactionResponse>({
    queryKey: ["traderTransactions", "v2", traderWalletAddress],
    queryFn: () =>
      apiClient.getTraderTransactions(traderWalletAddress!, { limit: 100 }),
    enabled: !!traderWalletAddress && routeTab === "transactions",
  });

  useEffect(() => {
    if (!trader || !traderWalletAddress) {
      return;
    }

    const recentProfile = {
      id: traderWalletAddress,
      name:
        trader.username ||
        trader.name ||
        `${traderWalletAddress.slice(0, 6)}...${traderWalletAddress.slice(-4)}`,
      avatar: trader.avatar,
    };

    try {
      const stored = localStorage.getItem("recentProfiles");
      const parsed = stored ? JSON.parse(stored) : [];
      const profiles = Array.isArray(parsed) ? parsed : [];

      const nextProfiles = [
        recentProfile,
        ...profiles.filter(
          (profile: { id?: string }) =>
            profile?.id && profile.id !== recentProfile.id,
        ),
      ].slice(0, 5);

      localStorage.setItem("recentProfiles", JSON.stringify(nextProfiles));
    } catch (error) {
      console.error("Failed to persist recent profiles:", error);
    }
  }, [trader, traderWalletAddress]);

  const isPhone = useIsPhone();
  // Phones open a trader on the Profile tab; desktop has no Profile tab (the header is always shown).
  const bareTraderPath = !location.split("?")[0].split("/").filter(Boolean)[2];
  const activeTab: TraderTab =
    isPhone && bareTraderPath ? "profile" : !isPhone && routeTab === "profile" ? "positions" : routeTab;

  useEffect(() => {
    if (!traderId || movedTarget) return;
    const path = location.split("?")[0];
    const target = traderTabHref(traderId, activeTab, positionsTab);
    if (path === target) return;
    if (
      path === `/trader/${encodeURIComponent(traderId)}` ||
      path === `/trader/${traderId}` ||
      (activeTab === "positions" &&
        positionsTab === "active" &&
        (path === `/trader/${encodeURIComponent(traderId)}/positions/active` ||
          path === `/trader/${traderId}/positions/active`))
    ) {
      navigate(target, { replace: true });
    }
  }, [
    activeTab,
    location,
    movedTarget,
    navigate,
    positionsTab,
    traderId,
  ]);

  const setActiveTab = (next: TraderTab) => {
    if (!traderId || next === activeTab) return;
    navigate(
      traderTabHref(
        traderId,
        next,
        next === "positions" ? positionsTab : "active",
      ),
    );
  };

  const swipeTabs = useMemo<TraderTab[]>(
    () => (traderWalletAddress ? ["profile", "positions", "stats", "replay", "activity", "transactions"] : ["profile", "positions", "stats", "replay", "activity"]),
    [traderWalletAddress],
  );
  // One entry per swipe page, in the order the pages render (every TabsContent is always rendered).
  const pageTabs = useMemo<TraderTab[]>(
    () => (isPhone ? ["profile", "positions", "stats", "replay", "activity", "transactions"] : ["positions", "stats", "replay", "activity", "transactions"]),
    [isPhone],
  );

  const setPositionsTab = (next: PositionsTab) => {
    if (!traderId || next === positionsTab) return;
    navigate(traderTabHref(traderId, "positions", next));
  };

  const closedPositionsCsvFilename = `${sanitizeFilenameSegment(
    trader?.username || trader?.name || traderWalletAddress || traderId || "trader",
  ) || "trader"}-closed-positions.csv`;
  const tradesCsvFilename = `${sanitizeFilenameSegment(
    trader?.username || trader?.name || traderWalletAddress || traderId || "trader",
  ) || "trader"}-trades.csv`;

  const handleDownloadTrades = async () => {
    if (!traderWalletAddress || isDownloadingTrades) return;
    setIsDownloadingTrades(true);
    try {
      await apiClient.downloadTraderTrades(traderWalletAddress, tradesCsvFilename);
    } catch (error) {
      console.error("Failed to download trader trades:", error);
      window.alert("Failed to download trades. Please try again.");
    } finally {
      setIsDownloadingTrades(false);
    }
  };

  const transactionList = transactionsData?.transactions ?? [];
  const transactionSummary = transactionsData?.summary ?? {
    totalDeposited: 0,
    totalWithdrawn: 0,
    netFlow: 0,
    hasMore: false,
  };
  const transactionError = transactionsData?.error ?? null;
  const maxTransactionAmount = useMemo(
    () => transactionList.reduce((max, transaction) => Math.max(max, transaction.amount), 0),
    [transactionList],
  );

  const positionsLoading = activePositionsLoading;

  const {
    activePositions,
    closingPositions,
    exitPositionValue,
    totalExitPnl,
  } = useMemo(() => {
    const nextActive: Position[] = [];
    const nextClosing: Position[] = [];

    let nextExitPositionValue = 0;
    let nextTotalExitPnl = 0;

    for (const position of activePositionsData) {
      const normalizedPosition: Position = {
        id: position.id,
        market: position.market,
        slug: position.slug,
        eventSlug: position.eventSlug,
        thumbnail: position.thumbnail || undefined,
        outcome: position.outcome,
        shares: position.shares,
        avgPrice: position.avgPrice,
        currentPrice: position.currentPrice,
        exitPrice: position.exitPrice,
        value: position.value,
        profitLoss: position.profitLoss,
        profitLossPercent: position.profitLossPercent,
        marketUrl: position.marketUrl,
      };

      nextExitPositionValue += normalizedPosition.value;
      nextTotalExitPnl += normalizedPosition.profitLoss || 0;

      if (normalizedPosition.value > 0.1) {
        nextActive.push(normalizedPosition);
      } else {
        nextClosing.push(normalizedPosition);
      }
    }

    return {
      activePositions: nextActive,
      closingPositions: nextClosing,
      exitPositionValue: nextExitPositionValue,
      totalExitPnl: nextTotalExitPnl,
    };
  }, [activePositionsData]);

  const normalizedCumulativePnls = useMemo(() => {
    if (pnlChartPending) {
      return [];
    }
    const official = pnlChart?.points ?? [];
    if (official.length) {
      return official.filter(
        (point) => Number.isFinite(point.ts) && Number.isFinite(point.pnl) && point.ts > 0,
      );
    }

    const points = trader?.cumulativePnls ?? [];

    return points
      .map((point) => {
        const ts = normalizeTimestampMs(point?.date);
        const pnl = Number(point?.pnl ?? 0);
        if (ts === null || !Number.isFinite(pnl)) {
          return null;
        }
        return { ts, pnl };
      })
      .filter((point): point is { ts: number; pnl: number } => point !== null);
  }, [pnlChart?.points, pnlChartPending, trader?.cumulativePnls]);

  const hasCumulativePnlHistory = normalizedCumulativePnls.length > 0;
  const allTimePnl = pnlChart?.totalPnl ?? allTimePnlChart?.totalPnl ?? null;

  const rebasedPnlSeries = useMemo(() => {
    if (!hasCumulativePnlHistory) {
      return [];
    }

    const now = Date.now();
    const durationMs = pnlRange === "all" ? null : PNL_RANGE_MS[pnlRange];
    const windowStart =
      durationMs === null ? normalizedCumulativePnls[0].ts : now - durationMs;
    return rebasePnlSeries(
      normalizedCumulativePnls,
      windowStart,
      now,
      pnlRange === "all",
    );
  }, [hasCumulativePnlHistory, normalizedCumulativePnls, pnlRange]);

  useEffect(() => {
    if (rebasedPnlSeries.length < 2) {
      setSelectedPnlRange(null);
      return;
    }

    setSelectedPnlRange({
      startIndex: 0,
      endIndex: rebasedPnlSeries.length - 1,
    });
  }, [rebasedPnlSeries]);

  const deferredPnlRange = useDeferredValue(selectedPnlRange);

  const brushedPnlSeries = useMemo(() => {
    if (!rebasedPnlSeries.length) {
      return [];
    }

    if (!deferredPnlRange) {
      return rebasedPnlSeries;
    }

    const safeStart = Math.max(
      0,
      Math.min(deferredPnlRange.startIndex, rebasedPnlSeries.length - 1),
    );
    const safeEnd = Math.max(
      safeStart,
      Math.min(deferredPnlRange.endIndex, rebasedPnlSeries.length - 1),
    );

    const sliced = rebasedPnlSeries.slice(safeStart, safeEnd + 1);
    if (!sliced.length) {
      return [];
    }

    const baseline = sliced[0].pnl;
    return sliced.map((point, index) => ({
      ts: point.ts,
      pnl: index === 0 ? 0 : point.pnl - baseline,
    }));
  }, [deferredPnlRange, rebasedPnlSeries]);

  const chartPnlSeries = useMemo(() => samplePnlChart(brushedPnlSeries), [brushedPnlSeries]);
  // The P&L line is green when the visible range ends at or above its start, red when it ends lower.
  const pnlLineColor =
    chartPnlSeries.length < 2 || chartPnlSeries[chartPnlSeries.length - 1].pnl >= chartPnlSeries[0].pnl
      ? "#10b981"
      : "#f43f5e";

  const pnlSeriesMaxIndex = Math.max(0, rebasedPnlSeries.length - 1);

  const selectedPnlBounds = useMemo(() => {
    if (!rebasedPnlSeries.length) {
      return null;
    }

    if (!deferredPnlRange) {
      return {
        startTs: rebasedPnlSeries[0].ts,
        endTs: rebasedPnlSeries[rebasedPnlSeries.length - 1].ts,
      };
    }

    const safeStart = Math.max(
      0,
      Math.min(deferredPnlRange.startIndex, rebasedPnlSeries.length - 1),
    );
    const safeEnd = Math.max(
      safeStart,
      Math.min(deferredPnlRange.endIndex, rebasedPnlSeries.length - 1),
    );

    return {
      startTs: rebasedPnlSeries[safeStart].ts,
      endTs: rebasedPnlSeries[safeEnd].ts,
    };
  }, [rebasedPnlSeries, deferredPnlRange]);

  const normalizedMarketPnls = useMemo(() => {
    return (trader?.marketPnls ?? [])
      .map(([closedAt, realizedPnl]) => {
        const ts = normalizeTimestampMs(closedAt ?? null);
        const pnl = Number(realizedPnl ?? 0);
        if (ts === null || !Number.isFinite(pnl)) {
          return null;
        }
        return { ts, pnl };
      })
      .filter((point): point is { ts: number; pnl: number } => point !== null);
  }, [trader?.marketPnls]);

  const selectedRangeStats = useMemo(() => {
    if (!selectedPnlBounds) {
      return {
        biggestWin: 0,
        biggestLoss: 0,
        avgWin: 0,
        avgLoss: 0,
        expectedValue: 0,
        won: 0,
        lost: 0,
        winRate: 0,
      };
    }

    let biggestWin = 0;
    let biggestLoss = 0;
    let totalWins = 0;
    let totalLosses = 0;
    let won = 0;
    let lost = 0;

    for (const point of normalizedMarketPnls) {
      if (
        point.ts < selectedPnlBounds.startTs ||
        point.ts > selectedPnlBounds.endTs
      ) {
        continue;
      }

      if (point.pnl > 0) {
        won += 1;
        totalWins += point.pnl;
        if (point.pnl > biggestWin) {
          biggestWin = point.pnl;
        }
      } else if (point.pnl < 0) {
        lost += 1;
        totalLosses += point.pnl;
        if (point.pnl < biggestLoss) {
          biggestLoss = point.pnl;
        }
      }
    }

    const decided = won + lost;
    const expectedValue = decided > 0 ? (totalWins + totalLosses) / decided : 0;

    return {
      biggestWin,
      biggestLoss,
      avgWin: won > 0 ? totalWins / won : 0,
      avgLoss: lost > 0 ? totalLosses / lost : 0,
      expectedValue,
      won,
      lost,
      winRate: decided > 0 ? (won / decided) * 100 : 0,
    };
  }, [normalizedMarketPnls, selectedPnlBounds]);

  const pnlVisibleSpanMs = useMemo(() => {
    if (brushedPnlSeries.length < 2) {
      return 0;
    }

    return Math.max(
      0,
      brushedPnlSeries[brushedPnlSeries.length - 1].ts - brushedPnlSeries[0].ts,
    );
  }, [brushedPnlSeries]);

  const pnlXAxisTickCount = useMemo(() => {
    switch (pnlRange) {
      case "1h":
      case "2h":
        return 6;
      case "6h":
      case "12h":
      case "day":
        return 7;
      case "week":
        return 6;
      case "month":
        return 8;
      case "year":
        return 12;
      case "all":
      default:
        if (pnlVisibleSpanMs >= 2 * PNL_RANGE_MS.year) {
          return 8;
        }
        if (pnlVisibleSpanMs >= PNL_RANGE_MS.year) {
          return 12;
        }
        if (pnlVisibleSpanMs >= PNL_RANGE_MS.month) {
          return 8;
        }
        if (pnlVisibleSpanMs >= PNL_RANGE_MS.week) {
          return 6;
        }
        return 7;
    }
  }, [pnlRange, pnlVisibleSpanMs]);

  const pnlTicksPerDay = useMemo(() => {
    const counts = new Map<string, number>();

    for (const point of brushedPnlSeries) {
      const date = new Date(point.ts);
      if (Number.isNaN(date.getTime())) {
        continue;
      }

      const dayKey = `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
      counts.set(dayKey, (counts.get(dayKey) ?? 0) + 1);
    }

    return counts;
  }, [brushedPnlSeries]);

  const formatPnlXAxisLabel = (timestamp: number): string => {
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) {
      return "";
    }

    if (pnlRange === "1h" || pnlRange === "2h") {
      return date.toLocaleTimeString("en-US", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
    }

    if (pnlRange === "6h" || pnlRange === "12h" || pnlRange === "day") {
      return date.toLocaleTimeString("en-US", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
    }

    if (pnlRange === "year") {
      return date.toLocaleDateString("en-US", {
        month: "short",
      });
    }

    if (pnlRange === "all" && pnlVisibleSpanMs >= 2 * PNL_RANGE_MS.year) {
      return date.toLocaleDateString("en-US", {
        year: "numeric",
        month: "short",
      });
    }

    const dayKey = `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
    const hasMultipleTicksSameDay = (pnlTicksPerDay.get(dayKey) ?? 0) > 1;

    if (hasMultipleTicksSameDay) {
      return date.toLocaleString("en-US", {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      });
    }

    return date.toLocaleDateString("en-US", {
      month: "short",
      day: "numeric",
    });
  };

  // Short totals for the phone quick look (the desktop stat cards format the same values).
  const balanceText = balanceLoading
    ? "…"
    : balanceData?.balance != null
      ? `$${balanceData.balance.toLocaleString(undefined, { maximumFractionDigits: 0 })}`
      : "—";
  const portfolioText =
    balanceLoading || activePositionsLoading
      ? "…"
      : balanceData?.balance != null && !activePositionsError
        ? `$${(balanceData.balance + exitPositionValue).toLocaleString(undefined, { maximumFractionDigits: 0 })}`
        : "—";

  // The profile header, totals and quick look: above the tabs on desktop, the first swipe page on phones.
  const profileBlock = trader ? (
    <div className="space-y-3 sm:space-y-5">
    {traderWalletAddress && (
      <div className="max-sm:hidden flex justify-end items-center -mb-2">
        <PolymarketProfileLink wallet={traderWalletAddress} />
        <FavoriteButton
          trader={{
            wallet: traderWalletAddress,
            name: trader.username || trader.name || traderWalletAddress,
            avatar: trader.avatar || null,
          }}
        />
      </div>
    )}
    <TraderProfileHeader
      name={trader.name}
      username={trader.username}
      avatar={trader.avatar || undefined}
      joinedDate={trader.joinedDate}
      views={trader.views}
      verified={trader.verified === 1}
      tradeStyle={trader.tradeStyle}
      actions={
        traderWalletAddress && (
          <div className="sm:hidden flex items-center shrink-0">
            <PolymarketProfileLink wallet={traderWalletAddress} />
            <FavoriteButton
              trader={{
                wallet: traderWalletAddress,
                name: trader.username || trader.name || traderWalletAddress,
                avatar: trader.avatar || null,
              }}
            />
          </div>
        )
      }
    />

    {statsWallet && (
      <div className="sm:hidden">
        <TraderQuickLook
          wallet={statsWallet}
          won={selectedRangeStats.won}
          lost={selectedRangeStats.lost}
          balance={balanceText}
          portfolio={portfolioText}
        />
      </div>
    )}
    <div className="max-sm:hidden grid grid-cols-2 lg:grid-cols-5 gap-2 sm:gap-4">
      <StatCard
        label="USDC Balance"
        value={
          balanceLoading
            ? "…"
            : balanceData?.balance != null
              ? `${balanceData.balance.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} USDC`
              : "—"
        }
      />
      <StatCard
        label="Exit Value"
        value={activePositionsLoading ? "…" : activePositionsError ? "—" : `$${exitPositionValue.toFixed(2)}`}
      />
      <StatCard
        label="Portfolio Value"
        value={
          balanceLoading || activePositionsLoading
            ? "…"
            : balanceData?.balance != null && !activePositionsError
              ? `$${(
                  balanceData.balance + exitPositionValue
                ).toLocaleString(undefined, {
                  minimumFractionDigits: 2,
                  maximumFractionDigits: 2,
                })}`
              : "—"
        }
      />
      <StatCard
        label="Net Trading PNL"
        className={
          netTradingPnl == null
            ? "!border-primary/40 !bg-primary/5"
            : netTradingPnl >= 0
              ? "!border-emerald-500/50 !bg-emerald-500/10"
              : "!border-rose-500/50 !bg-rose-500/10"
        }
        valueClassName={
          netTradingPnl == null ? "text-foreground" : netTradingPnl >= 0 ? "text-emerald-500" : "text-rose-500"
        }
        value={
          netTradingPnl != null
            ? `${netTradingPnl >= 0 ? "+" : "-"}$${Math.abs(netTradingPnl).toLocaleString(undefined, {
                minimumFractionDigits: 2,
                maximumFractionDigits: 2,
              })}`
            : netPnlData
              ? "—"
              : "…"
        }
      />
      <StatCard
        label="All Time PNL"
        value={
          allTimePnl != null
            ? `${allTimePnl >= 0 ? "+" : "-"}$${Math.abs(
                allTimePnl,
              ).toLocaleString(undefined, {
                minimumFractionDigits: 2,
                maximumFractionDigits: 2,
              })}`
            : !statsReady || activePositionsLoading
              ? "…"
              : activePositionsError
                ? "—"
                : `${trader.realizedPnl + totalExitPnl >= 0 ? "+" : "-"}$${Math.abs(
                    trader.realizedPnl + totalExitPnl,
                  ).toLocaleString(undefined, {
                    minimumFractionDigits: 2,
                    maximumFractionDigits: 2,
                  })}`
        }
      />
    </div>

    <div role="status" className="max-sm:hidden flex items-center gap-3 text-xs text-muted-foreground">
      {statsReady && (statsError || statsSnapshot?.error) ? (
        <><span>Showing saved PnL. Refresh failed.</span>
          <Button variant="ghost" size="sm" onClick={() => retryStats()}>Retry</Button></>
      ) : !statsReady ? (
        <span className="inline-flex items-center gap-2">
          <svg
            viewBox="0 0 24 24"
            className="h-4 w-4 shrink-0 animate-spin"
            aria-hidden="true"
          >
            <circle
              cx="12"
              cy="12"
              r="9"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.5"
              className="opacity-20"
            />
            <circle
              cx="12"
              cy="12"
              r="9"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.5"
              strokeLinecap="round"
              strokeDasharray="14 43"
              strokeDashoffset="0"
              transform="rotate(-90 12 12)"
            />
          </svg>
          <span>
            Loading PnL history
            {statsSnapshot?.recordsProcessed
              ? ` · ${statsSnapshot.recordsProcessed.toLocaleString()} records processed`
              : "…"}
            {statsSnapshot?.error ? " · retrying…" : ""}
          </span>
        </span>
      ) : (
        <span className="inline-flex items-center gap-2">
          {statsSnapshot?.refreshing && (
            <svg
              viewBox="0 0 24 24"
              className="h-3.5 w-3.5 shrink-0 animate-spin"
              aria-hidden="true"
            >
              <circle
                cx="12"
                cy="12"
                r="9"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.5"
                className="opacity-20"
              />
              <circle
                cx="12"
                cy="12"
                r="9"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.5"
                strokeLinecap="round"
                strokeDasharray="14 43"
                transform="rotate(-90 12 12)"
              />
            </svg>
          )}
          <span>
            {statsSnapshot?.partial
              ? `Loading full history · stats so far cover the newest ${statsSnapshot.recordsProcessed.toLocaleString()} records`
              : `PnL updated ${new Date(statsSnapshot!.updatedAt! * 1000).toLocaleString()}`}
            {statsSnapshot?.refreshing && !statsSnapshot?.partial ? " · Refreshing…" : ""}
          </span>
        </span>
      )}
    </div>

    </div>
  ) : null;

  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      <div className="max-w-7xl mx-auto px-3 pt-3 pb-4 sm:px-6 sm:pt-3 sm:pb-6 space-y-3 sm:space-y-5 max-sm:flex max-sm:flex-col max-sm:gap-3 max-sm:space-y-0">
        {traderError ? (
          <div className="text-center">
            <div className="text-destructive bg-destructive/10 px-6 py-4 rounded-md inline-block space-y-3">
              <p>{describeError(traderError, "this trader")}</p>
              <Button variant="outline" size="sm" onClick={() => refetchTrader()}>Retry</Button>
            </div>
          </div>
        ) : traderLoading ? (
          <div className="space-y-3 sm:space-y-5">
            <div className="flex items-center gap-3">
              <Skeleton className="h-10 w-10 sm:h-14 sm:w-14 rounded-full flex-shrink-0" />
              <div className="space-y-1.5 flex-1">
                <Skeleton className="h-5 sm:h-7 w-40 sm:w-56" />
                <Skeleton className="h-3 sm:h-4 w-28 sm:w-40" />
              </div>
            </div>
            <div className="grid grid-cols-2 lg:grid-cols-4 gap-2 sm:gap-4">
              {[1, 2, 3, 4].map((i) => (
                <Skeleton key={i} className="h-16 sm:h-24" />
              ))}
            </div>
          </div>
        ) : trader ? (
          <>
            {!isPhone && profileBlock}

            <div className="max-sm:order-1">
              <Tabs
                value={activeTab}
                onValueChange={(value) => setActiveTab(value as TraderTab)}
                className="w-full"
              >
                <div className="flex items-center justify-between gap-2 mb-4 max-sm:mb-0">
                  {/* Tab list: on phones it is a full-width row of swipeable text tabs. */}
                  <div className="flex-1 min-w-0 sm:flex-none overflow-x-auto">
                    <TabsList id="trader-tabs" className="w-max">
                      <TabsTrigger value="profile" className="gap-2 sm:hidden">
                        Profile
                      </TabsTrigger>
                      <TabsTrigger value="positions" className="gap-2">
                        Positions
                      </TabsTrigger>
                      <TabsTrigger value="stats" className="gap-2">
                        Stats
                      </TabsTrigger>
                      <TabsTrigger value="replay" className="gap-2">
                        Replay
                      </TabsTrigger>
                      <TabsTrigger value="activity" className="gap-2">
                        <Activity className="h-4 w-4" />
                        Activity
                        {activeTab === "activity"
                          ? ` (${activityData.length})`
                          : ""}
                      </TabsTrigger>
                      {traderWalletAddress && (
                        <TabsTrigger value="transactions" className="gap-2">
                          Transactions
                          {activeTab === "transactions"
                            ? ` (${transactionList.length})`
                            : ""}
                        </TabsTrigger>
                      )}
                    </TabsList>
                  </div>

                  {activeTab === "positions" && (
                    <Button
                      disabled={!statsReady || activePositionsLoading || !!activePositionsError}
                      onClick={() => setSimulateDialogOpen(true)}
                      variant="outline"
                      className="gap-2 shrink-0 max-sm:hidden"
                    >
                      <Calculator className="h-4 w-4" />
                      <span className="hidden sm:inline">Simulate All</span>
                      <span className="sr-only sm:hidden">Simulate</span>
                    </Button>
                  )}
                </div>

                {/* Phones: Profile and the tab panels are swipe pages that follow the finger. */}
                <SwipePages tabsId="trader-tabs" index={pageTabs.indexOf(activeTab)} onIndexChange={(i) => setActiveTab(pageTabs[i])}>
                {isPhone && <div className="pt-1">{profileBlock}</div>}
                <TabsContent forceMount={isPhone || undefined} value="positions">
                  {/* Phones: the exit calculator is an action inside Positions, not a tab. */}
                  <div className="sm:hidden mb-3">
                    <Button
                      disabled={!statsReady || activePositionsLoading || !!activePositionsError}
                      onClick={() => setSimulateDialogOpen(true)}
                      variant="outline"
                      size="sm"
                      className="gap-2 rounded-full"
                      data-testid="button-simulate-phone"
                    >
                      <Calculator className="h-4 w-4" />
                      Simulate exits
                    </Button>
                  </div>
                  {activePositionsError ? (<p role="alert">Positions could not be loaded. Please refresh to retry.</p>) : positionsLoading ? (
                    <Skeleton className="h-96" />
                  ) : (
                    <>
                      <PositionsTable
                        key={traderId}
                        activePositions={activePositions}
                        closingPositions={closingPositions}
                        closedPositions={[]}
                        closedTraderId={statsWallet ?? undefined}
                        snapshotVersion={statsSnapshot?.updatedAt ?? undefined}
                        value={positionsTab}
                        onValueChange={setPositionsTab}
                        closedPositionsCsvFilename={closedPositionsCsvFilename}
                      />
                      {statsReady && simulateDialogOpen && <SimulateDialog
                        open={simulateDialogOpen}
                        onOpenChange={setSimulateDialogOpen}
                        positions={activePositions}
                        realizedPnl={trader.realizedPnl}
                      />}
                    </>
                  )}
                </TabsContent>

                <TabsContent forceMount={isPhone || undefined} value="stats">
                  <div className="space-y-4 phone-sections">
                  <div className="border border-border bg-card overflow-hidden">
                    {!hasCumulativePnlHistory && (pnlChartPending || !statsReady) ? (
                      <div className="p-8"><Skeleton className="h-64" /></div>
                    ) : !hasCumulativePnlHistory ? (
                      <div className="py-8 text-center text-muted-foreground">
                        No realized PnL history available.
                      </div>
                    ) : (
                      <>
                        {/* Summary bar */}
                        <div className="grid grid-cols-2 sm:flex sm:items-center sm:gap-6 px-4 sm:px-6 py-3 border-b border-border bg-muted/20 text-sm gap-x-3 gap-y-2">
                          <div className="flex items-center gap-2">
                            <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">Win Rate</span>
                            <span className="font-semibold">{selectedRangeStats.winRate.toFixed(2)}%</span>
                          </div>
                          <div className="hidden sm:block w-px h-4 bg-border" />
                          <div className="flex items-center gap-1">
                            <span className="text-emerald-500 font-medium">{selectedRangeStats.won}W</span>
                            <span className="text-muted-foreground mx-0.5">/</span>
                            <span className="text-rose-500 font-medium">{selectedRangeStats.lost}L</span>
                          </div>
                          <div className="hidden sm:block w-px h-4 bg-border" />
                          <div className="flex items-center gap-2">
                            <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">Best</span>
                            <span className="font-mono text-emerald-500">{formatUsd(selectedRangeStats.biggestWin)}</span>
                          </div>
                          <div className="hidden sm:block w-px h-4 bg-border" />
                          <div className="flex items-center gap-2">
                            <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest">EV</span>
                            <span className={cn("font-mono", selectedRangeStats.expectedValue >= 0 ? "text-emerald-500" : "text-rose-500")}>
                              {formatSignedUsd(selectedRangeStats.expectedValue)}
                            </span>
                          </div>
                        </div>

                        {/* Range selector — above chart */}
                        <div className="px-3 sm:px-6 pt-4 pb-1 flex justify-start overflow-x-auto border-b border-border">
                          <div className="flex gap-1 pb-3 shrink-0">
                            {PNL_RANGE_OPTIONS.map((option) => (
                              <button
                                key={option.value}
                                onClick={() => setPnlRange(option.value)}
                                className={cn(
                                  "px-3 py-1.5 text-xs font-semibold font-mono transition-colors duration-100",
                                  pnlRange === option.value
                                    ? "bg-primary text-primary-foreground"
                                    : "text-muted-foreground hover:text-foreground hover:bg-muted/60",
                                )}
                              >
                                {option.label}
                              </button>
                            ))}
                          </div>
                        </div>

                        {/* PnL Chart */}
                        <div className="px-1 sm:px-4 pt-2">
                          <ChartContainer
                            config={{
                              pnl: {
                                label: "PnL",
                                color: pnlLineColor,
                              },
                            }}
                            className="h-[220px] sm:h-[280px] w-full"
                          >
                            <AreaChart
                              data={chartPnlSeries}
                              margin={{ top: 10, right: 2, left: 0, bottom: 0 }}
                            >
                              <defs>
                                <linearGradient
                                  id="cumulativePnlGradient"
                                  x1="0" y1="0" x2="0" y2="1"
                                >
                                  <stop offset="0%" stopColor="var(--color-pnl)" stopOpacity={0.3} />
                                  <stop offset="100%" stopColor="var(--color-pnl)" stopOpacity={0} />
                                </linearGradient>
                              </defs>
                              <CartesianGrid vertical={false} />
                              <XAxis
                                dataKey="ts"
                                tickLine={false}
                                axisLine={false}
                                interval="preserveStartEnd"
                                tickCount={pnlXAxisTickCount}
                                minTickGap={56}
                                tickMargin={8}
                                padding={{ left: 0, right: 0 }}
                                tickFormatter={(value) => formatPnlXAxisLabel(Number(value))}
                              />
                              <YAxis
                                tickLine={false}
                                axisLine={false}
                                tickMargin={8}
                                width={44}
                                tickFormatter={(value) => formatCompactSignedNumber(Number(value))}
                              />
                              <ChartTooltip
                                content={
                                  <ChartTooltipContent
                                    labelFormatter={(_, payload) => {
                                      const hoveredTs = Number(payload?.[0]?.payload?.ts ?? 0);
                                      return formatFullTimestamp(hoveredTs);
                                    }}
                                    formatter={(value) => [formatSignedUsd(Number(value)), "PnL"]}
                                  />
                                }
                              />
                              <Area
                                isAnimationActive={false}
                                dot={false}
                                type="linear"
                                dataKey="pnl"
                                stroke="var(--color-pnl)"
                                strokeWidth={2}
                                fill="url(#cumulativePnlGradient)"
                              />
                            </AreaChart>
                          </ChartContainer>
                        </div>

                        {/* Slider brush (desktop only; phones use the range chips) */}
                        {pnlSeriesMaxIndex > 0 && selectedPnlRange && (
                          <div className="max-sm:hidden px-3 sm:px-6 pt-[20px] pb-[0px]">
                            <div className="flex items-center gap-4">
                              <span className="text-[10px] font-bold text-muted-foreground uppercase tracking-widest shrink-0">
                                Zoom
                              </span>
                              <div className="flex-1 space-y-2">
                                <Slider
                                  min={0}
                                  max={pnlSeriesMaxIndex}
                                  step={1}
                                  value={[selectedPnlRange.startIndex, selectedPnlRange.endIndex]}
                                  onValueChange={(value) => {
                                    const nextStart = Math.max(0, Math.min(value[0] ?? 0, pnlSeriesMaxIndex));
                                    const nextEnd = Math.max(nextStart, Math.min(value[1] ?? pnlSeriesMaxIndex, pnlSeriesMaxIndex));
                                    startTransition(() => {
                                      setSelectedPnlRange({ startIndex: nextStart, endIndex: nextEnd });
                                    });
                                  }}
                                />
                                <div className="flex items-center justify-between">
                                  <span className="text-[10px] text-muted-foreground font-medium">
                                    {formatShortDate(rebasedPnlSeries[selectedPnlRange.startIndex]?.ts ?? 0)}
                                  </span>
                                  <span className="text-[10px] text-muted-foreground font-medium">
                                    {formatShortDate(rebasedPnlSeries[selectedPnlRange.endIndex]?.ts ?? 0)}
                                  </span>
                                </div>
                              </div>
                            </div>
                          </div>
                        )}

                        {/* Stats grids */}
                        <div className="px-3 sm:px-6 pt-4 pb-6 flex flex-col gap-3 border-t border-border">
                          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2 sm:gap-3">
                            <StatCell label="Positions Value" value={`$${(trader.positionsValue ?? 0).toFixed(2)}`} />
                            <StatCell label="Avg Entry" value={`${(trader.avgEntryPrice ?? 0).toFixed(4)}`} />
                            <StatCell label="Weighted Avg" value={`${(trader.weightedAvgEntryPrice ?? 0).toFixed(4)}`} />
                            <StatCell label="Biggest Win" value={formatUsd(trader.biggestWin ?? 0)} valueColor="text-emerald-500" />
                            <StatCell
                              label="t-stat"
                              value={trader.tStat == null
                                ? "—"
                                : `${trader.tStat.toFixed(2)} · N ${(trader.tStatMarkets ?? 0).toLocaleString()}`}
                              valueColor={trader.tStat == null ? "text-foreground" : trader.tStat >= 2 ? "text-emerald-500" : trader.tStat <= -2 ? "text-rose-500" : "text-foreground"}
                            />
                          </div>
                          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2 sm:gap-3">
                            <StatCell
                              label="Range Best"
                              value={formatUsd(selectedRangeStats.biggestWin)}
                              valueColor={selectedRangeStats.biggestWin >= 0 ? "text-emerald-500" : "text-rose-500"}
                            />
                            <StatCell
                              label="Range Worst"
                              value={formatUsd(selectedRangeStats.biggestLoss)}
                              valueColor={selectedRangeStats.biggestLoss >= 0 ? "text-emerald-500" : "text-rose-500"}
                            />
                            <StatCell
                              label="Avg Win"
                              value={formatUsd(selectedRangeStats.avgWin)}
                              valueColor="text-emerald-500"
                            />
                            <StatCell
                              label="Avg Loss"
                              value={formatUsd(selectedRangeStats.avgLoss)}
                              valueColor={selectedRangeStats.avgLoss < 0 ? "text-rose-500" : "text-foreground"}
                            />
                            <StatCell
                              label="EV"
                              value={formatSignedUsd(selectedRangeStats.expectedValue)}
                              valueColor={selectedRangeStats.expectedValue >= 0 ? "text-emerald-500" : "text-rose-500"}
                            />
                          </div>
                        </div>
                      </>
                    )}
                  </div>
                  {statsWallet && <TraderTakerRebate wallet={statsWallet} />}
                  {statsWallet && <TraderPnlBreakdown wallet={statsWallet} />}
                  {statsWallet && <TraderPerformance wallet={statsWallet} />}
                  {statsWallet && <TraderFingerprint wallet={statsWallet} />}
                  {statsWallet && <TraderActivityChart wallet={statsWallet} />}
                  </div>
                </TabsContent>

                <TabsContent forceMount={isPhone || undefined} value="replay">
                  {statsWallet ? (
                    <TraderMarketReplay traderId={statsWallet} />
                  ) : (
                    <div className="p-8 text-sm text-muted-foreground">Trader wallet is required for replay.</div>
                  )}
                </TabsContent>

                <TabsContent forceMount={isPhone || undefined} value="activity">
                  <div className="space-y-4 phone-sections">
                  {statsWallet && <TraderActivityChart wallet={statsWallet} />}
                  {activityLoading ? (
                    <Skeleton className="h-96" />
                  ) : activityData.length === 0 ? (
                    <div className="border border-border bg-card">
                      <div className="flex items-center justify-between gap-3 px-4 sm:px-6 py-3 border-b">
                        <span className="text-sm font-semibold">Trades</span>
                        <Button
                          variant="outline"
                          size="sm"
                          className="gap-2 max-md:hidden"
                          onClick={handleDownloadTrades}
                          disabled={!traderWalletAddress || isDownloadingTrades}
                        >
                          <Download className="h-4 w-4" />
                          {isDownloadingTrades ? "Preparing…" : "Download CSV"}
                        </Button>
                      </div>
                      <div className="py-8 text-center text-muted-foreground">
                        No recent activity found. You can still download the full trade history.
                      </div>
                    </div>
                  ) : (
                    <div className="border border-border bg-card">
                      <div className="flex items-center justify-between gap-3 px-4 sm:px-6 py-3 border-b">
                        <span className="text-sm font-semibold">Trades</span>
                        <Button
                          variant="outline"
                          size="sm"
                          className="gap-2 max-md:hidden"
                          onClick={handleDownloadTrades}
                          disabled={!traderWalletAddress || isDownloadingTrades}
                        >
                          <Download className="h-4 w-4" />
                          {isDownloadingTrades ? "Preparing…" : "Download CSV"}
                        </Button>
                      </div>
                      <div className="p-0">
                        {/* Mobile card list */}
                        <div className="sm:hidden divide-y">
                          {!isSmUp && activityData.map((activity) => {
                            const activityTypeDisplay = getActivityTypeDisplay(activity.type, activity.side);
                            const isBuy = activity.side === "BUY";
                            const isSell = activity.side === "SELL";
                            const isRedeem = activity.type === "REDEEM";
                            const formattedShares = parseFloat(activity.size).toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
                            const marketDetails = [];
                            if (activity.price && activity.price !== "0.00" && !isRedeem) marketDetails.push(`${activity.price}¢`);
                            if (activity.size && parseFloat(activity.size) > 0) marketDetails.push(`${formattedShares} shares`);
                            const outcomeUpper = activity.outcome?.toUpperCase() || "";
                            const isYes = outcomeUpper === "YES" || outcomeUpper === "UP";
                            const isNo = outcomeUpper === "NO" || outcomeUpper === "DOWN";

                            return (
                              <div
                                key={activity.id}
                                className="px-4 py-3 cursor-pointer hover-elevate active-elevate-2"
                                onClick={() => { if (activity.marketUrl) window.open(activity.marketUrl, "_blank"); }}
                              >
                                {/* Row 1: badge + time */}
                                <div className="flex items-center justify-between gap-2 mb-2">
                                  <Badge
                                    variant={isBuy ? "default" : isSell ? "secondary" : "outline"}
                                    className={
                                      isBuy ? "bg-green-600 text-white" :
                                      isSell ? "bg-red-600 text-white" :
                                      isRedeem ? "bg-blue-600 text-white" : ""
                                    }
                                  >
                                    {activityTypeDisplay}
                                  </Badge>
                                  <span className="text-xs text-muted-foreground shrink-0">
                                    {formatRelativeTime(activity.timestamp)}
                                  </span>
                                </div>

                                {/* Row 2: avatar + market name */}
                                <div className="flex items-start gap-2.5 mb-1.5">
                                  {activity.thumbnail && (
                                    <Avatar className="h-8 w-8 flex-shrink-0 mt-0.5">
                                      <AvatarImage src={activity.thumbnail} alt={activity.market} />
                                      <AvatarFallback className="text-[10px]">
                                        {activity.market.substring(0, 2).toUpperCase()}
                                      </AvatarFallback>
                                    </Avatar>
                                  )}
                                  <span className="font-medium text-sm line-clamp-2 leading-snug flex-1 min-w-0">
                                    {activity.market}
                                  </span>
                                </div>

                                {/* Row 3: outcome + details + amount */}
                                <div className="flex items-center justify-between gap-2 pl-0.5">
                                  <div className="flex items-center gap-1.5 flex-wrap min-w-0">
                                    {activity.outcome && (isYes || isNo) && (
                                      <Badge
                                        variant="outline"
                                        className={isYes
                                          ? "bg-green-600/20 border-green-600 text-green-400 text-[10px] px-1.5 py-0 h-4"
                                          : "bg-red-600/20 border-red-600 text-red-400 text-[10px] px-1.5 py-0 h-4"}
                                      >
                                        {activity.outcome}
                                      </Badge>
                                    )}
                                    {marketDetails.length > 0 && (
                                      <span className="text-xs text-muted-foreground font-mono truncate">
                                        {marketDetails.join(" · ")}
                                      </span>
                                    )}
                                  </div>
                                  <div className="flex items-center gap-1 shrink-0">
                                    <span className="font-semibold text-sm font-mono">
                                      ${parseFloat(activity.usdcSize).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                                    </span>
                                    <ExternalLink className="h-3 w-3 text-muted-foreground opacity-50" />
                                  </div>
                                </div>
                              </div>
                            );
                          })}
                        </div>

                        {/* Desktop table */}
                        <div className="hidden sm:block overflow-x-auto">
                          {isSmUp && <Table>
                            <TableHeader>
                              <TableRow>
                                <TableHead>TYPE</TableHead>
                                <TableHead>MARKET</TableHead>
                                <TableHead className="text-right">AMOUNT</TableHead>
                              </TableRow>
                            </TableHeader>
                            <TableBody>
                              {activityData.map((activity) => {
                                const activityTypeDisplay = getActivityTypeDisplay(activity.type, activity.side);
                                const isBuy = activity.side === "BUY";
                                const isSell = activity.side === "SELL";
                                const isRedeem = activity.type === "REDEEM";
                                const formattedShares = parseFloat(activity.size).toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
                                const marketDetails = [];
                                if (activity.price && activity.price !== "0.00" && !isRedeem) marketDetails.push(`${activity.price}¢`);
                                if (activity.size && parseFloat(activity.size) > 0) marketDetails.push(`${formattedShares} shares`);
                                const outcomeUpper = activity.outcome?.toUpperCase() || "";
                                const isYes = outcomeUpper === "YES" || outcomeUpper === "UP";
                                const isNo = outcomeUpper === "NO" || outcomeUpper === "DOWN";

                                return (
                                  <TableRow
                                    key={activity.id}
                                    className="cursor-pointer hover:bg-muted/50"
                                    onClick={() => { if (activity.marketUrl) window.open(activity.marketUrl, "_blank"); }}
                                  >
                                    <TableCell>
                                      <Badge
                                        variant={isBuy ? "default" : isSell ? "secondary" : "outline"}
                                        className={
                                          isBuy ? "bg-green-600 text-white" :
                                          isSell ? "bg-red-600 text-white" :
                                          isRedeem ? "bg-blue-600 text-white" : ""
                                        }
                                      >
                                        {activityTypeDisplay}
                                      </Badge>
                                    </TableCell>
                                    <TableCell>
                                      <div className="flex items-center gap-3">
                                        {activity.thumbnail && (
                                          <Avatar className="h-10 w-10 flex-shrink-0">
                                            <AvatarImage src={activity.thumbnail} alt={activity.market} />
                                            <AvatarFallback className="text-xs">
                                              {activity.market.substring(0, 2).toUpperCase()}
                                            </AvatarFallback>
                                          </Avatar>
                                        )}
                                        <div className="flex-1 min-w-0">
                                          <div className="font-medium text-sm mb-1 line-clamp-2">{activity.market}</div>
                                          <div className="flex items-center gap-2 flex-wrap">
                                            {activity.outcome && (isYes || isNo) && (
                                              <Badge
                                                variant="outline"
                                                className={isYes
                                                  ? "bg-green-600/20 border-green-600 text-green-400 text-[10px] px-1.5 py-0 h-4"
                                                  : "bg-red-600/20 border-red-600 text-red-400 text-[10px] px-1.5 py-0 h-4"}
                                              >
                                                {activity.outcome}
                                              </Badge>
                                            )}
                                            {marketDetails.length > 0 && (
                                              <span className="text-xs text-muted-foreground font-mono">{marketDetails.join(" ")}</span>
                                            )}
                                          </div>
                                        </div>
                                      </div>
                                    </TableCell>
                                    <TableCell className="text-right">
                                      <div className="flex flex-col items-end gap-1">
                                        <div className="font-semibold text-sm">
                                          ${parseFloat(activity.usdcSize).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                                        </div>
                                        <div className="flex flex-col items-end gap-0.5 text-xs text-muted-foreground">
                                          <span className="font-mono">{formatFullTimestamp(activity.timestamp)}</span>
                                          <div className="flex items-center gap-1">
                                            <span>{formatRelativeTime(activity.timestamp)}</span>
                                            <ExternalLink className="h-3 w-3 opacity-50" />
                                          </div>
                                        </div>
                                      </div>
                                    </TableCell>
                                  </TableRow>
                                );
                              })}
                            </TableBody>
                          </Table>}
                        </div>
                      </div>
                      {hasMoreActivity && (
                        <div className="flex justify-center border-t px-4 py-3">
                          <Button
                            variant="outline"
                            size="sm"
                            onClick={() => fetchMoreActivity()}
                            disabled={activityLoadingMore}
                          >
                            {activityLoadingMore ? "Loading…" : "Load more activity"}
                          </Button>
                        </div>
                      )}
                    </div>
                  )}
                  </div>
                </TabsContent>

                <TabsContent forceMount={isPhone || undefined} value="transactions" className="phone-sections">
                  {!traderWalletAddress ? (
                    <Card>
                      <CardContent className="py-8 text-center text-muted-foreground">
                        No wallet address available for this trader.
                      </CardContent>
                    </Card>
                  ) : transactionsLoading ? (
                    <Skeleton className="h-96" />
                  ) : transactionError ? (
                    <Card>
                      <CardContent className="py-8 text-center">
                        <div className="text-sm font-medium">Transaction data unavailable</div>
                        <div className="mt-2 text-sm text-muted-foreground">
                          {transactionError}
                        </div>
                      </CardContent>
                    </Card>
                  ) : transactionList.length === 0 ? (
                    <Card>
                      <CardContent className="py-8 text-center text-muted-foreground">
                        No recent Polygon USDC/pUSD transfers found for this wallet.
                      </CardContent>
                    </Card>
                  ) : (
                    <div className="space-y-4">
                      <div className="grid gap-3 md:grid-cols-2">
                        <Card className="border-emerald-500/20 bg-emerald-500/[0.06]">
                          <CardContent className="p-4">
                            <div className="text-[11px] font-bold uppercase tracking-[0.18em] text-emerald-500/80">
                              Deposited
                            </div>
                            <div className="mt-2 font-mono text-2xl font-semibold text-emerald-400">
                              {formatUsd(transactionSummary.totalDeposited)}
                            </div>
                            <div className="mt-1 text-xs text-muted-foreground">
                              Received from other addresses (listed transfers only)
                            </div>
                          </CardContent>
                        </Card>
                        <Card className="border-rose-500/20 bg-rose-500/[0.06]">
                          <CardContent className="p-4">
                            <div className="text-[11px] font-bold uppercase tracking-[0.18em] text-rose-500/80">
                              Withdrawn
                            </div>
                            <div className="mt-2 font-mono text-2xl font-semibold text-rose-400">
                              {formatUsd(transactionSummary.totalWithdrawn)}
                            </div>
                            <div className="mt-1 text-xs text-muted-foreground">
                              Sent to other addresses (listed transfers only)
                            </div>
                          </CardContent>
                        </Card>
                      </div>

                      <Card className="border-dashed">
                        <CardContent className="py-3 text-sm text-muted-foreground">
                          USDC on hand is trading cash. It will not match deposits minus withdrawals, and Polymarket fills are listed under Activity.
                          {transactionSummary.hasMore ? " Older wallet transfers exist beyond this list." : ""}
                        </CardContent>
                      </Card>

                      <Card>
                        <CardContent className="p-0">
                          <div className="border-b px-4 py-3">
                            <div className="text-sm font-semibold">Wallet transfers</div>
                            <div className="text-xs text-muted-foreground">
                              Deposits and withdrawals for {formatAddress(traderWalletAddress)}
                            </div>
                          </div>

                          <div className="sm:hidden divide-y">
                            {!isSmUp && transactionList.map((transaction) => {
                              const isDeposit = transaction.type === "deposit";
                              const counterpartyLabel = isDeposit ? "From" : "To";
                              const counterparty = isDeposit ? transaction.from : transaction.to;
                              const barWidth = maxTransactionAmount > 0
                                ? Math.max(8, Math.round((transaction.amount / maxTransactionAmount) * 100))
                                : 0;

                              return (
                                <div
                                  key={`${transaction.hash}-${transaction.logIndex}`}
                                  className="px-4 py-3 cursor-pointer hover-elevate active-elevate-2"
                                  onClick={() => window.open(transaction.explorerUrl, "_blank")}
                                >
                                  <div className="flex items-center justify-between gap-3">
                                    <Badge
                                      variant="outline"
                                      className={isDeposit
                                        ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-400"
                                        : "border-rose-500/40 bg-rose-500/10 text-rose-400"}
                                    >
                                      {isDeposit ? (
                                        <ArrowDownLeft className="mr-1 h-3.5 w-3.5" />
                                      ) : (
                                        <ArrowUpRight className="mr-1 h-3.5 w-3.5" />
                                      )}
                                      {isDeposit ? "Deposit" : "Withdrawal"}
                                    </Badge>
                                    <span className="text-xs text-muted-foreground">
                                      {formatRelativeTime(transaction.timestamp)}
                                    </span>
                                  </div>

                                  <div className="mt-3 flex items-start justify-between gap-3">
                                    <div className="min-w-0">
                                      <div className="text-sm font-medium">
                                        {counterpartyLabel} {formatAddress(counterparty)}
                                      </div>
                                      <div className="mt-1 text-xs font-mono text-muted-foreground">
                                        {formatFullTimestamp(transaction.timestamp)}
                                      </div>
                                      <div className="mt-1 flex items-center gap-1 text-xs font-mono text-muted-foreground">
                                        <span>{formatAddress(transaction.hash)}</span>
                                        <ExternalLink className="h-3 w-3 opacity-60" />
                                      </div>
                                    </div>

                                    <div className="w-28 shrink-0">
                                      <div
                                        className={cn(
                                          "text-right font-mono text-sm font-semibold",
                                          isDeposit ? "text-emerald-400" : "text-rose-400",
                                        )}
                                      >
                                        {formatSignedUsd(isDeposit ? transaction.amount : -transaction.amount)}
                                      </div>
                                      <div className="mt-2 h-2 overflow-hidden rounded-full bg-muted">
                                        <div
                                          className={cn(
                                            "h-full rounded-full",
                                            isDeposit ? "bg-emerald-500" : "bg-rose-500",
                                          )}
                                          style={{ width: `${barWidth}%` }}
                                        />
                                      </div>
                                    </div>
                                  </div>
                                </div>
                              );
                            })}
                          </div>

                          <div className="hidden sm:block overflow-x-auto">
                            {isSmUp && <Table>
                              <TableHeader>
                                <TableRow>
                                  <TableHead>Timestamp</TableHead>
                                  <TableHead>Type</TableHead>
                                  <TableHead>Counterparty</TableHead>
                                  <TableHead className="text-right">Amount (USDC)</TableHead>
                                  <TableHead className="text-right">Transaction</TableHead>
                                </TableRow>
                              </TableHeader>
                              <TableBody>
                                {transactionList.map((transaction) => {
                                  const isDeposit = transaction.type === "deposit";
                                  const counterpartyLabel = isDeposit ? "From" : "To";
                                  const counterparty = isDeposit ? transaction.from : transaction.to;
                                  const barWidth = maxTransactionAmount > 0
                                    ? Math.max(8, Math.round((transaction.amount / maxTransactionAmount) * 100))
                                    : 0;

                                  return (
                                    <TableRow
                                      key={`${transaction.hash}-${transaction.logIndex}`}
                                      className="cursor-pointer hover:bg-muted/50"
                                      onClick={() => window.open(transaction.explorerUrl, "_blank")}
                                    >
                                      <TableCell>
                                        <div className="flex flex-col">
                                          <span className="font-mono text-sm">
                                            {formatFullTimestamp(transaction.timestamp)}
                                          </span>
                                          <span className="text-xs text-muted-foreground">
                                            {formatRelativeTime(transaction.timestamp)}
                                          </span>
                                        </div>
                                      </TableCell>
                                      <TableCell>
                                        <Badge
                                          variant="outline"
                                          className={isDeposit
                                            ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-400"
                                            : "border-rose-500/40 bg-rose-500/10 text-rose-400"}
                                        >
                                          {isDeposit ? (
                                            <ArrowDownLeft className="mr-1 h-3.5 w-3.5" />
                                          ) : (
                                            <ArrowUpRight className="mr-1 h-3.5 w-3.5" />
                                          )}
                                          {isDeposit ? "Deposit" : "Withdrawal"}
                                        </Badge>
                                      </TableCell>
                                      <TableCell>
                                        <div className="flex flex-col">
                                          <span className="text-sm font-medium">
                                            {counterpartyLabel} {formatAddress(counterparty)}
                                          </span>
                                          <span className="font-mono text-xs text-muted-foreground">
                                            {counterparty}
                                          </span>
                                        </div>
                                      </TableCell>
                                      <TableCell className="text-right">
                                        <div className="ml-auto w-40">
                                          <div
                                            className={cn(
                                              "font-mono text-sm font-semibold",
                                              isDeposit ? "text-emerald-400" : "text-rose-400",
                                            )}
                                          >
                                            {formatSignedUsd(isDeposit ? transaction.amount : -transaction.amount)}
                                          </div>
                                          <div className="mt-2 h-2 overflow-hidden rounded-full bg-muted">
                                            <div
                                              className={cn(
                                                "h-full rounded-full",
                                                isDeposit ? "bg-emerald-500" : "bg-rose-500",
                                              )}
                                              style={{ width: `${barWidth}%` }}
                                            />
                                          </div>
                                        </div>
                                      </TableCell>
                                      <TableCell className="text-right">
                                        <div className="inline-flex items-center gap-1 font-mono text-sm text-primary">
                                          <span>{formatAddress(transaction.hash)}</span>
                                          <ExternalLink className="h-3.5 w-3.5 opacity-70" />
                                        </div>
                                      </TableCell>
                                    </TableRow>
                                  );
                                })}
                              </TableBody>
                            </Table>}
                          </div>
                        </CardContent>
                      </Card>
                    </div>
                  )}
                </TabsContent>
                </SwipePages>

              </Tabs>
            </div>
          </>
        ) : null}
      </div>
    </div>
  );
}
