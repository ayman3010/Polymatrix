import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Card, CardContent } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useIsMobile } from "@/hooks/use-mobile";
import apiClient, { type BotExecutionSummary, type BotTradeEvent, type BotTradeKind, type BotTrades as Trades } from "@/lib/apiClient";

// Why an order that went out bought nothing.
const REASONS: Record<string, string> = {
  no_match: "No match",
  ask_gone: "Ask gone after hold",
  expired: "Market ended",
  failed: "Order failed",
  order_failed: "Order failed",
  unresolved: "Fill unknown",
  no_fill_row: "No fill row",
};
const reasonLabel = (r: string | null) => (r ? REASONS[r] ?? r.replace(/_/g, " ") : "");

const cents = (v: number | null | undefined, sign = false) =>
  v == null ? "—" : `${sign && v > 0 ? "+" : ""}${(v * 100).toFixed(1)}¢`;
const usd = (v: number | null | undefined, sign = true) =>
  v == null ? "—" : `${sign && v > 0 ? "+" : v < 0 ? "-" : ""}$${Math.abs(v).toFixed(2)}`;
const tone = (v: number | null | undefined) =>
  v == null ? "" : v > 0 ? "text-emerald-500" : v < 0 ? "text-rose-500" : "";
const time = (at: string | null) => (at ? at.slice(5, 19).replace("T", " ") : "—");

// "btc-updown-5m-1729800000" -> "BTC 5m 20:00" (the window start, UTC).
function market(slug: string | null) {
  const m = /^([a-z]+)-(?:updown|up-or-down)-(\w+?)-(\d+)$/.exec(slug ?? "");
  if (!m) return slug ?? "—";
  return `${m[1].toUpperCase()} ${m[2]} ${new Date(Number(m[3]) * 1000).toISOString().slice(11, 16)}`;
}

const SORT_COLUMNS = [
  ["at", "Time (UTC)"], ["market_slug", "Market"], ["side", "Side"],
  ["mode", "Mode"], ["result", "Result"], ["fair", "Fair"],
  ["ask", "Ask"], ["gap", "Gap"], ["price", "Fill"], ["cost", "Cost"],
  ["pnl", "P&L"], ["hold_ms", "Hold ms"], ["seconds_left", "Left s"],
  ["decision_mid", "Decision mid"], ["benchmark_shares", "Filled / benchmark shares"],
  ["net_fees", "Net fees"], ["slippage_c", "Slippage ¢/share"],
  ["missed_cost", "Estimated missed cost $"], ["shortfall", "Shortfall $"], ["markout_c", "30s markout"],
] as const;
type SortKey = typeof SORT_COLUMNS[number][0];
function sortValue(e: BotTradeEvent, key: SortKey): string | number | null {
  if (key === "result") return e.kind === "trade" ? (e.attempt === 2 ? "Retry trade" : "Trade") : reasonLabel(e.reason);
  if (key === "market_slug") return e.market_slug == null ? null : market(e.market_slug);
  if (key === "at") return e.at == null ? null : Date.parse(e.at);
  if (key in e) return (e[key as keyof BotTradeEvent] as string | number | undefined) ?? null;
  return (e.execution?.[key as keyof NonNullable<BotTradeEvent["execution"]>] as number | undefined) ?? null;
}

function Result({ e }: { e: BotTradeEvent }) {
  return e.kind === "trade" ? (
    <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[11px] text-emerald-500">{e.attempt === 2 ? "Retry trade" : "Trade"}</span>
  ) : (
    <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[11px] text-amber-500">{e.attempt === 2 ? "Retry: " : ""}{reasonLabel(e.reason)}</span>
  );
}

