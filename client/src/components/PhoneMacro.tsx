import { ArrowDownRight, ArrowUpRight, Minus } from "lucide-react";
import { Skeleton } from "@/components/ui/skeleton";
import DataSource from "@/components/DataSource";
import { useMacroDashboard, type MacroStat } from "@/components/MacroDashboard";
import { billRead, pct, useFedOutlook } from "@/components/FedOutlook";
import { daysUntil, inDays, shortDate } from "@/lib/fed";
import { cn } from "@/lib/classNames";

// Phone versions of the macro dashboard and the Fed decision context: full-width rows,
// large numbers, every stat visible (the desktop cards scroll sideways and hide most of them on a phone).

function SectionLabel({ children }: { children: React.ReactNode }) {
  return <h2 className="px-4 pt-5 pb-2 text-[15px] font-bold">{children}</h2>;
}

function Trend({ stat }: { stat: MacroStat }) {
  const Icon = stat.direction === "up" ? ArrowUpRight : stat.direction === "down" ? ArrowDownRight : Minus;
  return (
    <span
      className={cn(
        "inline-flex items-center gap-0.5 text-[13px] font-medium",
        stat.direction === "up" ? "text-emerald-500" : stat.direction === "down" ? "text-rose-500" : "text-muted-foreground",
      )}
    >
      <Icon className="h-3.5 w-3.5" />
      {stat.trendDisplay}
    </span>
  );
}

export function PhoneMacroList() {
  const { data, isLoading, error } = useMacroDashboard();
  return (
    <section data-testid="phone-macro">
      <SectionLabel>Macro</SectionLabel>
      {isLoading ? (
        <div className="divide-y divide-border border-y border-border">
          {[0, 1, 2, 3, 4].map((i) => (
            <div key={i} className="flex items-center justify-between px-4 py-3">
              <div className="space-y-2"><Skeleton className="h-3 w-16" /><Skeleton className="h-4 w-28" /></div>
              <Skeleton className="h-6 w-20" />
            </div>
          ))}
        </div>
      ) : error || !data?.stats?.length ? (
        <p className="px-4 py-6 text-[15px] text-muted-foreground">{error ? "Failed to load macro data." : "No macro data."}</p>
      ) : (
        <ul className="divide-y divide-border border-y border-border">
          {data.stats.map((stat) => (
            <li key={stat.id}>
              <a href={stat.href} target="_blank" rel="noopener noreferrer" className="flex items-center justify-between gap-3 px-4 py-3">
                <div className="min-w-0">
                  <p className="text-[13px] text-muted-foreground">{stat.category} · {stat.source}</p>
                  <p className="text-[15px] font-medium truncate">{stat.name}</p>
                </div>
                <div className="text-right shrink-0">
                  <p className="text-[20px] font-bold font-mono leading-tight">{stat.valueDisplay}</p>
                  <Trend stat={stat} />
                </div>
              </a>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function Row({ label, value, sub }: { label: string; value: string; sub?: React.ReactNode }) {
  return (
    <li className="flex items-center justify-between gap-3 px-4 py-3">
      <span className="text-[15px] text-muted-foreground">{label}</span>
      <span className="text-right">
        <span className="block text-[17px] font-bold font-mono">{value}</span>
        {sub}
      </span>
    </li>
  );
}

export function PhoneFedContext() {
  const { data, isLoading, error, dataUpdatedAt } = useFedOutlook();
  const next = data?.fomc?.upcoming?.[0];
  const later = data?.fomc?.upcoming?.slice(1) ?? [];
  const rates = data?.rates;
  const read = billRead(rates?.billSpread);
  const spread = rates?.billSpread;

  if (isLoading) {
    return (
      <div className="px-4 pt-5 space-y-3">
        <Skeleton className="h-5 w-40" />
        <Skeleton className="h-20 w-full" />
        <Skeleton className="h-32 w-full" />
      </div>
    );
  }
  if (error || !data) return <p className="px-4 py-6 text-[15px] text-muted-foreground">Failed to load Fed data.</p>;

  return (
    <section data-testid="phone-fed-context">
      <SectionLabel>Next FOMC decision</SectionLabel>
      <div className="px-4 pb-3 border-b border-border">
        {next ? (
          <>
            <p className="text-[28px] font-bold font-mono leading-tight">{shortDate(next.date)}</p>
            <p className="text-[15px] text-muted-foreground">
              {inDays(daysUntil(next.date))} · statement 2:00 PM ET{next.sep ? " · with projections" : ""}
            </p>
            {later.length > 0 && (
              <p className="mt-2 text-[13px] text-muted-foreground">
                Then {later.map((m) => `${shortDate(m.date)}${m.sep ? "*" : ""}`).join(" · ")}
                {later.some((m) => m.sep) ? "  (* with projections)" : ""}
              </p>
            )}
          </>
        ) : (
          <p className="text-[15px] text-muted-foreground">No date found.</p>
        )}
      </div>

      <SectionLabel>Rates</SectionLabel>
      <ul className="divide-y divide-border border-y border-border">
        <Row
          label="Target range"
          value={rates?.targetFrom != null && rates?.targetTo != null ? `${rates.targetFrom.toFixed(2)}–${rates.targetTo.toFixed(2)}%` : "–"}
        />
        <Row label="Effective fed funds" value={pct(rates?.effr)} />
        <Row
          label="3-month T-bill"
          value={pct(rates?.bill3m)}
          sub={
            spread != null && (
              <span className={cn("block text-[13px] font-mono", spread <= -0.1 ? "text-rose-500" : spread >= 0.1 ? "text-emerald-500" : "text-muted-foreground")}>
                {spread > 0 ? "+" : ""}{spread.toFixed(2)} vs fed funds
              </span>
            )
          }
        />
        <Row label="2-year Treasury" value={pct(rates?.yield2y)} />
      </ul>
      {read && <p className="px-4 pt-3 text-[15px] leading-snug">{read}</p>}

      {data.releases.length > 0 && (
        <>
          <SectionLabel>Next data releases</SectionLabel>
          <ul className="divide-y divide-border border-y border-border">
            {data.releases.map((r) => (
              <li key={r.name} className="flex items-center justify-between gap-3 px-4 py-3">
                <span className="text-[15px] font-medium">{r.name}</span>
                <span className="text-right">
                  <span className="block text-[15px] font-mono">{shortDate(r.date)}{r.time ? ` ${r.time}` : ""}</span>
                  <span className="block text-[13px] text-muted-foreground">{inDays(daysUntil(r.date))}</span>
                </span>
              </li>
            ))}
          </ul>
        </>
      )}

      <DataSource
        className="px-4 pt-3 pb-4"
        source={`${data.fomc?.source ?? "federalreserve.gov"} (FOMC dates), NY Fed (fed funds), US Treasury (yields)${data.releases.length ? ", BLS (release dates)" : ""}`}
        updatedAt={dataUpdatedAt}
      />
    </section>
  );
}
