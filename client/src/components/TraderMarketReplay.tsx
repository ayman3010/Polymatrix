import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import ReplayMarketSearch, { parseReplaySlugs, toggleReplaySlug, type ReplayMarketOption } from "@/components/ReplayMarketSearch";
import { useIsPhone } from "@/lib/native";
import { shortMarketLabel } from "@/lib/marketLabel";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/classNames";
import apiClient from "@/lib/apiClient";
import { MarketReplayChart, type ReplayResponse } from "@/components/MarketReplayChart";

function TraderMarketReplayChart({traderId, slug, onRemove}: {traderId: string; slug: string; onRemove?: () => void}) {
  const query = useQuery<ReplayResponse>({queryKey: ["traderReplay", traderId, slug],
    queryFn: () => apiClient.getTraderMarketReplay(traderId, slug), enabled: !!traderId && !!slug, staleTime: 60_000});
  return <MarketReplayChart identity={traderId} slug={slug} onRemove={onRemove}
    replay={query.data} loadingReplay={query.isFetching} replayError={query.error}
    loadBook={(trade, outcome) => apiClient.getTraderMarketReplayBook(traderId, slug, trade.t, outcome)} />;
}

// Phones: before any search, the trader's replayable crypto-minute markets as plain tappable rows.
function PhoneReplayMarketList({ traderId, onPick }: { traderId: string; onPick: (slug: string) => void }) {
  const { data, isPending } = useQuery<{ markets: ReplayMarketOption[]; message?: string }>({
    queryKey: ["traderReplayMarkets", traderId, ""],
    queryFn: () => apiClient.searchTraderReplayMarkets(traderId, ""),
    enabled: !!traderId,
    staleTime: 30_000,
  });
  if (isPending) {
    return <div className="space-y-2 px-1">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-11" />)}</div>;
  }
  const markets = data?.markets ?? [];
  if (!markets.length) {
    return <p className="px-1 text-[13px] text-muted-foreground">{data?.message || "No replayable crypto 5m or 15m markets for this trader."}</p>;
  }
  return (
    <ul className="-mx-3 divide-y divide-border">
      {markets.slice(0, 40).map((m) => (
        <li key={m.slug}>
          <button type="button" onClick={() => onPick(m.slug)} className="w-full min-h-[52px] flex items-center justify-between gap-3 px-4 py-2 text-left">
            <span className="min-w-0">
              <span className="block text-[15px] font-medium truncate">{shortMarketLabel(m.slug, m.title)}</span>
              {m.status && <span className="block text-[13px] text-muted-foreground">{m.status}</span>}
            </span>
            {m.pnl !== undefined && (
              <span className={cn("font-mono text-[15px] shrink-0", m.pnl >= 0 ? "text-emerald-500" : "text-rose-500")}>
                {m.pnl >= 0 ? "+" : "−"}${Math.abs(m.pnl).toLocaleString(undefined, { maximumFractionDigits: 2 })}
              </span>
            )}
          </button>
        </li>
      ))}
    </ul>
  );
}

export default function TraderMarketReplay({
  traderId,
  initialSlug = null,
  initialSlugs,
  initialQuery = "",
  showMarketPicker = true,
  onSlugsChange,
  chartGridClassName,
}: {
  traderId: string;
  initialSlug?: string | null;
  initialSlugs?: string[] | null;
  initialQuery?: string;
  showMarketPicker?: boolean;
  chartGridClassName?: string;
  onSlugsChange?: (slugs: string[]) => void;
}) {
  const incomingSlugs = (initialSlugs ?? (initialSlug ? [initialSlug] : [])).join(",");
  const [query, setQuery] = useState(initialQuery);
  const [slugs, setSlugs] = useState<string[]>(() => parseReplaySlugs(incomingSlugs));

  useEffect(() => {
    setQuery(initialQuery);
    setSlugs(parseReplaySlugs(incomingSlugs));
  }, [traderId, initialQuery, incomingSlugs]);

  const isPhone = useIsPhone();
  const toggleSlug = (slug: string) => {
    const next = toggleReplaySlug(slugs, slug);
    setSlugs(next);
    onSlugsChange?.(next);
  };

  return (
    <div className="space-y-4">
      {showMarketPicker && (
        <div className="rounded-xl border border-border bg-card p-4 max-sm:rounded-none max-sm:p-0 max-sm:bg-transparent">
          <div className="max-w-xl">
            <ReplayMarketSearch
              placeholder={isPhone ? "Search markets" : undefined}
              traderId={traderId}
              value={query}
              onChange={setQuery}
              onToggle={toggleSlug}
              selectedSlugs={slugs}
            />
          </div>
        </div>
      )}
      {slugs.length === 0 && isPhone && showMarketPicker ? (
        <PhoneReplayMarketList traderId={traderId} onPick={toggleSlug} />
      ) : slugs.length === 0 ? (
        <div className="rounded-xl border border-border bg-card p-8 text-sm text-muted-foreground">
          Search a BTC/ETH/SOL 5m or BTC 15m market this trader has positions in. Click several results to compare them. PMData L2 is on disk from 14 Aug 2026.
        </div>
      ) : (
        <div className={cn(
          "grid gap-4",
          // Columns adapt to available width: each chart keeps at least ~620px.
          chartGridClassName ?? "grid-cols-[repeat(auto-fit,minmax(min(100%,620px),1fr))]",
        )}>
          {slugs.map((slug) => (
            <TraderMarketReplayChart
              key={slug}
              traderId={traderId}
              slug={slug}
              onRemove={slugs.length > 1 || isPhone ? () => toggleSlug(slug) : undefined}
            />
          ))}
        </div>
      )}
    </div>
  );
}

