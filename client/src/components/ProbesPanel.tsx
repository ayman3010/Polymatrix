import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { apiClient, type Probe, type ProbeOrder, type ProbeRow } from "@/lib/apiClient";

const REFRESH_MS = 30_000;
const LIVE_COLOR = "hsl(217 91% 60%)";
const PAPER_COLOR = "hsl(var(--muted-foreground))";

const ET_TIME = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function et(iso: string | null | undefined) {
  return iso ? ET_TIME.format(new Date(iso)) : "–";
}

function usd(v: number | null | undefined, digits = 2) {
  return v == null ? "–" : `$${v.toFixed(digits)}`;
}

function signed(v: number | null | undefined) {
  if (v == null) return "–";
  const s = Math.abs(v).toFixed(2);
  return v > 0 ? `+$${s}` : v < 0 ? `−$${s}` : `$${s}`;
}

function tone(v: number | null | undefined) {
  if (v == null || Math.abs(v) < 0.005) return "text-muted-foreground";
  return v > 0 ? "text-emerald-500" : "text-rose-500";
}

function running(row: ProbeRow | null) {
  return row?.unit_state === "active";
}

function ProbeCard({ probe, selected, onSelect }: { probe: Probe; selected: boolean; onSelect: () => void }) {
  const live = probe.live;
  const twin = probe.twin;
  const main = live ?? twin;
  const on = running(main);
  const units = main && main.units_total > 1 ? ` ${main.units_active}/${main.units_total}` : "";
  return (
    <button
      type="button"
      onClick={onSelect}
      data-testid={`probe-${probe.name}`}
      className={`w-full rounded-lg border p-3 text-left transition-colors ${
        selected ? "border-primary bg-primary/5" : "border-border hover:bg-muted/40"
      }`}
    >
      <div className="flex items-center gap-2">
        <span className={`h-2 w-2 shrink-0 rounded-full ${on ? "bg-emerald-400" : "bg-muted-foreground/40"}`} />
        <span className="truncate font-medium">{probe.label}</span>
        <span className="ml-auto shrink-0 text-xs text-muted-foreground">
          {on ? "Running" : "Stopped"}{units}
        </span>
      </div>
      {main?.stopped ? <div className="mt-1 truncate text-xs text-amber-500">{main.stopped}</div> : null}
      <div className="mt-2 grid grid-cols-3 gap-x-2 gap-y-1 text-xs">
        <div className="text-muted-foreground">Live P&L</div>
        <div className="text-muted-foreground">Paper P&L</div>
        <div className="text-muted-foreground">Fills</div>
        <div className={`font-mono ${tone(live?.settled_pnl)}`}>{live ? signed(live.settled_pnl) : "–"}</div>
        <div className={`font-mono ${tone(twin?.settled_pnl)}`}>{twin ? signed(twin.settled_pnl) : "–"}</div>
        <div className="font-mono">
          {live ? live.fills : "–"}
          {twin ? <span className="text-muted-foreground"> / {twin.fills}</span> : null}
        </div>
        <div className="text-muted-foreground">Stop</div>
        <div className="text-muted-foreground">Budget left</div>
        <div className="text-muted-foreground">Held</div>
        <div className="font-mono">{usd(main?.stop_usd, 0)}</div>
        <div className="font-mono">{usd(main?.budget_left)}</div>
        <div className="font-mono">{usd(main?.held_usd)}</div>
      </div>
    </button>
  );
}

type Point = { t: number; live?: number; paper?: number };

