import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { MarketReplayChart, type BookResponse, type ReplayResponse, type ReplayTrade } from "@/components/MarketReplayChart";
import apiClient from "@/lib/apiClient";
import { describeError } from "@/lib/errors";
import { shortMarketLabel } from "@/lib/marketLabel";
import { cn } from "@/lib/classNames";

type Series = { coin: string; frame: "5m" | "15m"; days: string[] };

const FRAME_LABEL = { "5m": "5 min", "15m": "15 min" } as const;

function dayLabel(day: string) {
  const [year, month, date] = day.split("-").map(Number);
  return new Date(Date.UTC(year, month - 1, date)).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

function windowLabel(slug: string) {
  const start = Number(slug.split("-").pop());
  if (!Number.isFinite(start)) return slug;
  return new Date(start * 1000).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
}

async function unusedBook(_trade: ReplayTrade, _outcome: string, _mode: string): Promise<BookResponse> {
  throw new Error("No fills on an archived market");
}

export function CryptoHistory() {
  const catalog = useQuery({
    queryKey: ["cryptoHistory"],
    queryFn: () => apiClient.getCryptoHistory() as Promise<{ series: Series[] }>,
    staleTime: 5 * 60_000,
  });
  const series = catalog.data?.series ?? [];
  const [coin, setCoin] = useState("btc");
  const [frame, setFrame] = useState<"5m" | "15m">("5m");
  const [day, setDay] = useState("");
  const [slug, setSlug] = useState("");

  const coins = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const row of series) {
      if (seen.has(row.coin)) continue;
      seen.add(row.coin);
      out.push(row.coin);
    }
    return out;
  }, [series]);
  const activeCoin = coins.includes(coin) ? coin : coins[0] ?? "";
  const frames = useMemo(
    () => series.filter((row) => row.coin === activeCoin).map((row) => row.frame),
    [series, activeCoin],
  );
  const activeFrame = frames.includes(frame) ? frame : frames[0] ?? "5m";
  const days = series.find((row) => row.coin === activeCoin && row.frame === activeFrame)?.days ?? [];
  const activeDay = days.includes(day) ? day : days[0] ?? "";

  const markets = useQuery({
    queryKey: ["cryptoHistoryMarkets", activeCoin, activeFrame, activeDay],
    queryFn: () => apiClient.getCryptoHistoryMarkets(activeCoin, activeFrame, activeDay) as Promise<{ slugs: string[] }>,
    enabled: Boolean(activeCoin && activeDay),
    staleTime: 5 * 60_000,
  });
  const slugs = markets.data?.slugs ?? [];
  const activeSlug = slugs.includes(slug) ? slug : slugs[0] ?? "";

  const chart = useQuery({
    queryKey: ["cryptoHistoryChart", activeSlug],
    queryFn: () => apiClient.getCryptoHistoryChart(activeSlug) as Promise<ReplayResponse>,
    enabled: Boolean(activeSlug),
    staleTime: 10 * 60_000,
  });
  const replay = useMemo(() => {
    if (!chart.data) return undefined;
    return {
      ...chart.data,
      market: {
        ...chart.data.market,
        title: shortMarketLabel(chart.data.market.slug, chart.data.market.title),
      },
    };
  }, [chart.data]);

  if (catalog.isError) {
    return <p className="text-sm text-muted-foreground" role="alert">{describeError(catalog.error, "historical markets")}</p>;
  }
  if (catalog.isSuccess && series.length === 0) {
    return <p className="text-sm text-muted-foreground">No archived markets.</p>;
  }

  return (
    <section className="space-y-3" data-testid="crypto-history">
      <h2 className="text-sm font-semibold max-sm:pt-2 max-sm:text-[17px]">History</h2>
      <div className="flex flex-wrap items-center gap-2">
        {coins.map((item) => (
          <button
            key={item}
            type="button"
            aria-pressed={item === activeCoin}
            onClick={() => setCoin(item)}
            className={cn(
              "h-8 rounded-md border px-2.5 text-xs font-semibold uppercase",
              item === activeCoin
                ? "border-foreground bg-foreground text-background"
                : "border-border text-muted-foreground hover:text-foreground",
            )}
          >
            {item}
          </button>
        ))}
        {frames.map((item) => (
          <button
            key={item}
            type="button"
            aria-pressed={item === activeFrame}
            onClick={() => setFrame(item)}
            className={cn(
              "h-8 rounded-md border px-2.5 text-xs font-semibold",
              item === activeFrame
                ? "border-foreground bg-foreground text-background"
                : "border-border text-muted-foreground hover:text-foreground",
            )}
          >
            {FRAME_LABEL[item]}
          </button>
        ))}
        <select
          aria-label="Day"
          value={activeDay}
          onChange={(event) => setDay(event.target.value)}
          disabled={!days.length}
          className="h-8 min-w-0 rounded-md border border-border bg-background px-2 text-xs"
          data-testid="history-day"
        >
          {days.map((item) => (
            <option key={item} value={item}>{dayLabel(item)}</option>
          ))}
        </select>
        <select
          aria-label="Window"
          value={activeSlug}
          onChange={(event) => setSlug(event.target.value)}
          disabled={!slugs.length || markets.isLoading}
          className="h-8 min-w-0 rounded-md border border-border bg-background px-2 font-mono text-xs"
          data-testid="history-window"
        >
          {slugs.map((item) => (
            <option key={item} value={item}>{windowLabel(item)}</option>
          ))}
        </select>
      </div>
      {markets.isError && (
        <p className="text-sm text-muted-foreground" role="alert">{describeError(markets.error, "windows")}</p>
      )}
      {markets.isSuccess && slugs.length === 0 && (
        <p className="text-sm text-muted-foreground">No windows for this day.</p>
      )}
      {activeSlug && (
        <MarketReplayChart
          key={activeSlug}
          identity={activeSlug}
          slug={activeSlug}
          replay={replay}
          loadingReplay={chart.isLoading}
          replayError={chart.error}
          loadBook={unusedBook}
        />
      )}
    </section>
  );
}