function EventRow({ e, onDetail }: { e: BotTradeEvent; onDetail: () => void }) {
  return (
    <TableRow>
      <TableCell className="font-mono text-xs whitespace-nowrap">{time(e.at)}</TableCell>
      <TableCell className="text-xs whitespace-nowrap" title={e.market_slug ?? undefined}>{market(e.market_slug)}</TableCell>
      <TableCell className="text-xs">{e.side ?? "—"}</TableCell>
      <TableCell className="text-xs capitalize">{e.mode ?? "—"}</TableCell>
      <TableCell><Result e={e} /></TableCell>
      <TableCell className="text-right font-mono text-xs">{cents(e.fair)}</TableCell>
      <TableCell className="text-right font-mono text-xs">{cents(e.ask)}</TableCell>
      <TableCell className={`text-right font-mono text-xs ${tone(e.gap)}`}>{cents(e.gap, true)}</TableCell>
      <TableCell className="text-right font-mono text-xs">{cents(e.price)}</TableCell>
      <TableCell className="text-right font-mono text-xs">{e.cost == null ? "—" : usd(e.cost, false)}</TableCell>
      <TableCell className={`text-right font-mono text-xs ${tone(e.pnl)}`}>{usd(e.pnl)}</TableCell>
      <TableCell className="text-right font-mono text-xs">{e.hold_ms == null ? "—" : e.hold_ms.toFixed(0)}</TableCell>
      <TableCell className="text-right font-mono text-xs">{e.seconds_left == null ? "—" : e.seconds_left.toFixed(0)}</TableCell>
      <TableCell className="text-right font-mono text-xs">{executionPrice(e.execution?.decision_mid)}</TableCell>
      <TableCell className="text-right font-mono text-xs whitespace-nowrap">{quantity(e.execution?.filled_shares)} / {quantity(e.execution?.benchmark_shares)}</TableCell>
      <TableCell className={`text-right font-mono text-xs ${costTone(e.execution?.net_fees)}`}>{executionUsd(e.execution?.net_fees)}</TableCell>
      <TableCell className={`text-right font-mono text-xs ${costTone(e.execution?.slippage_c)}`}>{executionCents(e.execution?.slippage_c)}</TableCell>
      <TableCell className={`text-right font-mono text-xs ${costTone(e.execution?.missed_cost)}`}>{executionUsd(e.execution?.missed_cost)}</TableCell>
      <TableCell className={`text-right font-mono text-xs ${costTone(e.execution?.shortfall)}`}>{executionUsd(e.execution?.shortfall)}</TableCell>
      <TableCell className={`text-right font-mono text-xs ${tone(e.execution?.markout_c)}`} title={e.execution?.fill_time_source === "confirmation_observed" ? "30s after observed confirmation; post-fill timing proxy" : "30s after the observed paper fill"}>{e.execution?.filled_shares === 0 ? "N/A (no fill)" : executionCents(e.execution?.markout_c)}</TableCell>
      <TableCell><button type="button" onClick={onDetail} className="text-xs underline underline-offset-4 whitespace-nowrap">Details</button></TableCell>
    </TableRow>
  );
}

function EventItem({ e, onDetail }: { e: BotTradeEvent; onDetail: () => void }) {
  const right = e.kind === "trade"
    ? <span className={`font-mono text-sm ${tone(e.pnl)}`}>{e.pnl == null ? `${usd(e.cost, false)} open` : usd(e.pnl)}</span>
    : <span className="font-mono text-sm text-muted-foreground">{e.gap == null ? "" : cents(e.gap, true)}</span>;
  return (
    <li className="py-2.5">
      <div className="flex items-center justify-between gap-3">
      <div className="min-w-0 space-y-1">
        <div className="flex items-center gap-2 text-sm">
          <span className="font-medium">{market(e.market_slug)}</span>
          <span className="text-muted-foreground">{e.side}</span>
          <Result e={e} />
        </div>
        <div className="font-mono text-xs text-muted-foreground">
          {time(e.at)} · {e.mode}
          {e.hold_ms != null ? ` · hold ${e.hold_ms.toFixed(0)} ms` : ""}
          {e.kind === "trade" ? ` · ${cents(e.price)}` : e.ask != null ? ` · ask ${cents(e.ask)} / fair ${cents(e.fair)}` : ""}
        </div>
      </div>
      {right}
      </div>
      <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[11px]">
        {([
          ["Decision mid", executionPrice(e.execution?.decision_mid)],
          ["Filled / benchmark shares", `${quantity(e.execution?.filled_shares)} / ${quantity(e.execution?.benchmark_shares)}`],
          ["Net fees", executionUsd(e.execution?.net_fees)],
          ["Slippage ¢/share", executionCents(e.execution?.slippage_c)],
          ["Estimated missed cost", executionUsd(e.execution?.missed_cost)],
          ["Shortfall", executionUsd(e.execution?.shortfall)],
          [e.execution?.fill_time_source === "confirmation_observed" ? "30s after confirmation" : "30s markout", e.execution?.filled_shares === 0 ? "N/A (no fill)" : executionCents(e.execution?.markout_c)],
        ]).map(([label, value]) => <div key={label}><dt className="text-muted-foreground">{label}</dt><dd className="font-mono">{value}</dd></div>)}
      </dl>
      <button type="button" onClick={onDetail} className="mt-2 text-xs underline underline-offset-4">Execution details</button>
    </li>
  );
}

