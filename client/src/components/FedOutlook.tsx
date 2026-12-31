import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ExternalLink, Landmark } from "lucide-react";
import { Link } from "wouter";
import { apiClient } from "@/lib/apiClient";
import { Skeleton } from "@/components/ui/skeleton";
import DataSource from "@/components/DataSource";
import { daysUntil, inDays, shortDate, timeAgo, type FedNewsData, type FedNewsItem, type FedOutlookData } from "@/lib/fed";

export const pct = (v: number | undefined, digits = 2) => (v == null ? "–" : `${v.toFixed(digits)}%`);

// What the 3-month T-bill says about the next 3 months. A rough gauge: bills and EFFR use different quote bases.
export function billRead(spread: number | undefined): string | null {
  if (spread == null) return null;
  if (spread <= -0.1) return "3-month bill is below the fed funds rate: the market leans to a cut within 3 months.";
  if (spread >= 0.1) return "3-month bill is above the fed funds rate: the market leans to a hike within 3 months.";
  return "3-month bill is close to the fed funds rate: no clear move is priced for the next 3 months.";
}

export function useFedOutlook() {
  return useQuery<FedOutlookData>({
    queryKey: ["fedOutlook"],
    queryFn: () => apiClient.getFedOutlook(),
    refetchInterval: 15 * 60 * 1000,
    staleTime: 5 * 60 * 1000,
  });
}

export function useFedNews() {
  return useQuery<FedNewsData>({
    queryKey: ["fedNews"],
    queryFn: () => apiClient.getFedNews(),
    refetchInterval: 2 * 60 * 1000,
    staleTime: 60 * 1000,
  });
}

function Label({ children }: { children: React.ReactNode }) {
  return <div className="text-[10px] font-semibold tracking-widest text-muted-foreground uppercase mb-2">{children}</div>;
}

