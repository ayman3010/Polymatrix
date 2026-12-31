import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { LiveValue } from "@/components/LiveValue";
import { useInfiniteQuery, useQuery, useQueryClient } from "@tanstack/react-query";
import apiClient, { type BotEdgeTest, type BotLivePnl, type BotRangeStats } from "@/lib/apiClient";
import { useToast } from "@/hooks/use-toast";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  Play,
  Pause,
  Square,
  Hash,
  CalendarDays,
  TrendingUp,
  Timer,
  Zap,
  Loader2,
  Trophy,
  X,
  CircleDot,
  ExternalLink,
  Maximize2,
  LineChart,
  Archive,
  ArchiveRestore,
  Pencil,
  Check,
  Link2,
  Unlink,
} from "lucide-react";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import StrategyParameterFields from "@/components/StrategyParameterFields";
import { MarketReplayChart, type ReplayResponse } from "@/components/MarketReplayChart";
import { BotPnlChart, type Range as PnlRange } from "@/components/BotPnlChart";
import { useBotsLivePnl } from "@/hooks/useBots";
import { describeLabBot, type LabBotDescription } from "@shared/labRules";
import {
  isParameterVisible,
  parameterErrors,
  parameterPayload,
  parameterValues,
  type StrategyParameter,
} from "@/lib/backtestingApi";

/** The name a bot shows: its own name, else its template's title, else the template name. */
export function botDisplayName(bot: { bot_name?: string | null; strategy_title: string | null; strat_name: string }): string {
  return bot.bot_name || bot.strategy_title || bot.strat_name;
}

export interface BotData {
  strat_instance_id: string;
  /** When the bot was pinned; null = not pinned. */
  pinned_at?: string | null;
  /** When the bot was archived; null = not archived. Archived bots are hidden in the bot list. */
  archived_at?: string | null;
  /** Leaderboard totals per range key ("1H" ... "All"). */
  ranges?: Record<string, BotRangeStats>;
  strat_name: string;
  /** The bot's own name; null shows the template title. */
  bot_name?: string | null;
  strategy_title: string | null;
  is_active: number;
  filled_trades: number;
  low_bound: number;
  high_bound: number;
  trigger_price: number | null;
  order_size_usdc: number | null;
  monitor_interval: number | null;
  cutoff_interval: number;
  price_increase: number;
  trigger_decrease: number;
  strat_pnl: number | null;
  /** The loss (USD, positive) at which the bot stops; null = no stop loss. */
  stop_loss?: number | null;
  won_markets: number;
  lost_markets: number;
  unresolved_markets: number;
  roi_pct?: number | null;
  acceleration_horizon_seconds: number | null;
  min_acceleration_cents_per_s2: number | null;
  parameter_strategy_id?: string;
  parameters?: Record<string, number | null>;
  /** The fields of `parameters`: labels, ranges and option labels. */
  parameter_schema?: StrategyParameter[];
  live_trading?: boolean;
  create_dt?: string | null;
  /** When the current run started. Null while the bot is paused. */
  activated_at?: string | null;
  /** The linked twin (the paper bot of a live bot, or the live bot of a paper bot); null = none.
   * Start, pause, a stop-loss stop and settings changes apply to both bots. */
  twin_id?: string | null;
  edge_test?: BotEdgeTest | null;
}

const INTERVAL_MINUTES: Record<string, number> = {
  "5min": 5,
  "15min": 15,
  "1hour": 60,
  "4hour": 240,
  "5m": 5,
  "15m": 15,
  "1h": 60,
  "4h": 240,
};

const INTERVAL_SLUG: Record<number, string> = {
  5: "5m",
  15: "15m",
  60: "1h",
  240: "4h",
};

function strategySegment(stratName: string): string | null {
  if (stratName.includes("_crypto_updown_v2_")) return "_crypto_updown_v2_";
  if (stratName.includes("_crypto_updown_")) return "_crypto_updown_";
  if (stratName.includes("_crypto_model_")) return "_crypto_model_";
  return null;
}

/** Current Polymarket window for a catalogue name such as `btcusdt_crypto_updown_5m`. */
export function liveMarketSlug(stratName: string, now = new Date()): string | null {
  const segment = strategySegment(stratName);
  if (!segment) return null;
  const name = stratName.toLowerCase();
  const idx = name.indexOf(segment);
  if (idx === -1) return null;

  const parts = name.split("_").filter(Boolean);
  const minutes = parts.map((part) => INTERVAL_MINUTES[part]).find((value) => value != null);
  if (minutes == null) return null;

  const prefix = name.slice(0, idx).replace(/^_+|_+$/g, "").split("_").pop() ?? "";
  const suffix = name.slice(idx + segment.length).replace(/^_+|_+$/g, "").split("_")[0] ?? "";
  const rawCoin = prefix && INTERVAL_MINUTES[prefix] == null ? prefix : suffix;
  if (!rawCoin || INTERVAL_MINUTES[rawCoin] != null) return null;
  const coin = rawCoin.endsWith("usdt") ? rawCoin.slice(0, -4) : rawCoin;
  if (!coin) return null;

  const windowMs = minutes * 60 * 1000;
  const startSec = Math.floor(now.getTime() / windowMs) * (windowMs / 1000);
  return `${coin}-updown-${INTERVAL_SLUG[minutes]}-${startSec}`;
}

export interface BotMarketOrder {
  id: string;
  market_slug: string | null;
  outcome: string | null;
  status: string;
  pnl: number | null;
  making_amount: number | null;
  taking_amount: number | null;
  triggered_price: number | null;
  order_size_usdc: number | null;
  expires_at: string | null;
  triggered_at?: string | null;
}

const WINDOW_SECONDS: Record<string, number> = {
  "5m": 5 * 60,
  "15m": 15 * 60,
  "1h": 60 * 60,
  "4h": 4 * 60 * 60,
};

type MarketFilter = "traded" | "won" | "lost" | "open" | "all";
type MarketResult = "won" | "lost" | "open" | "missed";

const MARKET_FILTERS: MarketFilter[] = ["traded", "won", "lost", "open", "all"];

export function marketWindowLabel(slug: string | null, expiresAt: string | null): string {
  const match = slug?.match(/-(5m|15m|1h|4h)-(\d+)$/);
  if (match) {
    const seconds = WINDOW_SECONDS[match[1]];
    const start = Number(match[2]);
    if (seconds && Number.isFinite(start)) {
      const startDate = new Date(start * 1000);
      const endDate = new Date((start + seconds) * 1000);
      const startText = formatClock(startDate);
      const endText = formatClock(endDate);
      const startMeridiem = startText.split(" ").slice(1).join(" ");
      const endMeridiem = endText.split(" ").slice(1).join(" ");
      const day = formatShortDate(startDate);
      if (startMeridiem && startMeridiem === endMeridiem) {
        return `${day} ${startText.replace(` ${startMeridiem}`, "")}–${endText}`;
      }
      return `${day} ${startText}–${endText}`;
    }
  }
  if (expiresAt) {
    const end = new Date(expiresAt);
    if (!Number.isNaN(end.getTime())) return `${formatShortDate(end)} ${formatClock(end)}`;
  }
  return slug || "Market";
}

