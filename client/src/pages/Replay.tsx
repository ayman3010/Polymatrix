import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useLocation, useSearch } from "wouter";
import { LineChart } from "lucide-react";
import Navbar from "@/components/Navbar";
import SwipePages from "@/components/SwipePages";
import ResearchGlossary from "@/components/ResearchGlossary";
import ReplayMarketSearch, {
  isCryptoMinuteSlug,
  parseMarketInput,
  parseReplaySlugs,
  ReplaySelectedMarkets,
  toggleReplaySlug,
  WalletField,
} from "@/components/ReplayMarketSearch";
import { BotMarketReplayChart, BotReplaySelector, useReplayBots } from "@/components/BotReplay";
import apiClient from "@/lib/apiClient";
import TraderMarketReplay from "@/components/TraderMarketReplay";
import Backtesting from "@/pages/Backtesting";
import BatchSimulation from "@/components/BatchSimulation";
import ReplayCompare from "@/components/ReplayCompare";
import ModelReplay from "@/components/ModelReplay";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useCachedSearch } from "@/hooks/useCachedSearch";
import { parseWalletAddress } from "@/lib/wallet";
import { FieldLabel, SELECT_CLASS } from "@/components/StrategyParameterFields";

const RESEARCH_TABS = ["replay", "compare", "strategy", "simulate", "models"];
const TAB_PATHS: Record<string, string> = {
  simulate: "/replay/simulate",
  strategy: "/replay/strategy",
  compare: "/replay/compare",
  models: "/replay/models",
  replay: "/replay",
};

function readParams(search = window.location.search) {
  const params = new URLSearchParams(search.startsWith("?") ? search.slice(1) : search);
  return {
    bot: (params.get("bot") || "").trim(),
    source: params.has("bot") || params.get("source") === "bot" ? "bot" : "wallet",
    wallet: (params.get("wallet") || "").trim(),
    slugs: parseReplaySlugs(params.getAll("slug")),
    q: (params.get("q") || "").trim(),
  };
}

function tabFromPath(location: string, search: string) {
  if (location.startsWith("/replay/simulate") || (location.startsWith("/replay/strategy") && new URLSearchParams(search).get("tab") === "simulate")) return "simulate";
  if (location.startsWith("/replay/compare")) return "compare";
  if (location.startsWith("/replay/models")) return "models";
  return location.startsWith("/replay/strategy") || location.startsWith("/replay/backtesting")
    ? "strategy"
    : "replay";
}