function PnlChart({ name, hasTwin }: { name: string; hasTwin: boolean }) {
  const { data } = useQuery({
    queryKey: ["probe-pnl", name],
    queryFn: () => apiClient.getProbePnl(name),
    refetchInterval: REFRESH_MS,
  });
  const points = useMemo(() => {
    const series = data?.series ?? {};
    const events: { t: number; key: "live" | "paper"; v: number }[] = [];
    for (const p of series.live ?? []) events.push({ t: Date.parse(p.t), key: "live", v: p.pnl });
    for (const p of series["dry-run"] ?? []) events.push({ t: Date.parse(p.t), key: "paper", v: p.pnl });
    events.sort((a, b) => a.t - b.t);
    if (!events.length) return [] as Point[];
    const out: Point[] = [{ t: events[0].t - 60_000, live: 0, ...(hasTwin ? { paper: 0 } : {}) }];
    let live = 0;
    let paper = 0;
    for (const e of events) {
      if (e.key === "live") live = e.v;
      else paper = e.v;
      out.push({ t: e.t, live, ...(hasTwin ? { paper } : {}) });
    }
    out.push({ ...out[out.length - 1], t: Date.now() });
    return out;
  }, [data, hasTwin]);

  return (
    <Card>
      <CardContent className="space-y-2 p-3 sm:p-4">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
          <span className="font-medium text-foreground">Settled P&L</span>
          <span className="flex items-center gap-1">
            <span className="h-0.5 w-3 rounded" style={{ background: LIVE_COLOR }} />Live
          </span>
          {hasTwin ? (
            <span className="flex items-center gap-1">
              <span className="h-0.5 w-3 rounded border-t border-dashed" style={{ borderColor: PAPER_COLOR }} />Paper
            </span>
          ) : null}
        </div>
        {points.length ? (
          <div className="h-52 sm:h-64">
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={points} margin={{ top: 4, right: 8, bottom: 0, left: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="hsl(var(--border))" vertical={false} />
                <XAxis
                  dataKey="t"
                  type="number"
                  scale="time"
                  domain={["dataMin", "dataMax"]}
                  tickFormatter={(t) => et(new Date(t).toISOString())}
                  tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }}
                  minTickGap={40}
                />
                <YAxis
                  tickFormatter={(v) => `$${v}`}
                  tick={{ fontSize: 11, fill: "hsl(var(--muted-foreground))" }}
                  width={44}
                />
                <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" strokeOpacity={0.5} />
                <Tooltip
                  contentStyle={{ background: "hsl(var(--popover))", border: "1px solid hsl(var(--border))", fontSize: 12 }}
                  labelFormatter={(t) => `${et(new Date(Number(t)).toISOString())} ET`}
                  formatter={(v: number, k: string) => [signed(v), k === "live" ? "Live" : "Paper"]}
                />
                <Line type="stepAfter" dataKey="live" stroke={LIVE_COLOR} strokeWidth={2} dot={false} isAnimationActive={false} />
                {hasTwin ? (
                  <Line
                    type="stepAfter"
                    dataKey="paper"
                    stroke={PAPER_COLOR}
                    strokeWidth={1.5}
                    strokeDasharray="4 3"
                    dot={false}
                    isAnimationActive={false}
                  />
                ) : null}
              </LineChart>
            </ResponsiveContainer>
          </div>
        ) : (
          <div className="flex h-24 items-center justify-center text-sm text-muted-foreground">No settled fills</div>
        )}
      </CardContent>
    </Card>
  );
}

function result(o: ProbeOrder) {
  if (o.payout == null) return <span className="text-muted-foreground">Open</span>;
  if (o.payout >= 0.99) return <span className="text-emerald-500">Won</span>;
  if (o.payout <= 0.01) return <span className="text-rose-500">Lost</span>;
  return <span className="text-muted-foreground">{`Void ${o.payout}`}</span>;
}

