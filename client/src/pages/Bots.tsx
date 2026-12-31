import { useCallback, useEffect, useState } from "react";
import { useLocation } from "wouter";
import Navbar from "@/components/Navbar";
import StrategiesPanel from "@/components/StrategiesPanel";
import BotLeaderboard from "@/components/BotLeaderboard";
import BotPerformance from "@/components/BotPerformance";
import BotAnalysis from "@/components/BotAnalysis";
import ProbesPanel from "@/components/ProbesPanel";
import ScorecardPanel from "@/components/ScorecardPanel";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import LoginRequired from "@/components/LoginRequired";
import { useSignedIn } from "@/lib/authSession";

type Tab = "bots" | "leaderboard" | "analysis" | "performance" | "probes" | "scorecard";

export default function Bots() {
  const isAuthenticated = useSignedIn();
  // The tab is in the URL: /bots, /bots/leaderboard, /bots/analysis, /bots/performance, /bots/probes or /bots/scorecard.
  const [location, navigate] = useLocation();
  const tab: Tab = location.startsWith("/bots/leaderboard")
    ? "leaderboard"
    : location.startsWith("/bots/performance") ? "performance"
    : location.startsWith("/bots/analysis") ? "analysis"
    : location.startsWith("/bots/probes") ? "probes"
    : location.startsWith("/bots/scorecard") ? "scorecard" : "bots";
  const setTab = useCallback((next: Tab) => navigate(next === "bots" ? "/bots" : `/bots/${next}`), [navigate]);
  const [focusBotId, setFocusBotId] = useState<string | null>(null);
  const clearFocus = useCallback(() => setFocusBotId(null), []);
  const [actionsTarget, setActionsTarget] = useState<HTMLDivElement | null>(null);
  const openBot = useCallback((id: string) => {
    setFocusBotId(id);
    setTab("bots");
  }, [setTab]);


  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      {isAuthenticated === false ? (
        <LoginRequired
          title="Log in to see your bots"
        />
      ) : isAuthenticated ? (
        <div className="mx-auto min-w-0 max-w-7xl overflow-x-clip px-3 pt-3 pb-4 sm:overflow-visible sm:px-6 space-y-3">
          <div className="flex min-w-0 items-center gap-1">
            <h1 className="sr-only">Bots</h1>
            <Tabs value={tab} onValueChange={(value) => setTab(value as Tab)} className="min-w-0 flex-1 sm:flex-none">
              <TabsList className="w-full min-w-0 max-w-full sm:w-auto">
                <TabsTrigger className="max-sm:flex-none max-sm:px-2 max-sm:text-[13px]" value="bots" data-testid="tab-bots-list">Bots</TabsTrigger>
                <TabsTrigger className="max-sm:flex-none max-sm:px-2 max-sm:text-[13px]" value="leaderboard" data-testid="tab-bots-leaderboard">Leaderboard</TabsTrigger>
                <TabsTrigger className="max-sm:flex-none max-sm:px-2 max-sm:text-[13px]" value="analysis" data-testid="tab-bots-analysis">Analysis</TabsTrigger>
                <TabsTrigger className="max-sm:flex-none max-sm:px-2 max-sm:text-[13px]" value="performance" data-testid="tab-bots-performance">Performance</TabsTrigger>
                <TabsTrigger className="max-sm:flex-none max-sm:px-2 max-sm:text-[13px]" value="probes" data-testid="tab-bots-probes">Probes</TabsTrigger>
                <TabsTrigger className="max-sm:flex-none max-sm:px-2 max-sm:text-[13px]" value="scorecard" data-testid="tab-bots-scorecard">Scorecard</TabsTrigger>
              </TabsList>
            </Tabs>
            <div ref={setActionsTarget} className={tab === "bots" ? "ml-auto shrink-0" : "hidden"} />
          </div>
          {/* The bot list stays mounted, so the selected bot is kept when the tab changes. */}
          <div className={tab === "bots" ? "" : "hidden"}>
            <StrategiesPanel enabled focusBotId={focusBotId} onFocusHandled={clearFocus} actionsTarget={actionsTarget} />
          </div>
          {tab === "leaderboard" && <BotLeaderboard enabled onOpenBot={openBot} />}
          {tab === "analysis" && <BotAnalysis enabled />}
          {tab === "performance" && <BotPerformance enabled />}
          {tab === "probes" && <ProbesPanel enabled />}
          {tab === "scorecard" && <ScorecardPanel enabled />}
        </div>
      ) : null}
    </div>
  );
}
