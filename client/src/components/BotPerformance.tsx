import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Activity } from "lucide-react";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { StatusBar } from "@/components/beui/charts/status-bar";
import { apiClient, type PerfHour, type PerfReport } from "@/lib/apiClient";

type Level = "good" | "warn" | "bad" | "none";

// Green up to the first target, red above the second, amber between.
function level(value: number | null | undefined, target?: [number, number]): Level {
  if (value == null || !target) return "none";
  if (value <= target[0]) return "good";
  return value <= target[1] ? "warn" : "bad";
}

const TONE: Record<Level, string> = {
  good: "text-emerald-500",
  warn: "text-amber-500",
  bad: "text-rose-500",
  none: "text-muted-foreground",
};
const DOT: Record<Level, string> = {
  good: "bg-emerald-400",
  warn: "bg-amber-400",
  bad: "bg-rose-400",
  none: "bg-muted-foreground/40",
};

function fmt(value: number | null | undefined, unit = "", digits = 0) {
  return value == null ? "–" : `${value.toFixed(digits)}${unit}`;
}

function hourLabel(iso: string) {
  const d = new Date(iso);
  return `${d.toISOString().slice(5, 10)} ${d.toISOString().slice(11, 13)}:00`;
}

function Tile({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone: Level }) {
  return (
    <Card>
      <CardContent className="p-4 space-y-1">
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <span className={`h-1.5 w-1.5 rounded-full ${DOT[tone]}`} />
          {label}
        </div>
        <div className={`font-mono text-2xl font-semibold ${TONE[tone]}`}>{value}</div>
        {sub ? <div className="text-xs text-muted-foreground">{sub}</div> : null}
      </CardContent>
    </Card>
  );
}

type Series = { key: string; name: string; color: string; value: (h: PerfHour) => number | null | undefined };

