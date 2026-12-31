import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation } from "wouter";
import { useQuery } from "@tanstack/react-query";
import { LineChart, Pencil } from "lucide-react";
import ReplayMarketSearch, {
  isCryptoMinuteSlug,
  parseMarketInput,
  parseReplaySlugs,
  ReplaySelectedMarkets,
  WalletField,
} from "@/components/ReplayMarketSearch";
import { MarketReplayChart, type ReplayResponse } from "@/components/MarketReplayChart";
import { BotMarketReplayChart, BotReplaySelector, useReplayBots } from "@/components/BotReplay";
import { botDisplayName } from "@/components/BotCard";
import { RunResult } from "@/components/RunResult";
import StrategyParameterFields, { FieldLabel, SELECT_CLASS } from "@/components/StrategyParameterFields";
import apiClient from "@/lib/apiClient";
import { backtestingApi as api, executionDefaults, executionPayload, executionValues, parameterPayload, parameterValues, pollWhileActive, type StrategyReplayJob } from "@/lib/backtestingApi";
import ExecutionSettingsFields from "@/components/ExecutionSettingsFields";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useCachedSearch } from "@/hooks/useCachedSearch";
import { useStrategies } from "@/hooks/useStrategies";
import { parseWalletAddress, shortenWallet } from "@/lib/wallet";
import { cn } from "@/lib/classNames";

type CompareMode = "trader" | "strategy" | "strategies" | "bot" | "bots";

function money(value: unknown) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  const sign = number > 0 ? "+" : number < 0 ? "−" : "";
  return `${sign}$${Math.abs(number).toFixed(2)}`;
}

function readCompare(search: string) {
  const params = new URLSearchParams(search.startsWith("?") ? search.slice(1) : search);
  const slugs = parseReplaySlugs(params.getAll("slug"));
  const rawVs = params.get("vs");
  const vs: CompareMode = rawVs === "strategies" || rawVs === "strategy" || rawVs === "bot" || rawVs === "bots" ? rawVs : "trader";
  return {
    slugs,
    slug: slugs[0] || "",
    q: (params.get("q") || "").trim(),
    a: parseWalletAddress(params.get("a") || params.get("wallet") || ""),
    bot: (params.get("bot") || "").trim(),
    botB: (params.get("bot_b") || "").trim(),
    b: parseWalletAddress(params.get("b") || ""),
    vs,
    strategy: params.get("strategy") || "staleask",
    strategyB: params.get("strategy_b") || "staleask",
    params,
  };
}

function TraderPane({ traderId, slug, label }: { traderId: string; slug: string; label: string }) {
  const query = useQuery<ReplayResponse>({
    queryKey: ["traderReplay", traderId, slug],
    queryFn: () => apiClient.getTraderMarketReplay(traderId, slug),
    enabled: !!traderId && !!slug,
    staleTime: 60_000,
  });
  return (
    <section className="space-y-2 min-w-0">
      <div className="flex items-baseline justify-between gap-3">
        <h3 className="text-sm font-semibold">{label}</h3>
        <Link href={`/trader/${traderId}`} className="font-mono text-[11px] text-muted-foreground hover:text-foreground">
          {shortenWallet(traderId)}
        </Link>
      </div>
      <MarketReplayChart
        identity={traderId}
        slug={slug}
        replay={query.data}
        loadingReplay={query.isFetching}
        replayError={query.error}
        loadBook={(trade, outcome) => apiClient.getTraderMarketReplayBook(traderId, slug, trade.t, outcome)}
      />
    </section>
  );
}