function TraderReplayPanel({ active }: { active: boolean }) {
  const search = useCachedSearch(active);
  const [, navigate] = useLocation();
  const initial = readParams(search);
  const [chartsPerRow, setChartsPerRow] = useState(() => {
    const saved = localStorage.getItem("replayChartsPerRow");
    return saved && ["1", "2", "3"].includes(saved) ? saved : "auto";
  });
  const chartGridClassName = chartsPerRow === "1" ? "grid-cols-1"
    : chartsPerRow === "2" ? "grid-cols-1 md:grid-cols-2"
    : chartsPerRow === "3" ? "grid-cols-1 md:grid-cols-3"
    : "grid-cols-[repeat(auto-fit,minmax(min(100%,620px),1fr))]";
  const [source, setSource] = useState(initial.source);
  const [botId, setBotId] = useState(initial.bot);
  const bots = useReplayBots(active && source === "bot");
  const [walletInput, setWalletInput] = useState(initial.wallet);
  const [marketInput, setMarketInput] = useState(initial.q);
  const [wallet, setWallet] = useState(parseWalletAddress(initial.wallet));
  const [slugs, setSlugs] = useState(initial.slugs);
  const [query, setQuery] = useState(initial.q);
  const [error, setError] = useState<string | null>(
    initial.wallet && !parseWalletAddress(initial.wallet) ? "Enter a valid 0x wallet address." : null,
  );

  useEffect(() => {
    const next = readParams(search);
    const parsedWallet = parseWalletAddress(next.wallet);
    setSource(next.source);
    setBotId(next.bot);
    setWalletInput(next.wallet);
    setMarketInput(next.q);
    setWallet(parsedWallet);
    setSlugs(next.slugs);
    setQuery(next.q);
    setError(next.wallet && !parsedWallet ? "Enter a valid 0x wallet address." : null);
  }, [search]);

  const apply = (nextWallet: string, nextSlugs: string[], searchText: string, nextSource = source, nextBot = botId) => {
    const parsedWallet = parseWalletAddress(nextWallet);
    if (nextSource === "wallet" && nextWallet.trim() && !parsedWallet) {
      setError("Enter a valid 0x wallet address.");
      return;
    }
    const walletChanged = nextSource === "wallet" && Boolean(parsedWallet && wallet && parsedWallet !== wallet);
    const unique = parseReplaySlugs(walletChanged ? [] : nextSlugs);
    const typed = walletChanged ? "" : parseMarketInput(searchText);
    const qs = new URLSearchParams();
    if (nextSource === "bot") {
      if (nextBot) qs.set("bot", nextBot);
      else qs.set("source", "bot");
    } else if (parsedWallet) qs.set("wallet", parsedWallet);
    for (const slug of unique) qs.append("slug", slug);
    if (typed && !unique.includes(typed)) qs.set("q", typed);
    const nextSearch = qs.toString();
    setSlugs(unique);
    if (walletChanged) setMarketInput("");
    navigate(nextSearch ? `/replay?${nextSearch}` : "/replay");
  };

  const toggleSlug = (slug: string) => {
    apply(walletInput, toggleReplaySlug(slugs, slug), marketInput);
  };

  const searchBotMarkets = useCallback((text: string) => botId && bots.signedIn
    ? apiClient.searchBotReplayMarkets(botId, text)
    : Promise.resolve({ markets: [], message: "Choose a saved bot to search its filled markets." }), [botId, bots.signedIn]);

  return (
    <div className="space-y-6">
      <div className="max-w-7xl mx-auto px-3 sm:px-6 space-y-6">
        <form
          className="relative z-20 flex flex-col gap-3 overflow-visible lg:flex-row lg:items-end"
          onSubmit={(event) => {
            event.preventDefault();
            const typed = parseMarketInput(marketInput);
            apply(
              walletInput,
              isCryptoMinuteSlug(typed)
                ? slugs.includes(typed)
                  ? slugs
                  : toggleReplaySlug(slugs, typed)
                : slugs,
              isCryptoMinuteSlug(typed) ? "" : marketInput,
            );
          }}
        >
          <label className="space-y-1.5 lg:w-36">
            <FieldLabel>Replay source</FieldLabel>
            <select aria-label="Replay source" className={SELECT_CLASS} value={source}
              onChange={(event) => apply(parseWalletAddress(walletInput) || "", [], "", event.target.value)}>
              <option value="wallet">Trader wallet</option>
              <option value="bot">Saved bot</option>
            </select>
          </label>
          {source === "bot" ? (
            <BotReplaySelector value={botId} bots={bots} className="flex-1"
              onChange={(id) => apply(walletInput, [], "", "bot", id)} />
          ) : <WalletField
            label="Trader wallet"
            value={walletInput}
            onChange={setWalletInput}
            testId="input-replay-wallet"
            className="flex-1"
          />}
          <div className="flex-[1.4] space-y-1.5">
            <FieldLabel>Markets</FieldLabel>
            <ReplayMarketSearch
              traderId={source === "wallet" ? parseWalletAddress(walletInput) || wallet || undefined : undefined}
              searchMarkets={source === "bot" ? searchBotMarkets : undefined}
              searchKey={`botReplayMarkets:${botId}`}
              emptyMessage={source === "bot" ? "No saved fills match this market search." : undefined}
              value={marketInput}
              onChange={setMarketInput}
              onToggle={toggleSlug}
              selectedSlugs={slugs}
              showChips={false}
              placeholder="Search and click to add markets, or paste a slug"
              inputClassName="font-mono"
              testId="input-replay-market"
            />
          </div>
          <Button type="submit" className="lg:w-28 shrink-0" data-testid="button-replay-load">
            <LineChart className="h-4 w-4" />
            Load
          </Button>
        </form>
        <div className="flex flex-wrap items-start gap-3">
          <div className="min-w-0 flex-1"><ReplaySelectedMarkets slugs={slugs} onToggle={toggleSlug} /></div>
          <label className="hidden md:flex shrink-0 items-center gap-2 text-xs text-muted-foreground">
            Charts per row
            <select aria-label="Charts per row" value={chartsPerRow}
              className="h-8 rounded-lg border border-input bg-background px-2 text-foreground"
              onChange={(event) => {
                setChartsPerRow(event.target.value);
                localStorage.setItem("replayChartsPerRow", event.target.value);
              }}>
              <option value="auto">Auto</option>
              <option value="1">1</option>
              <option value="2">2</option>
              <option value="3">3</option>
            </select>
          </label>
        </div>

        {source === "wallet" && error && (
          <p className="text-sm text-destructive" role="alert">
            {error}
          </p>
        )}

        {source === "wallet" && wallet && (
          <div className="text-xs text-muted-foreground">
            <Link href={`/trader/${wallet}`} className="font-mono hover:text-foreground">
              {wallet}
            </Link>
          </div>
        )}
      </div>

      {source === "bot" ? (
        <div className="px-4 sm:px-6">
          {botId && bots.signedIn && slugs.length ? (
            <div className={`grid gap-4 ${chartGridClassName}`}>
              {slugs.map((slug) => <BotMarketReplayChart key={`${botId}:${slug}`} botId={botId} slug={slug}
                active={active} onRemove={() => toggleSlug(slug)} />)}
            </div>
          ) : <div className="max-w-7xl mx-auto border border-border bg-card p-8 text-sm text-muted-foreground">
            Choose a saved bot, then select one or more markets to replay its actual fills.
          </div>}
        </div>
      ) : wallet ? (
        <div className="px-4 sm:px-6">
          <TraderMarketReplay
            traderId={wallet}
            initialSlugs={slugs}
            initialQuery={query}
            showMarketPicker={false}
            chartGridClassName={chartGridClassName}
            onSlugsChange={(next) => apply(wallet, next, marketInput)}
          />
        </div>
      ) : (
        <div className="max-w-7xl mx-auto px-3 sm:px-6">
          <div className="border border-border bg-card p-8 text-sm text-muted-foreground">
            Enter a wallet, then click one or more markets to replay.
          </div>
        </div>
      )}
    </div>
  );
}

