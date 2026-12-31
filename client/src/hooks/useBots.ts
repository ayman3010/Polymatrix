import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import apiClient, { type BotsLivePnl } from "@/lib/apiClient";
import type { BotData } from "@/components/BotCard";

// The snapshot belongs to one account: it holds the wallet, and a login or logout removes it.
export const SNAPSHOT_KEY = "bots-snapshot-v2";

function readSnapshot(): BotData[] | undefined {
  try {
    const raw = localStorage.getItem(SNAPSHOT_KEY);
    const parsed = raw ? JSON.parse(raw) : undefined;
    const wallet = localStorage.getItem("wallet_address");
    if (!wallet || parsed?.wallet !== wallet) return undefined;
    return Array.isArray(parsed.bots) ? parsed.bots : undefined;
  } catch {
    return undefined;
  }
}

// The user's bots, shared by the bot list and the leaderboard (one request, one cache).
// The last answer is kept in localStorage, so a cold start shows it at once while the
// fresh list loads in the background.
export function useBots(enabled: boolean) {
  const query = useQuery<BotData[]>({
    queryKey: ["bots"],
    queryFn: () => apiClient.getBots(),
    enabled,
    placeholderData: readSnapshot,
    refetchOnWindowFocus: true,
    // Every 10 s while a bot runs or waits on a settlement: the list is the live dashboard.
    refetchInterval: (q) =>
      enabled &&
      (q.state.data as BotData[] | undefined)?.some((bot) => bot.is_active === 1 || bot.unresolved_markets > 0)
        ? 10_000
        : false,
  });

  useEffect(() => {
    if (!query.data || query.isPlaceholderData) return;
    try {
      const wallet = localStorage.getItem("wallet_address");
      if (wallet) localStorage.setItem(SNAPSHOT_KEY, JSON.stringify({ wallet, bots: query.data }));
    } catch {
      // Storage full or blocked: the snapshot is only a speed-up.
    }
  }, [query.data, query.isPlaceholderData]);

  return query;
}

// Live P&L of the user's bots: settled P&L plus the open fills at the market, every 3 s.
// `stale` is true when the last answer is older than 30 s or the book feed is quiet: show the value as old.
export function useBotsLivePnl(enabled: boolean) {
  const query = useQuery<BotsLivePnl>({
    queryKey: ["bots-live-pnl"],
    queryFn: () => apiClient.getBotsLivePnl(),
    enabled,
    refetchInterval: enabled ? 3_000 : false,
    refetchIntervalInBackground: false,
  });
  const feeds = query.data?.feeds;
  const stale =
    !query.data ||
    Date.now() - query.dataUpdatedAt > 30_000 ||
    (feeds != null && feeds.tokens > 0 && (feeds.book_age_s == null || feeds.book_age_s > 30));
  return { live: query.data?.bots, stale };
}