/** Next FOMC decision, rate expectations and upcoming data releases. */
export function FedOutlook() {
  const { data, isLoading, error, dataUpdatedAt } = useFedOutlook();
  const next = data?.fomc?.upcoming?.[0];
  const later = data?.fomc?.upcoming?.slice(1) ?? [];
  const rates = data?.rates;
  const read = billRead(rates?.billSpread);

  return (
    <div className="w-full bg-card px-4 py-4 rounded-xl border border-border" data-testid="fed-outlook">
      <h2 className="text-[11px] font-bold text-muted-foreground uppercase tracking-wider mb-3">Fed Decision Context</h2>

      {isLoading ? (
        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          {[0, 1, 2].map((i) => <Skeleton key={i} className="h-[120px] rounded-lg" />)}
        </div>
      ) : error || !data ? (
        <div className="text-sm text-muted-foreground py-6 text-center">Failed to load Fed data.</div>
      ) : (
        <div className={`grid grid-cols-1 gap-3 ${data.releases.length ? "md:grid-cols-3" : "md:grid-cols-2"}`}>
          <div className="rounded-lg border border-border bg-background p-3">
            <Label>Next FOMC decision</Label>
            {next ? (
              <>
                <div className="text-xl font-bold font-mono leading-none">{shortDate(next.date)}</div>
                <div className="text-xs text-muted-foreground mt-1">
                  {inDays(daysUntil(next.date))}, statement at 2:00 PM ET{next.sep ? ", with projections" : ""}
                </div>
                {later.length > 0 && (
                  <div className="text-xs text-muted-foreground mt-2">
                    Then: {later.map((m) => `${shortDate(m.date)}${m.sep ? "*" : ""}`).join(", ")}
                  </div>
                )}
              </>
            ) : (
              <div className="text-sm text-muted-foreground">No date found.</div>
            )}
          </div>

          <div className="rounded-lg border border-border bg-background p-3">
            <Label>Rates</Label>
            <table className="w-full text-xs">
              <tbody className="[&_td]:py-0.5">
                <tr>
                  <td className="text-muted-foreground">Target range</td>
                  <td className="text-right font-mono">
                    {rates?.targetFrom != null && rates?.targetTo != null
                      ? `${rates.targetFrom.toFixed(2)}–${rates.targetTo.toFixed(2)}%`
                      : "–"}
                  </td>
                </tr>
                <tr>
                  <td className="text-muted-foreground">Effective fed funds</td>
                  <td className="text-right font-mono">{pct(rates?.effr)}</td>
                </tr>
                <tr>
                  <td className="text-muted-foreground">3-month T-bill</td>
                  <td className="text-right font-mono">
                    {pct(rates?.bill3m)}
                    {rates?.billSpread != null && (
                      <span className="text-muted-foreground"> ({rates.billSpread > 0 ? "+" : ""}{rates.billSpread.toFixed(2)})</span>
                    )}
                  </td>
                </tr>
                <tr>
                  <td className="text-muted-foreground">2-year Treasury</td>
                  <td className="text-right font-mono">{pct(rates?.yield2y)}</td>
                </tr>
              </tbody>
            </table>
            {read && <p className="text-[11px] text-muted-foreground mt-2 leading-snug">{read}</p>}
          </div>

          {data.releases.length > 0 && (
            <div className="rounded-lg border border-border bg-background p-3">
              <Label>Next data releases</Label>
              <ul className="space-y-1.5 text-xs">
                {data.releases.map((r) => (
                  <li key={r.name} className="flex justify-between gap-2">
                    <span>{r.name}</span>
                    <span className="font-mono text-muted-foreground">
                      {shortDate(r.date)}{r.time ? ` ${r.time}` : ""} · {inDays(daysUntil(r.date))}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      <DataSource
        className="mt-3"
        source={`${data?.fomc?.source ?? "federalreserve.gov"} (FOMC dates), NY Fed (fed funds), US Treasury (yields)${data?.releases?.length ? ", BLS (release dates)" : ""}`}
        updatedAt={dataUpdatedAt}
      />
    </div>
  );
}

/** A plain list of Fed headlines: Fed press releases and speeches, or news. */
export function FedNewsList({ which, limit }: { which: "fed" | "news"; limit?: number }) {
  const { data, isLoading, error } = useFedNews();
  const items = (data?.[which] ?? []).slice(0, limit);

  if (isLoading) {
    return (
      <div className="space-y-3 py-2">
        {[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-10 w-full" />)}
      </div>
    );
  }
  if (error || !items.length) {
    return <p className="text-sm text-muted-foreground py-6 text-center">{error ? "Failed to load news." : "No recent items."}</p>;
  }
  return (
    <ul className="divide-y divide-border/40">
      {items.map((item) => (
        <li key={item.url} className="py-3 px-2">
          <a
            href={item.url}
            target="_blank"
            rel="noopener noreferrer"
            className="group text-sm text-foreground/90 leading-snug hover:underline"
          >
            {item.title}
            <ExternalLink className="inline h-3 w-3 ml-1 text-muted-foreground opacity-0 group-hover:opacity-100" />
          </a>
          <div className="text-[11px] text-muted-foreground mt-1">
            {which === "fed" ? (item.kind === "Fed speech" ? "Speech" : "Press release") : item.source || "News"}
            {item.publishedAt ? ` · ${timeAgo(item.publishedAt)}` : ""}
          </div>
        </li>
      ))}
    </ul>
  );
}

/** One-line Fed context for a single Fed market page. */
export function FedStrip() {
  const { data } = useFedOutlook();
  if (!data) return null;
  const next = data.fomc?.upcoming?.[0];
  const r = data.rates;
  const parts: string[] = [];
  if (next) parts.push(`Next FOMC ${shortDate(next.date)} (${inDays(daysUntil(next.date))})`);
  if (r?.targetFrom != null && r?.targetTo != null) parts.push(`Target ${r.targetFrom.toFixed(2)}–${r.targetTo.toFixed(2)}%`);
  if (r?.bill3m != null) {
    const spread = r.billSpread != null ? ` (${r.billSpread > 0 ? "+" : ""}${r.billSpread.toFixed(2)} vs EFFR)` : "";
    parts.push(`3M bill ${r.bill3m.toFixed(2)}%${spread}`);
  }
  for (const rel of data.releases) parts.push(`${rel.name} ${shortDate(rel.date)}`);
  if (!parts.length) return null;
  return (
    <div className="flex-none px-4 py-2 border-t border-foreground/8 bg-card flex items-center gap-4 font-mono text-[11px] text-muted-foreground overflow-x-auto whitespace-nowrap" data-testid="fed-strip">
      <span className="text-[10px] font-bold tracking-widest uppercase text-foreground/40">Fed</span>
      {parts.map((p) => <span key={p}>{p}</span>)}
      <Link href="/events" className="ml-auto font-sans hover:text-foreground">More on the Fed tab</Link>
    </div>
  );
}

/** A pulsing green dot that marks a live, auto-refreshing feed. */
export function LiveDot() {
  return (
    <span className="relative flex h-2 w-2">
      <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-500 opacity-60" />
      <span className="relative inline-flex h-2 w-2 rounded-full bg-emerald-500" />
    </span>
  );
}

export function SourceIcon({ item, size = 28 }: { item: FedNewsItem; size?: number }) {
  const [failed, setFailed] = useState(false);
  let host: string | null = null;
  try {
    host = item.sourceUrl ? new URL(item.sourceUrl).hostname : null;
  } catch {
    host = null;
  }
  if (item.kind !== "News" || !host || failed) {
    return (
      <div
        className="shrink-0 rounded-full border border-border bg-muted/40 flex items-center justify-center"
        style={{ width: size, height: size }}
      >
        <Landmark className="text-muted-foreground" style={{ width: size * 0.5, height: size * 0.5 }} />
      </div>
    );
  }
  return (
    <img
      src={`https://www.google.com/s2/favicons?domain=${host}&sz=64`}
      alt=""
      className="shrink-0 rounded-full border border-border bg-white object-contain p-1"
      style={{ width: size, height: size }}
      onError={() => setFailed(true)}
    />
  );
}