function OrdersTable({ title, orders, missed }: { title: string; orders: ProbeOrder[]; missed: boolean }) {
  const total = orders.reduce((s, o) => s + (o.pnl ?? 0), 0);
  const settled = orders.filter((o) => o.pnl != null).length;
  return (
    <Card className="min-w-0">
      <CardContent className="space-y-2 p-0">
        <div className="flex items-center gap-2 px-3 pt-3 text-sm sm:px-4">
          <span className="font-medium">{title}</span>
          <span className="font-mono text-xs text-muted-foreground">{orders.length}</span>
          <span className={`ml-auto font-mono text-sm ${tone(settled ? total : null)}`}>
            {settled ? signed(total) : "–"}
          </span>
        </div>
        {orders.length ? (
          <div className="max-h-[420px] overflow-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="whitespace-nowrap">Time ET</TableHead>
                  <TableHead>Market</TableHead>
                  <TableHead>Side</TableHead>
                  <TableHead className="text-right">Price</TableHead>
                  <TableHead className="text-right">Cost</TableHead>
                  <TableHead>Result</TableHead>
                  <TableHead className="text-right">P&L</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {orders.map((o) => {
                  const cost = missed ? (o.shares != null && o.price != null ? o.shares * o.price : o.usd) : o.cost;
                  return (
                    <TableRow key={o.order_id}>
                      <TableCell className="whitespace-nowrap font-mono text-xs">
                        {et(missed ? o.posted_at : o.filled_at ?? o.posted_at)}
                      </TableCell>
                      <TableCell className="max-w-[16rem] truncate text-xs" title={o.market ?? o.slug ?? ""}>
                        {o.market ?? o.slug ?? "–"}
                      </TableCell>
                      <TableCell className="max-w-[9rem] truncate text-xs" title={o.outcome ?? ""}>
                        {o.outcome ?? "–"}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">
                        {o.price != null ? `${(o.price * 100).toFixed(1)}¢` : "–"}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs">{usd(cost)}</TableCell>
                      <TableCell className="text-xs">{result(o)}</TableCell>
                      <TableCell className={`text-right font-mono text-xs ${tone(o.pnl)}`}>{signed(o.pnl)}</TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        ) : (
          <div className="px-4 pb-4 text-sm text-muted-foreground">None</div>
        )}
      </CardContent>
    </Card>
  );
}

function Orders({ name, mode }: { name: string; mode: string }) {
  const { data, isLoading } = useQuery({
    queryKey: ["probe-orders", name, mode],
    queryFn: () => apiClient.getProbeOrders(name, mode),
    refetchInterval: REFRESH_MS,
  });
  if (isLoading) return <Skeleton className="h-40 w-full" />;
  const orders = data?.orders ?? [];
  const made = orders.filter((o) => o.status === "filled");
  const missed = orders.filter((o) => o.status === "missed");
  return (
    <div className="grid min-w-0 gap-3 xl:grid-cols-2">
      <OrdersTable title="Trades made" orders={made} missed={false} />
      <OrdersTable title="Trades missed" orders={missed} missed />
    </div>
  );
}

export default function ProbesPanel({ enabled }: { enabled: boolean }) {
  const { data, isLoading, error } = useQuery({
    queryKey: ["probes"],
    queryFn: () => apiClient.getProbes(),
    enabled,
    refetchInterval: REFRESH_MS,
  });
  const probes = data?.probes ?? [];
  const [selected, setSelected] = useState<string | null>(null);
  const [mode, setMode] = useState<"live" | "dry-run">("live");
  useEffect(() => {
    if (!selected && probes.length) setSelected(probes[0].name);
  }, [probes, selected]);
  const probe = probes.find((p) => p.name === selected) ?? null;
  const tableMode = probe && !probe.live ? "dry-run" : probe && !probe.twin ? "live" : mode;

  if (isLoading) return <Skeleton className="h-48 w-full" />;
  if (error) return <div className="text-sm text-rose-500">{(error as Error).message}</div>;

  return (
    <div className="min-w-0 space-y-3">
      <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
        {probes.map((p) => (
          <ProbeCard key={p.name} probe={p} selected={p.name === selected} onSelect={() => setSelected(p.name)} />
        ))}
      </div>
      {probe ? (
        <>
          <PnlChart name={probe.name} hasTwin={!!probe.twin} />
          {probe.live && probe.twin ? (
            <div className="inline-flex rounded-md border p-0.5 text-xs">
              {(["live", "dry-run"] as const).map((m) => (
                <button
                  key={m}
                  type="button"
                  onClick={() => setMode(m)}
                  className={`rounded px-3 py-1 ${tableMode === m ? "bg-primary text-primary-foreground" : "text-muted-foreground"}`}
                >
                  {m === "live" ? "Live" : "Paper"}
                </button>
              ))}
            </div>
          ) : null}
          <Orders name={probe.name} mode={tableMode} />
        </>
      ) : null}
    </div>
  );
}
