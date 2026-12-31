import { useMemo, useRef, useState, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import apiClient, { type CreateBotRequest } from "@/lib/apiClient";
import type { BotData } from "@/components/BotCard";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useToast } from "@/hooks/use-toast";
import StrategyParameterFields from "@/components/StrategyParameterFields";
import {
  isParameterVisible,
  parameterErrors,
  parameterPayload,
  parameterValues,
  type StrategyParameter,
} from "@/lib/backtestingApi";
import {
  BrainCircuit,
  LineChart,
  Globe,
  UserCircle,
  Loader2,
  BotIcon,
  Trash2,
  ArrowLeft,
  X,
  Search,
  Zap,
  ChevronLeft,
} from "lucide-react";
import CoinIcon, { coinSymbolFromName } from "@/components/CoinIcon";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";

interface StrategyTemplate {
  strat_id: string;
  strat_name: string;
  user_id: string | null;
  title: string | null;
  description: string | null;
  default_low_bound: number;
  default_high_bound: number;
  default_monitor_interval: number | null;
  default_cutoff_interval: number;
  default_price_increase: number;
  default_trigger_decrease: number;
  default_trigger_price: number | null;
  default_order_size_usdc: number | null;
  default_stop_loss: number | null;
  parameter_strategy_id?: string;
  parameters?: StrategyParameter[];
  // One template per strategy: the coin and the window are chosen for the new bot.
  market_choices?: { coins: string[]; intervals: string[]; coin?: string; interval?: string };
}

type CatalogFilter = "all" | "mine" | "global" | "updown" | "ml";

function isUpDownV2(stratName: string): boolean {
  return stratName.includes("_crypto_updown_v2_");
}

function parameterStrategyId(strategy: StrategyTemplate | null): string | null {
  if (!strategy) return null;
  if (strategy.parameter_strategy_id) return strategy.parameter_strategy_id;
  if (isUpDownV2(strategy.strat_name)) return "updown-v2";
  return strategy.strat_name.includes("_crypto_updown_") ? "updown" : null;
}

function parameterDisplayValue(field: StrategyParameter): string {
  if (field.default === null) return "Disabled";
  return field.options?.find((option) => option.value === field.default)?.label ?? String(field.default);
}

function typeFromStrategy(strategy: StrategyTemplate): "ML Model" | "UpDown V2" | "UpDown" {
  if (parameterStrategyId(strategy) === "updown-v2") return "UpDown V2";
  return strategy.strat_name.includes("_crypto_model_") ? "ML Model" : "UpDown";
}

function intervalFromName(strat_name: string): string {
  const m = strat_name.match(/_(\d+[mh])$/);
  return m ? m[1] : "–";
}

function ParamCard({ label, value, icon }: { label: string; value: string; icon?: ReactNode }) {
  return (
    <div className="bg-muted/40 rounded-xl px-4 py-3 flex flex-col gap-1">
      <span className="text-[10px] font-medium text-muted-foreground uppercase tracking-wider leading-none">
        {label}
      </span>
      <span className="text-sm font-mono font-semibold text-foreground leading-tight truncate flex items-center gap-1.5">
        {icon}
        {value}
      </span>
    </div>
  );
}

function ChoiceRow({
  label,
  options,
  value,
  onChange,
  testId,
}: {
  label: string;
  options: { value: string; label: string }[];
  value: string;
  onChange: (v: string) => void;
  testId: string;
}) {
  return (
    <div className="space-y-1">
      <span className="block text-xs uppercase tracking-wider text-muted-foreground font-mono">{label}</span>
      <div className="inline-flex rounded-lg border border-border p-0.5 bg-muted/40" data-testid={testId}>
        {options.map((option) => (
          <button
            key={option.value}
            type="button"
            onClick={() => onChange(option.value)}
            disabled={options.length === 1}
            className={`h-8 px-3 rounded-md text-xs font-mono font-medium transition-colors ${
              value === option.value ? "bg-sky-500/15 text-sky-600" : "text-muted-foreground hover:text-foreground"
            }`}
            data-testid={`${testId}-${option.value}`}
          >
            {option.label}
          </button>
        ))}
      </div>
    </div>
  );
}