// One measure over the hours of the report; the dashed lines are the green and red limits of `target`.
function MetricChart({ title, unit, hours, series, target }: {
  title: string;
  unit: string;
  hours: PerfHour[];
  series: Series[];
  target?: [number, number];
}) {
  const points = hours.map((h) => {
    const point: Record<string, number | string | null> = { hour: hourLabel(h.hour).slice(6) };
    for (const s of series) point[s.key] = s.value(h) ?? null;
    return point;
  });
  return (
    <Card>
      <CardContent className="p-4 space-y-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
          <span className="font-medium text-foreground">{title}</span>
          {series.map((s) => (
            <span key={s.key} className="flex items-center gap-1">
              <span className="h-0.5 w-3 rounded" style={{ background: s.color }} />
              {s.name}
            </span>
          ))}
        </div>
        <div className="h-40">
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={points} margin={{ top: 4, right: 8, bottom: 0, left: -12 }}>
              <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
              <XAxis dataKey="hour" tick={{ fontSize: 10 }} stroke="hsl(var(--muted-foreground))" minTickGap={24} />
              <YAxis tick={{ fontSize: 10 }} stroke="hsl(var(--muted-foreground))" width={44} />
              <Tooltip
                contentStyle={{ background: "hsl(var(--card))", border: "1px solid hsl(var(--border))", fontSize: 12 }}
                formatter={(v: number, name: string) => [v == null ? "–" : `${v}${unit}`, name]}
              />
              {target ? (
                <>
                  <ReferenceLine y={target[0]} stroke="#34d399" strokeDasharray="4 4" />
                  <ReferenceLine y={target[1]} stroke="#fb7185" strokeDasharray="4 4" />
                </>
              ) : null}
              {series.map((s) => (
                <Line key={s.key} dataKey={s.key} name={s.name} stroke={s.color} dot={false} strokeWidth={2}
                  connectNulls isAnimationActive={false} />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      </CardContent>
    </Card>
  );
}

const HOUR_STATUSES = [
  { id: "good", label: "Within limits", color: "#059669" },
  { id: "warn", label: "Near limit", color: "#d97706" },
  { id: "bad", label: "Over limit", color: "#e11d48" },
  { id: "none", label: "No data", color: "hsl(var(--muted-foreground))" },
];
const RANK: Record<Level, number> = { none: 0, good: 1, warn: 2, bad: 3 };

// One bar per hour: the worst level of the tile measures, with the measures off target.
function hourStatus(h: PerfHour, t: PerfReport["targets"]) {
  const checks: [string, Level][] = [
    ["Binance → order sent", level(h.stale_ask.p50, t.stale_ask_p50_ms)],
    ["disconnects", level(h.buckets ? (h.closes * 12) / h.buckets : null, t.closes_per_hour)],
    ["loop pause", level(h.loop?.max, t.loop_pause_max_ms)],
    ["order answer", level(h.order_ms?.p50 ?? null, t.order_p50_ms)],
    ["monitor CPU", level(h.monitor_cpu_pct, t.monitor_cpu_pct)],
    ["CPU steal", level(h.box_steal_pct, t.box_steal_pct)],
  ];
  const worst = checks.reduce<Level>((acc, [, l]) => (RANK[l] > RANK[acc] ? l : acc), "none");
  const off = checks.filter(([, l]) => l === "warn" || l === "bad").map(([name]) => name);
  return {
    id: h.hour,
    label: `${hourLabel(h.hour)} UTC`,
    status: worst,
    description: off.length ? off.join(", ") : undefined,
  };
}

const BLUE = "#60a5fa";
const VIOLET = "#a78bfa";
const AMBER = "#fbbf24";

// The last full hour, or the running hour when it is the only one.
function headline(report: PerfReport): PerfHour | undefined {
  const full = report.hours.filter((h) => h.buckets >= 12);
  return full[full.length - 1] ?? report.hours[report.hours.length - 1];
}

const LATENCY_STAGES = [
  ["executor_queue_ms", "Executor queue", "Time waiting for the order executor."],
  ["create_ms", "Create / sign", "Order creation and signing."],
  ["request_prepare_ms", "Request preparation", "Prepare the HTTP request before sending."],
  ["connection_acquire_ms", "Connection acquisition", "Acquire a connection, including any connection setup."],
  ["connection_setup_ms", "Connection setup", "Setup within connection acquisition; do not add both."],
  ["request_upload_ms", "Request upload", "Send the request headers and body."],
  ["upload_to_response_headers_ms", "Upload → response headers", "Response wait includes network and exchange processing."],
  ["response_download_parse_ms", "Response download / parse", "Read and parse the HTTP response."],
  ["post_ms", "Taker POST roundtrip", "Entire POST call through HTTP return, including failed calls."],
  ["post_to_notice_ms", "POST → fill notice", "From POST start to a matching stream fill notice."],
  ["upload_to_notice_ms", "Upload → fill notice", "From upload completion to a matching stream fill notice."],
  ["notice_to_http_return_ms", "Fill notice → HTTP return", "Signed: positive when the notice arrives before HTTP return; negative when it arrives later."],
] as const;

export default function BotPerformance({ enabled }: { enabled: boolean }) {
  const [selectedLatencyHour, setSelectedLatencyHour] = useState<string | null>(null);
  const { data, isLoading, error } = useQuery<PerfReport>({
    queryKey: ["perf", 24],
    queryFn: () => apiClient.getPerf(24),
    enabled,
    refetchInterval: 60_000,
  });

  if (isLoading) {
    return (
      <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
        {Array.from({ length: 4 }, (_, i) => <Skeleton key={i} className="h-24" />)}
      </div>
    );
  }
  if (error || !data) {
    return <div className="text-sm text-muted-foreground">Could not load the performance data.</div>;
  }
  if (!data.hours.length) {
    return (
      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <Activity className="h-4 w-4" /> No snapshots yet. The box writes one every 5 minutes.
      </div>
    );
  }

  const t = data.targets;
  const h = headline(data)!;
  const perHour = h.buckets ? 12 / h.buckets : 1;
  const latest = data.latest;
  const rows = [...data.hours].reverse();
  const latestMeasured = rows.find((row) => row.latency && (
    row.latency.post_count > 0 || Object.values(row.latency.stages).some((stage) => stage.n > 0)
  ));
  const latencyHour = rows.find((row) => row.hour === selectedLatencyHour) ?? latestMeasured ?? rows[0];
  const latency = latencyHour.latency;
  const hasLatency = latency && (latency.post_count > 0 || Object.values(latency.stages).some((stage) => stage.n > 0));

  return (
    <div className="space-y-4">
      <div className="text-xs text-muted-foreground">
        {h.buckets >= 12 ? "Last full hour" : "This hour so far"}: {hourLabel(h.hour)} UTC. Updated every 5 minutes
        {latest ? `, last at ${latest.bucket_end.slice(11, 16)} UTC` : ""}.
      </div>
      <Card>
        <CardContent className="p-4">
          <StatusBar label="Hourly health" statuses={HOUR_STATUSES} data={data.hours.map((x) => hourStatus(x, t))} />
        </CardContent>
      </Card>
      <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
        <Tile
          label="Binance → order sent (median)"
          value={fmt(h.stale_ask.p50, " ms")}
          sub={`p90 ${fmt(h.stale_ask.p90, " ms")} · p99 ${fmt(h.stale_ask.p99, " ms")} · ${h.stale_ask.n} decisions`}
          tone={level(h.stale_ask.p50, t.stale_ask_p50_ms)}
        />
        <Tile
          label="Polymarket disconnects / hour"
          value={fmt(h.closes * perHour)}
          sub={`${fmt(h.seconds_without_data * perHour, " s", 1)} without data`}
          tone={level(h.closes * perHour, t.closes_per_hour)}
        />
        <Tile
          label="Longest loop pause"
          value={fmt(h.loop?.max, " ms")}
          sub={h.loop ? `${h.loop.pauses} pauses of 50 ms+ · p99 ${fmt(h.loop.p99, " ms")}` : "no probe data yet"}
          tone={level(h.loop?.max, t.loop_pause_max_ms)}
        />
        <Tile
          label="Order sent → answer (median)"
          value={fmt(h.order_ms?.p50, " ms")}
          sub={`${h.order_ms?.n ?? 0} live orders · CLOB check ${fmt(h.clob_check_ms?.p50, " ms")}`}
          tone={level(h.order_ms?.p50 ?? null, t.order_p50_ms)}
        />
        <Tile
          label="Taker POST roundtrip (median)"
          value={fmt(h.hold_ms.all.p50, " ms")}
          sub={`fills ${fmt(h.hold_ms.fill.p50, " ms")} · misses ${fmt(h.hold_ms.kill.p50, " ms")} · max ${fmt(h.hold_ms.all.max, " ms")} · ${h.hold_ms.fill.n} fills / ${h.hold_ms.kill.n} misses`}
          tone="none"
        />
        <Tile
          label="Monitor CPU"
          value={fmt(h.monitor_cpu_pct, "%")}
          sub={latest?.monitor?.memory_mb != null ? `${latest.monitor.memory_mb} MB memory` : undefined}
          tone={level(h.monitor_cpu_pct, t.monitor_cpu_pct)}
        />
        <Tile
          label="Box CPU steal"
          value={fmt(h.box_steal_pct, "%", 1)}
          sub={`box CPU ${fmt(h.box_cpu_pct, "%")}`}
          tone={level(h.box_steal_pct, t.box_steal_pct)}
        />
      </div>
      <Card>
        <CardContent className="p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="text-sm font-medium">Taker latency breakdown</div>
              <div className="text-xs text-muted-foreground">Latest measured hour by default; includes the running hour.</div>
            </div>
            <Select value={selectedLatencyHour ?? "latest"} onValueChange={(value) => setSelectedLatencyHour(value === "latest" ? null : value)}>
              <SelectTrigger className="w-64" aria-label="Latency measurement hour"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="latest">Latest measured hour</SelectItem>
                {rows.map((row) => <SelectItem key={row.hour} value={row.hour}>{hourLabel(row.hour)} UTC</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
          <div className="text-xs text-muted-foreground">{hourLabel(latencyHour.hour)} UTC{latencyHour.buckets < 12 ? " · hour in progress" : ""}</div>
          {latency ? (
            <div className="flex flex-wrap gap-x-5 gap-y-1 text-xs">
              <span>POSTs <span className="font-mono">{latency.post_count}</span></span>
              <span>HTTP traced <span className="font-mono">{latency.traced_count} / {latency.post_count}</span></span>
              <span>Failed POSTs <span className="font-mono">{latency.failed_count}</span></span>
              <span>Matched fill notices <span className="font-mono">{latency.fill_notice_count}</span></span>
            </div>
          ) : null}
          {hasLatency ? (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Stage</TableHead>
                  <TableHead className="text-right">Median</TableHead>
                  <TableHead className="text-right">p90</TableHead>
                  <TableHead className="text-right">Max</TableHead>
                  <TableHead className="text-right">Samples</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {LATENCY_STAGES.map(([key, label, description]) => {
                  const times = latency.stages[key];
                  return (
                    <TableRow key={key}>
                      <TableCell>
                        <div className="text-xs font-medium">{label}</div>
                        <div className="text-xs text-muted-foreground">{description}</div>
                      </TableCell>
                      <TableCell className="text-right font-mono whitespace-nowrap">{fmt(times?.n ? times.p50 : null, " ms", 1)}</TableCell>
                      <TableCell className="text-right font-mono whitespace-nowrap">{fmt(times?.n ? times.p90 : null, " ms", 1)}</TableCell>
                      <TableCell className="text-right font-mono whitespace-nowrap">{fmt(times?.n ? times.max : null, " ms", 1)}</TableCell>
                      <TableCell className="text-right font-mono">{times?.n ?? 0}</TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          ) : <div className="text-sm text-muted-foreground">No latency measurements for this hour. Waiting for instrumented orders.</div>}
          <div className="text-xs text-muted-foreground space-y-1">
            <p>Stream coverage: {latency && Object.keys(latency.stream_states).length
              ? Object.entries(latency.stream_states).map(([state, count]) => `${state}: ${count}`).join(" · ")
              : "no stream coverage recorded"}.</p>
            <p>A missing fill notice does not mean a failed fill. Notice timings include only matched notices. A subscription sent does not confirm authentication; a user event confirms stream activity.</p>
            <p>Response wait includes network and exchange processing, not a pure exchange hold. Connection setup is part of acquisition; stages must not be summed. Exact DNS time and connection pool wait are unavailable.</p>
          </div>
        </CardContent>
      </Card>
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <MetricChart title="Binance → order sent" unit=" ms" hours={data.hours} target={t.stale_ask_p50_ms} series={[
          { key: "p50", name: "median", color: BLUE, value: (x) => x.stale_ask.p50 },
          { key: "p99", name: "p99", color: VIOLET, value: (x) => x.stale_ask.p99 },
        ]} />
        <MetricChart title="Order sent → answer" unit=" ms" hours={data.hours} target={t.order_p50_ms} series={[
          { key: "order", name: "live orders (median)", color: BLUE, value: (x) => x.order_ms?.p50 },
          { key: "clob", name: "CLOB check (median)", color: AMBER, value: (x) => x.clob_check_ms?.p50 },
        ]} />
        <MetricChart title="Taker POST roundtrip" unit=" ms" hours={data.hours} series={[
          { key: "fill", name: "fills (median)", color: BLUE, value: (x) => x.hold_ms.fill.p50 },
          { key: "kill", name: "misses (median)", color: VIOLET, value: (x) => x.hold_ms.kill.p50 },
          { key: "max", name: "longest", color: AMBER, value: (x) => x.hold_ms.all.max },
        ]} />
        <MetricChart title="Taker response wait / signing" unit=" ms" hours={data.hours} series={[
          { key: "wait", name: "upload → headers (median)", color: BLUE, value: (x) => x.latency?.stages.upload_to_response_headers_ms?.p50 },
          { key: "sign", name: "create / sign (median)", color: VIOLET, value: (x) => x.latency?.stages.create_ms?.p50 },
        ]} />
        <MetricChart title="Loop pauses" unit=" ms" hours={data.hours} target={t.loop_pause_max_ms} series={[
          { key: "max", name: "longest", color: VIOLET, value: (x) => x.loop?.max },
          { key: "p99", name: "p99", color: BLUE, value: (x) => x.loop?.p99 },
        ]} />
        <MetricChart title="Polymarket disconnects / hour" unit="" hours={data.hours} target={t.closes_per_hour} series={[
          { key: "closes", name: "disconnects", color: BLUE, value: (x) => (x.buckets ? Math.round(x.closes * 12 / x.buckets) : null) },
          { key: "nodata", name: "seconds without data", color: AMBER, value: (x) => x.seconds_without_data },
        ]} />
        <MetricChart title="CPU" unit="%" hours={data.hours} target={t.monitor_cpu_pct} series={[
          { key: "monitor", name: "monitor", color: BLUE, value: (x) => x.monitor_cpu_pct },
          { key: "box", name: "box", color: VIOLET, value: (x) => x.box_cpu_pct },
          { key: "steal", name: "steal", color: AMBER, value: (x) => x.box_steal_pct },
        ]} />
      </div>
      {latest ? (
        <div className="text-xs text-muted-foreground font-mono">
          monitor {latest.monitor?.active ?? "?"} since {latest.monitor?.started ?? "?"} · restarts{" "}
          {latest.monitor?.restarts ?? 0} · deploy {latest.deploy?.commit ?? "?"}
        </div>
      ) : null}
      <Card>
        <CardContent className="p-0">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Hour (UTC)</TableHead>
                <TableHead className="text-right">Delay p50</TableHead>
                <TableHead className="text-right">p90</TableHead>
                <TableHead className="text-right">p99</TableHead>
                <TableHead className="text-right">Decisions</TableHead>
                <TableHead className="text-right">Disconnects</TableHead>
                <TableHead className="text-right">No data</TableHead>
                <TableHead className="text-right">Monitor CPU</TableHead>
                <TableHead className="text-right">Steal</TableHead>
                <TableHead className="text-right">Loop max</TableHead>
                <TableHead className="text-right">Order p50</TableHead>
                <TableHead className="text-right">CLOB check</TableHead>
                <TableHead className="text-right">POST roundtrip p50</TableHead>
                <TableHead className="text-right">POST roundtrip max</TableHead>
                <TableHead className="text-right">Fills / misses</TableHead>
                <TableHead className="text-right">Errors</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={row.hour}>
                  <TableCell className="font-mono text-xs whitespace-nowrap">
                    {hourLabel(row.hour)}
                    {row.buckets < 12 ? <span className="text-muted-foreground"> ({row.buckets * 5} min)</span> : null}
                  </TableCell>
                  <TableCell className={`text-right font-mono ${TONE[level(row.stale_ask.p50, t.stale_ask_p50_ms)]}`}>
                    {fmt(row.stale_ask.p50, " ms")}
                  </TableCell>
                  <TableCell className="text-right font-mono">{fmt(row.stale_ask.p90, " ms")}</TableCell>
                  <TableCell className={`text-right font-mono ${TONE[level(row.stale_ask.p99, t.stale_ask_p99_ms)]}`}>
                    {fmt(row.stale_ask.p99, " ms")}
                  </TableCell>
                  <TableCell className="text-right font-mono">{row.stale_ask.n}</TableCell>
                  <TableCell
                    className={`text-right font-mono ${TONE[level((row.closes * 12) / Math.max(row.buckets, 1), t.closes_per_hour)]}`}
                    title={Object.entries(row.codes).map(([c, n]) => `${c}: ${n}`).join(", ")}
                  >
                    {row.closes}
                  </TableCell>
                  <TableCell className="text-right font-mono">{fmt(row.seconds_without_data, " s", 1)}</TableCell>
                  <TableCell className={`text-right font-mono ${TONE[level(row.monitor_cpu_pct, t.monitor_cpu_pct)]}`}>
                    {fmt(row.monitor_cpu_pct, "%")}
                  </TableCell>
                  <TableCell className="text-right font-mono">{fmt(row.box_steal_pct, "%", 1)}</TableCell>
                  <TableCell className={`text-right font-mono ${TONE[level(row.loop?.max, t.loop_pause_max_ms)]}`}>
                    {fmt(row.loop?.max, " ms")}
                  </TableCell>
                  <TableCell className="text-right font-mono">{fmt(row.order_ms?.p50, " ms")}</TableCell>
                  <TableCell className="text-right font-mono">{fmt(row.clob_check_ms?.p50, " ms")}</TableCell>
                  <TableCell className="text-right font-mono">{fmt(row.hold_ms.all.p50, " ms")}</TableCell>
                  <TableCell className="text-right font-mono">{fmt(row.hold_ms.all.max, " ms")}</TableCell>
                  <TableCell className="text-right font-mono">{row.hold_ms.fill.n} / {row.hold_ms.kill.n}</TableCell>
                  <TableCell className={`text-right font-mono ${row.error_lines ? "text-amber-500" : ""}`}>
                    {row.error_lines}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}