const quantity = (v: number | null | undefined) => v == null ? "Unavailable" : v.toLocaleString(undefined, { maximumFractionDigits: 2 });
const executionUsd = (v: number | null | undefined) => v == null ? "Unavailable" : usd(v);
const executionPrice = (v: number | null | undefined) => v == null ? "Unavailable" : cents(v);
const executionCents = (v: number | null | undefined) => v == null ? "Unavailable" : `${v > 0 ? "+" : ""}${v.toFixed(2)}¢`;
const costTone = (v: number | null | undefined) => v == null ? "" : tone(-v);
const percent = (v: number | null | undefined) => v == null ? "Unavailable" : `${(v * 100).toFixed(1)}%`;
const quoteSource = (source: string | null | undefined, age?: number | null) => source ? `${source.replace(/_/g, " ")}${age == null ? "" : ` · quote lag ${age.toFixed(0)} ms`}` : "Unavailable";
const capturedAt = (v: string | null | undefined) => v ? `${v.replace("T", " ").replace(/Z$/, "")} UTC` : "Unavailable";

function ExecutionAnalysis({ summary, scope }: {
  summary: Trades["summary"]["execution"];
  scope: "all" | "run";
}) {
  const [mode, setMode] = useState("all");
  const selectedMode = summary?.by_mode?.find((item) => item.mode === mode);
  const activeMode = selectedMode ? mode : "all";
  const s: BotExecutionSummary | undefined = selectedMode ?? summary;
  const metric = (label: string, value: string, context: string, valueTone = "") => (
    <div className="rounded-md border border-border/70 p-3" key={label}>
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className={`mt-1 font-mono text-lg tabular-nums ${valueTone}`}>{value}</div>
      <div className="mt-1 text-[11px] leading-relaxed text-muted-foreground">{context}</div>
    </div>
  );
  return (
    <section className="border-b border-border px-4 py-4" aria-label="Execution analysis">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-medium">Execution analysis</h3>
          <p className="mt-1 text-xs text-muted-foreground">{scope === "run" ? "Current run" : "All runs"} · entire selected scope, independent of the table filters and row limit.</p>
        </div>
        <label className="flex items-center gap-2 text-xs text-muted-foreground">Execution mode
          <select value={activeMode} onChange={(e) => setMode(e.target.value)} className="rounded-md border border-border bg-background px-2 py-1 text-foreground">
            <option value="all">All modes</option>
            {summary?.by_mode?.map((item) => <option key={item.mode} value={item.mode}>{item.mode}</option>)}
          </select>
        </label>
      </div>
      {s ? <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-4">
        {metric("Implementation shortfall", executionUsd(s.shortfall), `${executionUsd(s.avg_shortfall)} / eligible submitted order · ${s.shortfall_orders} / ${s.sent_orders} sent covered`, costTone(s.shortfall))}
        {metric("Filled slippage", executionUsd(s.filled_slippage), `${executionCents(s.avg_slippage_c)} / share · ${quantity(s.slippage_shares)} shares across ${s.slippage_orders} / ${s.sent_orders} sent`, costTone(s.filled_slippage))}
        {metric("Estimated missed cost", executionUsd(s.missed_cost), `${executionUsd(s.avg_missed_cost)} / eligible underfilled order · ${s.missed_orders} orders. Total includes signed overfills.`, costTone(s.missed_cost))}
        {metric("Net fees", executionUsd(s.net_fees), `All known fees less rebates · ${s.fee_orders} / ${s.sent_orders} sent covered`, costTone(s.net_fees))}
        {metric("Sent-order fill rate", percent(s.sent_orders ? s.with_fill / s.sent_orders : null), `${s.with_fill} with a fill / ${s.sent_orders} actually sent`)}
        {metric("Benchmark share fill rate", percent(s.benchmark_fill_rate), `${quantity(s.filled_benchmark_shares)} / ${quantity(s.benchmark_shares)} shares · ${s.benchmark_orders} / ${s.sent_orders} sent covered; each fill capped at its benchmark`)}
        {metric("30s trader markout", executionCents(s.markout_c), `Share weighted · ${quantity(s.markout_shares)} shares across ${s.markout_orders} / ${s.with_fill} filled orders; live timing may use confirmation. Positive is favorable.`, tone(s.markout_c))}
      </div> : <p className="mt-3 text-xs text-muted-foreground">Execution measurements unavailable for this scope or mode.</p>}
      <details className="mt-3 text-xs text-muted-foreground">
        <summary className="cursor-pointer text-foreground">Benchmarks and methodology</summary>
        <div className="mt-2 max-w-4xl space-y-2 leading-relaxed">
          <p>Costs are positive when worse; negative values are savings. Each order buys its Up or Down outcome. Decision mid is that outcome’s market midpoint, separate from model Fair. Paper and live observations are separated by the execution mode selector.</p>
          <p>For cash budget B and decision midpoint m₀, freeze hypothetical benchmark shares Q = B / m₀. This is a comparison target, not the quantity requested from the exchange. Actual filled shares q can exceed Q after price improvement; signed residual Q − q can be negative.</p>
          <p>Filled slippage = q × (fill price − m₀). Estimated missed cost = (Q − q) × (decision + 30s midpoint − m₀). Shortfall = filled slippage + estimated missed cost + net fees. The missed-cost average covers eligible underfilled orders only, while its total includes all eligible signed residuals.</p>
          <p>Slippage and markout averages are share weighted. Trader markout = later midpoint − fill price, measured in cents per share; positive is favorable. Effective spread and realized spread are diagnostics, already related to these costs; do not add them or markout to shortfall.</p>
          <p>30s is the target horizon; details show actual quote capture times. For live confirmation observations, the horizon is 30s after confirmation, a proxy for post-fill timing. Fill time provenance is explicit, including proxies. Historical midpoints can be reconstructed from archived L2 quotes at or before the target, at most 1s old; reconstructed sources and quote lags appear in details. Missing historical quotes, fees or timing remain unavailable, never zero; each measure uses only its eligible observations.</p>
        </div>
      </details>
    </section>
  );
}

