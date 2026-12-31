import { describeError } from "@/lib/errors";
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import apiClient from "@/lib/apiClient";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from "@/components/ui/dialog";
import { useToast } from "@/hooks/use-toast";
import {
  TrendingUp,
  TrendingDown,
  CircleDot,
  CheckCircle2,
  Clock3,
  ChevronLeft,
  ChevronRight,
  Tag,
  Hash,
  XCircle,
  Loader2,
  Edit2,
  Trash2,
  RefreshCw,
} from "lucide-react";
type FutureOrder = {
  id: string;
  market_slug: string;
  market_title: string;
  outcome: "Yes" | "No" | "up" | "down";
  trigger_price: number;
  order_size_usdc: number;
  status: string;
  created_at: string;
  current_price_snapshot?: number;
  expires_at?: string;
  strat_name?: string;
  strat_id?: string;
  taking_amount?: number | null;
  making_amount?: number | null;
  triggered_price?: number | null;
  pnl?: number | null;
};

const PAGE_SIZE = 5;

function formatExpires(dateString: string | undefined): string {
  if (!dateString) return "N/A";
  const d = new Date(dateString);
  return new Intl.DateTimeFormat(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    timeZoneName: "short",
  }).format(d);
}

function statusAccent(status: string): { bar: string; border: string } {
  switch (status) {
    case "filled":
      return { bar: "bg-emerald-500", border: "border-emerald-500/30" };
    case "cancelled":
    case "expired":
      return { bar: "bg-muted-foreground", border: "border-muted-foreground/30" };
    default:
      return { bar: "bg-amber-400", border: "border-amber-400/40" };
  }
}

function StatusIndicator({ status }: { status: string }) {
  switch (status) {
    case "filled":
      return (
        <span className="inline-flex items-center gap-1 text-xs text-emerald-600 dark:text-emerald-400 font-medium">
          <CheckCircle2 className="w-3.5 h-3.5" /> Filled
        </span>
      );
    case "cancelled":
      return (
        <span className="inline-flex items-center gap-1 text-xs text-muted-foreground font-medium">
          <XCircle className="w-3.5 h-3.5" /> Cancelled
        </span>
      );
    case "expired":
      return (
        <span className="inline-flex items-center gap-1 text-xs text-red-500 dark:text-red-400 font-medium">
          <XCircle className="w-3.5 h-3.5" /> Expired
        </span>
      );
    case "started":
      return (
        <span className="inline-flex items-center gap-1 text-xs text-purple-500 dark:text-purple-400 font-medium">
          <CircleDot className="w-3.5 h-3.5" /> Started
        </span>
      );
    case "loaded":
      return (
        <span className="inline-flex items-center gap-1 text-xs text-amber-600 dark:text-amber-400 font-medium">
          <CircleDot className="w-3.5 h-3.5" /> Loaded
        </span>
      );
    default:
      return (
        <span className="inline-flex items-center gap-1 text-xs text-amber-500 dark:text-amber-400 font-medium">
          <CircleDot className="w-3.5 h-3.5" /> Pending
        </span>
      );
  }
}

