import { useEffect, useRef, useState } from "react";
import { useLocation } from "wouter";
import { useQuery } from "@tanstack/react-query";
import { Search, X, Clock, Wallet, CalendarDays, BarChart3 } from "lucide-react";
import Navbar from "@/components/Navbar";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Skeleton } from "@/components/ui/skeleton";
import apiClient from "@/lib/apiClient";
import { useDebounce } from "@/hooks/useDebounce";
import { isWalletQuery, parseWalletAddress, shortenWallet } from "@/lib/wallet";

const RECENT_KEY = "app_recent_searches";
const MAX_RECENT = 12;

function readRecent(): string[] {
  try {
    const list = JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
    return Array.isArray(list) ? list.filter((q) => typeof q === "string") : [];
  } catch {
    return [];
  }
}

function writeRecent(list: string[]) {
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(list.slice(0, MAX_RECENT)));
  } catch {
    // Storage can be off in a private window; recent searches are a convenience only.
  }
}

type Row =
  | { kind: "trader"; key: string; name: string; wallet: string; avatar?: string }
  | { kind: "event"; key: string; title: string; slug: string }
  | { kind: "market"; key: string; title: string; slug: string };

function toRows(response: any): Row[] {
  const rows: Row[] = [];
  const profiles = response?.profiles || response?.users || [];
  for (const p of Array.isArray(profiles) ? profiles : []) {
    const wallet = parseWalletAddress(p.proxyWallet || p.walletAddress || p.wallet || p.address || "");
    if (!wallet) continue;
    rows.push({ kind: "trader", key: `t-${wallet}`, name: p.name || p.pseudonym || shortenWallet(wallet), wallet, avatar: p.profileImage });
  }
  for (const e of Array.isArray(response?.events) ? response.events : []) {
    const slug = e.slug || e.eventSlug;
    if (slug) rows.push({ kind: "event", key: `e-${slug}`, title: e.title, slug });
    for (const m of Array.isArray(e.markets) ? e.markets.slice(0, 3) : []) {
      if (m.slug && m.question && m.question !== e.title) rows.push({ kind: "market", key: `m-${m.slug}`, title: m.question, slug: m.slug });
    }
  }
  return rows;
}