function ExecutionDetail({ event, onClose }: { event: BotTradeEvent | null; onClose: () => void }) {
  const x = event?.execution;
  const confirmationProxy = x?.fill_time_source === "confirmation_observed";
  const row = (label: string, value: string) => <div key={label} className="grid grid-cols-[minmax(0,1fr)_minmax(0,1.5fr)] gap-3 border-b border-border/50 py-2"><dt className="text-muted-foreground">{label}</dt><dd className="break-words font-mono text-right">{value}</dd></div>;
  return <Dialog open={event != null} onOpenChange={(open) => { if (!open) onClose(); }}>
    <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-2xl">
      <DialogHeader>
        <DialogTitle>Execution details</DialogTitle>
        <DialogDescription>{event ? `${market(event.market_slug)} · ${event.side ?? "Unknown outcome"} · ${event.mode ?? "Unknown mode"}` : "Order execution benchmarks"}</DialogDescription>
      </DialogHeader>
      <p className="text-xs text-muted-foreground">Costs: positive is worse. Markout: positive is favorable. Quote times below are actual capture times in UTC; the target horizon is 30 seconds. {confirmationProxy ? "Timing uses 30s after observed confirmation, a proxy for post-fill timing." : ""}</p>
      <dl className="text-xs">
        {row("Decision midpoint m₀", executionPrice(x?.decision_mid))}
        {row("Decision event time", capturedAt(x?.decision_target_at))}
        {row("Decision quote captured", capturedAt(x?.decision_at))}
        {row("Decision quote source", quoteSource(x?.decision_source, x?.decision_quote_age_ms))}
        {row("Filled / benchmark shares q / Q", `${quantity(x?.filled_shares)} / ${quantity(x?.benchmark_shares)}`)}
        {row("Signed residual Q − q", quantity(x?.residual_shares))}
        {row("Quantity basis", x?.quantity_basis ? x.quantity_basis.replace(/_/g, " ") : "Unavailable")}
        {row("Fill price p", executionPrice(x?.fill_price))}
        {row("Fill-time midpoint mƒ", executionPrice(x?.fill_mid))}
        {row("Fill / observed time", capturedAt(x?.fill_at))}
        {row("Fill time source", x?.fill_time_source ? x.fill_time_source.replace(/_/g, " ") : "Unavailable")}
        {row("Decision + 30s midpoint mₕ", executionPrice(x?.decision_horizon_mid))}
        {row("Decision horizon target", capturedAt(x?.decision_horizon_target_at))}
        {row("Decision horizon quote captured", capturedAt(x?.decision_horizon_at))}
        {row("Decision horizon source", quoteSource(x?.decision_horizon_source, x?.decision_horizon_quote_age_ms))}
        {row(confirmationProxy ? "30s after confirmation midpoint m₊" : "Fill + 30s midpoint m₊", executionPrice(x?.post_fill_mid))}
        {row("Post-fill / confirmation horizon target", capturedAt(x?.post_fill_target_at))}
        {row("Post-fill quote captured", capturedAt(x?.post_fill_at))}
        {row("Post-fill quote source", quoteSource(x?.post_fill_source, x?.post_fill_quote_age_ms))}
        {row("Net fees (fees less rebates)", executionUsd(x?.net_fees))}
        {row("Filled slippage q × (p − m₀)", executionUsd(x?.filled_slippage))}
        {row("Slippage 100 × (p − m₀)", executionCents(x?.slippage_c))}
        {row("Estimated missed cost (Q − q) × (mₕ − m₀)", executionUsd(x?.missed_cost))}
        {row("Shortfall: slippage + missed cost + net fees", executionUsd(x?.shortfall))}
        {row("Effective spread 200 × (p − mƒ)", executionCents(x?.effective_spread_c))}
        {row("Trader markout 100 × (m₊ − p)", executionCents(x?.markout_c))}
        {row("Realized spread 200 × (p − m₊)", executionCents(x?.realized_spread_c))}
      </dl>
      <p className="text-xs leading-relaxed text-muted-foreground">Q = budget / decision midpoint is a hypothetical target, not exchange requested shares. Fill-time proxies are not true fill moments; effective spread is unavailable without a verified fill-time quote. Realized spread = −2 × trader markout. These diagnostics are not additional shortfall charges.</p>
      {!x || x.missing.length ? <p className="text-xs text-muted-foreground">Unavailable inputs: {x?.missing.length ? x.missing.map((item) => item.replace(/_/g, " ")).join(", ") : "Historical execution measurements were not captured."}</p> : null}
    </DialogContent>
  </Dialog>;
}

