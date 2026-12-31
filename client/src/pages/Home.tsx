import React, { useState, useRef, useEffect } from "react";
import { Link, useLocation } from "wouter";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import Navbar from "@/components/Navbar";
import apiClient from "@/lib/apiClient";
import { parseWalletAddress } from "@/lib/wallet";
import { cn } from "@/lib/classNames";
import {
  Search,
  ArrowRight,
  Command,
  Clock,
  Wallet,
  ChevronRight,
  Loader2,
  Activity,
  LineChart,
  Users,
  Bot,
  Zap,
} from "lucide-react";

type RecentProfile = { id: string; name: string; avatar: string | null };

const FEATURES = [
  { icon: Activity, label: "Live markets", desc: "Prices for the current crypto markets", href: "/markets" },
  { icon: LineChart, label: "Past markets", desc: "Run a past market again and compare results", href: "/replay/strategy" },
  { icon: Users, label: "Traders", desc: "See who made or lost money", href: "/traders" },
  { icon: Bot, label: "Trading bots", desc: "Practice bots and real bots, with fees shown separately", href: "/bots" },
];

function formatPnl(value: number): string {
  const sign = value >= 0 ? "+" : "-";
  return `${sign}$${Math.abs(value).toLocaleString(undefined, {
    maximumFractionDigits: 0,
  })}`;
}

function RecentRow({
  profile,
  onClick,
}: {
  profile: RecentProfile;
  onClick: () => void;
}) {
  const { data, isLoading } = useQuery<{ realizedPnl?: number | string }>({
    queryKey: ["trader", profile.id],
    queryFn: () => apiClient.getTrader(profile.id),
    enabled: !!profile.id,
  });

  const pnl =
    data && data.realizedPnl !== undefined && data.realizedPnl !== null
      ? Number(data.realizedPnl)
      : null;

  return (
    <button
      data-testid={`row-recent-${profile.id}`}
      onClick={onClick}
      className="group flex items-center justify-between gap-3 p-4 sm:p-5 border-b border-border last:border-0 hover-elevate transition-colors cursor-pointer text-left"
    >
      <div className="flex items-center gap-4 min-w-0">
        <div className="w-10 h-10 rounded bg-muted/60 border border-border flex items-center justify-center overflow-hidden flex-shrink-0">
          {profile.avatar ? (
            <img
              src={profile.avatar}
              alt={profile.name}
              className="h-full w-full object-cover"
            />
          ) : (
            <Wallet className="w-4 h-4 text-muted-foreground" />
          )}
        </div>
        <div className="min-w-0">
          <div className="font-mono text-sm text-foreground truncate">
            {profile.id.slice(0, 6)}…{profile.id.slice(-4)}
          </div>
          {!profile.name.startsWith("0x") && (
            <div className="text-xs text-muted-foreground truncate">
              @{profile.name}
            </div>
          )}
        </div>
      </div>
      <div className="flex items-center gap-4 flex-shrink-0">
        <div className="text-right">
          <div className="text-[10px] uppercase tracking-wider text-muted-foreground/70">
            Realized P&L
          </div>
          {isLoading ? (
            <div className="ml-auto h-4 w-16 rounded bg-muted/60 animate-pulse" />
          ) : pnl === null ? (
            <div className="font-mono text-sm text-muted-foreground">—</div>
          ) : (
            <div
              className={cn(
                "font-mono text-sm font-medium",
                pnl >= 0 ? "text-emerald-500" : "text-rose-500"
              )}
              data-testid={`text-recent-pnl-${profile.id}`}
            >
              {formatPnl(pnl)}
            </div>
          )}
        </div>
        <ChevronRight className="w-4 h-4 text-muted-foreground flex-shrink-0" />
      </div>
    </button>
  );
}