// Phone search, like the X app: a full page with recent searches and live results.
export default function AppSearch() {
  const [, navigate] = useLocation();
  const [query, setQuery] = useState("");
  const [recent, setRecent] = useState<string[]>(readRecent);
  const inputRef = useRef<HTMLInputElement>(null);
  const debounced = useDebounce(query.trim(), 300);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  const wallet = isWalletQuery(debounced) ? parseWalletAddress(debounced) : null;
  const { data: rows, isFetching } = useQuery({
    queryKey: ["appSearch", debounced],
    queryFn: async () =>
      toRows(
        await apiClient.publicSearch(debounced, {
          limit_per_type: 8,
          search_profiles: true,
          search_tags: false,
          events_status: "active",
          keep_closed_markets: 0,
        }),
      ),
    enabled: debounced.length >= 2 && !wallet,
    staleTime: 60_000,
  });

  const remember = (q: string) => {
    const text = q.trim();
    if (!text) return;
    const next = [text, ...recent.filter((r) => r.toLowerCase() !== text.toLowerCase())];
    setRecent(next);
    writeRecent(next);
  };

  const open = (path: string) => {
    remember(query);
    navigate(path);
  };

  const removeRecent = (q: string) => {
    const next = recent.filter((r) => r !== q);
    setRecent(next);
    writeRecent(next);
  };

  const showResults = debounced.length >= 2;

  return (
    <div className="min-h-screen bg-background text-foreground">
      <div className="hidden md:block">
        <Navbar />
      </div>
      {/* Search header replaces the top bar on this page. */}
      <div className="sticky top-0 z-50 bg-background/95 backdrop-blur border-b border-border pt-[env(safe-area-inset-top)]">
        <form
          className="flex items-center gap-3 px-3 h-12"
          onSubmit={(e) => {
            e.preventDefault();
            if (wallet) open(`/trader/${wallet}`);
            else if (query.trim()) open(`/search?q=${encodeURIComponent(query.trim())}`);
          }}
        >
          <div className="flex-1 flex items-center gap-2 h-9 rounded-full bg-muted px-3">
            <Search className="h-4 w-4 text-muted-foreground shrink-0" />
            <input
              ref={inputRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search traders, wallets, markets"
              enterKeyHint="search"
              autoCapitalize="off"
              autoCorrect="off"
              className="flex-1 min-w-0 bg-transparent text-[15px] outline-none placeholder:text-muted-foreground"
              data-testid="input-app-search"
            />
            {query && (
              <button type="button" onClick={() => setQuery("")} aria-label="Clear" className="text-muted-foreground">
                <X className="h-4 w-4" />
              </button>
            )}
          </div>
          <button type="button" onClick={() => window.history.back()} className="text-[15px] font-medium" data-testid="button-search-cancel">
            Cancel
          </button>
        </form>
      </div>

      {!showResults ? (
        <section>
          {recent.length > 0 ? (
            <>
              <div className="flex items-center justify-between px-4 pt-4 pb-2">
                <h2 className="text-[17px] font-bold">Recent</h2>
                <button
                  onClick={() => { setRecent([]); writeRecent([]); }}
                  className="text-[13px] font-medium text-primary"
                  data-testid="button-clear-recent"
                >
                  Clear all
                </button>
              </div>
              <ul>
                {recent.map((q) => (
                  <li key={q} className="flex items-center">
                    <button
                      onClick={() => setQuery(q)}
                      className="flex-1 min-w-0 flex items-center gap-3 px-4 h-12 text-left text-[15px]"
                    >
                      <Clock className="h-4 w-4 text-muted-foreground shrink-0" />
                      <span className="truncate">{q}</span>
                    </button>
                    <button onClick={() => removeRecent(q)} aria-label={`Remove ${q}`} className="h-12 w-12 flex items-center justify-center text-muted-foreground">
                      <X className="h-4 w-4" />
                    </button>
                  </li>
                ))}
              </ul>
            </>
          ) : (
            <p className="px-4 pt-8 text-center text-[15px] text-muted-foreground">Your recent searches show here.</p>
          )}
        </section>
      ) : wallet ? (
        <button onClick={() => open(`/trader/${wallet}`)} className="w-full flex items-center gap-3 px-4 py-3 border-b border-border text-left">
          <span className="h-10 w-10 rounded-full bg-muted flex items-center justify-center"><Wallet className="h-5 w-5 text-muted-foreground" /></span>
          <span className="min-w-0">
            <span className="block text-[15px] font-bold">Open wallet</span>
            <span className="block text-[13px] text-muted-foreground font-mono truncate">{shortenWallet(wallet)}</span>
          </span>
        </button>
      ) : isFetching && !rows ? (
        <div className="divide-y divide-border">
          {[0, 1, 2, 3, 4, 5].map((i) => (
            <div key={i} className="flex items-center gap-3 px-4 py-3">
              <Skeleton className="h-10 w-10 rounded-full" />
              <div className="flex-1 space-y-2"><Skeleton className="h-4 w-2/3" /><Skeleton className="h-3 w-1/3" /></div>
            </div>
          ))}
        </div>
      ) : rows && rows.length > 0 ? (
        <ul className="divide-y divide-border" data-testid="list-app-search-results">
          {rows.map((row) => (
            <li key={row.key}>
              {row.kind === "trader" ? (
                <button onClick={() => open(`/trader/${row.wallet}`)} className="w-full flex items-center gap-3 px-4 py-3 text-left">
                  <Avatar className="h-10 w-10">
                    <AvatarImage src={row.avatar} alt="" />
                    <AvatarFallback className="text-xs">{row.name.slice(0, 2).toUpperCase()}</AvatarFallback>
                  </Avatar>
                  <span className="min-w-0">
                    <span className="block text-[15px] font-bold truncate">{row.name}</span>
                    <span className="block text-[13px] text-muted-foreground font-mono">{shortenWallet(row.wallet)}</span>
                  </span>
                </button>
              ) : (
                <button
                  onClick={() => open(row.kind === "event" ? `/event/${row.slug}` : `/market/${row.slug}`)}
                  className="w-full flex items-center gap-3 px-4 py-3 text-left"
                >
                  <span className="h-10 w-10 shrink-0 rounded-full bg-muted flex items-center justify-center">
                    {row.kind === "event" ? <CalendarDays className="h-5 w-5 text-muted-foreground" /> : <BarChart3 className="h-5 w-5 text-muted-foreground" />}
                  </span>
                  <span className="min-w-0">
                    <span className="block text-[15px] font-medium line-clamp-2">{row.title}</span>
                    <span className="block text-[13px] text-muted-foreground">{row.kind === "event" ? "Event" : "Market"}</span>
                  </span>
                </button>
              )}
            </li>
          ))}
        </ul>
      ) : (
        <p className="px-4 pt-8 text-center text-[15px] text-muted-foreground">No results for “{debounced}”.</p>
      )}

      {/* The tab bar stays visible on the search page. */}
      <div className="md:hidden">
        <Navbar tabBarOnly />
      </div>
    </div>
  );
}
