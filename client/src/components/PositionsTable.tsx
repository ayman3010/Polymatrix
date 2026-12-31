import { useQuery } from "@tanstack/react-query";
import apiClient from "@/lib/apiClient";
import { useDeferredValue, useEffect, useMemo, useState } from "react";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import {
  Search,
  ArrowUpDown,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronsLeft,
  ChevronsRight,
  Download,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/classNames";
import PnLSimulator from "./PnLSimulator";
import CopyButton from "@/components/CopyButton";
import { useIsMobile } from "@/hooks/use-mobile";
import { Skeleton } from "@/components/ui/skeleton";

export interface Position {
  id: string;
  market: string;
  slug?: string | null;
  eventSlug?: string | null;
  thumbnail?: string;
  outcome: string;
  shares: number;
  avgPrice: number;
  currentPrice: number;
  exitPrice: number;
  value: number;
  profitLoss: number;
  profitLossPercent: number;
  marketUrl?: string;
  closedAt?: string | number | null;
}

function positionSlugKey(position: Position): string {
  const fromUrl = position.marketUrl?.split("/market/")[1]?.split(/[?#]/)[0] || "";
  return (position.slug || fromUrl || position.eventSlug || position.market || "").toLowerCase();
}

function compareBySlug(a: Position, b: Position): number {
  const slugCmp = positionSlugKey(a).localeCompare(positionSlugKey(b));
  if (slugCmp !== 0) return slugCmp;
  const outcomeCmp = (a.outcome || "").localeCompare(b.outcome || "");
  if (outcomeCmp !== 0) return outcomeCmp;
  return (a.market || "").localeCompare(b.market || "");
}

function boughtCostUsd(position: Position) {
  return (position.shares * position.avgPrice) / 100;
}

function formatShares(value: number) {
  return value.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function copyableSlug(position: Position): string {
  const fromUrl = position.marketUrl?.split("/market/")[1]?.split(/[?#]/)[0] || "";
  return (position.slug || fromUrl || position.eventSlug || "").trim();
}

function MarketTitle({
  position,
  className,
}: {
  position: Position;
  className?: string;
}) {
  const slug = copyableSlug(position);
  return (
    <div className="flex items-start gap-1 min-w-0">
      <a
        href={position.marketUrl}
        target="_blank"
        rel="noopener noreferrer"
        className={cn(
          "font-medium text-sm line-clamp-2 text-primary hover:underline cursor-pointer",
          className,
        )}
      >
        {position.market}
      </a>
      {slug ? (
        <CopyButton
          value={slug}
          label="Copy market slug"
          data-testid={`button-copy-slug-${position.id}`}
        />
      ) : null}
    </div>
  );
}

function BoughtSize({ position, showCost = true }: { position: Position; showCost?: boolean }) {
  return (
    <div className="font-mono text-sm">
      <div>
        {formatShares(position.shares)} sh @ {position.avgPrice}¢
      </div>
      {showCost && (
        <div className="text-xs text-muted-foreground">${boughtCostUsd(position).toFixed(2)}</div>
      )}
    </div>
  );
}

interface PositionsTableProps {
  activePositions: Position[];
  closedPositions: Position[];
  closingPositions: Position[];
  value?: "active" | "closing" | "closed";
  onValueChange?: (value: "active" | "closing" | "closed") => void;
  closedPositionsLoading?: boolean;
  closedPositionsCsvFilename?: string;
  closedTraderId?: string;
  snapshotVersion?: number;
}

export default function PositionsTable({
  activePositions,
  closedPositions: suppliedClosedPositions,
  closingPositions,
  value,
  onValueChange,
  closedPositionsLoading: suppliedClosedLoading = false,
  closedTraderId,
  snapshotVersion,
  closedPositionsCsvFilename = "closed-positions.csv",
}: PositionsTableProps) {
  type ClosedSortField = "date" | "pnl" | "slug";
  type ClosedPnlFilter = "all" | "positive" | "negative";

  const [searchQuery, setSearchQuery] = useState("");
  const [sortField, setSortField] = useState<keyof Position | null>("market");
  const [sortDirection, setSortDirection] = useState<"asc" | "desc">("asc");
  const [closedSortField, setClosedSortField] =
    useState<ClosedSortField>("slug");
  const [closedSortDirection, setClosedSortDirection] =
    useState<"asc" | "desc">("asc");
  const [closedPnlFilter, setClosedPnlFilter] =
    useState<ClosedPnlFilter>("all");
  const [expandedRows, setExpandedRows] = useState<Set<string>>(new Set());
  const [activePage, setActivePage] = useState(0);
  const [closingPage, setClosingPage] = useState(0);
  const [closedPage, setClosedPage] = useState(0);
  const [internalTab, setInternalTab] = useState<"active" | "closing" | "closed">(
    value ?? "active"
  );
  const isMobile = useIsMobile();
  const currentTab = value ?? internalTab;

  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [isDownloading, setIsDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  useEffect(() => {
    if (searchQuery === debouncedSearch) return;
    const timer = window.setTimeout(() => { setDebouncedSearch(searchQuery); setClosedPage(0); }, 250);
    return () => window.clearTimeout(timer);
  }, [searchQuery, debouncedSearch]);
  const { data: remoteClosed, isLoading: remoteLoading, error: closedError, refetch: retryClosed } = useQuery<{
    positions: Position[]; total: number | null; hasMore: boolean; pending: boolean;
  }>({
    queryKey: ["closedPositionsPage", closedTraderId, closedPage, debouncedSearch, closedPnlFilter, closedSortField, closedSortDirection, snapshotVersion],
    queryFn: () => apiClient.getClosedPositionsPage(closedTraderId!, {
      offset: closedPage * 50, search: debouncedSearch, pnl: closedPnlFilter,
      sort: closedSortField, direction: closedSortDirection,
    }),
    enabled: !!closedTraderId && currentTab === "closed",
    staleTime: 300_000,
    refetchInterval: (query) => query.state.data?.pending ? 2_000 : false,
  });
  const closedPositions = closedTraderId ? remoteClosed?.positions ?? [] : suppliedClosedPositions;
  const closedPositionsLoading = suppliedClosedLoading || (!!closedTraderId && (remoteLoading || !!remoteClosed?.pending));
  const closedCount = closedTraderId ? remoteClosed?.total : closedPositions.length;

  const ROWS_PER_PAGE = 50;

  const getPositionTimestamp = (position: Position): number => {
    if (position.closedAt == null) return 0;
    if (typeof position.closedAt === "number") {
      return position.closedAt > 1_000_000_000_000
        ? position.closedAt
        : position.closedAt * 1000;
    }

    const parsedDate = Date.parse(position.closedAt);
    if (!Number.isNaN(parsedDate)) {
      return parsedDate;
    }

    const numeric = Number(position.closedAt);
    if (!Number.isNaN(numeric)) {
      return numeric > 1_000_000_000_000 ? numeric : numeric * 1000;
    }

    return 0;
  };

  const formatClosedDate = (position: Position): string => {
    const ts = getPositionTimestamp(position);
    if (!ts) return "Unknown";
    return new Date(ts).toLocaleString("en-US", {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
    });
  };

  const toggleRowExpansion = (rowId: string) => {
    const newExpanded = new Set(expandedRows);
    if (newExpanded.has(rowId)) {
      newExpanded.delete(rowId);
    } else {
      newExpanded.add(rowId);
    }
    setExpandedRows(newExpanded);
  };

  const handleSort = (field: keyof Position) => {
    if (sortField === field) {
      setSortDirection(sortDirection === "asc" ? "desc" : "asc");
    } else {
      setSortField(field);
      setSortDirection(field === "market" ? "asc" : "desc");
    }
  };

  const positionMatchesSearch = (position: Position, query: string) => {
    const needle = query.trim().toLowerCase();
    if (!needle) return true;
    const slugFromUrl = position.marketUrl?.split("/market/")[1] || "";
    const fields = [
      position.market,
      position.outcome,
      position.slug,
      position.eventSlug,
      slugFromUrl,
    ];
    return fields.some((value) => {
      if (!value) return false;
      const text = String(value).toLowerCase();
      return text.includes(needle) || text.replace(/-/g, " ").includes(needle);
    });
  };

  const filterPositions = (positions: Position[], query: string) => {
    const filtered = positions.filter((pos) => positionMatchesSearch(pos, query));
    const bySlug = sortField == null || sortField === "market" || sortField === "slug" || sortField === "eventSlug";

    filtered.sort((a, b) => {
      if (bySlug) {
        const cmp = compareBySlug(a, b);
        return sortDirection === "asc" ? cmp : -cmp;
      }
      const aVal = a[sortField];
      const bVal = b[sortField];
      if (typeof aVal === "number" && typeof bVal === "number" && aVal !== bVal) {
        return sortDirection === "asc" ? aVal - bVal : bVal - aVal;
      }
      return compareBySlug(a, b);
    });

    return filtered;
  };

  const handleClosedSort = (field: ClosedSortField) => {
    setClosedPage(0);
    if (closedSortField === field) {
      setClosedSortDirection(closedSortDirection === "asc" ? "desc" : "asc");
    } else {
      setClosedSortField(field);
      setClosedSortDirection(field === "slug" ? "asc" : "desc");
    }
  };

  const deferredSearch = useDeferredValue(searchQuery);
  const filteredClosedPositions = useMemo(() => {
    if (closedTraderId) return closedPositions;
    const filtered = closedPositions
      .filter((pos) => positionMatchesSearch(pos, deferredSearch))
      .filter((pos) => {
        if (closedPnlFilter === "positive") return pos.profitLoss > 0;
        if (closedPnlFilter === "negative") return pos.profitLoss < 0;
        return true;
      });

    filtered.sort((a, b) => {
      if (closedSortField === "slug") {
        const cmp = compareBySlug(a, b);
        return closedSortDirection === "asc" ? cmp : -cmp;
      }
      if (closedSortField === "date") {
        const aTs = getPositionTimestamp(a);
        const bTs = getPositionTimestamp(b);
        if (aTs !== bTs) {
          return closedSortDirection === "asc" ? aTs - bTs : bTs - aTs;
        }
        return compareBySlug(a, b);
      }

      const pnlDiff = a.profitLoss - b.profitLoss;
      if (pnlDiff !== 0) {
        return closedSortDirection === "asc" ? pnlDiff : -pnlDiff;
      }
      return compareBySlug(a, b);
    });

    return filtered;
  }, [
    closedTraderId,
    closedPositions,
    deferredSearch,
    closedPnlFilter,
    closedSortField,
    closedSortDirection,
  ]);

  // Memoized so expanding a row or paging doesn't re-filter and re-sort every open position.
  const filteredActivePositions = useMemo(
    () => filterPositions(activePositions, deferredSearch),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [activePositions, deferredSearch, sortField, sortDirection],
  );
  const filteredClosingPositions = useMemo(
    () => filterPositions(closingPositions, deferredSearch),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [closingPositions, deferredSearch, sortField, sortDirection],
  );

  const activeTotalPages = Math.max(
    1,
    Math.ceil(filteredActivePositions.length / ROWS_PER_PAGE)
  );
  const closingTotalPages = Math.max(
    1,
    Math.ceil(filteredClosingPositions.length / ROWS_PER_PAGE)
  );
  const closedTotalPages = Math.max(
    1,
    closedTraderId
      ? remoteClosed?.total != null ? Math.ceil(remoteClosed.total / ROWS_PER_PAGE) : closedPage + 1 + (remoteClosed?.hasMore ? 1 : 0)
      : Math.ceil(filteredClosedPositions.length / ROWS_PER_PAGE)
  );

  const activePageSafe = Math.min(
    Math.max(0, activePage),
    activeTotalPages - 1
  );
  const closingPageSafe = Math.min(
    Math.max(0, closingPage),
    closingTotalPages - 1
  );
  const closedPageSafe = closedTraderId ? closedPage : Math.min(
    Math.max(0, closedPage), closedTotalPages - 1
  );
  useEffect(() => {
    if (remoteClosed?.total != null && closedPage >= closedTotalPages) {
      setClosedPage(closedTotalPages - 1);
    }
  }, [remoteClosed?.total, closedPage, closedTotalPages]);

  const paginatedActive = filteredActivePositions.slice(
    activePageSafe * ROWS_PER_PAGE,
    (activePageSafe + 1) * ROWS_PER_PAGE
  );
  const paginatedClosing = filteredClosingPositions.slice(
    closingPageSafe * ROWS_PER_PAGE,
    (closingPageSafe + 1) * ROWS_PER_PAGE
  );
  const paginatedClosed = closedTraderId ? closedPositions : filteredClosedPositions.slice(
    closedPageSafe * ROWS_PER_PAGE,
    (closedPageSafe + 1) * ROWS_PER_PAGE
  );

  const escapeCsvValue = (value: string | number | null | undefined): string => {
    if (value === null || value === undefined) return "";

    const stringValue = String(value);
    if (/[",\n\r]/.test(stringValue)) {
      return `"${stringValue.replace(/"/g, '""')}"`;
    }

    return stringValue;
  };

  const getClosedDateIso = (position: Position): string => {
    const ts = getPositionTimestamp(position);
    return ts ? new Date(ts).toISOString() : "";
  };

  const downloadClosedPositionsCsv = async () => {
    setIsDownloading(true);
    setDownloadError(null);
    try {
    // A download explicitly requests the entire complete snapshot, independently
    // of table pagination and filters.
    const exportPositions: Position[] = closedTraderId
      ? await apiClient.getTraderPositions(closedTraderId, "closed")
      : closedPositions;
    const headers = [
      "id",
      "market",
      "outcome",
      "result",
      "closed_at",
      "shares",
      "avg_price_cents",
      "current_price_cents",
      "exit_price_cents",
      "total_bet_usd",
      "pnl_usd",
      "return_percent",
      "market_url",
    ];

    const rows = exportPositions.map((position) => [
      position.id,
      position.market,
      position.outcome,
      position.profitLoss >= 0 ? "Won" : "Lost",
      getClosedDateIso(position),
      position.shares,
      position.avgPrice,
      position.currentPrice,
      position.exitPrice,
      boughtCostUsd(position).toFixed(2),
      position.profitLoss,
      position.profitLossPercent,
      position.marketUrl ?? "",
    ]);

    const csv = [headers, ...rows]
      .map((row) => row.map(escapeCsvValue).join(","))
      .join("\n");

    const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = closedPositionsCsvFilename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
    } catch {
      setDownloadError("Could not download closed positions. Please try again.");
    } finally {
      setIsDownloading(false);
    }
  };

  const renderPositionRow = (
    position: Position,
    index: number,
    status: "active" | "closed" | "closing"
  ) => {
    const rowId = `${status}-${position.id}-${index}`;
    const isExpanded = expandedRows.has(rowId);
    const isProfit = position.profitLoss >= 0;

    if (isMobile) {
      return (
        <TableRow key={rowId} className="hover:bg-muted/50">
          <TableCell colSpan={3} className="p-0">
            <div className="p-4">
              <div className="flex items-start gap-3 mb-3">
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-6 w-6 p-0 mt-1"
                  onClick={() => toggleRowExpansion(rowId)}
                >
                  <ChevronDown
                    className={cn(
                      "h-4 w-4 transition-transform",
                      isExpanded ? "rotate-180" : ""
                    )}
                  />
                </Button>
                {position.thumbnail && (
                  <Avatar className="h-8 w-8 mt-1">
                    <AvatarImage
                      src={position.thumbnail}
                      alt={position.market}
                    />
                    <AvatarFallback>
                      {position.market.substring(0, 2)}
                    </AvatarFallback>
                  </Avatar>
                )}
                <div className="flex-1 min-w-0">
                  <MarketTitle position={position} className="block mb-2" />
                  <Badge
                    variant={
                      ["Yes", "Up"].includes(position.outcome) ? "default" : "secondary"
                    }
                    className={cn(
                      "text-xs",
                      ["Yes", "Up"].includes(position.outcome)
                        ? "bg-emerald-600 text-white"
                        : "bg-red-600 text-white"
                    )}
                  >
                    {position.outcome}
                  </Badge>
                </div>
              </div>
              {isExpanded && (
                <div className="mt-3 pt-3 border-t space-y-3">
                  <div className="grid grid-cols-2 gap-3 text-sm">
                    <div className="col-span-2">
                      <div className="text-muted-foreground text-xs mb-1">
                        Bought
                      </div>
                      <BoughtSize position={position} />
                    </div>
                    <div>
                      <div className="text-muted-foreground text-xs mb-1">
                        Current Price
                      </div>
                      <div className="font-mono">{position.currentPrice}¢</div>
                    </div>
                    <div>
                      <div className="text-muted-foreground text-xs mb-1">
                        Exit Price
                      </div>
                      <div className="font-mono">{position.exitPrice}¢</div>
                    </div>
                    <div>
                      <div className="text-muted-foreground text-xs mb-1">
                        Value
                      </div>
                      <div className="font-mono">
                        ${position.value.toFixed(2)}
                      </div>
                    </div>
                    <div>
                      <div className="text-muted-foreground text-xs mb-1">
                        P/L
                      </div>
                      <div
                        className={cn(
                          "font-mono font-medium",
                          isProfit ? "text-emerald-600" : "text-red-600"
                        )}
                      >
                        {isProfit ? "+" : ""}${position.profitLoss.toFixed(2)}
                        <div className="text-xs">
                          ({position.profitLossPercent.toFixed(2)}%)
                        </div>
                      </div>
                    </div>
                  </div>
                  {status === "active" && (
                    <div className="pt-3 border-t">
                      <h4 className="font-semibold mb-3 text-sm">
                        PnL Simulator
                      </h4>
                      <PnLSimulator
                        shares={position.shares}
                        avgPrice={position.avgPrice}
                        originalExitPrice={position.exitPrice}
                      />
                    </div>
                  )}
                </div>
              )}
            </div>
          </TableCell>
        </TableRow>
      );
    }

    return (
      <TableRow key={rowId} className="hover:bg-muted/50">
        <TableCell>
          <Button
            variant="ghost"
            size="sm"
            className="h-6 w-6 p-0 mr-2"
            onClick={() => toggleRowExpansion(rowId)}
          >
            <ChevronDown
              className={cn(
                "h-4 w-4 transition-transform",
                isExpanded ? "rotate-180" : ""
              )}
            />
          </Button>
        </TableCell>
        <TableCell>
          <div className="flex items-center gap-3">
            {position.thumbnail && (
              <Avatar className="h-8 w-8">
                <AvatarImage src={position.thumbnail} alt={position.market} />
                <AvatarFallback>
                  {position.market.substring(0, 2)}
                </AvatarFallback>
              </Avatar>
            )}
            <MarketTitle position={position} className="max-w-md" />
          </div>
        </TableCell>
        <TableCell>
          <Badge
            variant={["Yes", "Up"].includes(position.outcome) ? "default" : "secondary"}
            className={cn(
              "text-xs",
              ["Yes", "Up"].includes(position.outcome)
                ? "bg-emerald-600 text-white"
                : "bg-red-600 text-white"
            )}
          >
            {position.outcome}
          </Badge>
        </TableCell>
        <TableCell>
          <BoughtSize position={position} />
        </TableCell>
        <TableCell className="font-mono text-sm">
          {position.avgPrice}¢
        </TableCell>
        <TableCell className="font-mono text-sm">
          {position.currentPrice}¢
        </TableCell>
        <TableCell className="font-mono text-sm">
          {position.exitPrice}¢
        </TableCell>
        <TableCell className="font-mono text-sm">
          ${position.value.toFixed(2)}
        </TableCell>
        <TableCell>
          <div
            className={cn(
              "font-mono text-sm font-medium",
              isProfit ? "text-emerald-600" : "text-red-600"
            )}
          >
            {isProfit ? "+" : ""}${position.profitLoss.toFixed(2)}
            <div className="text-xs">
              ({position.profitLossPercent.toFixed(2)}%)
            </div>
          </div>
        </TableCell>
      </TableRow>
    );
  };

  return (
    <Tabs
      value={currentTab}
      onValueChange={(nextValue) => {
        const typedValue = nextValue as "active" | "closing" | "closed";
        if (value === undefined) {
          setInternalTab(typedValue);
        }
        onValueChange?.(typedValue);
      }}
      className="w-full"
    >
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between mb-4 gap-3 sm:gap-4">
        <TabsList>
          <TabsTrigger value="active" data-testid="tab-active">
            Active ({activePositions.length})
          </TabsTrigger>
          <TabsTrigger value="closing" data-testid="tab-closing">
            Closing ({closingPositions.length})
          </TabsTrigger>
          <TabsTrigger value="closed" data-testid="tab-closed">
            Closed{closedCount != null ? ` (${closedCount})` : ""}
          </TabsTrigger>
        </TabsList>
        <div className="relative w-full sm:flex-1 sm:max-w-sm">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
          <Input
            data-testid="input-search-positions"
            type="search"
            placeholder="Search by market title..."
            className="pl-10"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
          />
        </div>
      </div>

      <TabsContent value="active" className="mt-0">
        <div className="border border-border bg-card overflow-x-auto">
          <Table>
            {!isMobile && (
              <TableHeader>
                <TableRow>
                  <TableHead className="min-w-[40px]"></TableHead>
                  <TableHead className="min-w-[200px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleSort("market")}
                      className="h-8 px-2"
                    >
                      Market
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[80px]">Outcome</TableHead>
                  <TableHead className="min-w-[80px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleSort("shares")}
                      className="h-8 px-2"
                    >
                      Bought
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[60px]">Avg</TableHead>
                  <TableHead className="min-w-[70px]">Current</TableHead>
                  <TableHead className="min-w-[70px]">Exit</TableHead>
                  <TableHead className="min-w-[80px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleSort("value")}
                      className="h-8 px-2"
                    >
                      Value
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[100px]">P/L</TableHead>
                </TableRow>
              </TableHeader>
            )}
            <TableBody>
              {paginatedActive.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={isMobile ? 3 : 9}
                    className="text-center py-8 text-muted-foreground"
                  >
                    No active positions found
                  </TableCell>
                </TableRow>
              ) : (
                paginatedActive.flatMap((position, index) => {
                  const globalIndex =
                    activePageSafe * ROWS_PER_PAGE + index;
                  const rowId = `active-${position.id}-${globalIndex}`;
                  const isExpanded = expandedRows.has(rowId);

                  if (isMobile) {
                    return [
                      renderPositionRow(position, globalIndex, "active"),
                    ];
                  }

                  return [
                    renderPositionRow(position, globalIndex, "active"),
                    isExpanded && (
                      <TableRow
                        key={`${rowId}-expanded`}
                        className="bg-muted/30"
                      >
                        <TableCell colSpan={9} className="p-4">
                          <div className="max-w-4xl">
                            <h4 className="font-semibold mb-4 text-sm">
                              PnL Simulator
                            </h4>
                            <PnLSimulator
                              shares={position.shares}
                              avgPrice={position.avgPrice}
                              originalExitPrice={position.exitPrice}
                            />
                          </div>
                        </TableCell>
                      </TableRow>
                    ),
                  ];
                })
              )}
            </TableBody>
          </Table>
        </div>
        {activeTotalPages > 1 && (
          <div className="flex items-center justify-between px-2 py-4">
            <div className="text-muted-foreground flex-1 text-sm">
              {filteredActivePositions.length} position(s) total.
            </div>
            <div className="flex items-center space-x-6 lg:space-x-8">
              <div className="flex w-[100px] items-center justify-center text-sm font-medium">
                Page {activePageSafe + 1} of {activeTotalPages}
              </div>
              <div className="flex items-center space-x-2">
                <Button
                  variant="outline"
                  size="icon"
                  className="hidden size-8 lg:flex"
                  onClick={() => setActivePage(0)}
                  disabled={activePageSafe <= 0}
                >
                  <span className="sr-only">Go to first page</span>
                  <ChevronsLeft className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="size-8"
                  onClick={() => setActivePage((p) => Math.max(0, p - 1))}
                  disabled={activePageSafe <= 0}
                >
                  <span className="sr-only">Go to previous page</span>
                  <ChevronLeft className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="size-8"
                  onClick={() =>
                    setActivePage((p) =>
                      Math.min(activeTotalPages - 1, p + 1)
                    )
                  }
                  disabled={activePageSafe >= activeTotalPages - 1}
                >
                  <span className="sr-only">Go to next page</span>
                  <ChevronRight className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="hidden size-8 lg:flex"
                  onClick={() => setActivePage(activeTotalPages - 1)}
                  disabled={activePageSafe >= activeTotalPages - 1}
                >
                  <span className="sr-only">Go to last page</span>
                  <ChevronsRight className="h-4 w-4" />
                </Button>
              </div>
            </div>
          </div>
        )}
      </TabsContent>

      <TabsContent value="closing">
        <div className="border border-border bg-card overflow-hidden">
          <Table>
            {!isMobile && (
              <TableHeader>
                <TableRow>
                  <TableHead className="w-[50px]"></TableHead>
                  <TableHead className="min-w-[300px]">
                    <Button
                      variant="ghost"
                      onClick={() => handleSort("market")}
                      className="h-8 px-2"
                    >
                      Market
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[80px]">Outcome</TableHead>
                  <TableHead className="min-w-[100px]">
                    <Button
                      variant="ghost"
                      onClick={() => handleSort("shares")}
                      className="h-8 px-2"
                    >
                      Bought
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[100px]">
                    <Button
                      variant="ghost"
                      onClick={() => handleSort("avgPrice")}
                      className="h-8 px-2"
                    >
                      Avg Price
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[100px]">
                    <Button
                      variant="ghost"
                      onClick={() => handleSort("currentPrice")}
                      className="h-8 px-2"
                    >
                      Current Price
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[100px]">
                    <Button
                      variant="ghost"
                      onClick={() => handleSort("value")}
                      className="h-8 px-2"
                    >
                      Value
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[100px]">P/L $</TableHead>
                  <TableHead className="min-w-[100px]">P/L</TableHead>
                </TableRow>
              </TableHeader>
            )}
            <TableBody>
              {paginatedClosing.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={isMobile ? 3 : 9}
                    className="text-center py-8 text-muted-foreground"
                  >
                    No closing positions found
                  </TableCell>
                </TableRow>
              ) : (
                paginatedClosing.flatMap((position, index) => {
                  const globalIndex =
                    closingPageSafe * ROWS_PER_PAGE + index;
                  const rowId = `closing-${position.id}-${globalIndex}`;
                  const isExpanded = expandedRows.has(rowId);

                  if (isMobile) {
                    return [
                      renderPositionRow(position, globalIndex, "closing"),
                    ];
                  }

                  return [
                    renderPositionRow(position, globalIndex, "closing"),
                    isExpanded && (
                      <TableRow
                        key={`${rowId}-expanded`}
                        className="bg-muted/30"
                      >
                        <TableCell colSpan={9} className="p-4">
                          <div className="max-w-4xl">
                            <h4 className="font-semibold mb-4 text-sm">
                              PnL Simulator
                            </h4>
                            <PnLSimulator
                              shares={position.shares}
                              avgPrice={position.avgPrice}
                              originalExitPrice={position.exitPrice}
                            />
                          </div>
                        </TableCell>
                      </TableRow>
                    ),
                  ];
                })
              )}
            </TableBody>
          </Table>
        </div>
        {closingTotalPages > 1 && (
          <div className="flex items-center justify-between px-2 py-4">
            <div className="text-muted-foreground flex-1 text-sm">
              {filteredClosingPositions.length} position(s) total.
            </div>
            <div className="flex items-center space-x-6 lg:space-x-8">
              <div className="flex w-[100px] items-center justify-center text-sm font-medium">
                Page {closingPageSafe + 1} of {closingTotalPages}
              </div>
              <div className="flex items-center space-x-2">
                <Button
                  variant="outline"
                  size="icon"
                  className="hidden size-8 lg:flex"
                  onClick={() => setClosingPage(0)}
                  disabled={closingPageSafe <= 0}
                >
                  <span className="sr-only">Go to first page</span>
                  <ChevronsLeft className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="size-8"
                  onClick={() => setClosingPage((p) => Math.max(0, p - 1))}
                  disabled={closingPageSafe <= 0}
                >
                  <span className="sr-only">Go to previous page</span>
                  <ChevronLeft className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="size-8"
                  onClick={() =>
                    setClosingPage((p) =>
                      Math.min(closingTotalPages - 1, p + 1)
                    )
                  }
                  disabled={closingPageSafe >= closingTotalPages - 1}
                >
                  <span className="sr-only">Go to next page</span>
                  <ChevronRight className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="hidden size-8 lg:flex"
                  onClick={() => setClosingPage(closingTotalPages - 1)}
                  disabled={closingPageSafe >= closingTotalPages - 1}
                >
                  <span className="sr-only">Go to last page</span>
                  <ChevronsRight className="h-4 w-4" />
                </Button>
              </div>
            </div>
          </div>
        )}
      </TabsContent>

      <TabsContent value="closed" className="mt-0">
          <>
            {closedPositionsLoading && <p role="status" className="py-3 text-sm text-muted-foreground">{remoteClosed?.pending ? "Loading full history to apply filters…" : "Loading closed positions…"}</p>}
            {closedError && <p role="alert">Closed positions could not be loaded. <Button variant="ghost" onClick={() => retryClosed()}>Retry</Button></p>}
            {downloadError && <p role="alert">{downloadError}</p>}
            <div className="mb-3 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  variant={closedPnlFilter === "all" ? "default" : "outline"}
                  size="sm"
                  onClick={() => { setClosedPnlFilter("all"); setClosedPage(0); }}
                >
                  Show all
                </Button>
                <Button
                  variant={closedPnlFilter === "positive" ? "default" : "outline"}
                  size="sm"
                  onClick={() => { setClosedPnlFilter("positive"); setClosedPage(0); }}
                >
                  Positive PnL
                </Button>
                <Button
                  variant={closedPnlFilter === "negative" ? "default" : "outline"}
                  size="sm"
                  onClick={() => { setClosedPnlFilter("negative"); setClosedPage(0); }}
                >
                  Negative PnL
                </Button>
              </div>
              <Button
                variant="outline"
                size="sm"
                onClick={downloadClosedPositionsCsv}
                disabled={isDownloading || (closedTraderId ? !snapshotVersion : closedPositions.length === 0)}
                title={closedTraderId && !snapshotVersion ? "Available when full history finishes loading" : undefined}
                className="gap-2 sm:shrink-0 max-md:hidden"
              >
                <Download className="h-4 w-4" />
                {isDownloading ? "Downloading…" : "Download CSV"}
              </Button>
            </div>
        <div className="border border-border bg-card overflow-x-auto">
          <Table>
            {!isMobile && (
              <TableHeader>
                <TableRow>
                  <TableHead className="min-w-[200px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleClosedSort("slug")}
                      className="h-8 px-2"
                    >
                      Market
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[80px]">Result</TableHead>
                  <TableHead className="min-w-[160px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleClosedSort("date")}
                      className="h-8 px-2"
                    >
                      Date
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[140px]">Bought</TableHead>
                  <TableHead className="min-w-[100px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleSort("value")}
                      className="h-8 px-2"
                    >
                      Total Bet
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[100px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleClosedSort("pnl")}
                      className="h-8 px-2"
                    >
                      PnL
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                  <TableHead className="min-w-[100px]">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => handleSort("profitLossPercent")}
                      className="h-8 px-2"
                    >
                      Return %
                      <ArrowUpDown className="ml-2 h-3 w-3" />
                    </Button>
                  </TableHead>
                </TableRow>
              </TableHeader>
            )}
            <TableBody>
              {paginatedClosed.length === 0 ? (
                <TableRow>
                  <TableCell
                    colSpan={isMobile ? 3 : 7}
                    className="text-center py-8 text-muted-foreground"
                  >
                    {closedPositionsLoading ? "Loading…" : closedError ? "Positions unavailable" : "No closed positions found"}
                  </TableCell>
                </TableRow>
              ) : isMobile ? (
                paginatedClosed.map((position, index) => {
                  const globalIndex = closedPageSafe * ROWS_PER_PAGE + index;
                  const rowId = `closed-${position.id}-${globalIndex}`;
                  const isExpanded = expandedRows.has(rowId);
                  const isProfit = position.profitLoss >= 0;
                  return (
                    <TableRow key={rowId} className="hover:bg-muted/50">
                      <TableCell colSpan={3} className="p-0">
                        <div className="p-4">
                          <div className="flex items-start gap-3 mb-3">
                            <Button
                              variant="ghost"
                              size="sm"
                              className="h-6 w-6 p-0 mt-1"
                              onClick={() => toggleRowExpansion(rowId)}
                            >
                              <ChevronDown
                                className={cn(
                                  "h-4 w-4 transition-transform",
                                  isExpanded ? "rotate-180" : ""
                                )}
                              />
                            </Button>
                            {position.thumbnail && (
                              <Avatar className="h-8 w-8 mt-1">
                                <AvatarImage
                                  src={position.thumbnail}
                                  alt={position.market}
                                />
                                <AvatarFallback>
                                  {position.market.substring(0, 2)}
                                </AvatarFallback>
                              </Avatar>
                            )}
                            <div className="flex-1 min-w-0">
                              <MarketTitle position={position} className="block mb-1" />
                              <div className="text-xs text-muted-foreground mb-2">
                                {formatClosedDate(position)}
                              </div>
                              <Badge
                                className={cn(
                                  "text-xs",
                                  isProfit
                                    ? "bg-emerald-600 text-white"
                                    : "bg-red-600 text-white"
                                )}
                              >
                                {isProfit ? "Won" : "Lost"}
                              </Badge>
                              <div className="mt-2">
                                <BoughtSize position={position} showCost={false} />
                              </div>
                            </div>
                          </div>
                          {isExpanded && (
                            <div className="mt-3 pt-3 border-t space-y-3">
                              <div className="grid grid-cols-2 gap-3 text-sm">
                                <div>
                                  <div className="text-muted-foreground text-xs mb-1">
                                    Bought
                                  </div>
                                  <BoughtSize position={position} showCost={false} />
                                </div>
                                <div>
                                  <div className="text-muted-foreground text-xs mb-1">
                                    Date
                                  </div>
                                  <div className="font-mono text-xs">
                                    {formatClosedDate(position)}
                                  </div>
                                </div>
                                <div>
                                  <div className="text-muted-foreground text-xs mb-1">
                                    Total Bet
                                  </div>
                                  <div className="font-mono">
                                    ${boughtCostUsd(position).toFixed(2)}
                                  </div>
                                </div>
                                <div>
                                  <div className="text-muted-foreground text-xs mb-1">
                                    PnL
                                  </div>
                                  <div
                                    className={cn(
                                      "font-mono font-medium",
                                      isProfit
                                        ? "text-emerald-600"
                                        : "text-red-600"
                                    )}
                                  >
                                    {isProfit ? "+" : ""}$
                                    {position.profitLoss.toFixed(2)}
                                  </div>
                                </div>
                                <div>
                                  <div className="text-muted-foreground text-xs mb-1">
                                    Return %
                                  </div>
                                  <div
                                    className={cn(
                                      "font-mono font-medium",
                                      isProfit
                                        ? "text-emerald-600"
                                        : "text-red-600"
                                    )}
                                  >
                                    {isProfit ? "+" : ""}
                                    {position.profitLossPercent.toFixed(2)}%
                                  </div>
                                </div>
                              </div>
                            </div>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })
              ) : (
                paginatedClosed.map((position, index) => {
                  const globalIndex = closedPageSafe * ROWS_PER_PAGE + index;
                  const isProfit = position.profitLoss >= 0;
                  return (
                    <TableRow
                      key={`closed-${position.id}-${globalIndex}`}
                      className="hover:bg-muted/50"
                    >
                      <TableCell>
                        <div className="flex items-center gap-3">
                          {position.thumbnail && (
                            <Avatar className="h-8 w-8">
                              <AvatarImage
                                src={position.thumbnail}
                                alt={position.market}
                              />
                              <AvatarFallback>
                                {position.market.substring(0, 2)}
                              </AvatarFallback>
                            </Avatar>
                          )}
                          <MarketTitle position={position} className="max-w-md" />
                        </div>
                      </TableCell>
                      <TableCell>
                        <Badge
                          className={cn(
                            "text-xs",
                            isProfit
                              ? "bg-emerald-600 text-white"
                              : "bg-red-600 text-white"
                          )}
                        >
                          {isProfit ? "Won" : "Lost"}
                        </Badge>
                      </TableCell>
                      <TableCell className="font-mono text-xs text-muted-foreground">
                        {formatClosedDate(position)}
                      </TableCell>
                      <TableCell className="align-top">
                        <BoughtSize position={position} showCost={false} />
                      </TableCell>
                      <TableCell className="font-mono text-sm">
                        ${boughtCostUsd(position).toFixed(2)}
                      </TableCell>
                      <TableCell>
                        <div
                          className={cn(
                            "font-mono text-sm font-medium",
                            isProfit ? "text-emerald-600" : "text-red-600"
                          )}
                        >
                          {isProfit ? "+" : ""}${position.profitLoss.toFixed(2)}
                        </div>
                      </TableCell>
                      <TableCell>
                        <div
                          className={cn(
                            "font-mono text-sm font-medium",
                            isProfit ? "text-emerald-600" : "text-red-600"
                          )}
                        >
                          {isProfit ? "+" : ""}
                          {position.profitLossPercent.toFixed(2)}%
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })
              )}
            </TableBody>
          </Table>
        </div>
        {closedTotalPages > 1 && (
          <div className="flex items-center justify-between px-2 py-4">
            <div className="text-muted-foreground flex-1 text-sm">
              {closedCount ?? closedPositions.length} position(s){closedCount == null ? " on this page · history syncing" : " total"}.
            </div>
            <div className="flex items-center space-x-6 lg:space-x-8">
              <div className="flex w-[100px] items-center justify-center text-sm font-medium">
                Page {closedPageSafe + 1}{closedCount != null ? ` of ${closedTotalPages}` : ""}
              </div>
              <div className="flex items-center space-x-2">
                <Button
                  variant="outline"
                  size="icon"
                  className="hidden size-8 lg:flex"
                  onClick={() => setClosedPage(0)}
                  disabled={closedPageSafe <= 0}
                >
                  <span className="sr-only">Go to first page</span>
                  <ChevronsLeft className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="size-8"
                  onClick={() => setClosedPage((p) => Math.max(0, p - 1))}
                  disabled={closedPageSafe <= 0}
                >
                  <span className="sr-only">Go to previous page</span>
                  <ChevronLeft className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="size-8"
                  onClick={() =>
                    setClosedPage((p) =>
                      Math.min(closedTotalPages - 1, p + 1)
                    )
                  }
                  disabled={closedPositionsLoading || closedPageSafe >= closedTotalPages - 1}
                >
                  <span className="sr-only">Go to next page</span>
                  <ChevronRight className="h-4 w-4" />
                </Button>
                <Button
                  variant="outline"
                  size="icon"
                  className="hidden size-8 lg:flex"
                  onClick={() => setClosedPage(closedTotalPages - 1)}
                  disabled={closedCount == null || closedPositionsLoading || closedPageSafe >= closedTotalPages - 1}
                >
                  <span className="sr-only">Go to last page</span>
                  <ChevronsRight className="h-4 w-4" />
                </Button>
              </div>
            </div>
          </div>
        )}
          </>
      </TabsContent>
    </Tabs>
  );
}