export default function Replay() {
  const [location, navigate] = useLocation();
  const search = useSearch();
  const tab = tabFromPath(location, search);
  const replayQuery = useRef("");
  const strategyQuery = useRef("");
  const simulateQuery = useRef("");
  const compareQuery = useRef("");
  const modelsQuery = useRef("");
  const queries = {
    simulate: simulateQuery,
    strategy: strategyQuery,
    compare: compareQuery,
    models: modelsQuery,
    replay: replayQuery,
  };
  if (tab === "simulate") simulateQuery.current = search;
  else if (tab === "strategy") strategyQuery.current = search;
  else if (tab === "compare") compareQuery.current = search;
  else if (tab === "models") modelsQuery.current = search;
  else replayQuery.current = search;

  const setTab = (next: string) => {
    if (next === tab) return;
    const qs = queries[next as keyof typeof queries].current;
    const path = TAB_PATHS[next] ?? "/replay";
    navigate(qs ? `${path}?${qs}` : path);
  };

  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      <div className="pt-0 pb-6 sm:pt-3 space-y-4">
        <div className="max-w-7xl mx-auto px-3 sm:px-6">
          <div className="space-y-3">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
              <div className="flex items-center gap-2">
                <h1 className="sr-only">Past markets</h1>
                <ResearchGlossary />
              </div>
              <Tabs value={tab} onValueChange={setTab} className="shrink-0">
                <TabsList id="research-tabs">
                  <TabsTrigger value="replay" data-testid="tab-replay-trader">
                    Trader
                  </TabsTrigger>
                  <TabsTrigger value="compare" data-testid="tab-replay-compare">
                    Compare
                  </TabsTrigger>
                  <TabsTrigger value="strategy" data-testid="tab-replay-strategy">
                    Strategy
                  </TabsTrigger>
                  <TabsTrigger value="simulate" data-testid="tab-replay-simulate">
                    Simulate
                  </TabsTrigger>
                  <TabsTrigger value="models" data-testid="tab-replay-models">
                    Models
                  </TabsTrigger>
                </TabsList>
              </Tabs>
            </div>
          </div>
        </div>

        {/* Phones: the five tools slide side by side with the finger. */}
        <SwipePages tabsId="research-tabs" keepMounted index={RESEARCH_TABS.indexOf(tab)} onIndexChange={(i) => setTab(RESEARCH_TABS[i])}>
          <TraderReplayPanel active={tab === "replay"} />
          <ReplayCompare active={tab === "compare"} />
          <Backtesting active={tab === "strategy"} />
          <BatchSimulation active={tab === "simulate"} />
          <ModelReplay active={tab === "models"} />
        </SwipePages>
      </div>
    </div>
  );
}