function EditCard({
  label,
  value,
  onChange,
  type = "number",
  step,
  placeholder,
  testId,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  type?: string;
  step?: string;
  placeholder?: string;
  testId?: string;
}) {
  return (
    <div className="bg-muted/40 rounded-xl px-4 py-3 flex flex-col gap-1.5">
      <span className="text-[10px] font-medium text-muted-foreground uppercase tracking-wider leading-none">
        {label}
      </span>
      <Input
        type={type}
        step={step}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        data-testid={testId}
        className="h-8 text-sm px-2.5 border-border/50 bg-background font-mono"
      />
    </div>
  );
}

export default function CreateBotModal({
  open,
  onOpenChange,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated?: (botId: string) => void;
}) {
  const { toast } = useToast();
  const queryClient = useQueryClient();

  const [selected, setSelected] = useState<StrategyTemplate | null>(null);
  const [editing, setEditing] = useState(false);
  const [creating, setCreating] = useState(false);
  const [deletingStrategyId, setDeletingStrategyId] = useState<string | null>(null);
  const [mobileShowDetail, setMobileShowDetail] = useState(false);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<CatalogFilter>("all");

  const [fLowBound, setFLowBound] = useState("");
  const [fHighBound, setFHighBound] = useState("");
  const [fTriggerPrice, setFTriggerPrice] = useState("");
  const [fOrderSize, setFOrderSize] = useState("");
  const [fMonitorInterval, setFMonitorInterval] = useState("");
  const [fCutoffInterval, setFCutoffInterval] = useState("");
  const [fPriceIncrease, setFPriceIncrease] = useState("");
  const [fTriggerDecrease, setFTriggerDecrease] = useState("");
  const [fStopLoss, setFStopLoss] = useState("");
  const [strategyParameterValues, setStrategyParameterValues] = useState<Record<string, string>>({});
  const [liveTrading, setLiveTrading] = useState(false);
  const [withTwin, setWithTwin] = useState(true);
  const [botName, setBotName] = useState("");
  const [stopLoss, setStopLoss] = useState("50");
  const [marketCoin, setMarketCoin] = useState("");
  const [marketInterval, setMarketInterval] = useState("");

  const { data: strategies = [], isLoading } = useQuery<StrategyTemplate[]>({
    queryKey: ["strategies"],
    queryFn: () => apiClient.getStrategies(),
    enabled: open,
  });

  const myStrategies = strategies.filter((s) => s.user_id !== null);
  const globalStrategies = strategies.filter((s) => s.user_id === null);

  const catalog = useMemo(() => {
    const q = query.trim().toLowerCase();
    return strategies.filter((s) => {
      const type = typeFromStrategy(s);
      if (filter === "mine" && s.user_id === null) return false;
      if (filter === "global" && s.user_id !== null) return false;
      if (filter === "ml" && type !== "ML Model") return false;
      if (filter === "updown" && !type.startsWith("UpDown")) return false;
      if (!q) return true;
      const title = (s.title || s.strat_name).toLowerCase();
      const coin = (s.market_choices?.coins.join(" ") ?? coinSymbolFromName(s.strat_name)).toLowerCase();
      return (
        title.includes(q)
        || s.strat_name.toLowerCase().includes(q)
        || coin.includes(q)
        || type.toLowerCase().includes(q)
      );
    });
  }, [strategies, filter, query]);

  const handleSelect = (s: StrategyTemplate) => {
    setSelected(s);
    setMarketCoin(s.market_choices?.coin ?? s.market_choices?.coins[0] ?? "");
    setMarketInterval(s.market_choices?.interval ?? s.market_choices?.intervals[0] ?? "");
    setStrategyParameterValues({});
    setEditing(false);
    setMobileShowDetail(true);
  };

  const handleEditAndCreate = () => {
    if (!selected) return;
    if (parameterStrategyId(selected)) {
      setStrategyParameterValues(parameterValues(selected.parameters ?? []));
      setEditing(true);
      return;
    }
    setFLowBound(selected.default_low_bound.toString());
    setFHighBound(selected.default_high_bound.toString());
    setFTriggerPrice(selected.default_trigger_price?.toString() ?? "");
    setFOrderSize(selected.default_order_size_usdc?.toString() ?? "");
    setFMonitorInterval(selected.default_monitor_interval?.toString() ?? "");
    setFCutoffInterval(selected.default_cutoff_interval.toString());
    setFPriceIncrease(selected.default_price_increase.toString());
    setFTriggerDecrease(selected.default_trigger_decrease.toString());
    setFStopLoss(selected.default_stop_loss?.toString() ?? "");
    setEditing(true);
  };

  const selectedParameterStrategyId = parameterStrategyId(selected);
  const selectedParameterFields = selectedParameterStrategyId ? selected?.parameters ?? [] : [];
  const strategyParameterErrors = selectedParameterStrategyId
    ? parameterErrors(selectedParameterFields, strategyParameterValues, selectedParameterStrategyId)
    : [];

  const market = selected?.market_choices ? { coin: marketCoin, interval: marketInterval } : {};

  const handleCreate = async (useCustom = false) => {
    if (!selected) return;
    if (useCustom && selectedParameterStrategyId && strategyParameterErrors.length) return;
    setCreating(true);
    try {
      const payload: CreateBotRequest = selectedParameterStrategyId
        ? {
            strat_name: selected.strat_name,
            ...market,
            parameters: parameterPayload(
              selectedParameterFields,
              useCustom ? strategyParameterValues : parameterValues(selectedParameterFields),
            ),
            live_trading: liveTrading,
            stop_loss: parseFloat(stopLoss) > 0 ? parseFloat(stopLoss) : null,
            ...(botName.trim() ? { name: botName.trim() } : {}),
          }
        : useCustom
        ? {
            strat_name: selected.strat_name,
            ...market,
            ...(fLowBound ? { low_bound: parseFloat(fLowBound) } : {}),
            ...(fHighBound ? { high_bound: parseFloat(fHighBound) } : {}),
            ...(fCutoffInterval ? { cutoff_interval: parseInt(fCutoffInterval, 10) } : {}),
            ...(fPriceIncrease ? { price_increase: parseFloat(fPriceIncrease) } : {}),
            ...(fTriggerDecrease ? { trigger_decrease: parseFloat(fTriggerDecrease) } : {}),
            ...(fTriggerPrice ? { trigger_price: parseFloat(fTriggerPrice) } : {}),
            ...(fOrderSize ? { order_size_usdc: parseFloat(fOrderSize) } : {}),
            ...(fMonitorInterval ? { monitor_interval: parseInt(fMonitorInterval, 10) } : {}),
            ...(fStopLoss ? { stop_loss: parseFloat(fStopLoss) } : { stop_loss: null }),
            live_trading: liveTrading,
            ...(botName.trim() ? { name: botName.trim() } : {}),
          }
        : {
            strat_name: selected.strat_name,
            ...market,
            live_trading: liveTrading,
            ...(botName.trim() ? { name: botName.trim() } : {}),
          };
      const created = await apiClient.createBot(payload);
      // A live bot can get a paper twin: the same settings in paper mode, to compare live fills with paper.
      const twin = liveTrading && withTwin
        ? await apiClient.createBot({
            ...payload,
            live_trading: false,
            name: `${botName.trim() || selected.title || selected.strat_name} (paper twin)`,
            twin_of: created.strat_instance_id,
          })
        : null;
      // Put the new bots in the list at once; the bot list request takes some seconds to come back.
      for (const bot of [twin, created]) {
        if (!bot?.strat_instance_id) continue;
        const row = {
          filled_trades: 0, won_markets: 0, lost_markets: 0, unresolved_markets: 0, strat_pnl: null,
          ...bot,
        } as BotData;
        queryClient.setQueryData<BotData[]>(["bots"], (old) =>
          old?.some((b) => b.strat_instance_id === row.strat_instance_id) ? old : [row, ...(old ?? [])],
        );
      }
      if (created?.strat_instance_id) onCreated?.(created.strat_instance_id);
      if (twin?.twin_error) toast({ title: "Twin not linked", description: twin.twin_error, variant: "destructive" });
      else toast({ title: twin ? "Bot and paper twin created" : "Bot created" });
      queryClient.invalidateQueries({ queryKey: ["bots"] });
      handleClose();
    } catch (err: any) {
      toast({
        title: "Error",
        description: err.message || "Failed to create bot",
        variant: "destructive",
      });
    } finally {
      setCreating(false);
    }
  };

  const handleClose = () => {
    setSelected(null);
    setEditing(false);
    setMobileShowDetail(false);
    setStrategyParameterValues({});
    setLiveTrading(false);
    setWithTwin(true);
    setBotName("");
    setStopLoss("50");
    setMarketCoin("");
    setMarketInterval("");
    setQuery("");
    setFilter("all");
    onOpenChange(false);
  };

  const handleMobileBack = () => {
    setMobileShowDetail(false);
    setEditing(false);
  };

  const handleDeleteStrategy = async () => {
    if (!selected || selected.user_id === null) return;

    setDeletingStrategyId(selected.strat_id);
    try {
      await apiClient.deleteStrategy(selected.strat_id);
      toast({ title: "Strategy deleted" });
      await queryClient.invalidateQueries({ queryKey: ["strategies"] });
      await queryClient.invalidateQueries({ queryKey: ["bots"] });
      setSelected(null);
      setEditing(false);
      setMobileShowDetail(false);
    } catch (err: any) {
      toast({
        title: "Delete failed",
        description: err.message || "Failed to delete strategy",
        variant: "destructive",
      });
    } finally {
      setDeletingStrategyId(null);
    }
  };

  const coin = selected ? (marketCoin.toUpperCase() || coinSymbolFromName(selected.strat_name)) : null;
  const stratType = selected ? typeFromStrategy(selected) : null;
  const interval = selected ? (marketInterval || intervalFromName(selected.strat_name)) : null;
  const botStratName = selected?.market_choices
    ? selected.strat_name.replace(
        /^[a-z]+?(usdt)?_(.+)_\d+[mh]$/,
        (_, usdt: string | undefined, family: string) => `${marketCoin}${usdt ?? ""}_${family}_${marketInterval}`,
      )
    : selected?.strat_name;
  const isGlobal = selected ? selected.user_id === null : false;
  const isDeletingSelected = selected ? deletingStrategyId === selected.strat_id : false;

  const filters: { key: CatalogFilter; label: string }[] = [
    { key: "all", label: "All" },
    { key: "mine", label: `Mine (${myStrategies.length})` },
    { key: "global", label: `Global (${globalStrategies.length})` },
    { key: "updown", label: "UpDown" },
    { key: "ml", label: "ML" },
  ];

  const canCreate =
    Boolean(selected)
    && !creating
    && !isDeletingSelected
    && !(selectedParameterStrategyId && selectedParameterFields.length === 0)
    && !(editing && selectedParameterStrategyId && strategyParameterErrors.length);

  // Phones: back goes from a strategy's form to the list, then closes the screen; a right swipe from the left edge does the same.
  const goBack = () => (mobileShowDetail ? setMobileShowDetail(false) : handleClose());
  const edgeStart = useRef<{ x: number; y: number } | null>(null);

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next) handleClose(); }}>
      <DialogContent
        className="p-0 gap-0 overflow-hidden flex flex-col [&>button]:hidden w-full h-[100dvh] sm:h-[min(720px,90vh)] sm:max-w-5xl sm:rounded-2xl rounded-none max-sm:border-0 max-sm:pt-[env(safe-area-inset-top)] max-sm:pb-[env(safe-area-inset-bottom)]"
        data-testid="dialog-create-bot"
        onTouchStart={(e) => {
          const t = e.touches[0];
          edgeStart.current = t.clientX < 40 ? { x: t.clientX, y: t.clientY } : null;
        }}
        onTouchEnd={(e) => {
          const t = e.changedTouches[0];
          const start = edgeStart.current;
          edgeStart.current = null;
          if (start && t.clientX - start.x > 80 && Math.abs(t.clientY - start.y) < 60) goBack();
        }}
      >
        <DialogHeader className="px-5 py-3 border-b border-border/60 shrink-0 max-sm:px-3 max-sm:py-2">
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={goBack}
              aria-label="Back"
              className="sm:hidden -ml-1 h-9 w-9 flex items-center justify-center text-foreground"
              data-testid="button-create-bot-back"
            >
              <ChevronLeft className="h-6 w-6" />
            </button>
            <DialogTitle className="text-base font-semibold max-sm:flex-1 max-sm:text-[17px] max-sm:font-bold">Create Bot</DialogTitle>
            <Button
              variant="ghost"
              size="icon"
              onClick={handleClose}
              className="max-sm:hidden"
              data-testid="button-close-bot-modal"
            >
              <X className="w-4 h-4" />
            </Button>
          </div>
        </DialogHeader>

        <div className="flex flex-1 overflow-hidden min-h-0">
          <aside
            className={`${mobileShowDetail ? "hidden sm:flex" : "flex"} w-full sm:w-[340px] shrink-0 sm:border-r border-border/60 flex-col bg-muted/10`}
          >
            <div className="p-3 space-y-3 border-b border-border/60 shrink-0">
              <div className="relative">
                <Search className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 text-muted-foreground" />
                <Input
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Search templates…"
                  className="h-9 pl-9 rounded-xl"
                  data-testid="input-strategy-search"
                />
              </div>
              <div className="flex items-center gap-1.5 flex-wrap">
                {filters.map((item) => (
                  <button
                    key={item.key}
                    type="button"
                    onClick={() => setFilter(item.key)}
                    className={`h-7 px-2.5 rounded-lg text-[11px] font-mono border transition-colors ${
                      filter === item.key
                        ? "border-border bg-muted text-foreground"
                        : "border-border/60 text-muted-foreground hover:text-foreground"
                    }`}
                    data-testid={`filter-strategy-${item.key}`}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
            </div>

            <ScrollArea className="flex-1">
              {isLoading ? (
                <div className="p-3 space-y-2">
                  {[1, 2, 3, 4, 5].map((i) => (
                    <Skeleton key={i} className="h-14 w-full rounded-lg" />
                  ))}
                </div>
              ) : catalog.length === 0 ? (
                <div className="p-6 text-center text-sm text-muted-foreground">No templates match.</div>
              ) : (
                <div className="divide-y divide-border/50">
                  {catalog.map((s) => {
                    const type = typeFromStrategy(s);
                    const isSelected = selected?.strat_id === s.strat_id;
                    const isCustom = s.user_id !== null;
                    return (
                      <button
                        key={s.strat_id}
                        type="button"
                        onClick={() => handleSelect(s)}
                        data-testid={`row-strategy-${s.strat_name}`}
                        className={`w-full text-left px-4 py-3.5 transition-colors ${
                          isSelected ? "bg-muted/80" : "hover:bg-muted/40"
                        }`}
                      >
                        <div className="flex items-start gap-3">
                          <CoinIcon coin={coinSymbolFromName(s.strat_name)} size="sm" />
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center justify-between gap-2">
                              <span className="text-sm font-medium truncate">
                                {s.title || s.strat_name}
                              </span>
                              <span
                                className={`text-[10px] px-1.5 py-0.5 rounded shrink-0 ${
                                  isCustom
                                    ? "bg-emerald-500/10 text-emerald-500"
                                    : "bg-sky-500/10 text-sky-500"
                                }`}
                              >
                                {isCustom ? "Custom" : "Global"}
                              </span>
                            </div>
                            <div className="mt-1.5 flex items-center gap-2 flex-wrap text-[11px] font-mono text-muted-foreground">
                              <span className="inline-flex items-center gap-1">
                                {type === "ML Model" ? (
                                  <BrainCircuit className="w-3 h-3" />
                                ) : (
                                  <LineChart className="w-3 h-3" />
                                )}
                                {type}
                              </span>
                              <span>·</span>
                              <span>{s.market_choices?.intervals.join(" / ") || intervalFromName(s.strat_name)}</span>
                              {s.default_order_size_usdc != null && (
                                <>
                                  <span>·</span>
                                  <span>${s.default_order_size_usdc}</span>
                                </>
                              )}
                            </div>
                          </div>
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}
            </ScrollArea>

            <div className="px-4 py-2.5 border-t border-border/60 text-[11px] font-mono text-muted-foreground flex items-center justify-between shrink-0">
              <span className="inline-flex items-center gap-1.5">
                <UserCircle className="w-3 h-3" />
                {myStrategies.length} mine
              </span>
              <span className="inline-flex items-center gap-1.5">
                <Globe className="w-3 h-3" />
                {globalStrategies.length} global
              </span>
            </div>
          </aside>

          <section
            className={`${mobileShowDetail ? "flex" : "hidden sm:flex"} flex-1 flex-col overflow-hidden min-w-0`}
          >
            {!selected ? (
              <div className="flex-1 flex flex-col items-center justify-center text-muted-foreground gap-3 p-8">
                <div className="w-14 h-14 rounded-full bg-muted flex items-center justify-center">
                  <BotIcon className="w-6 h-6 opacity-40" />
                </div>
                <p className="text-sm">Select a template to inspect parameters and create an instance.</p>
              </div>
            ) : (
              <>
                <div className="px-5 sm:px-6 py-4 border-b border-border/60 flex items-start justify-between gap-4 flex-wrap shrink-0">
                  <div className="flex items-start gap-3 min-w-0">
                    {coin && <CoinIcon coin={coin} size="md" />}
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 flex-wrap mb-1">
                        <h3 className="text-lg sm:text-xl font-semibold truncate">
                          {selected.title || selected.strat_name}
                        </h3>
                        <Badge
                          variant="outline"
                          className={`text-[10px] px-2 h-5 ${
                            isGlobal
                              ? "text-sky-500 border-sky-500/30"
                              : "text-emerald-500 border-emerald-500/30"
                          }`}
                        >
                          {isGlobal ? "Global" : "Custom"}
                        </Badge>
                        <Badge variant="secondary" className="text-[10px] px-2 h-5 gap-1">
                          {stratType === "ML Model" ? (
                            <BrainCircuit className="w-3 h-3" />
                          ) : (
                            <LineChart className="w-3 h-3" />
                          )}
                          {stratType}
                        </Badge>
                      </div>
                      <div className="text-[11px] font-mono text-muted-foreground truncate">
                        {botStratName}
                      </div>
                      <div className="text-[10px] font-mono text-muted-foreground/70 mt-0.5">
                        {selected.strat_id} · {interval}
                      </div>
                    </div>
                  </div>

                  {!isGlobal && (
                    <AlertDialog>
                      <AlertDialogTrigger asChild>
                        <Button
                          variant="ghost"
                          className="h-10 px-3 rounded-xl text-rose-500 hover:text-rose-500 hover:bg-rose-500/10"
                          disabled={creating || isDeletingSelected}
                          data-testid="button-delete-strategy"
                        >
                          {isDeletingSelected ? (
                            <Loader2 className="w-4 h-4 animate-spin" />
                          ) : (
                            <Trash2 className="w-4 h-4" />
                          )}
                          <span className="ml-1.5">Delete</span>
                        </Button>
                      </AlertDialogTrigger>
                      <AlertDialogContent>
                        <AlertDialogHeader>
                          <AlertDialogTitle>Delete strategy?</AlertDialogTitle>
                          <AlertDialogDescription>
                            This removes the uploaded strategy template and any bots created from it for your account.
                          </AlertDialogDescription>
                        </AlertDialogHeader>
                        <AlertDialogFooter>
                          <AlertDialogCancel disabled={isDeletingSelected}>Cancel</AlertDialogCancel>
                          <AlertDialogAction
                            onClick={handleDeleteStrategy}
                            disabled={isDeletingSelected}
                            className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                          >
                            {isDeletingSelected ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
                            Delete
                          </AlertDialogAction>
                        </AlertDialogFooter>
                      </AlertDialogContent>
                    </AlertDialog>
                  )}
                </div>

                <ScrollArea className="flex-1">
                  <div className="p-5 sm:p-6 space-y-6">
                    {selectedParameterStrategyId === "updown" || selectedParameterStrategyId === "updown-v2" ? (
                      <p className="text-sm text-muted-foreground leading-relaxed">
                        {selectedParameterStrategyId === "updown-v2"
                          ? "Uses the canonical UpDown rules plus midpoint movement for the initial purchase. The opposite-side rescue follows its configured reversal settings after a confirmed fill and bypasses the initial movement filter."
                          : "Uses the canonical UpDown rules: the initial purchase follows the configured ask bounds, trigger, spread and budget; the opposite-side purchase follows its configured reversal settings after a confirmed fill."}
                      </p>
                    ) : selected.description ? (
                      <p className="text-sm text-muted-foreground leading-relaxed">
                        {selected.description}
                      </p>
                    ) : null}

                    <label className="block space-y-1">
                      <span className="text-xs uppercase tracking-wider text-muted-foreground font-mono">Name</span>
                      <Input
                        value={botName}
                        maxLength={80}
                        placeholder={
                          selected.market_choices
                            ? `${selected.title} — ${coin} ${interval}`
                            : selected.title || selected.strat_name
                        }
                        onChange={(event) => setBotName(event.target.value)}
                        data-testid="input-create-bot-name"
                      />
                    </label>

                    {selectedParameterStrategyId && (
                      <label className="block space-y-1">
                        <span className="text-xs uppercase tracking-wider text-muted-foreground font-mono">Stop loss (USD)</span>
                        <Input
                          type="number"
                          min={0}
                          step={1}
                          value={stopLoss}
                          placeholder="None"
                          onChange={(event) => setStopLoss(event.target.value)}
                          className="font-mono"
                          data-testid="input-create-bot-stop-loss"
                        />
                      </label>
                    )}

                    {selected.market_choices && (
                      <div className="flex flex-wrap gap-x-6 gap-y-3">
                        <ChoiceRow
                          label="Coin"
                          options={selected.market_choices.coins.map((c) => ({ value: c, label: c.toUpperCase() }))}
                          value={marketCoin}
                          onChange={setMarketCoin}
                          testId="choice-coin"
                        />
                        <ChoiceRow
                          label="Window"
                          options={selected.market_choices.intervals.map((i) => ({ value: i, label: i }))}
                          value={marketInterval}
                          onChange={setMarketInterval}
                          testId="choice-interval"
                        />
                      </div>
                    )}

                    <div className="flex items-center justify-between gap-3 flex-wrap">
                      <div>
                        <h4 className="text-xs uppercase tracking-wider text-muted-foreground font-mono">
                          Trading mode
                        </h4>
                        <p className="text-[11px] text-muted-foreground mt-1">
                          {liveTrading
                            ? "Orders are submitted to Polymarket."
                            : "Paper mode records fills and PnL without submitting orders."}
                        </p>
                      </div>
                      <div
                        className="inline-flex rounded-lg border border-border p-0.5 bg-muted/40 shrink-0"
                        data-testid="checkbox-live-trading"
                      >
                        <button
                          type="button"
                          onClick={() => setLiveTrading(false)}
                          className={`h-8 px-3 rounded-md text-xs font-medium transition-colors ${
                            !liveTrading
                              ? "bg-sky-500/15 text-sky-600"
                              : "text-muted-foreground hover:text-foreground"
                          }`}
                          data-testid="button-mode-paper"
                        >
                          Paper
                        </button>
                        <button
                          type="button"
                          onClick={() => setLiveTrading(true)}
                          className={`h-8 px-3 rounded-md text-xs font-medium transition-colors ${
                            liveTrading
                              ? "bg-emerald-500/15 text-emerald-600"
                              : "text-muted-foreground hover:text-foreground"
                          }`}
                          data-testid="button-mode-live"
                        >
                          Live
                        </button>
                      </div>
                      {liveTrading && (
                        <label className="flex w-full items-center justify-end gap-2 text-xs text-muted-foreground">
                          Paper twin
                          <Switch checked={withTwin} onCheckedChange={setWithTwin} data-testid="switch-paper-twin" />
                        </label>
                      )}
                    </div>

                    <div>
                      <div className="flex items-center justify-between gap-3 mb-3">
                        <h4 className="text-xs uppercase tracking-wider text-muted-foreground font-mono">
                          {editing ? "Configure parameters" : "Default parameters"}
                        </h4>
                        <button
                          type="button"
                          onClick={() => (editing ? setEditing(false) : handleEditAndCreate())}
                          disabled={Boolean(selectedParameterStrategyId && selectedParameterFields.length === 0)}
                          className="text-[11px] font-mono text-muted-foreground hover:text-foreground underline-offset-2 hover:underline disabled:opacity-40"
                          data-testid="button-edit-create"
                        >
                          {editing ? "Reset to defaults" : "Customize"}
                        </button>
                      </div>

                      {selectedParameterStrategyId ? (
                        !editing ? (
                          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                            {selectedParameterFields.filter((field) => isParameterVisible(field, {}, selectedParameterFields)).map((field) => (
                              <ParamCard
                                key={field.key}
                                label={field.label}
                                value={parameterDisplayValue(field)}
                              />
                            ))}
                            {selectedParameterFields.length === 0 && (
                              <p className="col-span-full text-xs text-destructive">
                                Strategy parameters are unavailable. Refresh and try again.
                              </p>
                            )}
                          </div>
                        ) : (
                          <div className="space-y-3">
                            <StrategyParameterFields
                              fields={selectedParameterFields}
                              values={strategyParameterValues}
                              onChange={(key, value) =>
                                setStrategyParameterValues((current) => ({
                                  ...current,
                                  [key]: value,
                                }))
                              }
                              required
                              className="grid-cols-1 sm:grid-cols-2 lg:grid-cols-2"
                            />
                            {strategyParameterErrors.length > 0 && (
                              <div className="space-y-1" data-testid="text-strategy-parameter-errors">
                                {strategyParameterErrors.map((error) => (
                                  <p key={error} className="text-xs text-destructive">
                                    {error}
                                  </p>
                                ))}
                              </div>
                            )}
                          </div>
                        )
                      ) : !editing ? (
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                          <ParamCard
                            label="USDC budget"
                            value={
                              selected.default_order_size_usdc != null
                                ? `$${selected.default_order_size_usdc}`
                                : "—"
                            }
                          />
                          <ParamCard label="Monitoring" value={selected.default_monitor_interval != null ? `${selected.default_monitor_interval}s` : "—"} />
                          <ParamCard
                            label="Initial range"
                            value={`${selected.default_low_bound}–${selected.default_high_bound}`}
                          />
                          <ParamCard
                            label="Trigger"
                            value={
                              selected.default_trigger_price != null
                                ? `$${selected.default_trigger_price}`
                                : "—"
                            }
                            icon={
                              selected.default_trigger_price != null ? (
                                <Zap className="w-3.5 h-3.5 text-amber-500" />
                              ) : undefined
                            }
                          />
                          <ParamCard label="Cutoff interval" value={`${selected.default_cutoff_interval}s`} />
                          <ParamCard label="Price incr." value={String(selected.default_price_increase)} />
                          <ParamCard label="Trig. decr." value={String(selected.default_trigger_decrease)} />
                          <ParamCard
                            label="Stop loss"
                            value={
                              selected.default_stop_loss != null
                                ? `$${selected.default_stop_loss}`
                                : "None"
                            }
                          />
                        </div>
                      ) : (
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                          <EditCard label="Order Size (USDC)" value={fOrderSize} onChange={setFOrderSize} step="0.01" testId="input-order-size" />
                          <EditCard label="Low Bound" value={fLowBound} onChange={setFLowBound} step="0.01" testId="input-low-bound" />
                          <EditCard label="High Bound" value={fHighBound} onChange={setFHighBound} step="0.01" testId="input-high-bound" />
                          <EditCard label="Trigger Price" value={fTriggerPrice} onChange={setFTriggerPrice} step="0.01" placeholder="Optional" testId="input-trigger-price" />
                          <EditCard label="Monitor (s)" value={fMonitorInterval} onChange={setFMonitorInterval} placeholder="None" testId="input-monitor-interval" />
                          <EditCard label="Cutoff (s)" value={fCutoffInterval} onChange={setFCutoffInterval} testId="input-cutoff-interval" />
                          <EditCard label="Price Incr." value={fPriceIncrease} onChange={setFPriceIncrease} step="0.001" testId="input-price-increase" />
                          <EditCard label="Trig. Decr." value={fTriggerDecrease} onChange={setFTriggerDecrease} step="0.001" testId="input-trigger-decrease" />
                          <EditCard label="Stop Loss" value={fStopLoss} onChange={setFStopLoss} step="0.01" placeholder="None" testId="input-stop-loss" />
                        </div>
                      )}
                    </div>
                  </div>
                </ScrollArea>

                <div className="px-5 sm:px-6 py-3.5 border-t border-border/60 flex items-center justify-between gap-2.5 shrink-0 flex-wrap">
                  <div className="flex items-center gap-2">
                    {mobileShowDetail && (
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={handleMobileBack}
                        className="text-muted-foreground sm:hidden"
                        data-testid="button-mobile-back"
                      >
                        <ArrowLeft className="w-4 h-4 mr-1" />
                        Back
                      </Button>
                    )}
                  </div>
                  <div className="flex items-center gap-2 ml-auto">
                    <Button variant="outline" onClick={handleClose}>
                      Cancel
                    </Button>
                    <Button
                      disabled={!canCreate}
                      onClick={() => handleCreate(editing)}
                      data-testid="button-confirm-create-bot"
                      className="gap-2"
                    >
                      {creating ? <Loader2 className="w-4 h-4 animate-spin" /> : <BotIcon className="w-4 h-4" />}
                      Create Bot
                    </Button>
                  </div>
                </div>
              </>
            )}
          </section>
        </div>
      </DialogContent>
    </Dialog>
  );
}