// Every order of one bot: the fills, and the orders that bought nothing with the reason.
export default function BotTrades({ botId, scope }: { botId: string; scope: "all" | "run" }) {
  const isMobile = useIsMobile();
  const [detail, setDetail] = useState<BotTradeEvent | null>(null);
  const [sort, setSort] = useState<{ key: SortKey; descending: boolean }>({ key: "at", descending: true });
  const [kind, setKind] = useState<BotTradeKind>("all");
  const [reason, setReason] = useState<string | null>(null);
  const { data, isLoading, isError } = useQuery<Trades>({
    queryKey: ["bot-trades", botId, scope, kind, reason],
    queryFn: () => apiClient.getBotTrades(botId, scope, kind, reason),
    refetchInterval: 60_000,
    placeholderData: (prev) => prev,
  });
  const events = useMemo(() => [...(data?.events ?? [])].sort((a, b) => {
    const av = sortValue(a, sort.key);
    const bv = sortValue(b, sort.key);
    // Missing values stay last in either direction.
    if (av == null) return bv == null ? 0 : 1;
    if (bv == null) return -1;
    const comparison = typeof av === "number" && typeof bv === "number"
      ? av - bv : String(av).localeCompare(String(bv), undefined, { numeric: true });
    return sort.descending ? -comparison : comparison;
  }), [data?.events, sort]);
  const s = data?.summary;
  const chip = (active: boolean) =>
    `rounded px-2 py-1 text-[11px] whitespace-nowrap max-md:py-1.5 max-md:text-xs ${
      active ? "bg-muted text-foreground" : "text-muted-foreground hover:text-foreground"
    }`;
  const pick = (k: BotTradeKind, r: string | null = null) => { setKind(k); setReason(r); };

  return (
    <Card data-testid="bot-trades">
      <CardContent className="p-0">
        <ExecutionAnalysis summary={s?.execution} scope={scope} />
        <div className="flex flex-wrap items-center gap-2 px-4 pt-3 pb-2">
          <div className="text-xs font-medium mr-auto">Trades and misses</div>
          {s?.fill_rate != null ? (
            <div className="font-mono text-[11px] text-muted-foreground">
              filled {s.sent_filled} / {s.sent} sent · {(s.fill_rate * 100).toFixed(0)}%
              {s.retries ? ` · retries filled ${s.retries_filled} / ${s.retries}` : ""}
            </div>
          ) : null}
          <div className="flex rounded-md border border-border bg-background/60 p-0.5 max-md:w-full">
            {([["all", "All"], ["trade", "Trades"], ["miss", "Misses"]] as const).map(([k, label]) => (
              <button key={k} type="button" className={`${chip(kind === k && !reason)} max-md:flex-1`}
                aria-pressed={kind === k && !reason} onClick={() => pick(k)} data-testid={`button-trades-${k}`}>
                {label}
                {s ? <span className="ml-1 font-mono opacity-70">
                  {k === "trade" ? s.trades : k === "miss" ? s.misses : s.trades + s.misses}
                </span> : null}
              </button>
            ))}
          </div>
        </div>
        {s?.reasons.length ? (
          <div className="flex gap-1 overflow-x-auto px-4 pb-2 [scrollbar-width:none]" aria-label="Miss reasons">
            {s.reasons.map((r) => (
              <button key={r.reason} type="button" className={`${chip(reason === r.reason)} border border-border`}
                aria-pressed={reason === r.reason} onClick={() => (reason === r.reason ? pick("all") : pick("miss", r.reason))}>
                {reasonLabel(r.reason)} <span className="font-mono opacity-70">{r.count.toLocaleString()}</span>
              </button>
            ))}
          </div>
        ) : null}

        {isLoading ? (
          <div className="px-4 pb-4"><Skeleton className="h-40" /></div>
        ) : isError || !data ? (
          <div className="text-sm text-muted-foreground py-8 text-center">The trades did not load.</div>
        ) : !data.events.length ? (
          <div className="text-sm text-muted-foreground py-8 text-center">Nothing in this view.</div>
        ) : isMobile ? (
          <ul className="max-h-[70vh] overflow-y-auto divide-y divide-border/50 px-4">
            {events.map((e, i) => <EventItem key={`${e.at}-${i}`} e={e} onDetail={() => setDetail(e)} />)}
          </ul>
        ) : (
          <div className="max-h-[480px] overflow-y-auto">
            <Table>
              <TableHeader className="sticky top-0 bg-card">
                <TableRow>
                  {SORT_COLUMNS.map(([key, label], index) => (
                    <TableHead key={key} className={index >= 5 ? "text-right" : undefined}
                      aria-sort={sort.key === key ? (sort.descending ? "descending" : "ascending") : "none"}>
                      <button type="button"
                        className={`inline-flex items-center gap-1 whitespace-nowrap rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring hover:text-foreground ${index >= 5 ? "justify-end" : ""}`}
                        onClick={() => setSort((current) => ({ key, descending: current.key === key ? !current.descending : false }))}>
                        {label}<span aria-hidden="true" className="text-xs">{sort.key === key ? (sort.descending ? "↓" : "↑") : "↕"}</span>
                      </button>
                    </TableHead>
                  ))}
                  <TableHead><span className="sr-only">Execution details</span></TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {events.map((e, i) => <EventRow key={`${e.at}-${i}`} e={e} onDetail={() => setDetail(e)} />)}
              </TableBody>
            </Table>
          </div>
        )}
      </CardContent>
      <ExecutionDetail event={detail} onClose={() => setDetail(null)} />
    </Card>
  );
}