function CompareMarketSection({ config, slug, active, botLabel, botLabelB, signedIn }: {
  config: ReturnType<typeof readCompare>;
  slug: string;
  active: boolean;
  botLabel: string;
  botLabelB: string;
  signedIn: boolean | null;
}) {
  const parsed = { ...config, slug };
  const catalog = useStrategies({ enabled: active && parsed.vs !== "bot" && parsed.vs !== "bots", chartSupportedOnly: true });
  const requestStrategy = catalog.data?.strategies.find((item) => item.id === parsed.strategy);
  const requestStrategyB = catalog.data?.strategies.find((item) => item.id === parsed.strategyB);
  const requestFields = requestStrategy?.parameters ?? [];
  const requestFieldsB = requestStrategyB?.parameters ?? [];
  const executionFields = catalog.data?.execution_fields ?? [];
  const executionInUrl = Object.fromEntries(executionFields.filter((field) => parsed.params.has(`x.${field.key}`))
    .map((field) => [field.key, parsed.params.get(`x.${field.key}`) ?? ""]));
  const executionRequest = executionPayload(executionFields, executionInUrl);
  const executionKey = JSON.stringify(executionInUrl);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [job, setJob] = useState<StrategyReplayJob | null>(null);
  const [pairJobs, setPairJobs] = useState<{ left: StrategyReplayJob | null; right: StrategyReplayJob | null }>({ left: null, right: null });
  const startedRun = useRef("");
  const startedPair = useRef("");

  const runKey = parsed.vs === "strategy" && parsed.slug && parsed.a
    ? `${parsed.slug}|${parsed.strategy}|${requestFields.map((field) => parsed.params.get(`p.${field.key}`) ?? field.default).join(",")}|${executionKey}`
    : "";

  useEffect(() => {
    if (!active || !runKey || !requestStrategy || startedRun.current === runKey) return;
    startedRun.current = runKey;
    const values = parameterPayload(requestFields, parameterValues(requestFields,
      Object.fromEntries(requestFields.map((field) => [field.key, parsed.params.get(`p.${field.key}`)]))));
    setPending(true);
    setError("");
    void api<StrategyReplayJob>("/runs", {
      strategy: parsed.strategy,
      market: parsed.slug,
      book_policy: "book_first",
      parameters: values,
      execution: executionRequest,
    }).then((next) => {
      if (startedRun.current !== runKey) return;
      setJob(next);
    }).catch((err) => {
      if (startedRun.current !== runKey) return;
      setError(String(err));
    }).finally(() => {
      if (startedRun.current === runKey) setPending(false);
    });
    // executionRequest is derived from the URL and captured in runKey.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, runKey, requestStrategy, requestFields, parsed.params, parsed.strategy, parsed.slug]);

  const pairKey = parsed.vs === "strategies" && parsed.slug
    ? `${parsed.slug}|${parsed.strategy}|${requestFields.map((field) => parsed.params.get(`p.${field.key}`) ?? field.default).join(",")}|${parsed.strategyB}|${requestFieldsB.map((field) => parsed.params.get(`pb.${field.key}`) ?? field.default).join(",")}|${executionKey}`
    : "";

  useEffect(() => {
    if (!active || !pairKey || !requestStrategy || !requestStrategyB || startedPair.current === pairKey) return;
    startedPair.current = pairKey;
    const leftParameters = parameterPayload(requestFields, parameterValues(requestFields,
      Object.fromEntries(requestFields.map((field) => [field.key, parsed.params.get(`p.${field.key}`)]))));
    const rightParameters = parameterPayload(requestFieldsB, parameterValues(requestFieldsB,
      Object.fromEntries(requestFieldsB.map((field) => [field.key, parsed.params.get(`pb.${field.key}`)]))));
    setPending(true);
    setError("");
    setPairJobs({ left: null, right: null });
    void Promise.allSettled([
      api<StrategyReplayJob>("/runs", { strategy: parsed.strategy, market: parsed.slug, book_policy: "book_first", parameters: leftParameters, execution: executionRequest }),
      api<StrategyReplayJob>("/runs", { strategy: parsed.strategyB, market: parsed.slug, book_policy: "book_first", parameters: rightParameters, execution: executionRequest }),
    ]).then((results) => {
      if (startedPair.current !== pairKey) return;
      const [left, right] = results;
      setPairJobs({
        left: left.status === "fulfilled" ? left.value : null,
        right: right.status === "fulfilled" ? right.value : null,
      });
      const failures = [
        left.status === "rejected" ? `Strategy A: ${left.reason}` : "",
        right.status === "rejected" ? `Strategy B: ${right.reason}` : "",
      ].filter(Boolean);
      if (failures.length) setError(failures.join(" "));
    }).finally(() => {
      if (startedPair.current === pairKey) setPending(false);
    });
  }, [active, pairKey, requestStrategy, requestStrategyB, requestFields, requestFieldsB, parsed.params, parsed.strategy, parsed.strategyB, parsed.slug]);

  const jobStatus = useQuery<StrategyReplayJob>({
    queryKey: ["backtestJob", job?.id],
    queryFn: () => api(`/runs/${job!.id}`),
    enabled: active && !!job?.id,
    initialData: job ?? undefined,
    refetchInterval: pollWhileActive,
  });
  const leftReplay = useQuery<ReplayResponse>({
    queryKey: ["traderReplay", parsed.a, parsed.slug],
    queryFn: () => apiClient.getTraderMarketReplay(parsed.a, parsed.slug),
    enabled: active && !!parsed.a && !!parsed.slug,
    staleTime: 60_000,
  });
  const rightReplay = useQuery<ReplayResponse>({
    queryKey: ["traderReplay", parsed.b, parsed.slug],
    queryFn: () => apiClient.getTraderMarketReplay(parsed.b, parsed.slug),
    enabled: active && parsed.vs === "trader" && !!parsed.b && !!parsed.slug,
    staleTime: 60_000,
  });
  const botReplay = useQuery<ReplayResponse>({
    queryKey: ["botReplay", parsed.bot, parsed.slug],
    queryFn: () => apiClient.getBotMarketReplay(parsed.bot, parsed.slug),
    enabled: active && (parsed.vs === "bot" || parsed.vs === "bots") && signedIn === true && !!parsed.bot && !!parsed.slug,
    staleTime: 60_000,
  });
  const botReplayB = useQuery<ReplayResponse>({
    queryKey: ["botReplay", parsed.botB, parsed.slug],
    queryFn: () => apiClient.getBotMarketReplay(parsed.botB, parsed.slug),
    enabled: active && parsed.vs === "bots" && signedIn === true && !!parsed.botB && !!parsed.slug && parsed.bot !== parsed.botB,
    staleTime: 60_000,
  });
  const strategyResult = useQuery<{ summary: { pnl_net: string; fills: number; shares: string; fees: string } }>({
    queryKey: ["backtestResult", job?.id],
    queryFn: () => api(`/runs/${job!.id}/result`),
    enabled: active && jobStatus.data?.status === "completed",
  });
  const pairLeftStatus = useQuery<StrategyReplayJob>({
    queryKey: ["backtestJob", pairJobs.left?.id],
    queryFn: () => api(`/runs/${pairJobs.left!.id}`),
    enabled: active && parsed.vs === "strategies" && !!pairJobs.left?.id,
    initialData: pairJobs.left ?? undefined,
    refetchInterval: pollWhileActive,
  });
  const pairRightStatus = useQuery<StrategyReplayJob>({
    queryKey: ["backtestJob", pairJobs.right?.id],
    queryFn: () => api(`/runs/${pairJobs.right!.id}`),
    enabled: active && parsed.vs === "strategies" && !!pairJobs.right?.id,
    initialData: pairJobs.right ?? undefined,
    refetchInterval: pollWhileActive,
  });
  const pairLeftResult = useQuery<{ summary: { pnl_net: string } }>({
    queryKey: ["backtestResult", pairJobs.left?.id],
    queryFn: () => api(`/runs/${pairJobs.left!.id}/result`),
    enabled: active && pairLeftStatus.data?.status === "completed",
  });
  const pairRightResult = useQuery<{ summary: { pnl_net: string } }>({
    queryKey: ["backtestResult", pairJobs.right?.id],
    queryFn: () => api(`/runs/${pairJobs.right!.id}/result`),
    enabled: active && pairRightStatus.data?.status === "completed",
  });

  const comparison = useMemo(() => {
    if (!parsed.slug) return null;
    if (parsed.vs === "strategies") {
      const left = pairLeftResult.data ? Number(pairLeftResult.data.summary.pnl_net) : undefined;
      const right = pairRightResult.data ? Number(pairRightResult.data.summary.pnl_net) : undefined;
      if (left == null || right == null || !Number.isFinite(left) || !Number.isFinite(right)) return null;
      return {
        leftLabel: `${requestStrategy?.name ?? parsed.strategy} P&L`,
        rightLabel: `${requestStrategyB?.name ?? parsed.strategyB} P&L`,
        left,
        right,
      };
    }
    if (parsed.vs === "bots") {
      const left = botReplay.data?.pnl.total;
      const right = botReplayB.data?.pnl.total;
      if (left == null || right == null) return null;
      return { leftLabel: `${botLabel} P&L`, rightLabel: `${botLabelB} P&L`, left, right };
    }
    if (!parsed.a) return null;
    const left = leftReplay.data?.pnl.total;
    const right = parsed.vs === "trader"
      ? rightReplay.data?.pnl.total
      : parsed.vs === "bot" ? botReplay.data?.pnl.total
      : strategyResult.data ? Number(strategyResult.data.summary.pnl_net) : undefined;
    if (left == null || right == null || !Number.isFinite(right)) return null;
    return {
      leftLabel: "Trader A P&L",
      rightLabel: parsed.vs === "trader" ? "Trader B P&L" : parsed.vs === "bot" ? `${botLabel} P&L` : "Strategy P&L",
      left,
      right,
    };
  }, [botReplay.data, botReplayB.data, botLabel, botLabelB, leftReplay.data, pairLeftResult.data, pairRightResult.data, parsed.a, parsed.slug, parsed.strategy, parsed.strategyB, parsed.vs, requestStrategy?.name, requestStrategyB?.name, rightReplay.data, strategyResult.data]);

  return (
    <section className="space-y-4" data-testid="compare-market-result">
      <h2 className="font-mono text-sm font-semibold break-all">{slug}</h2>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {comparison && (
        <div className="grid grid-cols-2 gap-3 max-w-7xl">
          {[
            [comparison.leftLabel, money(comparison.left), comparison.left],
            [comparison.rightLabel, money(comparison.right), comparison.right],
          ].map(([label, value, amount], index) => (
            <div className="rounded-xl border p-3" key={index}>
              <div className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">{label}</div>
              <div className={cn("font-mono mt-1", Number(amount) > 0 ? "text-emerald-500" : Number(amount) < 0 ? "text-rose-500" : "")}>{value}</div>
            </div>
          ))}
        </div>
      )}
      {parsed.vs === "bots" ? (
        <div className="grid gap-4 items-start grid-cols-1 xl:grid-cols-2">
          <section className="space-y-2 min-w-0">
            <h3 className="text-sm font-semibold">{botLabel} · actual fills</h3>
            <BotMarketReplayChart botId={parsed.bot} slug={slug} active={active && signedIn === true} />
          </section>
          <section className="space-y-2 min-w-0">
            <h3 className="text-sm font-semibold">{botLabelB} · actual fills</h3>
            <BotMarketReplayChart botId={parsed.botB} slug={slug} active={active && signedIn === true} />
          </section>
        </div>
      ) : parsed.vs === "strategies" ? (
        <div className="grid gap-4 items-start grid-cols-1 xl:grid-cols-2">
          <section className="space-y-2 min-w-0">
            <h3 className="text-sm font-semibold">{requestStrategy?.name ?? parsed.strategy}</h3>
            {pairJobs.left ? <RunResult job={pairJobs.left} eager /> : (
              <p className="text-sm text-muted-foreground">{pending ? "Running strategy on this market…" : "Strategy run has not started."}</p>
            )}
          </section>
          <section className="space-y-2 min-w-0">
            <h3 className="text-sm font-semibold">{requestStrategyB?.name ?? parsed.strategyB}</h3>
            {pairJobs.right ? <RunResult job={pairJobs.right} eager /> : (
              <p className="text-sm text-muted-foreground">{pending ? "Running strategy on this market…" : "Strategy run has not started."}</p>
            )}
          </section>
        </div>
      ) : (
        <div className="grid gap-4 items-start grid-cols-1 xl:grid-cols-2">
          <TraderPane traderId={parsed.a} slug={slug} label="Trader A" />
          {parsed.vs === "trader" ? (
            <TraderPane traderId={parsed.b} slug={slug} label="Trader B" />
          ) : parsed.vs === "bot" ? (
            <section className="space-y-2 min-w-0">
              <h3 className="text-sm font-semibold">{botLabel} · actual fills</h3>
              <BotMarketReplayChart botId={parsed.bot} slug={slug} active={active && signedIn === true} />
            </section>
          ) : (
            <section className="space-y-2 min-w-0">
              <h3 className="text-sm font-semibold">{requestStrategy?.name ?? parsed.strategy}</h3>
              {job ? <RunResult job={job} eager /> : (
                <p className="text-sm text-muted-foreground">{pending ? "Running strategy on this market…" : "Strategy run has not started."}</p>
              )}
            </section>
          )}
        </div>
      )}
    </section>
  );
}

export default function ReplayCompare({ active }: { active: boolean }) {
  const search = useCachedSearch(active);
  const [, navigate] = useLocation();
  const parsed = readCompare(search);

  const [marketInput, setMarketInput] = useState(parsed.q);
  const [walletAInput, setWalletAInput] = useState(parsed.a);
  const [walletBInput, setWalletBInput] = useState(parsed.b);
  const [mode, setMode] = useState<CompareMode>(parsed.vs);
  const [botId, setBotId] = useState(parsed.bot);
  const [botIdB, setBotIdB] = useState(parsed.botB);
  const bots = useReplayBots(active && (mode === "bot" || mode === "bots"));
  const selectedBot = bots.data?.find((bot) => bot.strat_instance_id === parsed.bot);
  const selectedBotB = bots.data?.find((bot) => bot.strat_instance_id === parsed.botB);
  const botLabel = selectedBot ? botDisplayName(selectedBot) : "Saved bot";
  const botLabelB = selectedBotB ? botDisplayName(selectedBotB) : "Saved bot B";
  const [strategy, setStrategy] = useState(parsed.strategy);
  const [strategyB, setStrategyB] = useState(parsed.strategyB);
  const [parameters, setParameters] = useState<Record<string, string>>({});
  const [parametersB, setParametersB] = useState<Record<string, string>>({});
  const [executionEdits, setExecutionEdits] = useState<Record<string, string>>({});
  const [paramsOpen, setParamsOpen] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const next = readCompare(search);
    setMarketInput(next.q);
    setWalletAInput(next.a);
    setWalletBInput(next.b);
    setMode(next.vs);
    setBotId(next.bot);
    setBotIdB(next.botB);
    setStrategy(next.strategy);
    setStrategyB(next.strategyB);
  }, [search]);

  const catalog = useStrategies({ enabled: active && mode !== "bot" && mode !== "bots", chartSupportedOnly: true });
  const selectedStrategy = catalog.data?.strategies.find((item) => item.id === strategy);
  const selectedStrategyB = catalog.data?.strategies.find((item) => item.id === strategyB);
  const fields = selectedStrategy?.parameters ?? [];
  const fieldsB = selectedStrategyB?.parameters ?? [];
  const parameterRecord = parameterValues(fields, {
    ...Object.fromEntries(fields.map((field) => [field.key, parsed.params.get(`p.${field.key}`)])),
    ...parameters,
  });
  const parameterRecordB = parameterValues(fieldsB, {
    ...Object.fromEntries(fieldsB.map((field) => [field.key, parsed.params.get(`pb.${field.key}`)])),
    ...parametersB,
  });
  // One set of execution settings (x.<key>) applies to both sides; unset keys keep each
  // strategy family's own defaults on the server.
  const executionFields = catalog.data?.execution_fields ?? [];
  const executionInUrl = Object.fromEntries(executionFields.filter((field) => parsed.params.has(`x.${field.key}`))
    .map((field) => [field.key, parsed.params.get(`x.${field.key}`) ?? ""]));
  const executionChosen = { ...executionInUrl, ...executionEdits };
  const executionRecord = executionValues(executionFields, executionDefaults(selectedStrategy), executionChosen);
  const searchMarkets = useCallback(async (query: string) => {
    if (mode === "strategies") {
      const data = await api<{ markets: { slug: string; label: string }[] }>(`/markets?q=${encodeURIComponent(query)}&strategy=${encodeURIComponent(strategy)}`);
      return { markets: data.markets.map((market) => ({ slug: market.slug, title: market.label })) };
    }
    if (mode === "bots") {
      if (!botId || !botIdB || botId === botIdB || !bots.signedIn) return { markets: [] };
      const [left, right] = await Promise.all([
        apiClient.searchBotReplayMarkets(botId, query),
        apiClient.searchBotReplayMarkets(botIdB, query),
      ]);
      const rightSlugs = new Set((right.markets || []).map((market: { slug: string }) => market.slug));
      return { markets: (left.markets || []).filter((market: { slug: string }) => rightSlugs.has(market.slug)) };
    }
    const walletA = parseWalletAddress(walletAInput);
    if (!walletA) return { markets: [] };
    if (mode === "bot") {
      if (!botId || !bots.signedIn) return { markets: [] };
      const [traderMarkets, botMarkets] = await Promise.all([
        apiClient.searchTraderReplayMarkets(walletA, query),
        apiClient.searchBotReplayMarkets(botId),
      ]);
      const botSlugs = new Set(botMarkets.markets.map((market: { slug: string }) => market.slug));
      return { markets: (traderMarkets.markets || []).filter((market: { slug: string }) => botSlugs.has(market.slug)) };
    }
    const traderA = await apiClient.searchTraderReplayMarkets(walletA, query);
    const marketsA = traderA.markets || [];
    if (mode !== "trader") return { markets: marketsA };
    const walletB = parseWalletAddress(walletBInput);
    if (!walletB || walletA === walletB) return { markets: [] };
    const traderB = await apiClient.searchTraderReplayMarkets(walletB, query);
    const slugsB = new Set((traderB.markets || []).map((market: { slug: string }) => market.slug));
    return { markets: marketsA.filter((market: { slug: string }) => slugsB.has(market.slug)) };
  }, [mode, strategy, walletAInput, walletBInput, botId, botIdB, bots.signedIn]);

  const apply = (next: {
    slug?: string;
    slugs?: string[];
    a?: string;
    b?: string;
    bot?: string;
    botB?: string;
    vs?: CompareMode;
    strategy?: string;
    strategyB?: string;
    q?: string;
    parameterValues?: Record<string, string>;
    parameterValuesB?: Record<string, string>;
  }) => {
    const slugs = next.slugs ?? (next.slug === undefined ? parsed.slugs : next.slug ? [next.slug] : []);
    const a = parseWalletAddress(next.a ?? walletAInput);
    const b = parseWalletAddress(next.b ?? walletBInput);
    const vs = next.vs ?? mode;
    const qs = new URLSearchParams();
    for (const slug of slugs) qs.append("slug", slug);
    qs.set("vs", vs);
    if (vs === "trader") {
      if (a) qs.set("a", a);
      if (b) qs.set("b", b);
    } else if (vs === "bot") {
      if (a) qs.set("a", a);
      if (next.bot ?? botId) qs.set("bot", next.bot ?? botId);
    } else if (vs === "bots") {
      if (next.bot ?? botId) qs.set("bot", next.bot ?? botId);
      if (next.botB ?? botIdB) qs.set("bot_b", next.botB ?? botIdB);
    } else if (vs === "strategies") {
      qs.set("strategy", next.strategy ?? strategy);
      qs.set("strategy_b", next.strategyB ?? strategyB);
      const values = next.parameterValues ?? parameterRecord;
      const valuesB = next.parameterValuesB ?? parameterRecordB;
      for (const [key, value] of Object.entries(values)) qs.set(`p.${key}`, String(value));
      for (const [key, value] of Object.entries(valuesB)) qs.set(`pb.${key}`, String(value));
      for (const [key, value] of Object.entries(executionChosen)) qs.set(`x.${key}`, String(value));
    } else {
      if (a) qs.set("a", a);
      const strategyId = next.strategy ?? strategy;
      qs.set("strategy", strategyId);
      const values = next.parameterValues ?? parameterRecord;
      for (const [key, value] of Object.entries(values)) qs.set(`p.${key}`, String(value));
      for (const [key, value] of Object.entries(executionChosen)) qs.set(`x.${key}`, String(value));
    }
    const typed = next.q ?? "";
    if (typed && !slugs.includes(typed)) qs.set("q", typed);
    navigate(qs.toString() ? `/replay/compare?${qs}` : "/replay/compare");
  };

  const setSlug = (slug: string) => {
    const slugs = parsed.slugs.includes(slug)
      ? parsed.slugs.filter((item) => item !== slug)
      : [...parsed.slugs, slug];
    apply({ slugs, q: "" });
    setMarketInput("");
  };

  const submitForm = () => {
    setError("");
    const typed = parseMarketInput(marketInput);
    const slugs = isCryptoMinuteSlug(typed) && !parsed.slugs.includes(typed)
      ? [...parsed.slugs, typed] : parsed.slugs;
    const a = parseWalletAddress(walletAInput);
    const b = parseWalletAddress(walletBInput);
    if (mode === "bots") {
      if (!bots.signedIn) {
        setError("Sign in to compare your saved bots.");
        return;
      }
      if (!botId || !botIdB) {
        setError("Choose two saved bots to compare.");
        return;
      }
      if (botId === botIdB) {
        setError("Choose two different saved bots.");
        return;
      }
    }
    if (!slugs.length) {
      setError("Choose at least one crypto minute market.");
      return;
    }
    if (mode === "strategies") {
      apply({ slugs, vs: mode, strategy, strategyB, q: isCryptoMinuteSlug(typed) ? "" : marketInput });
      return;
    }
    if (mode === "bots") {
      apply({ slugs, bot: botId, botB: botIdB, vs: mode, q: isCryptoMinuteSlug(typed) ? "" : marketInput });
      return;
    }
    if (!a) {
      setError("Enter a trader wallet to compare from.");
      return;
    }
    if (mode === "bot" && (!botId || !bots.signedIn)) {
      setError(bots.signedIn ? "Choose a saved bot to compare its actual fills." : "Sign in to compare your saved bots.");
      return;
    }
    if (mode === "trader") {
      if (!b) {
        setError("Enter a second trader wallet, or switch the right side to a strategy.");
        return;
      }
      if (a === b) {
        setError("Choose two different traders.");
        return;
      }
    }
    apply({ slugs, a, b, vs: mode, q: isCryptoMinuteSlug(typed) ? "" : marketInput });
  };

  const ready = parsed.vs === "strategies"
    ? Boolean(parsed.slugs.length && parsed.strategy && parsed.strategyB)
    : parsed.vs === "bots"
    ? Boolean(parsed.slugs.length && parsed.bot && parsed.botB && parsed.bot !== parsed.botB && bots.signedIn)
    : Boolean(parsed.slugs.length && parsed.a && (parsed.vs === "strategy" || (parsed.vs === "bot" ? parsed.bot && bots.signedIn : parsed.b)));

  return (
    <div className="space-y-6">
      <div className="max-w-7xl mx-auto px-3 sm:px-6 lg:px-8 space-y-4">
        <form
          className="rounded-xl border p-4 space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            submitForm();
          }}
        >
          <div className="grid lg:grid-cols-3 gap-3">
            {mode === "bots" ? (
              <BotReplaySelector bots={bots} value={botId} label="Saved bot A" testId="select-compare-bot-a" onChange={(id) => {
                setBotId(id);
                setMarketInput("");
                apply({ bot: id, slug: "", q: "" });
              }} />
            ) : mode === "strategies" ? (
              <label className="space-y-1.5">
                <FieldLabel>Strategy A</FieldLabel>
                <select
                  aria-label="Strategy A"
                  className={SELECT_CLASS}
                  value={strategy}
                  onChange={(event) => {
                    setStrategy(event.target.value);
                    setParameters({});
                  }}
                  data-testid="select-compare-strategy-a"
                >
                  {catalog.data?.strategies.map((item) => (
                    <option key={item.id} value={item.id}>{item.name}</option>
                  ))}
                </select>
              </label>
            ) : (
              <WalletField
                label="Trader A"
                value={walletAInput}
                onChange={setWalletAInput}
                testId="input-compare-wallet-a"
              />
            )}
            <label className="space-y-1.5">
              <FieldLabel>Compare against</FieldLabel>
              <select
                aria-label="Compare against"
                className={SELECT_CLASS}
                value={mode}
                onChange={(event) => {
                  const next = event.target.value as CompareMode;
                  setMode(next);
                }}
                data-testid="select-compare-mode"
              >
                <option value="trader">Trader vs trader</option>
                <option value="strategies">Strategy vs strategy</option>
                <option value="strategy">Trader vs strategy</option>
                <option value="bot">Trader vs saved bot</option>
                <option value="bots">Saved bot vs saved bot</option>
              </select>
            </label>
            {mode === "trader" ? (
              <WalletField
                label="Trader B"
                value={walletBInput}
                onChange={setWalletBInput}
                testId="input-compare-wallet-b"
              />
            ) : mode === "bots" ? (
              <BotReplaySelector bots={bots} value={botIdB} label="Saved bot B" testId="select-compare-bot-b" onChange={(id) => {
                setBotIdB(id);
                setMarketInput("");
                apply({ botB: id, slug: "", q: "" });
              }} />
            ) : mode === "bot" ? (
              <BotReplaySelector bots={bots} value={botId} onChange={(id) => {
                setBotId(id);
                setMarketInput("");
                apply({ bot: id, slug: "", q: "" });
              }} />
            ) : (
              <label className="space-y-1.5">
                <FieldLabel>{mode === "strategies" ? "Strategy B" : "Strategy"}</FieldLabel>
                <select
                  aria-label={mode === "strategies" ? "Strategy B" : "Strategy"}
                  className={SELECT_CLASS}
                  value={mode === "strategies" ? strategyB : strategy}
                  onChange={(event) => {
                    if (mode === "strategies") {
                      setStrategyB(event.target.value);
                      setParametersB({});
                    } else {
                      setStrategy(event.target.value);
                      setParameters({});
                    }
                  }}
                  data-testid={mode === "strategies" ? "select-compare-strategy-b" : "select-compare-strategy"}
                >
                  {catalog.data?.strategies.map((item) => (
                    <option key={item.id} value={item.id}>{item.name}</option>
                  ))}
                </select>
              </label>
            )}
          </div>

          <div className="flex flex-col gap-3 lg:flex-row lg:items-end">
            <div className="flex-1 space-y-1.5">
              <FieldLabel>Market</FieldLabel>
              <ReplayMarketSearch
                value={marketInput}
                onChange={setMarketInput}
                onToggle={setSlug}
                selectedSlugs={parsed.slugs}
                showChips={false}
                searchMarkets={searchMarkets}
                searchKey={`compareMarkets:${mode}:${mode === "strategies" ? strategy : mode === "bots" ? botId : parseWalletAddress(walletAInput)}:${mode === "trader" ? parseWalletAddress(walletBInput) : mode === "bot" ? botId : mode === "bots" ? botIdB : ""}`}
                emptyMessage={mode === "bots"
                  ? (botId && botIdB && botId !== botIdB ? "No replayable markets shared by these bots." : "Choose two different saved bots to see shared markets.")
                  : mode === "bot"
                  ? (botId && parseWalletAddress(walletAInput) ? "No markets shared by this trader and saved bot." : "Enter a trader wallet and choose a saved bot to see shared markets.")
                  : mode === "strategies"
                  ? "No recorded markets match."
                  : mode === "trader"
                  ? (parseWalletAddress(walletAInput) && parseWalletAddress(walletBInput)
                    ? "No markets both traders traded."
                    : "Enter both trader wallets to see shared markets.")
                  : (parseWalletAddress(walletAInput)
                    ? "No matching markets this trader traded."
                    : "Enter a trader wallet to search markets.")}
                placeholder={mode === "bots" ? "Search markets shared by both bots" : mode === "bot" ? "Search markets shared by this trader and bot" : mode === "strategies" ? "Search recorded markets or paste a slug" : mode === "trader" ? "Search markets both traders traded" : "Search this trader's markets"}
                inputClassName="font-mono"
                testId="input-compare-market"
              />
            </div>
            {(mode === "strategy" || mode === "strategies") && (
              <Button
                type="button"
                variant="outline"
                className="shrink-0"
                onClick={() => setParamsOpen(true)}
                data-testid="button-compare-edit-params"
              >
                <Pencil className="h-4 w-4" />
                Edit params
              </Button>
            )}
            <Button type="submit" className="lg:w-32 shrink-0" data-testid="button-compare-load">
              <LineChart className="h-4 w-4" />
              Compare
            </Button>
          </div>

          <ReplaySelectedMarkets slugs={parsed.slugs} onToggle={setSlug} />
          {mode === "strategy" && selectedStrategy && (
            <p className="text-sm text-muted-foreground">{selectedStrategy.description}</p>
          )}
          {mode === "strategies" && (selectedStrategy || selectedStrategyB) && (
            <p className="text-sm text-muted-foreground">
              {[selectedStrategy?.description, selectedStrategyB?.description].filter(Boolean).join(" · ")}
            </p>
          )}
          {(error || (mode !== "bot" && mode !== "bots" && catalog.error)) && <p role="alert" className="text-sm text-destructive">{error || String(catalog.error)}</p>}
        </form>

        <Dialog open={paramsOpen} onOpenChange={setParamsOpen}>
          <DialogContent className="max-w-3xl max-h-[85vh] overflow-y-auto">
            <DialogHeader>
              <DialogTitle>Strategy and execution settings</DialogTitle>
              <DialogDescription className="sr-only">
                Starts from each strategy&apos;s defaults. Compare uses these values.
              </DialogDescription>
            </DialogHeader>
            {mode === "strategies" ? (
              <div className="grid gap-6 lg:grid-cols-2">
                <div className="space-y-2">
                  <p className="text-sm font-medium">{selectedStrategy?.name ?? "Strategy A"}</p>
                  <StrategyParameterFields
                    fields={fields}
                    values={parameterRecord}
                    onChange={(key, value) => setParameters((old) => ({ ...old, [key]: value }))}
                  />
                  {!fields.length && <p className="text-sm text-muted-foreground">No parameters.</p>}
                </div>
                <div className="space-y-2">
                  <p className="text-sm font-medium">{selectedStrategyB?.name ?? "Strategy B"}</p>
                  <StrategyParameterFields
                    fields={fieldsB}
                    values={parameterRecordB}
                    onChange={(key, value) => setParametersB((old) => ({ ...old, [key]: value }))}
                  />
                  {!fieldsB.length && <p className="text-sm text-muted-foreground">No parameters.</p>}
                </div>
              </div>
            ) : (
              <div className="space-y-2">
                <p className="text-sm font-medium">{selectedStrategy?.name ?? "Strategy"}</p>
                <StrategyParameterFields
                  fields={fields}
                  values={parameterRecord}
                  onChange={(key, value) => setParameters((old) => ({ ...old, [key]: value }))}
                />
                {!fields.length && <p className="text-sm text-muted-foreground">No parameters.</p>}
              </div>
            )}
            <ExecutionSettingsFields
              fields={executionFields}
              values={executionRecord}
              onChange={(key, value) => setExecutionEdits((old) => ({ ...old, [key]: value }))}
              gridClassName="gap-4 lg:grid-cols-2"
            />
            <DialogFooter>
              <Button type="button" onClick={() => setParamsOpen(false)} data-testid="button-compare-params-done">
                Done
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>

      </div>

      <div className="px-4 sm:px-6 lg:px-8 2xl:px-12 space-y-8">
        {!ready ? (
          <div className="max-w-7xl mx-auto rounded-xl border border-border bg-card p-8 text-sm text-muted-foreground">
            {mode === "bots"
              ? "Choose two different saved bots and at least one market they both filled."
              : mode === "strategies"
              ? "Choose two strategies and one or more markets to compare them on the same books."
              : "Enter a trader, select one or more markets, then compare against another wallet, a saved bot, or a strategy on those markets."}
          </div>
        ) : parsed.slugs.map((slug) => (
          <CompareMarketSection
            key={`${parsed.vs}:${slug}`}
            config={parsed}
            slug={slug}
            active={active}
            botLabel={botLabel}
            botLabelB={botLabelB}
            signedIn={bots.signedIn}
          />
        ))}
      </div>
    </div>
  );
}