// create_dt is a naive UTC timestamp from Postgres; parse it as UTC.
function parseCreateDt(value: string | null | undefined): Date | null {
  if (!value) return null;
  const hasZone = /[zZ]|[+-]\d{2}:?\d{2}$/.test(value);
  const date = new Date(hasZone ? value : `${value}Z`);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatCreatedShort(value: string | null | undefined): string | null {
  const date = parseCreateDt(value);
  if (!date) return null;
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleDateString([], {
    month: "short",
    day: "numeric",
    ...(sameYear ? {} : { year: "numeric" }),
  });
}

export function runningForMs(value: string | null | undefined, now = Date.now()): number | null {
  const date = parseCreateDt(value);
  if (!date) return null;
  return Math.max(0, now - date.getTime());
}

export function formatRunningFor(value: string | null | undefined, now = Date.now()): string | null {
  const ms = runningForMs(value, now);
  if (ms == null) return null;
  const minutes = Math.floor(ms / 60_000);
  if (minutes < 1) return "<1m";
  const hours = Math.floor(minutes / 60);
  const days = Math.floor(hours / 24);
  if (days >= 1) {
    const remHours = hours % 24;
    return remHours ? `${days}d ${remHours}h` : `${days}d`;
  }
  if (hours >= 1) {
    const remMin = minutes % 60;
    return remMin ? `${hours}h ${remMin}m` : `${hours}h`;
  }
  return `${minutes}m`;
}

export function formatCreatedFull(value: string | null | undefined): string | null {
  const date = parseCreateDt(value);
  if (!date) return null;
  return date.toLocaleString([], {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

// "Oct 17"; the year is added only when it is not the current year.
function formatShortDate(date: Date) {
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleDateString([], { month: "short", day: "numeric", ...(sameYear ? {} : { year: "2-digit" }) });
}

function formatClock(date: Date) {
  return date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

export function polymarketEventUrl(slug: string) {
  return `https://polymarket.com/event/${slug}`;
}

function marketResult(order: BotMarketOrder): MarketResult {
  if (order.status !== "filled") return "missed";
  if (order.pnl == null) return "open";
  if (order.pnl > 0) return "won";
  if (order.pnl < 0) return "lost";
  return "open";
}

function fillCents(order: BotMarketOrder): number | null {
  if (order.status !== "filled") return null;
  if (order.triggered_price != null && Number.isFinite(order.triggered_price)
    && order.triggered_price > 0 && order.triggered_price <= 1) {
    return Math.round(order.triggered_price * 100);
  }
  if (order.making_amount != null && order.taking_amount) {
    const price = order.making_amount / order.taking_amount;
    if (price > 0 && price <= 1) return Math.round(price * 100);
  }
  return null;
}

function outcomeLabel(outcome: string | null) {
  if (!outcome) return "—";
  const text = outcome.trim();
  return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase();
}

export function formatPnl(value: number | null) {
  if (value == null) return "—";
  const sign = value >= 0 ? "+" : "-";
  return `${sign}$${Math.abs(value).toFixed(2)}`;
}

// The parts of a bot's open P&L, for the tooltip of its value.
export function openPnlTitle(live: BotLivePnl) {
  const parts = [
    `Settled ${formatPnl(live.realized)} · Open ${formatPnl(live.unrealized)} = ${formatPnl(live.total)}`,
    `${live.open_fills} open fill${live.open_fills === 1 ? "" : "s"}: ${live.on_book} at the book, ${live.resolved ?? 0} resolved, ${live.pending} after the window (Chainlink), ${live.unmarked} at cost`,
    `Exit fee ${formatPnl(-live.exit_fee)} · At mid ${formatPnl(live.unrealized_mid)}`,
  ];
  return parts.join("\n");
}

export function formatRoi(value: number | null | undefined) {
  if (value == null) return "—";
  return `${value >= 0 ? "+" : "-"}${Math.abs(value).toFixed(1)}%`;
}

export function deriveBotView(bot: BotData) {
  const isActive = bot.is_active === 1;
  const pnlPos = bot.strat_pnl != null && bot.strat_pnl >= 0;
  const resolvedTotal = bot.won_markets + bot.lost_markets;
  const winRate = resolvedTotal > 0 ? Math.round((bot.won_markets / resolvedTotal) * 100) : null;
  const isUpDownV2 =
    bot.parameter_strategy_id === "updown-v2" || bot.strat_name.includes("_crypto_updown_v2_");
  const isUpDown =
    isUpDownV2
    || bot.parameter_strategy_id === "updown"
    || bot.strat_name.includes("_crypto_updown_");
  const isPaper = bot.live_trading === false;
  const canonical = bot.parameters;
  const budgetUsdc =
    typeof canonical?.budget_usdc === "number" ? canonical.budget_usdc : bot.order_size_usdc;
  const monitoringSeconds =
    typeof canonical?.monitoring_seconds === "number"
      ? canonical.monitoring_seconds
      : bot.monitor_interval;
  const lowCents =
    typeof canonical?.low_cents === "number" ? canonical.low_cents : bot.low_bound * 100;
  const highCents =
    typeof canonical?.high_cents === "number" ? canonical.high_cents : bot.high_bound * 100;
  const triggerCents =
    typeof canonical?.trigger_cents === "number"
      ? canonical.trigger_cents
      : bot.trigger_price == null
        ? null
        : bot.trigger_price * 100;
  const accelerationHorizon =
    typeof canonical?.acceleration_horizon_seconds === "number"
      ? canonical.acceleration_horizon_seconds
      : bot.acceleration_horizon_seconds;
  const minAcceleration =
    canonical && "min_acceleration_cents_per_s2" in canonical
      ? canonical.min_acceleration_cents_per_s2
      : bot.min_acceleration_cents_per_s2;

  const rangeLabel = isUpDown
    ? `${lowCents}–${highCents}¢`
    : `${bot.low_bound.toFixed(2)}–${bot.high_bound.toFixed(2)}`;
  const triggerLabel = isUpDown
    ? triggerCents == null
      ? null
      : `${triggerCents}¢`
    : bot.trigger_price == null
      ? null
      : `$${bot.trigger_price.toFixed(2)}`;

  return {
    isActive,
    pnlPos,
    winRate,
    isUpDownV2,
    isUpDown,
    isPaper,
    budgetUsdc,
    monitoringSeconds,
    accelerationHorizon,
    minAcceleration,
    rangeLabel,
    triggerLabel,
  };
}

/** The twin badge: opens the linked twin, or links a bot of the other mode with the same template. */
function TwinControl({ bot, onOpenBot }: { bot: BotData; onOpenBot?: (id: string) => void }) {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const bots = queryClient.getQueryData<BotData[]>(["bots"]) ?? [];
  const twin = bot.twin_id ? bots.find((b) => b.strat_instance_id === bot.twin_id) ?? null : null;
  const candidates = bots.filter((b) =>
    b.strat_instance_id !== bot.strat_instance_id
    && !b.twin_id
    && b.strat_name === bot.strat_name
    && !!b.live_trading !== !!bot.live_trading,
  );
  if (!bot.twin_id && candidates.length === 0) return null;

  const setTwin = async (twinId: string | null) => {
    setBusy(true);
    try {
      await apiClient.setBotTwin(bot.strat_instance_id, twinId);
      const ids = [bot.strat_instance_id, twinId ?? bot.twin_id];
      queryClient.setQueryData<BotData[]>(["bots"], (old) =>
        old?.map((b) =>
          b.strat_instance_id === bot.strat_instance_id ? { ...b, twin_id: twinId }
          : ids.includes(b.strat_instance_id) ? { ...b, twin_id: twinId ? bot.strat_instance_id : null } : b),
      );
      queryClient.invalidateQueries({ queryKey: ["bots"] });
      setOpen(false);
      toast({ title: twinId ? "Twins linked" : "Twins unlinked" });
    } catch (err: any) {
      toast({ title: "Error", description: err.message || "Failed to change the twin", variant: "destructive" });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <button
          type="button"
          className={`text-[9px] px-1.5 py-px rounded-full font-medium inline-flex items-center gap-1 ${
            bot.twin_id ? "bg-violet-500/10 text-violet-500" : "border border-dashed border-border text-muted-foreground"
          }`}
          data-testid={`button-bot-twin-${bot.strat_instance_id}`}
        >
          <Link2 className="w-2.5 h-2.5" />
          {bot.twin_id ? "Twin" : "Link twin"}
        </button>
      </DialogTrigger>
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <DialogTitle>{bot.twin_id ? "Twin" : "Link twin"}</DialogTitle>
          <DialogDescription className="sr-only">
            Linked twins start, pause, stop and change settings together.
          </DialogDescription>
        </DialogHeader>
        {bot.twin_id ? (
          <div className="space-y-3">
            <button
              type="button"
              onClick={() => {
                setOpen(false);
                onOpenBot?.(bot.twin_id!);
              }}
              disabled={!onOpenBot}
              className="w-full text-left rounded-lg border border-border/70 px-3 py-2 hover:bg-muted/60"
              data-testid={`button-open-twin-${bot.strat_instance_id}`}
            >
              <div className="text-sm font-medium truncate">{twin ? botDisplayName(twin) : bot.twin_id}</div>
              <div className="text-[10px] font-mono text-muted-foreground flex items-center gap-1.5">
                <span>{twin ? (twin.live_trading ? "Live" : "Paper") : ""}</span>
                <span>{twin ? (twin.is_active === 1 ? "Active" : "Paused") : ""}</span>
                <span className="truncate">{bot.twin_id}</span>
              </div>
            </button>
            <Button
              variant="outline"
              size="sm"
              className="w-full gap-1.5"
              disabled={busy}
              onClick={() => setTwin(null)}
              data-testid={`button-unlink-twin-${bot.strat_instance_id}`}
            >
              {busy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Unlink className="w-3.5 h-3.5" />}
              Unlink
            </Button>
          </div>
        ) : (
          <div className="space-y-1.5">
            {candidates.map((c) => (
              <button
                key={c.strat_instance_id}
                type="button"
                disabled={busy}
                onClick={() => setTwin(c.strat_instance_id)}
                className="w-full text-left rounded-lg border border-border/70 px-3 py-2 hover:bg-muted/60 disabled:opacity-50"
                data-testid={`button-link-twin-${c.strat_instance_id}`}
              >
                <div className="text-sm font-medium truncate">{botDisplayName(c)}</div>
                <div className="text-[10px] font-mono text-muted-foreground flex items-center gap-1.5">
                  <span>{c.live_trading ? "Live" : "Paper"}</span>
                  <span>{c.is_active === 1 ? "Active" : "Paused"}</span>
                  <span className="truncate">{c.strat_instance_id}</span>
                </div>
              </button>
            ))}
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

export function BotDetailPanel({
  bot,
  onDeleted,
  onOpenBot,
  enabled = true,
}: {
  bot: BotData;
  onDeleted?: () => void;
  onOpenBot?: (id: string) => void;
  enabled?: boolean;
}) {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [loading, setLoading] = useState<string | null>(null);
  const view = deriveBotView(bot);
  const marketSlug = liveMarketSlug(bot.strat_name);
  const lab = describeLabBot(bot.strat_name, bot.order_size_usdc, bot.parameters);

  // The P&L chart's range also sets the outcome and stat tiles; "All" keeps the bot's totals.
  const [range, setRange] = useState<PnlRange>("All");
  useEffect(() => setRange("All"), [bot.strat_instance_id]);
  const inRange = range === "All" ? null : bot.ranges?.[range] ?? null;
  const won = inRange ? inRange.wins : bot.won_markets;
  const lost = inRange ? inRange.losses : bot.lost_markets;
  // Live: settled P&L plus the open fills at the market. The range tiles keep the settled values.
  const { live, stale: liveStale } = useBotsLivePnl(enabled);
  const liveBot = live?.[bot.strat_instance_id] ?? null;
  const shownPnl = inRange ? inRange.pnl : liveBot ? liveBot.total : bot.strat_pnl;
  const shownRoi = inRange ? inRange.roi_pct : bot.roi_pct;
  const shownFills = inRange ? inRange.trades : bot.filled_trades;
  const shownWinRate = won + lost > 0 ? Math.round((won / (won + lost)) * 100) : null;

  // When the bot list shows a new settlement, refresh the chart and the fills at once,
  // so every panel agrees without a click.
  const settlementKey = `${bot.strat_pnl}|${bot.won_markets}|${bot.lost_markets}|${bot.unresolved_markets}|${bot.filled_trades}`;
  const lastSettlementKey = useRef(settlementKey);
  useEffect(() => {
    if (lastSettlementKey.current === settlementKey) return;
    lastSettlementKey.current = settlementKey;
    queryClient.invalidateQueries({ queryKey: ["bot-pnl", bot.strat_instance_id] });
    queryClient.invalidateQueries({ queryKey: ["bot-markets", bot.strat_instance_id] });
  }, [settlementKey, bot.strat_instance_id, queryClient]);

  // Start and pause change the linked twin too, so both rows change here at once.
  const pairIds = [bot.strat_instance_id, ...(bot.twin_id ? [bot.twin_id] : [])];
  const setBotFields = (fields: Partial<BotData>) =>
    queryClient.setQueryData<BotData[]>(["bots"], (old) =>
      old?.map((b) => (pairIds.includes(b.strat_instance_id) ? { ...b, ...fields } : b)),
    );

  const handleActivate = async () => {
    setLoading("activate");
    try {
      await apiClient.activateBot(bot.strat_instance_id);
      // Show the new state at once: the bot list request takes some seconds to come back.
      setBotFields({ is_active: 1, activated_at: new Date().toISOString() });
      toast({ title: bot.twin_id ? "Bot and twin activated" : "Bot activated" });
      queryClient.invalidateQueries({ queryKey: ["bots"] });
      queryClient.invalidateQueries({ queryKey: ["bot-markets", bot.strat_instance_id] });
      queryClient.invalidateQueries({ queryKey: ["bot-pnl", bot.strat_instance_id] });
    } catch (err: any) {
      toast({ title: "Error", description: err.message || "Failed to activate bot", variant: "destructive" });
    } finally {
      setLoading(null);
    }
  };

  const handleDeactivate = async () => {
    setLoading("deactivate");
    try {
      await apiClient.deactivateBot(bot.strat_instance_id);
      setBotFields({ is_active: 0, activated_at: null });
      toast({ title: bot.twin_id ? "Bot and twin paused" : "Bot paused" });
      queryClient.invalidateQueries({ queryKey: ["bots"] });
      queryClient.invalidateQueries({ queryKey: ["bot-markets", bot.strat_instance_id] });
      queryClient.invalidateQueries({ queryKey: ["bot-pnl", bot.strat_instance_id] });
    } catch (err: any) {
      toast({ title: "Error", description: err.message || "Failed to pause bot", variant: "destructive" });
    } finally {
      setLoading(null);
    }
  };

  const archived = !!bot.archived_at;
  const handleArchive = async () => {
    setLoading("archive");
    try {
      const res = await apiClient.archiveBot(bot.strat_instance_id, !archived);
      queryClient.setQueryData<BotData[]>(["bots"], (old) =>
        old?.map((b) => (b.strat_instance_id === bot.strat_instance_id ? { ...b, archived_at: res.archived_at } : b)),
      );
      toast({ title: archived ? "Bot restored" : "Bot archived" });
    } catch (err: any) {
      toast({ title: "Error", description: err.message || "Failed to archive bot", variant: "destructive" });
    } finally {
      setLoading(null);
    }
  };

  const handleDelete = async () => {
    if (!confirm("Are you sure you want to stop and delete this bot?")) return;
    setLoading("delete");
    try {
      await apiClient.deleteBot(bot.strat_instance_id);
      queryClient.setQueryData<BotData[]>(["bots"], (old) =>
        old?.filter((b) => b.strat_instance_id !== bot.strat_instance_id),
      );
      toast({ title: "Bot deleted" });
      queryClient.invalidateQueries({ queryKey: ["bots"] });
      onDeleted?.();
    } catch (err: any) {
      toast({ title: "Error", description: err.message || "Failed to delete bot", variant: "destructive" });
    } finally {
      setLoading(null);
    }
  };

  return (
    <div className="flex h-full min-w-0 flex-col" data-testid={`card-bot-${bot.strat_instance_id}`}>
      <div className="flex shrink-0 flex-col gap-2 border-b border-border/60 px-3 py-2.5 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between sm:px-4">
        <div className="min-w-0">
          <div className="mb-0.5 flex min-w-0 flex-wrap items-center gap-1.5">
            <BotNameEditor bot={bot} />
            <span
              className={`text-[9px] px-1.5 py-px rounded-full font-medium ${
                view.isPaper
                  ? "bg-sky-500/10 text-sky-500"
                  : "bg-emerald-500/10 text-emerald-500"
              }`}
              data-testid={`text-bot-mode-${bot.strat_instance_id}`}
            >
              {view.isPaper ? "Paper" : "Live"}
            </span>
            <span
              className={`text-[9px] px-1.5 py-px rounded-full font-medium ${
                view.isActive
                  ? "bg-emerald-500/10 text-emerald-500"
                  : "bg-amber-500/10 text-amber-600"
              }`}
            >
              {view.isActive ? "Active" : "Paused"}
            </span>
            <TwinControl bot={bot} onOpenBot={onOpenBot} />
          </div>
          <div className="min-w-0 text-[10px] font-mono text-muted-foreground">
            <div className="flex min-w-0 items-center gap-1">
              <Hash className="h-2.5 w-2.5 shrink-0" />
              <span className="truncate">{bot.strat_name}</span>
            </div>
            {formatCreatedFull(bot.create_dt) && (
              <div className="mt-0.5 flex min-w-0 items-center gap-1">
                <CalendarDays className="h-2.5 w-2.5 shrink-0" />
                <span className="truncate" data-testid={`text-bot-created-${bot.strat_instance_id}`}>
                  Created {formatCreatedFull(bot.create_dt)}
                </span>
              </div>
            )}
          </div>
          <div
            className="text-[9px] font-mono text-muted-foreground/70 mt-0.5 truncate"
            data-testid={`text-bot-instance-id-${bot.strat_instance_id}`}
          >
            {bot.strat_instance_id}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {marketSlug && (
            <a
              href={`https://polymarket.com/event/${marketSlug}`}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(event) => {
                const slug = liveMarketSlug(bot.strat_name, new Date());
                if (slug) event.currentTarget.href = `https://polymarket.com/event/${slug}`;
              }}
              className="h-7 px-2.5 rounded-lg text-[11px] font-medium inline-flex items-center gap-1.5 border border-border/70 hover:bg-muted/60"
              data-testid={`button-live-market-${bot.strat_instance_id}`}
            >
              <ExternalLink className="w-3 h-3" />
              Live market
            </a>
          )}
          {view.isActive ? (
            <button
              onClick={handleDeactivate}
              disabled={loading !== null}
              className="h-7 px-2.5 rounded-lg text-[11px] font-medium inline-flex items-center gap-1.5 bg-amber-500/15 text-amber-600 hover:bg-amber-500/25 disabled:opacity-40"
              data-testid={`button-deactivate-bot-${bot.strat_instance_id}`}
            >
              {loading === "deactivate" ? (
                <Loader2 className="w-3 h-3 animate-spin" />
              ) : (
                <Pause className="w-3 h-3" />
              )}
              Pause
            </button>
          ) : (
            <button
              onClick={handleActivate}
              disabled={loading !== null}
              className="h-7 px-2.5 rounded-lg text-[11px] font-medium inline-flex items-center gap-1.5 bg-emerald-500/15 text-emerald-600 hover:bg-emerald-500/25 disabled:opacity-40"
              data-testid={`button-activate-bot-${bot.strat_instance_id}`}
            >
              {loading === "activate" ? (
                <Loader2 className="w-3 h-3 animate-spin" />
              ) : (
                <Play className="w-3 h-3" />
              )}
              Activate
            </button>
          )}
          <button
            onClick={handleArchive}
            disabled={loading !== null}
            title={archived ? "Show this bot in the main list again" : "Hide this bot in the Archived group"}
            className="h-7 px-2.5 rounded-lg text-[11px] font-medium inline-flex items-center gap-1.5 border border-border/70 hover:bg-muted/60 disabled:opacity-40"
            data-testid={`button-archive-bot-${bot.strat_instance_id}`}
          >
            {loading === "archive" ? (
              <Loader2 className="w-3 h-3 animate-spin" />
            ) : archived ? (
              <ArchiveRestore className="w-3 h-3" />
            ) : (
              <Archive className="w-3 h-3" />
            )}
            {archived ? "Restore" : "Archive"}
          </button>
          <button
            onClick={handleDelete}
            disabled={loading !== null}
            className="h-7 px-2.5 rounded-lg text-[11px] font-medium inline-flex items-center gap-1.5 bg-rose-500/15 text-rose-500 hover:bg-rose-500/25 disabled:opacity-40"
            data-testid={`button-delete-bot-${bot.strat_instance_id}`}
          >
            {loading === "delete" ? (
              <Loader2 className="w-3 h-3 animate-spin" />
            ) : (
              <Square className="w-3 h-3" />
            )}
            Delete
          </button>
        </div>
      </div>

      <div className="min-w-0 flex-1 space-y-4 overflow-x-hidden overflow-y-auto p-3 sm:p-4">
        {/* Outcomes stay first, above the P&L chart and its trading, fees and rebates split. */}
        <div data-testid={`text-bot-outcomes-${bot.strat_instance_id}`}>
          <h3 className="text-[10px] uppercase tracking-wider text-muted-foreground font-mono mb-2">
            Outcomes
          </h3>
          <div className="grid min-w-0 grid-cols-3 divide-x divide-border/60 rounded-lg border border-border/60">
            <OutcomeRow
              icon={<Trophy className="w-3 h-3 text-emerald-500" />}
              label="Won"
              value={won}
              testId={`text-bot-won-${bot.strat_instance_id}`}
            />
            <OutcomeRow
              icon={<X className="w-3 h-3 text-rose-500" />}
              label="Lost"
              value={lost}
              testId={`text-bot-lost-${bot.strat_instance_id}`}
            />
            <OutcomeRow
              icon={<CircleDot className="w-3 h-3 text-muted-foreground" />}
              label="Unresolved"
              value={bot.unresolved_markets}
            />
          </div>
        </div>

        <BotPnlChart key={bot.strat_instance_id} bot={bot} enabled={enabled} range={range} onRangeChange={setRange} live={liveBot} liveStale={liveStale} />
        <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-2">
          <Stat
            label="P&L"
            value={<LiveValue value={shownPnl} format={formatPnl} />}
            tone={shownPnl == null ? undefined : shownPnl >= 0 ? "good" : "bad"}
          />
          <Stat
            label="Open P&L"
            value={liveBot ? (
              <span title={openPnlTitle(liveBot)} className={liveStale ? "opacity-50" : undefined}>
                <LiveValue value={liveBot.unrealized} format={formatPnl} />
              </span>
            ) : "—"}
            tone={!liveBot || liveStale || liveBot.open_fills === 0 ? undefined : liveBot.unrealized >= 0 ? "good" : "bad"}
            testId={`text-bot-open-pnl-${bot.strat_instance_id}`}
          />
          <Stat
            label="ROI"
            value={<LiveValue value={shownRoi} format={formatRoi} decimals={1} />}
            tone={shownRoi == null ? undefined : shownRoi >= 0 ? "good" : "bad"}
            testId={`text-bot-roi-${bot.strat_instance_id}`}
          />
          <Stat
            label="Fills"
            value={String(shownFills)}
            icon={<TrendingUp className="w-3 h-3" />}
          />
          <Stat
            label="Win rate"
            value={shownWinRate == null ? "—" : `${shownWinRate}%`}
            testId={`text-bot-winrate-${bot.strat_instance_id}`}
          />
          <Stat
            label="Unresolved"
            value={String(bot.unresolved_markets)}
            icon={<CircleDot className="w-3 h-3" />}
            testId={`text-bot-unresolved-${bot.strat_instance_id}`}
          />
          <Stat
            label="Stop loss"
            value={bot.stop_loss != null && Number(bot.stop_loss) > 0 ? `-$${Number(bot.stop_loss).toFixed(0)}` : "None"}
            tone={bot.stop_loss != null && Number(bot.stop_loss) > 0 ? undefined : "bad"}
            testId={`text-bot-stop-loss-${bot.strat_instance_id}`}
          />
        </div>
        <EdgeTestStats test={bot.edge_test} botId={bot.strat_instance_id} />

        {bot.parameter_schema?.length ? (
          <BotSettings bot={bot} />
        ) : !lab && <div>
          <h3 className="text-[10px] uppercase tracking-wider text-muted-foreground font-mono mb-2">
            Parameters
          </h3>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
            <Param
              label="USDC budget"
              value={view.budgetUsdc == null ? "—" : `$${view.budgetUsdc.toFixed(2)}`}
            />
            <Param
              label="Monitoring"
              value={view.monitoringSeconds == null ? "—" : `${view.monitoringSeconds}s`}
              icon={<Timer className="w-3 h-3" />}
            />
            <Param label="Initial range" value={view.rangeLabel} />
            <Param
              label="Trigger"
              value={view.triggerLabel ?? "—"}
              icon={
                view.triggerLabel ? <Zap className="w-3 h-3 text-amber-500" /> : undefined
              }
            />
            {view.isUpDownV2 && (
              <Param
                label="Acceleration"
                value={
                  view.minAcceleration == null
                    ? "Disabled"
                    : `${view.minAcceleration} ¢/s² over ${view.accelerationHorizon}s`
                }
                testId={`text-bot-acceleration-${bot.strat_instance_id}`}
              />
            )}
            <Param label="Cutoff interval" value={`${bot.cutoff_interval}s`} />
          </div>
        </div>}

        <BotMarkets botId={bot.strat_instance_id} enabled={enabled} refreshWhileSettling={view.isActive || bot.unresolved_markets > 0} />
        {/* The rule description stays at the bottom, after the P&L, chart and fills. */}
        {lab && <LabRuleSection lab={lab} botId={bot.strat_instance_id} />}
      </div>
    </div>
  );
}

const BOT_MARKETS_PAGE = 200;     // server/_api/bots_api.py get_bot_markets

function BotMarkets({ botId, enabled, refreshWhileSettling }: { botId: string; enabled: boolean; refreshWhileSettling: boolean }) {
  const [filter, setFilter] = useState<MarketFilter>("traded");
  // Pages of 200 orders, newest first; "Load older" reads the next page.
  const { data, isLoading, isError, fetchNextPage, hasNextPage, isFetchingNextPage } = useInfiniteQuery({
    queryKey: ["bot-markets", botId],
    queryFn: ({ pageParam }) => apiClient.getBotMarkets(botId, pageParam) as Promise<BotMarketOrder[]>,
    initialPageParam: 0,
    getNextPageParam: (last, pages) =>
      last.length === BOT_MARKETS_PAGE ? pages.reduce((n, page) => n + page.length, 0) : undefined,
    enabled,
    refetchInterval: enabled && refreshWhileSettling ? 30_000 : false,
  });
  // A new window between two pages shifts the offset by its rows: keep each order once.
  const orders = useMemo(() => {
    const seen = new Set<string | number>();
    return (data?.pages ?? []).flat().filter((order: BotMarketOrder) => !seen.has(order.id) && !!seen.add(order.id));
  }, [data]);
  const visible = orders.filter((order) => {
    const result = marketResult(order);
    if (filter === "all") return true;
    if (filter === "traded") return result !== "missed";
    return result === filter;
  });

  return (
    <div data-testid={`section-bot-markets-${botId}`}>
      <div className="flex items-center justify-between gap-2 mb-2 flex-wrap">
        <div className="flex items-center gap-1.5">
          <h3 className="text-[10px] uppercase tracking-wider text-muted-foreground font-mono">
            Traded markets
          </h3>
          <MarketTradesDialog orders={visible} botId={botId} />
        </div>
        <div className="flex gap-1 flex-wrap">
          {MARKET_FILTERS.map((item) => (
            <button
              key={item}
              type="button"
              onClick={() => setFilter(item)}
              className={`h-6 px-2 rounded-full text-[10px] font-medium capitalize ${
                filter === item
                  ? "bg-foreground text-background"
                  : "bg-muted text-muted-foreground hover:text-foreground"
              }`}
              data-testid={`button-bot-markets-${item}-${botId}`}
            >
              {item}
            </button>
          ))}
        </div>
      </div>
      <div className="rounded-lg border border-border/60 max-h-64 overflow-y-auto">
        {isLoading ? (
          <p className="px-3 py-4 text-xs text-muted-foreground text-center">Loading markets…</p>
        ) : isError && orders.length === 0 ? (
          <p className="px-3 py-4 text-xs text-muted-foreground text-center">Could not load markets.</p>
        ) : visible.length === 0 ? (
          <p className="px-3 py-4 text-xs text-muted-foreground text-center">No markets in this filter.</p>
        ) : (
          <ul>
            {visible.map((order) => (
              <MarketRow key={order.id} order={order} botId={botId} />
            ))}
          </ul>
        )}
        {hasNextPage && (
          <button
            type="button"
            onClick={() => fetchNextPage()}
            disabled={isFetchingNextPage}
            className="w-full px-3 py-2 text-[11px] font-medium text-muted-foreground hover:text-foreground border-t border-border/50"
            data-testid={`button-bot-markets-older-${botId}`}
          >
            {isFetchingNextPage ? "Loading…" : "Load older"}
          </button>
        )}
      </div>
    </div>
  );
}

function resultText(result: MarketResult) {
  if (result === "won") return "Won";
  if (result === "lost") return "Lost";
  if (result === "open") return "Open";
  return "No fill";
}

function resultTone(result: MarketResult) {
  if (result === "won") return "text-emerald-500";
  if (result === "lost") return "text-rose-500";
  if (result === "open") return "text-amber-500";
  return "text-muted-foreground";
}

function MarketRow({ order, botId }: { order: BotMarketOrder; botId: string }) {
  const result = marketResult(order);
  const tradeTime = order.status === "filled" ? parseCreateDt(order.triggered_at) : null;
  const cents = fillCents(order);
  const size = order.status === "filled" ? order.making_amount : order.order_size_usdc;
  const label = marketWindowLabel(order.market_slug, order.expires_at);
  const href = order.market_slug ? polymarketEventUrl(order.market_slug) : null;
  const outcome = outcomeLabel(order.outcome);
  const canReplay = order.status === "filled" && !!order.market_slug;

  return (
    <li className="px-2.5 py-1.5 border-b border-border/50 last:border-0" data-testid={`row-bot-market-${order.id}`}>
      <div className="flex min-w-max items-center justify-between gap-4 whitespace-nowrap">
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-1.5">
            {href ? (
              <a
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                className="font-mono text-xs hover:underline underline-offset-2"
                data-testid={`link-bot-market-${order.id}`}
              >
                {label}
              </a>
            ) : (
              <span className="font-mono text-xs">{label}</span>
            )}
            {canReplay && (
              <BotMarketReplayDialog
                botId={botId}
                slug={order.market_slug!}
                label={label}
                triggerId={order.id}
              />
            )}
            <span
              className={`text-[9px] px-1 py-px rounded font-medium ${
                outcome === "Up"
                  ? "bg-emerald-500/10 text-emerald-500"
                  : outcome === "Down"
                    ? "bg-rose-500/10 text-rose-500"
                    : "bg-muted text-muted-foreground"
              }`}
            >
              {outcome}
            </span>
          </div>
          <div className="text-[10px] text-muted-foreground font-mono">
            {cents == null ? "No fill" : `${cents}¢`}
            {size != null ? ` · $${Number(size).toFixed(2)}` : ""}
            {order.status === "filled" && order.taking_amount != null
              ? ` · ${Number(order.taking_amount).toLocaleString(undefined, { maximumFractionDigits: 4 })} shares` : ""}
          </div>
          {order.status === "filled" && (
            <div className="text-[10px] text-muted-foreground font-mono">
              {tradeTime ? <time dateTime={tradeTime.toISOString()} title={tradeTime.toISOString()}>
                {tradeTime.toLocaleTimeString("en-US", { timeZone: "America/Toronto", hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3, hour12: true, timeZoneName: "short" })}
              </time> : "Trade time unavailable"}
            </div>
          )}
        </div>
        <div className="flex shrink-0 items-center gap-2 text-right">
          <div
            className={`font-mono text-xs ${
              order.pnl == null ? "text-muted-foreground" : order.pnl >= 0 ? "text-emerald-500" : "text-rose-500"
            }`}
          >
            {formatPnl(order.pnl)}
          </div>
          <div className={`text-[9px] ${resultTone(result)}`}>{resultText(result)}</div>
        </div>
      </div>
    </li>
  );
}

function BotMarketReplayDialog({
  botId,
  slug,
  label,
  triggerId,
}: {
  botId: string;
  slug: string;
  label: string;
  triggerId: string;
}) {
  const [open, setOpen] = useState(false);
  const replayQuery = useQuery<ReplayResponse>({
    queryKey: ["bot-market-replay", botId, slug],
    queryFn: () => apiClient.getBotMarketReplay(botId, slug),
    enabled: open,
    staleTime: 60_000,
  });

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <button
          type="button"
          aria-label={`Replay ${label}`}
          title="Replay market"
          className="inline-flex h-5 w-5 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
          data-testid={`button-bot-market-replay-${triggerId}`}
        >
          <LineChart className="w-2.5 h-2.5" />
        </button>
      </DialogTrigger>
      <DialogContent className="max-w-6xl w-[min(96vw,72rem)] gap-0 p-0 overflow-hidden">
        <DialogHeader className="px-4 pt-4 pb-2 pr-12">
          <DialogTitle className="font-mono text-base">{label}</DialogTitle>
          <DialogDescription className="text-xs">
            {slug}
          </DialogDescription>
        </DialogHeader>
        <div className="border-t border-border/60 p-3 max-h-[80vh] overflow-y-auto">
          <MarketReplayChart
            identity={botId}
            slug={slug}
            replay={replayQuery.data}
            loadingReplay={replayQuery.isFetching}
            replayError={replayQuery.error}
            loadBook={(trade, outcome) =>
              apiClient.getBotMarketReplayBook(botId, slug, trade.t, outcome)
            }
          />
        </div>
      </DialogContent>
    </Dialog>
  );
}

function MarketTradesDialog({ orders, botId }: { orders: BotMarketOrder[]; botId: string }) {
  return (
    <Dialog>
      <DialogTrigger asChild>
        <button
          type="button"
          aria-label="Open traded markets"
          title="Open traded markets"
          className="inline-flex h-5 w-5 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
          data-testid={`button-bot-markets-expand-${botId}`}
        >
          <Maximize2 className="w-2.5 h-2.5" />
        </button>
      </DialogTrigger>
      <DialogContent className="max-w-4xl gap-0 p-0 overflow-hidden">
        <DialogHeader className="px-4 pt-4 pb-2 pr-12">
          <DialogTitle className="text-base">Traded markets</DialogTitle>
          <DialogDescription className="text-xs">
            {orders.length} trade{orders.length === 1 ? "" : "s"}
          </DialogDescription>
        </DialogHeader>
        <div className="max-h-[70vh] overflow-y-auto border-t border-border/60">
          {orders.length === 0 ? (
            <p className="px-4 py-6 text-xs text-muted-foreground text-center">No markets in this filter.</p>
          ) : (
            <table className="w-full text-xs">
              <thead className="sticky top-0 bg-background text-[9px] uppercase tracking-wider text-muted-foreground">
                <tr className="border-b border-border/60">
                  <th className="text-left font-medium px-4 py-1.5">Window</th>
                  <th className="text-left font-medium px-2 py-1.5">Side</th>
                  <th className="text-right font-medium px-2 py-1.5">Fill</th>
                  <th className="text-right font-medium px-2 py-1.5">Shares</th>
                  <th className="text-right font-medium px-2 py-1.5">USDC</th>
                  <th className="text-right font-medium px-2 py-1.5">P&L</th>
                  <th className="text-right font-medium px-4 py-1.5">Result</th>
                  <th className="text-right font-medium px-4 py-1.5">Replay</th>
                </tr>
              </thead>
              <tbody>
                {orders.map((order) => {
                  const result = marketResult(order);
                  const cents = fillCents(order);
                  const usdc = order.status === "filled" ? order.making_amount : order.order_size_usdc;
                  const label = marketWindowLabel(order.market_slug, order.expires_at);
                  const href = order.market_slug ? polymarketEventUrl(order.market_slug) : null;
                  const canReplay = order.status === "filled" && !!order.market_slug;
                  return (
                    <tr key={order.id} className="border-b border-border/40 last:border-0">
                      <td className="px-4 py-2 font-mono whitespace-nowrap">
                        {href ? (
                          <a
                            href={href}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="hover:underline underline-offset-2"
                          >
                            {label}
                          </a>
                        ) : (
                          label
                        )}
                      </td>
                      <td className="px-2 py-2">{outcomeLabel(order.outcome)}</td>
                      <td className="px-2 py-2 text-right font-mono">{cents == null ? "—" : `${cents}¢`}</td>
                      <td className="px-2 py-2 text-right font-mono">
                        {order.taking_amount == null ? "—" : Number(order.taking_amount).toFixed(2)}
                      </td>
                      <td className="px-2 py-2 text-right font-mono">
                        {usdc == null ? "—" : `$${Number(usdc).toFixed(2)}`}
                      </td>
                      <td
                        className={`px-2 py-2 text-right font-mono ${
                          order.pnl == null
                            ? "text-muted-foreground"
                            : order.pnl >= 0
                              ? "text-emerald-500"
                              : "text-rose-500"
                        }`}
                      >
                        {formatPnl(order.pnl)}
                      </td>
                      <td className={`px-4 py-2 text-right ${resultTone(result)}`}>{resultText(result)}</td>
                      <td className="px-4 py-2 text-right">
                        {canReplay ? (
                          <BotMarketReplayDialog
                            botId={botId}
                            slug={order.market_slug!}
                            label={label}
                            triggerId={`dialog-${order.id}`}
                          />
                        ) : (
                          <span className="text-muted-foreground">—</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

export function formatT(value: number | null | undefined) {
  if (value == null) return "—";
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)}`;
}

export function formatLogVol(value: number | null | undefined) {
  return value == null ? "—" : `${(value * 100).toFixed(1)}%`;
}

// t >= 2 is significant; between 0 and 2 is neutral.
function tTone(value: number | null | undefined): "good" | "bad" | undefined {
  if (value == null) return undefined;
  if (value >= 2) return "good";
  return value < 0 ? "bad" : undefined;
}

function EdgeTestStats({ test, botId }: { test?: BotEdgeTest | null; botId: string }) {
  const since = test ? formatCreatedFull(test.since) : null;
  const basis = test?.since_basis === "activated_at" ? "current run start" : "bot creation (no run start recorded)";
  return (
    <div className="grid grid-cols-2 md:grid-cols-5 gap-2" data-testid={`text-bot-edge-test-${botId}`}>
      <Stat label="t-stat (edge = 0)" value={formatT(test?.t)} tone={tTone(test?.t)} />
      <Stat
        label={`Corrected t (${test?.trials ?? 0} bots)`}
        value={formatT(test?.deflated_t)}
        tone={tTone(test?.deflated_t)}
      />
      <Stat
        label="Markets / needed"
        value={test ? `${test.n} / ${test.n_needed == null ? "—" : test.n_needed.toLocaleString()}` : "0 / —"}
      />
      <Stat
        label="Edge per $ / market"
        value={test?.mean == null ? "—" : `${test.mean >= 0 ? "+" : ""}${(test.mean * 100).toFixed(2)}%`}
        tone={test?.mean == null ? undefined : test.mean >= 0 ? "good" : "bad"}
      />
      <Stat label="Daily return vol" value={formatLogVol(test?.daily_vol)} />
      {since && (
        <div className="col-span-2 md:col-span-5 text-[10px] text-muted-foreground font-mono">
          Settled markets that end after {since} ({basis}). N needed: t = 2 at +{((test?.target_edge ?? 0.03) * 100).toFixed(0)}% edge per $.
        </div>
      )}
    </div>
  );
}

function Stat({
  label,
  value,
  tone,
  icon,
  testId,
}: {
  label: string;
  value: ReactNode;
  tone?: "good" | "bad";
  icon?: ReactNode;
  testId?: string;
}) {
  return (
    <div className="rounded-lg border border-border/60 bg-muted/30 px-2.5 py-2">
      <div className="text-[9px] uppercase tracking-wider text-muted-foreground mb-0.5">{label}</div>
      <div
        data-testid={testId}
        className={`text-sm font-mono font-semibold flex items-center gap-1 ${
          tone === "good"
            ? "text-emerald-500"
            : tone === "bad"
              ? "text-rose-500"
              : "text-foreground"
        }`}
      >
        {icon}
        {value}
      </div>
    </div>
  );
}

function LabRuleSection({ lab, botId }: { lab: LabBotDescription; botId: string }) {
  return (
    <div data-testid={`text-bot-lab-rule-${botId}`}>
      <h3 className="text-[10px] uppercase tracking-wider text-muted-foreground font-mono mb-2">
        What this bot does
      </h3>
      <div className="rounded-lg bg-muted/40 px-3 py-2.5 space-y-2 text-xs leading-relaxed">
        <div className="flex items-center gap-1.5 flex-wrap">
          <span className="font-semibold text-foreground">{lab.title}</span>
          <span className="text-[9px] px-1.5 py-px rounded-full font-medium bg-violet-500/10 text-violet-500">
            {lab.kind === "taker" ? "Taker" : "Maker"}
          </span>
          <span className="text-[10px] font-mono text-muted-foreground">
            {lab.coin} · {lab.window}
          </span>
        </div>
        <p className="text-foreground">{lab.does}</p>
        <LabLine label="When">{lab.when}</LabLine>
        <LabLine label="How it trades">{lab.common}</LabLine>
        <LabLine label="Why we test it">{lab.why}</LabLine>
      </div>
    </div>
  );
}

function LabLine({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <span className="text-[9px] uppercase tracking-wider text-muted-foreground mr-1.5">{label}</span>
      <span className="text-muted-foreground">{children}</span>
    </div>
  );
}

/** The bot's name with an inline rename. An empty name shows the template name again. */
function BotNameEditor({ bot }: { bot: BotData }) {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const save = async () => {
    if (draft == null) return;
    setSaving(true);
    try {
      await apiClient.updateBot(bot.strat_instance_id, { name: draft });
      await queryClient.invalidateQueries({ queryKey: ["bots"] });
      setDraft(null);
    } catch (err: any) {
      toast({ title: "Error", description: err.message || "Failed to rename bot", variant: "destructive" });
    } finally {
      setSaving(false);
    }
  };
  if (draft != null) {
    return (
      <form
        className="flex min-w-0 max-w-full items-center gap-1"
        onSubmit={(event) => {
          event.preventDefault();
          void save();
        }}
      >
        <Input
          autoFocus
          value={draft}
          maxLength={80}
          placeholder={bot.strategy_title || bot.strat_name}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Escape") setDraft(null);
          }}
          className="h-7 w-full min-w-0 max-w-56 text-sm sm:w-72"
          data-testid={`input-bot-name-${bot.strat_instance_id}`}
        />
        <Button type="submit" size="icon" variant="ghost" className="h-7 w-7" disabled={saving} aria-label="Save name">
          {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
        </Button>
        <Button type="button" size="icon" variant="ghost" className="h-7 w-7" onClick={() => setDraft(null)} aria-label="Cancel">
          <X className="w-3.5 h-3.5" />
        </Button>
      </form>
    );
  }
  return (
    <>
      <h2
        className="max-w-full truncate text-sm font-semibold sm:text-base"
        data-testid={`text-bot-name-${bot.strat_instance_id}`}
      >
        {botDisplayName(bot)}
      </h2>
      <button
        type="button"
        onClick={() => setDraft(bot.bot_name ?? "")}
        className="text-muted-foreground hover:text-foreground"
        aria-label="Rename bot"
        title="Rename"
        data-testid={`button-rename-bot-${bot.strat_instance_id}`}
      >
        <Pencil className="w-3 h-3" />
      </button>
    </>
  );
}

function settingText(field: StrategyParameter, value: number | null | undefined): string {
  if (value === undefined) value = field.default;          // a setting added after the bot was saved
  if (value == null) return field.nullable ? "Disabled" : "—";
  return field.options?.find((option) => option.value === value)?.label ?? String(value);
}

/** The bot's saved settings, with an editor. New settings apply to the rows the bot makes after the change. */
function BotSettings({ bot }: { bot: BotData }) {
  const { toast } = useToast();
  const queryClient = useQueryClient();
  const fields = bot.parameter_schema ?? [];
  const saved = bot.parameters ?? {};
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const errors = open ? parameterErrors(fields, values, bot.parameter_strategy_id) : [];
  const shown = fields.filter((field) =>
    isParameterVisible(field, Object.fromEntries(fields.filter((f) => saved[f.key] != null).map((f) => [f.key, String(saved[f.key])])), fields));

  const startEdit = () => {
    setValues(parameterValues(fields, Object.fromEntries(
      fields.map((field) => [field.key, saved[field.key] == null ? (field.nullable ? "" : undefined) : String(saved[field.key])]),
    )));
    setOpen(true);
  };
  const save = async () => {
    setSaving(true);
    try {
      await apiClient.updateBot(bot.strat_instance_id, { parameters: parameterPayload(fields, values) });
      await queryClient.invalidateQueries({ queryKey: ["bots"] });
      setOpen(false);
      toast({ title: bot.twin_id ? "Settings saved on both twins" : "Settings saved" });
    } catch (err: any) {
      toast({ title: "Error", description: err.message || "Failed to save settings", variant: "destructive" });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div data-testid={`section-bot-settings-${bot.strat_instance_id}`}>
      <div className="flex items-center gap-1.5 mb-2">
        <h3 className="text-[10px] uppercase tracking-wider text-muted-foreground font-mono">Settings</h3>
        <Dialog open={open} onOpenChange={(next) => (next ? startEdit() : setOpen(false))}>
          <DialogTrigger asChild>
            <button
              type="button"
              className="text-muted-foreground hover:text-foreground"
              aria-label="Edit settings"
              title="Edit"
              data-testid={`button-edit-settings-${bot.strat_instance_id}`}
            >
              <Pencil className="w-3 h-3" />
            </button>
          </DialogTrigger>
          <DialogContent className="max-w-lg">
            <DialogHeader>
              <DialogTitle>Settings · {botDisplayName(bot)}</DialogTitle>
              <DialogDescription className="sr-only">Edit the bot settings</DialogDescription>
            </DialogHeader>
            <StrategyParameterFields
              fields={fields}
              values={values}
              onChange={(key, value) => setValues((current) => ({ ...current, [key]: value }))}
              required
              className="grid-cols-1 sm:grid-cols-2 lg:grid-cols-2"
            />
            {errors.map((error) => (
              <p key={error} className="text-xs text-destructive">{error}</p>
            ))}
            <p className="text-xs text-muted-foreground">
              The bot makes its rows about 25 minutes ahead, so new settings start about 25 minutes after you save.
            </p>
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setOpen(false)}>Cancel</Button>
              <Button onClick={() => void save()} disabled={saving || errors.length > 0} data-testid={`button-save-settings-${bot.strat_instance_id}`}>
                {saving && <Loader2 className="w-3.5 h-3.5 mr-1 animate-spin" />}Save
              </Button>
            </div>
          </DialogContent>
        </Dialog>
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
        {shown.map((field) => (
          <Param
            key={field.key}
            label={field.label}
            value={settingText(field, saved[field.key])}
            testId={`text-bot-setting-${field.key}-${bot.strat_instance_id}`}
          />
        ))}
      </div>
    </div>
  );
}

function Param({
  label,
  value,
  icon,
  testId,
}: {
  label: string;
  value: string;
  icon?: ReactNode;
  testId?: string;
}) {
  return (
    <div className="rounded-lg bg-muted/40 px-2.5 py-2" data-testid={testId}>
      <div className="text-[9px] uppercase tracking-wider text-muted-foreground mb-0.5">{label}</div>
      <div className="text-xs font-mono text-foreground flex items-center gap-1">
        {icon}
        {value}
      </div>
    </div>
  );
}

function OutcomeRow({
  icon,
  label,
  value,
  testId,
}: {
  icon: ReactNode;
  label: string;
  value: number;
  testId?: string;
}) {
  return (
    <div className="flex min-w-0 flex-col items-center gap-0.5 px-1.5 py-2 text-center sm:flex-row sm:justify-between sm:px-2.5 sm:py-1.5 sm:text-left">
      <div className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground">
        {icon}
        <span className="truncate">{label}</span>
      </div>
      <div className="font-mono text-sm sm:text-xs" data-testid={testId}>
        {value}
      </div>
    </div>
  );
}

/** @deprecated Prefer BotDetailPanel in the Strategies master/detail layout. */
export default function BotCard({ bot }: { bot: BotData }) {
  return (
    <div className="rounded-xl border border-border bg-card overflow-hidden min-h-[420px]">
      <BotDetailPanel bot={bot} />
    </div>
  );
}