export default function Home() {
  const [recentProfiles, setRecentProfiles] = useState<RecentProfile[]>([]);
  const [searchValue, setSearchValue] = useState("");
  const [isFocused, setIsFocused] = useState(false);
  const [isSearching, setIsSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const [, navigate] = useLocation();
  const queryClient = useQueryClient();
  useEffect(() => {
    const stored = localStorage.getItem("recentProfiles");
    if (stored) {
      try {
        const parsed = JSON.parse(stored);
        const profiles: RecentProfile[] = Array.isArray(parsed)
          ? parsed.filter(
              (profile): profile is RecentProfile =>
                !!profile &&
                typeof profile.id === "string" &&
                profile.id.startsWith("0x") &&
                typeof profile.name === "string"
            )
          : [];
        setRecentProfiles(profiles);
      } catch (e) {
        console.error("Failed to parse recent profiles:", e);
      }
    }
  }, []);

  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        inputRef.current?.focus();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, []);

  const handleAnalyze = async () => {
    const query = searchValue.trim();
    if (!query) {
      setSearchError("Enter a trader name or address");
      return;
    }
    setIsSearching(true);
    setSearchError(null);

    const wallet = parseWalletAddress(query);
    if (wallet) {
      try {
        await Promise.all([
          queryClient.fetchQuery({
            queryKey: ["trader", wallet],
            queryFn: () => apiClient.getTrader(wallet),
          }),
          queryClient.fetchQuery({
            queryKey: ["traderPositions", wallet, "active"],
            queryFn: () => apiClient.getTraderPositions(wallet, "active"),
          }),
          queryClient.fetchQuery({
            queryKey: ["traderPositions", wallet, "closed"],
            queryFn: () => apiClient.getTraderPositions(wallet, "closed"),
          }),
        ]);
        navigate(`/trader/${wallet}`);
      } catch (error) {
        console.error("Search error:", error);
        setSearchError("Could not find that trader. Check the name or address and try again.");
      } finally {
        setIsSearching(false);
      }
      return;
    }
    try {
      navigate(`/search?q=${encodeURIComponent(query)}`);
    } finally {
      setIsSearching(false);
    }
  };

  const handleKeyPress = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter") {
      e.preventDefault();
      handleAnalyze();
    }
  };

  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />

      {/* Subtle background glow */}
      <div className="relative">
        <div className="pointer-events-none absolute top-0 left-1/2 -translate-x-1/2 w-full max-w-4xl h-[420px] opacity-60">
          <div className="absolute inset-0 bg-[radial-gradient(ellipse_at_top,hsl(var(--primary)/0.12)_0%,transparent_55%)]" />
        </div>

        <main className="relative z-10 max-w-5xl mx-auto px-3 sm:px-6 pt-6 sm:pt-10 pb-20">
          {/* Hero */}
          <div className="flex flex-col items-center text-center w-full mb-14 sm:mb-20">
            <img
              src="/polymatrix-horizental.png"
              alt="PolyMatrix"
              className="h-[7.5rem] sm:h-36 w-auto mb-8"
              data-testid="img-hero-logo"
            />

            <h1 className="text-4xl sm:text-6xl font-semibold tracking-tighter text-foreground mb-8 leading-[1.05]">
              See live prices and trader results.
            </h1>

            <div className="flex flex-wrap items-center justify-center gap-2 mb-8">
              <button
                onClick={() => navigate("/markets")}
                className="h-10 px-5 rounded-lg bg-foreground text-background text-sm font-medium hover:bg-foreground/90 transition-colors flex items-center gap-2"
                data-testid="button-hero-markets"
              >
                Open live markets <ArrowRight className="w-4 h-4" />
              </button>
              <button
                onClick={() => navigate("/replay/strategy")}
                className="h-10 px-5 rounded-lg border border-border text-sm font-medium text-foreground hover:bg-muted/50 transition-colors"
                data-testid="button-hero-research"
              >
                Test a past market
              </button>
            </div>

            {/* Hero search */}
            <div className="w-full max-w-3xl relative group">
              <div
                className={`absolute -inset-[1px] bg-gradient-to-r from-primary/40 via-primary/20 to-primary/40 rounded-xl opacity-0 blur-[2px] transition-all duration-500 ${
                  isFocused ? "opacity-100" : "group-hover:opacity-50"
                }`}
              />
              <div
                className={`relative flex items-center bg-card border transition-all duration-300 rounded-xl overflow-hidden shadow-lg ${
                  isFocused ? "border-primary/50" : "border-border"
                }`}
              >
                <div className="pl-4 sm:pl-5 pr-2 sm:pr-3 text-muted-foreground">
                  <Search className="w-5 h-5" />
                </div>
                <input
                  ref={inputRef}
                  data-testid="input-hero-search"
                  type="text"
                  placeholder="Trader name or address"
                  className="flex-1 bg-transparent border-none outline-none py-4 sm:py-5 px-1 sm:px-2 text-foreground placeholder:text-muted-foreground/60 font-mono text-sm sm:text-[15px] w-full"
                  value={searchValue}
                  onChange={(e) => {
                    setSearchValue(e.target.value);
                    if (searchError) setSearchError(null);
                  }}
                  onKeyDown={handleKeyPress}
                  onFocus={() => setIsFocused(true)}
                  onBlur={() => setIsFocused(false)}
                  spellCheck={false}
                  autoComplete="off"
                />
                <div className="pr-2">
                  <button
                    data-testid="button-analyze"
                    onClick={handleAnalyze}
                    disabled={isSearching}
                    className="bg-foreground text-background hover:bg-foreground/90 transition-all px-4 sm:px-6 py-2.5 rounded-lg font-medium text-sm flex items-center gap-2 disabled:opacity-60"
                  >
                    {isSearching ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : (
                      <>
                        <span className="hidden sm:inline">Look up</span>
                        <ArrowRight className="w-4 h-4" />
                      </>
                    )}
                  </button>
                </div>
              </div>

              {searchError ? (
                <p
                  data-testid="text-search-error"
                  className="absolute top-full left-0 right-0 mt-4 text-xs text-destructive"
                >
                  {searchError}
                </p>
              ) : (
                <div className="absolute top-full left-0 right-0 mt-4 hidden sm:flex items-center justify-center gap-6 text-[11px] font-mono text-muted-foreground">
                  <span className="flex items-center gap-1.5">
                    <kbd className="bg-card px-1.5 py-0.5 rounded border border-border flex items-center gap-0.5">
                      <Command className="w-3 h-3" /> K
                    </kbd>
                    to focus
                  </span>
                  <span className="flex items-center gap-1.5">
                    <kbd className="bg-card px-1.5 py-0.5 rounded border border-border">Enter</kbd>
                    to look up
                  </span>
                </div>
              )}
            </div>
          </div>

          {/* Stacked panels */}
          <div className="w-full flex flex-col gap-6 mt-8 sm:mt-16">
            {/* Recently Analyzed */}
            <div className="flex flex-col bg-card/50 rounded-xl border border-border overflow-hidden">
              <div className="flex items-center justify-between gap-2 px-5 py-4 border-b border-border bg-card">
                <h2 className="text-[13px] font-medium text-foreground flex items-center gap-2 uppercase tracking-wider">
                  <Clock className="w-3.5 h-3.5 text-muted-foreground" />
                  Recently Analyzed
                </h2>
              </div>

              {recentProfiles.length > 0 ? (
                <div className="flex flex-col">
                  {recentProfiles.map((profile) => (
                    <RecentRow
                      key={profile.id}
                      profile={profile}
                      onClick={() => navigate(`/trader/${profile.id}`)}
                    />
                  ))}
                </div>
              ) : (
                <div className="flex flex-col items-center justify-center text-center px-6 py-12 gap-2">
                  <Wallet className="w-6 h-6 text-muted-foreground/60" />
                  <p className="text-sm text-muted-foreground">
                    No traders analyzed yet
                  </p>
                </div>
              )}
            </div>

            {/* What you get */}
            <div className="flex flex-col bg-card/50 rounded-xl border border-border overflow-hidden">
              <div className="flex items-center gap-2 px-5 py-4 border-b border-border bg-card">
                <h2 className="text-[13px] font-medium text-foreground flex items-center gap-2 uppercase tracking-wider">
                  <Zap className="w-3.5 h-3.5 text-muted-foreground" />
                  What PolyMatrix Does
                </h2>
              </div>
              <ul className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 p-2 gap-2">
                {FEATURES.map(({ icon: Icon, label, desc, href }) => (
                  <li
                    key={label}
                    role="link"
                    tabIndex={0}
                    onClick={() => navigate(href)}
                    onKeyDown={(e) => { if (e.key === "Enter") navigate(href); }}
                    className="flex items-start gap-3 rounded-lg p-3 bg-muted/30 border border-border cursor-pointer hover:bg-muted/60 transition-colors"
                    data-testid={`link-feature-${href.slice(1).replace(/\//g, "-")}`}
                  >
                    <Icon className="w-4 h-4 text-primary mt-0.5 flex-shrink-0" />
                    <div className="min-w-0">
                      <div className="text-[13px] font-medium text-foreground">{label}</div>
                      <div className="text-xs text-muted-foreground">{desc}</div>
                    </div>
                  </li>
                ))}
              </ul>
            </div>

            {/* Disclaimer */}
            <div className="rounded-xl border border-border bg-card/50 px-5 py-4">
              <p className="text-[11px] uppercase tracking-widest text-muted-foreground font-medium mb-1.5">
                Disclaimer
              </p>
              <p className="text-sm text-muted-foreground leading-relaxed">
                PolyMatrix is a research tool for crypto up-or-down markets and Fed markets. Nothing on this
                site is financial advice. Replay and paper-bot results use recorded or simulated fills, so real
                trading results can be lower.
              </p>
              <nav aria-label="Pricing, terms, and privacy" className="flex gap-4 mt-3 text-sm">
                <Link href="/pricing" className="underline underline-offset-2">Pricing</Link>
                <Link href="/terms" className="underline underline-offset-2">Terms</Link>
                <Link href="/privacy" className="underline underline-offset-2">Privacy</Link>
              </nav>
            </div>
          </div>
        </main>
      </div>
    </div>
  );
}