function OrderCard({
  order,
  onEdit,
  onCancel,
  cancellingId,
}: {
  order: FutureOrder;
  onEdit: (o: FutureOrder) => void;
  onCancel: (id: string) => void;
  cancellingId: string | null;
}) {
  const { bar, border } = statusAccent(order.status);
  const isUp =
    order.outcome?.toLowerCase() === "yes" ||
    order.outcome?.toLowerCase() === "up";
  const triggerCents = (order.trigger_price * 100).toFixed(1);
  const snapshotCents = order.current_price_snapshot
    ? (order.current_price_snapshot * 100).toFixed(1)
    : null;
  const canAct = ["pending", "loaded"].includes(order.status);
  const fillOutcomeLabel = isUp ? "Up" : "Down";
  const avgFillPriceCents =
    order.triggered_price != null &&
    Number.isFinite(order.triggered_price) &&
    order.triggered_price > 0 &&
    order.triggered_price <= 1
      ? (order.triggered_price * 100).toFixed(1)
      : order.taking_amount != null &&
    order.making_amount != null &&
    order.taking_amount > 0
      ? ((order.making_amount / order.taking_amount) * 100).toFixed(1)
      : null;

  return (
    <Card
      className={`relative overflow-visible border ${border}`}
      data-testid={`card-order-${order.id}`}
    >
      <div className={`absolute top-0 left-0 w-1 h-full rounded-l-md ${bar}`} />
      <CardContent className="pl-5 pr-4 py-2.5">
        {/* Top row */}
        <div className="flex items-start justify-between gap-2 flex-wrap">
          <div>
            <div className="flex items-center gap-2 flex-wrap">
              <span className="font-semibold text-foreground text-sm">
                {order.market_title || order.market_slug}
              </span>
              <span className="text-xs text-muted-foreground font-mono">
                {order.id.slice(0, 8)}
              </span>
            </div>
            <div className="flex items-center gap-2 mt-1 flex-wrap">
              <span
                className={`inline-flex items-center gap-1 text-xs font-medium ${
                  isUp
                    ? "text-emerald-600 dark:text-emerald-400"
                    : "text-rose-500 dark:text-rose-400"
                }`}
              >
                {isUp ? (
                  <TrendingUp className="w-3 h-3" />
                ) : (
                  <TrendingDown className="w-3 h-3" />
                )}
                {order.outcome?.toUpperCase()}
              </span>
              <Badge variant="outline" className="text-xs px-1.5">
                BUY
              </Badge>
            </div>
          </div>
          <div className="flex items-center gap-2 pt-0.5">
            <StatusIndicator status={order.status} />
            {canAct && (
              <div className="flex items-center gap-1 ml-2">
                <Button
                  size="icon"
                  variant="ghost"
                  onClick={() => onEdit(order)}
                  data-testid={`button-edit-order-${order.id}`}
                  title="Edit order"
                >
                  <Edit2 className="w-3.5 h-3.5" />
                </Button>
                <Button
                  size="icon"
                  variant="ghost"
                  onClick={() => onCancel(order.id)}
                  disabled={cancellingId === order.id}
                  data-testid={`button-cancel-order-${order.id}`}
                  title="Cancel order"
                >
                  {cancellingId === order.id ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <Trash2 className="w-3.5 h-3.5" />
                  )}
                </Button>
              </div>
            )}
          </div>
        </div>

        {/* Metrics row */}
        <div className="mt-2 grid grid-cols-4 gap-3 text-xs">
          <div>
            <div className="text-muted-foreground mb-0.5">Trigger</div>
            <div className="font-mono font-medium">{triggerCents}¢</div>
          </div>
          <div>
            <div className="text-muted-foreground mb-0.5">Size</div>
            <div className="font-mono font-medium">
              ${order.order_size_usdc.toFixed(2)}
            </div>
          </div>
          <div>
            <div className="text-muted-foreground mb-0.5">Snapshot</div>
            <div className="font-mono font-medium">
              {snapshotCents ? `${snapshotCents}¢` : "—"}
            </div>
          </div>
          <div>
            <div className="text-muted-foreground mb-0.5">Expires</div>
            <div className="inline-flex items-center gap-1 font-medium">
              <Clock3 className="w-3 h-3 text-muted-foreground" />
              {formatExpires(order.expires_at)}
            </div>
          </div>
        </div>

        {/* Fill details row — only for filled orders */}
        {order.status === "filled" &&
          (order.taking_amount != null ||
            order.making_amount != null ||
            order.pnl != null) && (
            <div className="mt-2 pt-2 border-t border-border flex items-center gap-4 flex-wrap text-xs">
              {order.taking_amount != null && order.making_amount != null && (
                <div>
                  <span className="text-muted-foreground mr-1">Bought</span>
                  <span className="font-mono font-medium">
                    {order.taking_amount.toFixed(2)}{" "}
                    <span
                      className={
                        isUp
                          ? "text-emerald-600 dark:text-emerald-400"
                          : "text-rose-500 dark:text-rose-400"
                      }
                    >
                      {fillOutcomeLabel}
                    </span>{" "}
                    @{avgFillPriceCents != null ? `${avgFillPriceCents}¢` : "—"}{" "}
                    total: ${order.making_amount.toFixed(2)}
                  </span>
                </div>
              )}
              {order.pnl != null && (
                <div>
                  <span className="text-muted-foreground mr-1">P&amp;L</span>
                  <span
                    className={`font-mono font-semibold ${
                      order.pnl >= 0
                        ? "text-emerald-600 dark:text-emerald-400"
                        : "text-rose-500 dark:text-rose-400"
                    }`}
                  >
                    {order.pnl >= 0 ? "+" : ""}${order.pnl.toFixed(2)}
                  </span>
                </div>
              )}
            </div>
          )}

        {/* Strategy row */}
        {order.strat_name || order.strat_id ? (
          <div className="mt-2 pt-2 border-t border-border flex items-center gap-4 text-xs flex-wrap">
            <span className="inline-flex items-center gap-1.5 text-muted-foreground">
              <Tag className="w-3 h-3" />
              <span className="font-medium text-foreground">
                {order.strat_name || "—"}
              </span>
            </span>
            <span className="inline-flex items-center gap-1.5 text-muted-foreground font-mono">
              <Hash className="w-3 h-3" />
              {order.strat_id}
            </span>
          </div>
        ) : (
          <div className="mt-2 pt-2 border-t border-border">
            <span className="text-xs text-muted-foreground italic">
              No strategy
            </span>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default function FutureOrdersTable() {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [cancellingId, setCancellingId] = useState<string | null>(null);
  const [editingOrder, setEditingOrder] = useState<FutureOrder | null>(null);
  const [editTriggerPrice, setEditTriggerPrice] = useState("");
  const [editOrderSize, setEditOrderSize] = useState("");
  const [isSavingEdit, setIsSavingEdit] = useState(false);

  // Filters
  const [marketFilter, setMarketFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [stratFilter, setStratFilter] = useState<string>("all");
  const [hideWithStrat, setHideWithStrat] = useState(false);
  const [page, setPage] = useState(1);

  const {
    data: orders = [],
    isLoading,
    isFetching,
    error,
    refetch,
  } = useQuery<FutureOrder[]>({
    queryKey: ["futureOrders"],
    queryFn: () => apiClient.getFutureOrders(),
    refetchInterval: 10000,
  });

  const handleCancel = async (orderId: string) => {
    if (!confirm("Are you sure you want to cancel this future order?")) return;
    setCancellingId(orderId);
    try {
      await apiClient.cancelFutureOrder(orderId);
      toast({
        title: "Order cancelled",
        description: "Future order cancelled successfully.",
      });
      queryClient.invalidateQueries({ queryKey: ["futureOrders"] });
    } catch (err: any) {
      toast({
        title: "Error",
        description: err.message || "Failed to cancel order",
        variant: "destructive",
      });
    } finally {
      setCancellingId(null);
    }
  };

  const handleEditClick = (order: FutureOrder) => {
    setEditingOrder(order);
    setEditTriggerPrice((order.trigger_price * 100).toFixed(1));
    setEditOrderSize(order.order_size_usdc.toString());
  };

  const handleSaveEdit = async () => {
    if (!editingOrder) return;
    const triggerPriceNum = parseFloat(editTriggerPrice);
    const orderSizeNum = parseFloat(editOrderSize);
    if (
      isNaN(triggerPriceNum) ||
      triggerPriceNum <= 0 ||
      triggerPriceNum > 100
    ) {
      toast({
        title: "Invalid trigger price",
        description: "Must be between 0 and 100 cents.",
        variant: "destructive",
      });
      return;
    }
    if (isNaN(orderSizeNum) || orderSizeNum <= 0) {
      toast({
        title: "Invalid size",
        description: "Order size must be greater than 0.",
        variant: "destructive",
      });
      return;
    }
    setIsSavingEdit(true);
    try {
      await apiClient.updateFutureOrder(editingOrder.id, {
        trigger_price: triggerPriceNum / 100,
        order_size_usdc: orderSizeNum,
      });
      toast({
        title: "Order updated",
        description: "Future order updated successfully.",
      });
      setEditingOrder(null);
      queryClient.invalidateQueries({ queryKey: ["futureOrders"] });
    } catch (err: any) {
      toast({
        title: "Error",
        description: err.message || "Failed to update order",
        variant: "destructive",
      });
    } finally {
      setIsSavingEdit(false);
    }
  };

  // Unique strategy names from loaded data
  const allStrats = Array.from(
    new Set(orders.map((o) => o.strat_name).filter(Boolean)),
  ) as string[];

  // Filtered list
  const filtered = orders.filter((o) => {
    if (marketFilter.trim()) {
      const q = marketFilter.trim().toLowerCase();
      const title = (o.market_title ?? "").toLowerCase();
      const slug = (o.market_slug ?? "").toLowerCase();
      if (!title.includes(q) && !slug.includes(q)) return false;
    }
    if (statusFilter !== "all" && o.status !== statusFilter) return false;
    if (hideWithStrat && (o.strat_id || o.strat_name)) return false;
    if (stratFilter !== "all" && o.strat_name !== stratFilter) return false;
    return true;
  });

  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const paginated = filtered.slice(
    (safePage - 1) * PAGE_SIZE,
    safePage * PAGE_SIZE,
  );

  const pendingCount = filtered.filter((o) =>
    ["pending", "loaded", "started"].includes(o.status),
  ).length;
  const filledCount = filtered.filter((o) => o.status === "filled").length;

  function handleMarketFilter(val: string) {
    setMarketFilter(val);
    setPage(1);
  }
  function handleStatusFilter(val: string) {
    setStatusFilter(val);
    setPage(1);
  }
  function handleStratFilter(val: string) {
    setStratFilter(val);
    setPage(1);
  }
  function handleHideToggle(val: boolean) {
    setHideWithStrat(val);
    setPage(1);
  }

  if (isLoading) {
    return (
      <div className="space-y-4">
        <div className="h-6 w-40 bg-muted rounded animate-pulse" />
        <div className="space-y-2">
          {[1, 2, 3].map((i) => (
            <Skeleton key={i} className="h-24 w-full" />
          ))}
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <p className="text-destructive text-sm py-8 text-center">
        {describeError(error, "your future orders")}
      </p>
    );
  }

  return (
    <>
      <div className="space-y-4">
        {/* Header */}
        <div className="flex items-center justify-between gap-2 flex-wrap">
          <div>
            <h2 className="text-xl font-semibold">Future Orders</h2>
            <div className="flex items-center gap-3 mt-1">
              <span className="inline-flex items-center gap-1 text-xs text-emerald-600 dark:text-emerald-400">
                <CheckCircle2 className="w-3 h-3" />
                {filledCount} filled
              </span>
              <span className="inline-flex items-center gap-1 text-xs text-amber-500 dark:text-amber-400">
                <CircleDot className="w-3 h-3" />
                {pendingCount} active
              </span>
              <span
                className="text-xs text-muted-foreground"
                data-testid="text-order-count"
              >
                {filtered.length} total
              </span>
            </div>
          </div>
        </div>

        {/* Filters bar */}
        <div
          className="flex items-center gap-4 flex-wrap rounded-md border border-border bg-muted/30 px-4 py-3"
          data-testid="div-filters-bar"
        >
          {/* Market text filter */}
          <div className="flex items-center gap-2">
            <Label className="text-xs text-muted-foreground whitespace-nowrap">
              Market
            </Label>
            <Input
              type="text"
              placeholder="Filter by market title or slug..."
              value={marketFilter}
              onChange={(e) => handleMarketFilter(e.target.value)}
              className="h-8 text-xs w-48"
              data-testid="input-future-orders-market-filter"
            />
          </div>

          <div className="h-4 w-px bg-border" />

          {/* Status filter */}
          <div className="flex items-center gap-2">
            <Label className="text-xs text-muted-foreground whitespace-nowrap">
              Status
            </Label>
            <Select value={statusFilter} onValueChange={handleStatusFilter}>
              <SelectTrigger
                className="h-8 text-xs w-36"
                data-testid="select-status-filter"
              >
                <SelectValue placeholder="All statuses" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">All statuses</SelectItem>
                <SelectItem value="pending">Pending</SelectItem>
                <SelectItem value="loaded">Loaded</SelectItem>
                <SelectItem value="started">Started</SelectItem>
                <SelectItem value="filled">Filled</SelectItem>
                <SelectItem value="cancelled">Cancelled</SelectItem>
                <SelectItem value="expired">Expired</SelectItem>
              </SelectContent>
            </Select>
          </div>

          <div className="h-4 w-px bg-border" />

          {/* Strategy name picker */}
          <div className="flex items-center gap-2">
            <Label className="text-xs text-muted-foreground whitespace-nowrap">
              Strategy
            </Label>
            <Select value={stratFilter} onValueChange={handleStratFilter}>
              <SelectTrigger
                className="h-8 text-xs w-44"
                data-testid="select-strategy-filter"
              >
                <SelectValue placeholder="All strategies" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">All strategies</SelectItem>
                {allStrats.map((s) => (
                  <SelectItem key={s} value={s}>
                    {s}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="h-4 w-px bg-border" />

          {/* Exclude orders with a strategy */}
          <div className="flex items-center gap-2">
            <Switch
              id="hide-with-strat"
              checked={hideWithStrat}
              onCheckedChange={handleHideToggle}
              className="scale-90"
              data-testid="switch-exclude-with-strategy"
            />
            <Label
              htmlFor="hide-with-strat"
              className="text-xs text-muted-foreground cursor-pointer whitespace-nowrap"
            >
              Exclude orders with a strategy
            </Label>
          </div>

          <div className="ml-auto">
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => void refetch()}
              disabled={isFetching}
              data-testid="button-refresh-future-orders"
            >
              {isFetching ? (
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
              ) : (
                <RefreshCw className="w-3.5 h-3.5" />
              )}
              Refresh
            </Button>
          </div>
        </div>

        {/* Cards */}
        {orders.length === 0 ? (
          <p className="text-muted-foreground text-center py-12 text-sm">
            No future orders found. Create one on a market page.
          </p>
        ) : paginated.length === 0 ? (
          <p className="text-muted-foreground text-center py-12 text-sm">
            No orders match the current filters.
          </p>
        ) : (
          <div className="space-y-2">
            {paginated.map((order) => (
              <OrderCard
                key={order.id}
                order={order}
                onEdit={handleEditClick}
                onCancel={handleCancel}
                cancellingId={cancellingId}
              />
            ))}
          </div>
        )}

        {/* Pagination */}
        {totalPages > 1 && (
          <div className="flex items-center justify-between pt-1">
            <span className="text-xs text-muted-foreground">
              Page {safePage} of {totalPages} · {filtered.length} orders
            </span>
            <div className="flex items-center gap-1">
              <Button
                size="sm"
                variant="outline"
                disabled={safePage === 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                data-testid="button-prev-page"
              >
                <ChevronLeft className="w-3.5 h-3.5 mr-1" /> Prev
              </Button>
              {(() => {
                const delta = 1;
                const pages: (number | "...")[] = [];
                const rangeStart = Math.max(2, safePage - delta);
                const rangeEnd = Math.min(totalPages - 1, safePage + delta);
                pages.push(1);
                if (rangeStart > 2) pages.push("...");
                for (let i = rangeStart; i <= rangeEnd; i++) pages.push(i);
                if (rangeEnd < totalPages - 1) pages.push("...");
                if (totalPages > 1) pages.push(totalPages);
                return pages.map((n, idx) =>
                  n === "..." ? (
                    <span
                      key={`ellipsis-${idx}`}
                      className="text-muted-foreground text-xs px-1 select-none"
                    >
                      …
                    </span>
                  ) : (
                    <Button
                      key={n}
                      size="sm"
                      variant={n === safePage ? "default" : "outline"}
                      onClick={() => setPage(n as number)}
                      className="w-8 px-0"
                      data-testid={`button-page-${n}`}
                    >
                      {n}
                    </Button>
                  ),
                );
              })()}
              <Button
                size="sm"
                variant="outline"
                disabled={safePage === totalPages}
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                data-testid="button-next-page"
              >
                Next <ChevronRight className="w-3.5 h-3.5 ml-1" />
              </Button>
            </div>
          </div>
        )}
      </div>

      {/* Edit Dialog */}
      <Dialog
        open={!!editingOrder}
        onOpenChange={(open) => !open && !isSavingEdit && setEditingOrder(null)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Edit Future Order</DialogTitle>
          </DialogHeader>
          {editingOrder && (
            <div className="space-y-4">
              <div className="text-xs text-muted-foreground">
                <div className="font-medium">
                  {editingOrder.market_title || editingOrder.market_slug}
                </div>
                <div>Outcome: {editingOrder.outcome}</div>
              </div>
              <div className="space-y-2">
                <label
                  className="text-xs font-medium"
                  htmlFor="edit-trigger-price"
                >
                  Trigger Price (cents)
                </label>
                <Input
                  id="edit-trigger-price"
                  type="number"
                  min="0"
                  max="100"
                  step="0.1"
                  value={editTriggerPrice}
                  onChange={(e) => setEditTriggerPrice(e.target.value)}
                  disabled={isSavingEdit}
                  data-testid="input-edit-trigger-price"
                />
              </div>
              <div className="space-y-2">
                <label
                  className="text-xs font-medium"
                  htmlFor="edit-order-size"
                >
                  Size (USDC)
                </label>
                <Input
                  id="edit-order-size"
                  type="number"
                  min="0"
                  step="0.01"
                  value={editOrderSize}
                  onChange={(e) => setEditOrderSize(e.target.value)}
                  disabled={isSavingEdit}
                  data-testid="input-edit-order-size"
                />
              </div>
            </div>
          )}
          <DialogFooter className="mt-4">
            <Button
              variant="outline"
              onClick={() => !isSavingEdit && setEditingOrder(null)}
              disabled={isSavingEdit}
              data-testid="button-cancel-edit"
            >
              Cancel
            </Button>
            <Button
              onClick={handleSaveEdit}
              disabled={isSavingEdit || !editingOrder}
              data-testid="button-save-edit"
            >
              {isSavingEdit ? "Saving..." : "Save changes"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
