import { useEffect, useState } from "react";
import { LiveValue } from "@/components/LiveValue";
import { createPortal } from "react-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Plus,
  RefreshCw,
  ArrowLeft,
  Bot,
  Pin,
  ChevronRight,
  Link2,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  BotData,
  BotDetailPanel,
  botDisplayName,
  deriveBotView,
  formatCreatedFull,
  formatCreatedShort,
  formatPnl,
  formatRoi,
  openPnlTitle,
} from "@/components/BotCard";
import CreateBotModal from "@/components/CreateBotModal";
import { AddModelModal } from "@/components/AddModelModal";
import apiClient from "@/lib/apiClient";
import { useBots, useBotsLivePnl } from "@/hooks/useBots";
import { haptic } from "@/lib/native";

interface StrategiesPanelProps {
  enabled: boolean;
  /** Open this bot (set from the Leaderboard tab). */
  focusBotId?: string | null;
  onFocusHandled?: () => void;
  /** Element in the page header that holds the action buttons. Without it, the buttons render above the list. */
  actionsTarget?: HTMLElement | null;
}

export default function StrategiesPanel({ enabled, focusBotId, onFocusHandled, actionsTarget }: StrategiesPanelProps) {
  const queryClient = useQueryClient();
  const [createBotModalOpen, setCreateBotModalOpen] = useState(false);
  const [addModelModalOpen, setAddModelModalOpen] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [mobileShowDetail, setMobileShowDetail] = useState(false);
  // The Archived group is closed by default; the choice is kept per browser.
  const [showArchived, setShowArchived] = useState(() => {
    try {
      return localStorage.getItem("bots.showArchived") === "1";
    } catch {
      return false;
    }
  });
  const toggleArchived = () => {
    const next = !showArchived;
    setShowArchived(next);
    try {
      localStorage.setItem("bots.showArchived", next ? "1" : "0");
    } catch {
      /* storage blocked: keep the choice for this page view only */
    }
  };

  const { data: botsData = [], isLoading: botsLoading } = useBots(enabled);
  // Same live P&L as the detail panel: settled P&L plus the open fills at the market.
  const { live, stale: liveStale } = useBotsLivePnl(enabled);

  useEffect(() => {
    if (!botsData.length) {
      setSelectedId(null);
      setMobileShowDetail(false);
      return;
    }
    if (!selectedId || !botsData.some((b) => b.strat_instance_id === selectedId)) {
      const visible = botsData.filter((b) => !b.archived_at);
      setSelectedId((visible.find((b) => b.is_active === 1) ?? visible[0] ?? botsData[0]).strat_instance_id);
    }
  }, [botsData, selectedId]);

  useEffect(() => {
    if (!focusBotId || !botsData.some((b) => b.strat_instance_id === focusBotId)) return;
    setSelectedId(focusBotId);
    setMobileShowDetail(true);
    onFocusHandled?.();
  }, [focusBotId, botsData, onFocusHandled]);

  const selected = botsData.find((b) => b.strat_instance_id === selectedId) ?? null;
  // Pinned bots first (in the order they were pinned), then the rest in API order (newest first).
  const pinnedFirst = (bots: BotData[]) => [
    ...bots
      .filter((b) => b.pinned_at)
      .sort((a, b) => Date.parse(a.pinned_at!) - Date.parse(b.pinned_at!)),
    ...bots.filter((b) => !b.pinned_at),
  ];
  const unarchived = botsData.filter((b) => !b.archived_at);
  const runningBots = pinnedFirst(unarchived.filter((b) => b.is_active === 1));
  const pausedBots = pinnedFirst(unarchived.filter((b) => b.is_active !== 1));
  // Most recently archived first.
  const archivedBots = botsData
    .filter((b) => b.archived_at)
    .sort((a, b) => Date.parse(b.archived_at!) - Date.parse(a.archived_at!));

  const togglePin = async (bot: BotData) => {
    haptic();
    const pinned = !bot.pinned_at;
    const setPinnedAt = (pinnedAt: string | null) =>
      queryClient.setQueryData<BotData[]>(["bots"], (old) =>
        old?.map((b) => (b.strat_instance_id === bot.strat_instance_id ? { ...b, pinned_at: pinnedAt } : b)),
      );
    const previous = bot.pinned_at ?? null;
    setPinnedAt(pinned ? new Date().toISOString() : null);
    try {
      const res = await apiClient.pinBot(bot.strat_instance_id, pinned);
      setPinnedAt(res.pinned_at);
    } catch {
      setPinnedAt(previous);
    }
  };
  const activeCount = runningBots.length;
  const pausedCount = pausedBots.length;

  const selectBot = (id: string) => {
    setSelectedId(id);
    setMobileShowDetail(true);
  };

  const renderBotRow = (bot: BotData) => {
    const view = deriveBotView(bot);
    const selectedRow = bot.strat_instance_id === selectedId;
    const pinned = !!bot.pinned_at;
    const created = formatCreatedShort(bot.create_dt);
    const liveBot = live?.[bot.strat_instance_id] ?? null;
    // A bot with no settled fill and no open fill keeps the dash.
    const shownPnl = liveBot && (bot.strat_pnl != null || liveBot.open_fills > 0) ? liveBot.total : bot.strat_pnl;
    return (
      <div
        key={bot.strat_instance_id}
        role="button"
        tabIndex={0}
        onClick={() => selectBot(bot.strat_instance_id)}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            selectBot(bot.strat_instance_id);
          }
        }}
        className={`group w-full text-left px-4 py-3 lg:px-3 lg:py-2 cursor-pointer transition-colors focus-visible:outline-none focus-visible:bg-muted/50 ${
          selectedRow ? "bg-muted/70" : "hover:bg-muted/40"
        }`}
        data-testid={`row-bot-${bot.strat_instance_id}`}
      >
        <div className="flex items-center gap-3 lg:gap-2">
          {/* Phones: a round bot avatar with the status dot, like a post author. */}
          <span className="lg:hidden relative h-10 w-10 shrink-0 rounded-full bg-muted flex items-center justify-center">
            <Bot className="h-5 w-5 text-muted-foreground" />
            <span
              className={`absolute bottom-0 right-0 h-3 w-3 rounded-full border-2 border-background ${
                view.isActive ? "bg-emerald-400" : "bg-amber-400"
              }`}
            />
          </span>
          <span
            className={`max-lg:hidden self-start mt-1.5 w-1.5 h-1.5 rounded-full shrink-0 ${
              view.isActive
                ? "bg-emerald-400 shadow-[0_0_8px_rgba(52,211,153,0.55)]"
                : "bg-amber-400"
            }`}
          />
          <div className="min-w-0 flex-1">
            <div className="flex items-start gap-1">
              <span
                className="min-w-0 line-clamp-2 break-words text-[15px] leading-snug lg:text-xs font-bold lg:font-medium"
                title={botDisplayName(bot)}
              >
                {botDisplayName(bot)}
              </span>
              <button
                type="button"
                onClick={(event) => {
                  event.stopPropagation();
                  togglePin(bot);
                }}
                aria-label={pinned ? "Unpin bot" : "Pin bot"}
                aria-pressed={pinned}
                title={pinned ? "Unpin" : "Pin to top"}
                className={`shrink-0 -my-1.5 h-8 w-8 lg:-my-0.5 lg:h-5 lg:w-5 rounded-full flex items-center justify-center ${
                  pinned
                    ? "text-primary"
                    : "text-muted-foreground/50 hover:text-foreground lg:opacity-0 lg:group-hover:opacity-100 lg:focus-visible:opacity-100"
                }`}
                data-testid={`button-pin-bot-${bot.strat_instance_id}`}
              >
                <Pin className={`h-4 w-4 lg:h-3 lg:w-3 ${pinned ? "fill-current" : ""}`} />
              </button>
            </div>
            <div className="mt-0.5 flex items-center gap-1.5 text-[13px] lg:text-[10px] font-mono text-muted-foreground">
              <span
                className={`font-sans text-[11px] lg:text-[9px] px-1 py-px rounded ${
                  view.isPaper
                    ? "bg-sky-500/10 text-sky-500"
                    : "bg-emerald-500/10 text-emerald-500"
                }`}
              >
                {view.isPaper ? "Paper" : "Live"}
              </span>
              {bot.twin_id && (
                <Link2
                  className="h-3.5 w-3.5 lg:h-3 lg:w-3 shrink-0 text-violet-500"
                  aria-label="Linked twin"
                  data-testid={`icon-bot-twin-${bot.strat_instance_id}`}
                />
              )}
              {view.winRate != null && (
                <span className="lg:hidden truncate">
                  {view.winRate}% · {bot.won_markets}W {bot.lost_markets}L
                </span>
              )}
              {created && (
                <span className="max-lg:hidden truncate" title={`Created ${formatCreatedFull(bot.create_dt)}`}>
                  {created}
                </span>
              )}
            </div>
          </div>
          {/* P&L on top, ROI under it, right-aligned. */}
          <div className="shrink-0 text-right font-mono leading-tight">
            <div
              className={`text-[15px] lg:text-xs font-semibold ${
                shownPnl == null ? "text-muted-foreground" : shownPnl >= 0 ? "text-emerald-500" : "text-rose-500"
              } ${liveBot && liveStale ? "opacity-50" : ""}`}
              title={liveBot ? openPnlTitle(liveBot) : undefined}
            >
              <LiveValue value={shownPnl} format={formatPnl} />
            </div>
            <div
              className={`mt-0.5 text-[13px] lg:text-[10px] ${
                bot.roi_pct == null
                  ? "text-muted-foreground"
                  : bot.roi_pct >= 0
                    ? "text-emerald-500/80"
                    : "text-rose-500/80"
              }`}
              title="ROI after fees on settled fills"
            >
              <LiveValue value={bot.roi_pct} format={formatRoi} decimals={1} />
            </div>
          </div>
        </div>
      </div>
    );
  };

  const actions = (
    <div className="flex items-center gap-2">
      <Button
        variant="ghost"
        size="icon"
        onClick={() => {
          queryClient.invalidateQueries({ queryKey: ["bots"] });
          queryClient.invalidateQueries({ queryKey: ["bot-markets"] });
          queryClient.invalidateQueries({ queryKey: ["bot-pnl"] });
        }}
        title="Refresh bots"
        data-testid="button-refresh-bots"
      >
        <RefreshCw className="w-4 h-4" />
      </Button>
      <Button
        variant="outline"
        onClick={() => setAddModelModalOpen(true)}
        className="gap-2 max-md:hidden"
        data-testid="button-add-model"
      >
        <Plus className="w-4 h-4" />
        Add Model
      </Button>
      <Button
        onClick={() => setCreateBotModalOpen(true)}
        className="gap-2 max-md:hidden"
        data-testid="button-create-bot"
      >
        <Plus className="w-4 h-4" />
        Create Bot
      </Button>
    </div>
  );

  return (
    <div className="space-y-3">
      {actionsTarget ? createPortal(actions, actionsTarget) : <div className="flex justify-end">{actions}</div>}

      {botsLoading ? (
        <div className="grid grid-cols-1 lg:grid-cols-[300px_minmax(0,1fr)] gap-3 min-h-[520px]">
          <Skeleton className="h-full min-h-[320px] rounded-xl" />
          <Skeleton className="h-full min-h-[320px] rounded-xl" />
        </div>
      ) : botsData.length === 0 ? (
        <div
          className="text-center py-16 text-muted-foreground text-sm rounded-2xl border border-dashed border-border"
          data-testid="text-no-bots"
        >
          No bots created yet. Click &quot;Create Bot&quot; to get started.
        </div>
      ) : (
        <div className="grid min-w-0 grid-cols-1 lg:grid-cols-[300px_minmax(0,1fr)] gap-3 lg:min-h-[560px]">
          <aside
            className={`feed max-lg:border-t rounded-xl border border-border/70 bg-card overflow-hidden flex flex-col lg:min-h-[320px] lg:[contain:size] ${
              mobileShowDetail ? "hidden lg:flex" : "flex"
            }`}
          >
            <div className="max-lg:hidden px-3 py-2 border-b border-border/60 flex items-center justify-between shrink-0">
              <span className="text-[10px] uppercase tracking-wider text-muted-foreground font-mono">
                Instances
              </span>
              <span className="text-[10px] font-mono text-muted-foreground">
                {activeCount} active · {pausedCount} paused
              </span>
            </div>
            <div className="flex-1 overflow-auto overscroll-contain panel-scroll">
              {[
                { key: "running", label: "Running", bots: runningBots },
                { key: "paused", label: "Paused", bots: pausedBots },
                { key: "archived", label: "Archived", bots: archivedBots },
              ]
                .filter((group) => group.bots.length > 0)
                .map((group) => {
                  const collapsible = group.key === "archived";
                  const open = !collapsible || showArchived;
                  const headerClass =
                    "sticky top-0 z-10 w-full px-4 lg:px-3 py-1.5 bg-muted/60 backdrop-blur flex items-center justify-between border-b border-border/50";
                  const label = (
                    <span className="flex items-center gap-1 text-[11px] lg:text-[10px] uppercase tracking-wider text-muted-foreground font-mono">
                      {collapsible && <ChevronRight className={`h-3 w-3 transition-transform ${open ? "rotate-90" : ""}`} />}
                      {group.label}
                    </span>
                  );
                  const count = (
                    <span className="text-[11px] lg:text-[10px] font-mono text-muted-foreground">{group.bots.length}</span>
                  );
                  return (
                    <div key={group.key} data-testid={`section-bots-${group.key}`}>
                      {collapsible ? (
                        <button
                          type="button"
                          onClick={toggleArchived}
                          aria-expanded={open}
                          className={`${headerClass} hover:bg-muted`}
                          data-testid="button-toggle-archived-bots"
                        >
                          {label}
                          {count}
                        </button>
                      ) : (
                        <div className={headerClass}>
                          {label}
                          {count}
                        </div>
                      )}
                      {open && <div className="divide-y divide-border/50">{group.bots.map(renderBotRow)}</div>}
                    </div>
                  );
                })}
            </div>
          </aside>

          <section
            className={`feed min-w-0 max-lg:border-t max-lg:border-b-0 rounded-xl border border-border/70 bg-card overflow-hidden lg:min-h-[420px] ${
              mobileShowDetail ? "flex" : "hidden lg:flex"
            } flex-col`}
          >
            {selected ? (
              <>
                <div className="lg:hidden px-3 pt-3">
                  <Button
                    variant="ghost"
                    size="sm"
                    className="gap-1 px-1 text-muted-foreground"
                    onClick={() => setMobileShowDetail(false)}
                    data-testid="button-strategies-mobile-back"
                  >
                    <ArrowLeft className="w-4 h-4" />
                    Instances
                  </Button>
                </div>
                <BotDetailPanel
                  bot={selected}
                  enabled={enabled}
                  onOpenBot={selectBot}
                  onDeleted={() => {
                    setMobileShowDetail(false);
                  }}
                />
              </>
            ) : (
              <div className="flex-1 flex items-center justify-center text-sm text-muted-foreground p-8">
                Select a bot.
              </div>
            )}
          </section>
        </div>
      )}

      {/* Phones: the main action is a round floating button, like the X compose button. */}
      <button
        onClick={() => setCreateBotModalOpen(true)}
        aria-label="Create bot"
        className="md:hidden fixed right-4 z-40 bottom-[calc(4.25rem+env(safe-area-inset-bottom))] h-14 w-14 rounded-full bg-primary text-primary-foreground shadow-lg flex items-center justify-center"
        data-testid="button-create-bot-fab"
      >
        <Plus className="h-6 w-6" strokeWidth={2.5} />
      </button>

      <CreateBotModal open={createBotModalOpen} onOpenChange={setCreateBotModalOpen} onCreated={(id) => setSelectedId(id)} />
      <AddModelModal open={addModelModalOpen} onOpenChange={setAddModelModalOpen} />
    </div>
  );
}
