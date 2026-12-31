import { backtestingApi as api, executionSummary, pollWhileActive, type ExecutionSettings, type StrategyReplayJob } from "@/lib/backtestingApi";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { MarketReplayChart, type ReplayResponse, type ReplayTrade, type BookResponse } from "@/components/MarketReplayChart";

type Book = { bids: [string, string][]; asks: [string, string][]; receipt_us: number };
type Result = {
  replay: ReplayResponse;
  summary: { orders: number; fills: number; shares: string; fees: string; pnl_net: string; winner: string; missing_files: string[]; execution?: ExecutionSettings };
  diagnostics: { flagged_fills: number; flagged_notional: number; affected_position_pnl: number | null; mismatch_decisions: number };
  attempts: { order_id: string; outcome: string; side: string; limit: string; time_us: number; status: string; reason?: string | null; filled_shares: number }[];
  books: Record<string, { decision: Book; execution: Book; decision_us: number; execution_us: number }>;
};

export const RunResult = memo(function RunResult({ job, eager = false }: { job: StrategyReplayJob; eager?: boolean }) {
  const status = useQuery<StrategyReplayJob>({
    queryKey: ["backtestJob", job.id],
    queryFn: () => api(`/runs/${job.id}`),
    initialData: job,
    refetchInterval: pollWhileActive,
  });
  const result = useQuery<Result>({
    queryKey: ["backtestResult", job.id],
    queryFn: () => api(`/runs/${job.id}/result`),
    enabled: status.data?.status === "completed",
  });
  const r = result.data;
  const chartData = useMemo(() => r ? {
    ...r.replay,
    unfilledAttempts: r.attempts.filter((a) => a.filled_shares === 0).map((a) => ({
      t: a.time_us / 1000, price: Number(a.limit), outcome: a.outcome.toLowerCase(),
    })),
  } : undefined, [r]);
  const container = useRef<HTMLElement>(null);
  const [visible, setVisible] = useState(eager);
  useEffect(() => {
    if (eager || !container.current) return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) {
        setVisible(true);
        observer.disconnect();
      }
    }, { rootMargin: "80px" });
    observer.observe(container.current);
    return () => observer.disconnect();
  }, [eager]);
  const loadBook = useCallback(async (trade: ReplayTrade, outcome: string, mode: string): Promise<BookResponse> => {
    const saved = r!.books[trade.id!];
    const book = mode === "decision" ? saved.decision : saved.execution;
    const levels = (rows: [string, string][]) => rows.map(([p, q]) => ({ price: Number(p), size: Number(q) }));
    const upBids = levels(book.bids), upAsks = levels(book.asks);
    const time = (mode === "decision" ? saved.decision_us : saved.execution_us) / 1000;
    return {
      t: time, deltaMs: time - trade.t, outcome,
      bids: outcome === "down" ? upAsks.map((x) => ({ ...x, price: 1 - x.price })) : upBids,
      asks: outcome === "down" ? upBids.map((x) => ({ ...x, price: 1 - x.price })) : upAsks,
    };
  }, [r]);
  return (
    <section ref={container} className="space-y-3 min-w-0" style={{ contentVisibility: "auto", containIntrinsicSize: "auto 700px" }}>
      {(status.error || result.error) && <p role="alert" className="text-destructive">{String(status.error || result.error)}</p>}
      {!r && (
        <p role="status" className="text-muted-foreground">
          {status.data?.status}{status.data?.error ? `: ${status.data.error}` : ""}
        </p>
      )}
      {r && (
        <>
          {visible
            ? <MarketReplayChart identity={job.id} slug={job.market} replay={chartData} loadBook={loadBook} simulated />
            : <div className="h-96 border rounded flex items-center justify-center text-muted-foreground">Chart loads as you scroll into view.</div>}
          <div className="grid grid-cols-3 md:grid-cols-6 gap-3 rounded border p-3 text-sm">
            {Object.entries({
              Orders: r.summary.orders,
              Fills: r.summary.fills,
              Shares: Number(r.summary.shares).toFixed(4),
              Fees: `$${Number(r.summary.fees).toFixed(4)}`,
              Winner: r.summary.winner,
              "Net P&L": `$${Number(r.summary.pnl_net).toFixed(4)}`,
            }).map(([k, v]) => (
              <div key={k}>
                <div className="text-muted-foreground text-xs">{k}</div>
                <div className="font-mono">{v}</div>
              </div>
            ))}
          </div>
          <p className="text-xs text-muted-foreground">
            Mismatch diagnostics: {r.diagnostics.flagged_fills} flagged fills · ${r.diagnostics.flagged_notional.toFixed(4)} notional · affected-position P&L {r.diagnostics.affected_position_pnl === null ? "unresolved" : `$${r.diagnostics.affected_position_pnl.toFixed(4)}`} · {r.diagnostics.mismatch_decisions} flagged decision observations.
          </p>
          {r.summary.execution && (
            <p className="text-xs text-muted-foreground" data-testid="text-run-execution">Execution: {executionSummary(r.summary.execution)}</p>
          )}
          {r.summary.missing_files.length > 0 && (
            <p className="text-amber-600 text-sm">Unavailable streams: {r.summary.missing_files.join(", ")}</p>
          )}
          <details open={r.attempts.some(a => a.filled_shares === 0)} className="border rounded p-3 text-sm">
            <summary>Order attempts ({r.attempts.length})</summary>
            {r.attempts.length === 0 && <p className="mt-2">No entry signal under these rules.</p>}
            {r.attempts.map((a) => (
              <p className="font-mono text-xs mt-2" key={a.order_id}>
                {new Date(a.time_us / 1000).toISOString()} · {a.side} {a.outcome} · limit {Number(a.limit) * 100}¢ · {a.status} · {a.filled_shares} shares filled
                {a.reason && <span className="block font-sans text-muted-foreground mt-1">Reason: {a.reason.replaceAll("_", " ")}</span>}
                {!a.reason && a.filled_shares === 0 && <span className="block font-sans text-muted-foreground mt-1">No detailed reason recorded. Run again to capture execution diagnostics.</span>}
              </p>
            ))}
          </details>
        </>
      )}
    </section>
  );
});
