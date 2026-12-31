// Charts for the Findings tab. A report gets a chart from a ```chart fenced block (JSON),
// and a catalog brief gets one from its "chart" field. See docs/findings_charts.md for the format.
import { useMemo } from "react";
import {
  Area, AreaChart, Bar, BarChart, CartesianGrid, Cell, Legend, Line, LineChart, ReferenceLine,
  ResponsiveContainer, Scatter, ScatterChart, Tooltip, XAxis, YAxis, ZAxis,
} from "recharts";

export type ChartType = "line" | "area" | "bar" | "hbar" | "scatter" | "histogram";
type Row = Record<string, string | number | null>;

export interface ChartSeries {
  key: string;
  label?: string;
  color?: string;
}

export interface ChartSpec {
  type?: ChartType;
  title?: string;
  subtitle?: string;
  /** Key of the x value (category, date or number) in each row. Defaults to the first key. */
  x?: string;
  /** Keys to plot. Defaults to every numeric key except x. */
  series?: (string | ChartSeries)[];
  /** Rows of data, or the same data as CSV text with a header line. */
  data?: Row[];
  csv?: string;
  /** Histogram input: raw numbers and the number of bins. */
  values?: number[];
  bins?: number;
  /** "$" is a prefix. Any other unit ("%", "c", "s", "bps") is a suffix. */
  unit?: string;
  x_unit?: string;
  /** Green above zero, red below. Default: on for one-series bar charts with negative values. */
  signed?: boolean;
  stacked?: boolean;
  /** Plot height in pixels on a wide screen. */
  height?: number;
  /** Source or method line under the chart. */
  note?: string;
}

const PALETTE = ["hsl(var(--chart-1))", "hsl(var(--chart-2))", "hsl(var(--chart-4))", "hsl(var(--chart-3))", "hsl(var(--chart-5))", "#94a3b8", "#14b8a6", "#f97316"];
const POS = "#10b981";
const NEG = "#f43f5e";
const AXIS_TICK = { fill: "hsl(var(--muted-foreground))", fontSize: 11 };
/** Value range for bars: always includes 0 (so a bar length stays true to its value), ends on round ticks. */
function barDomain(p: Prepared): { domain: [number, number]; ticks: number[] } {
  const values = p.rows.flatMap((r) => p.series.map((s) => r[s.key])).filter((v): v is number => typeof v === "number");
  const lo = Math.min(0, ...values);
  const hi = Math.max(0, ...values);
  const raw = (hi - lo || 1) / 4;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((x) => x >= raw) ?? raw;
  const start = Math.floor(lo / step) * step;
  const end = Math.ceil(hi / step) * step;
  const ticks: number[] = [];
  for (let t = start; t <= end + step / 2; t += step) ticks.push(Math.round(t / step) * step);
  return { domain: [start, end], ticks };
}
const ISO_DATE = /^\d{4}-\d{2}-\d{2}(T[\d:.]+Z?)?$/;

export function parseChartSpec(raw: string): { spec?: ChartSpec; error?: string } {
  try {
    const spec = JSON.parse(raw) as ChartSpec;
    if (typeof spec !== "object" || spec === null) return { error: "The chart block is not a JSON object." };
    return { spec };
  } catch (e) {
    return { error: `The chart block is not valid JSON: ${(e as Error).message}` };
  }
}

function parseCsv(csv: string): Row[] {
  const lines = csv.trim().split(/\r?\n/).filter((l) => l.trim());
  const header = lines[0].split(",").map((h) => h.trim());
  return lines.slice(1).map((line) => {
    const cells = line.split(",");
    const row: Row = {};
    header.forEach((h, i) => {
      const cell = (cells[i] ?? "").trim();
      const n = Number(cell);
      row[h] = cell === "" ? null : Number.isFinite(n) ? n : cell;
    });
    return row;
  });
}

export function formatValue(v: number, unit = "", compact = false): string {
  if (!Number.isFinite(v)) return "";
  const abs = Math.abs(v);
  const digits = abs >= 100 ? 0 : abs >= 10 ? 1 : abs >= 1 ? 2 : 3;
  const num =
    compact && abs >= 10_000
      ? new Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(abs)
      : abs.toLocaleString("en-US", { maximumFractionDigits: digits });
  const sign = v < 0 ? "-" : "";
  if (unit === "$") return `${sign}$${num}`;
  const u = unit.trim();
  return `${sign}${num}${u && u !== "x" ? (/^[%c]$/.test(u) ? u : ` ${u}`) : u}`;
}

function formatX(v: unknown, unit?: string): string {
  if (typeof v === "number") return formatValue(v, unit, true);
  const s = String(v ?? "");
  if (ISO_DATE.test(s)) {
    const d = new Date(s.length === 10 ? `${s}T00:00:00Z` : s);
    return s.length === 10
      ? d.toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" })
      : d.toLocaleString("en-US", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "UTC" });
  }
  return s;
}

interface Prepared {
  type: ChartType;
  rows: Row[];
  x: string;
  series: Required<ChartSeries>[];
  signed: boolean;
  hasNegative: boolean;
}

function prepare(spec: ChartSpec): Prepared | string {
  const type: ChartType = spec.type ?? "bar";
  if (type === "histogram") {
    const values = (spec.values ?? []).filter((v) => typeof v === "number" && Number.isFinite(v));
    if (!values.length) return "A histogram needs a \"values\" list of numbers.";
    const bins = Math.max(2, Math.min(60, spec.bins ?? 20));
    const lo = Math.min(...values);
    const hi = Math.max(...values);
    const width = (hi - lo) / bins || 1;
    const rows: Row[] = Array.from({ length: bins }, (_, i) => ({ bin: lo + (i + 0.5) * width, count: 0 }));
    for (const v of values) {
      const row = rows[Math.min(bins - 1, Math.floor((v - lo) / width))];
      row.count = (row.count as number) + 1;
    }
    return {
      type: "bar", rows, x: "bin",
      series: [{ key: "count", label: "Count", color: PALETTE[0] }],
      signed: spec.signed ?? lo < 0, hasNegative: lo < 0,
    };
  }

  const rows = spec.csv ? parseCsv(spec.csv) : spec.data ?? [];
  if (!rows.length) return "The chart has no data. Add \"data\" rows or \"csv\" text.";
  const x = spec.x ?? Object.keys(rows[0])[0];
  const keys = spec.series ?? Object.keys(rows[0]).filter((k) => k !== x && rows.some((r) => typeof r[k] === "number"));
  if (!keys.length) return "The chart has no numeric series to plot.";
  const series = keys.map((s, i) => {
    const o = typeof s === "string" ? { key: s } : s;
    return { key: o.key, label: o.label ?? o.key, color: o.color ?? PALETTE[i % PALETTE.length] };
  });
  const hasNegative = rows.some((r) => series.some((s) => typeof r[s.key] === "number" && (r[s.key] as number) < 0));
  const signed = spec.signed ?? ((type === "bar" || type === "hbar") && series.length === 1 && hasNegative);
  return { type, rows, x, series, signed, hasNegative };
}

/** One line of tick text, cut with an ellipsis (Recharts wraps long labels onto lines that overlap). */
function lineTick(format: (v: unknown) => string, maxChars: number, vertical: boolean) {
  return ({ x, y, payload }: { x: number; y: number; payload: { value: unknown } }) => {
    const full = format(payload.value);
    const text = full.length > maxChars ? `${full.slice(0, Math.max(1, maxChars - 1))}…` : full;
    return (
      <text x={x} y={y} dy={vertical ? 4 : 14} dx={vertical ? -4 : 0} textAnchor={vertical ? "end" : "middle"} fill="hsl(var(--muted-foreground))" fontSize={11}>
        <title>{full}</title>
        {text}
      </text>
    );
  };
}

function ChartTooltip({ active, payload, label, spec, xKey, histogram }: any) {
  if (!active || !payload?.length) return null;
  const row = payload[0].payload as Row;
  const head = histogram ? `Around ${formatValue(row.bin as number, spec.x_unit ?? spec.unit)}` : formatX(label ?? row[xKey], spec.x_unit);
  return (
    <div className="rounded-md border border-border bg-popover px-2.5 py-2 text-[11px] shadow-xl">
      <p className="mb-1 font-medium">{head}</p>
      {payload.map((p: any) => (
        <p key={p.dataKey ?? p.name} className="flex items-center gap-1.5 font-mono">
          <span className="h-2 w-2 rounded-full" style={{ background: p.color ?? p.fill }} />
          <span className="text-muted-foreground">{p.name}</span>
          <span className="ml-auto pl-3">{histogram ? p.value : formatValue(p.value, spec.unit)}</span>
        </p>
      ))}
    </div>
  );
}

// ResponsiveContainer passes width and height to its child, so Plot hands them on to the chart.
function Plot({ spec, p, mini, width, height }: { spec: ChartSpec; p: Prepared; mini?: boolean; width?: number; height?: number }) {
  const size = { width, height };
  const histogram = spec.type === "histogram";
  const valueDomain = spec.stacked ? undefined : barDomain(p);
  // A report chart keeps its value axis on a phone too (the app hides Y axes by default there), but narrower.
  const phone = typeof window !== "undefined" && window.matchMedia("(max-width: 767px)").matches;
  const labelWidth = Math.min(phone ? 112 : 180, 8 + 6.6 * Math.max(...p.rows.map((r) => String(r[p.x] ?? "").length)));
  const yFmt = (v: number) => (histogram ? String(v) : formatValue(v, spec.unit, true));
  const xFmt = (v: unknown) => (histogram ? formatValue(v as number, spec.x_unit ?? spec.unit, true) : formatX(v, spec.x_unit));
  const legend = !mini && p.series.length > 1 && <Legend iconType="circle" iconSize={8} wrapperStyle={{ fontSize: 12 }} />;
  const grid = !mini && <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="3 5" vertical={false} />;
  const zero = p.hasNegative && <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" strokeDasharray="4 4" />;
  const tooltip = <Tooltip cursor={{ fill: "hsl(var(--muted))", opacity: 0.4 }} content={<ChartTooltip spec={spec} xKey={p.x} histogram={histogram} />} />;
  const margin = mini ? { top: 2, right: 2, bottom: 2, left: 2 } : { top: 8, right: 12, bottom: 0, left: 4 };
  // Few text categories: show every label, cut to the width of its band.
  const fewCategories = p.rows.length <= 12 && typeof p.rows[0]?.[p.x] === "string";
  const bandChars = Math.max(3, Math.floor(((width ?? 600) - 70) / p.rows.length / 6.4));
  const xAxis = (
    <XAxis
      dataKey={p.x} hide={!!mini} axisLine={false} tickLine={false}
      {...(fewCategories
        ? { interval: 0, tick: lineTick(xFmt, bandChars, false) }
        : { tickFormatter: xFmt, tick: AXIS_TICK, minTickGap: 16, interval: "preserveStartEnd" as const })}
    />
  );
  const labelChars = Math.floor((labelWidth - 8) / 6.4);
  const yAxis = <YAxis hide={!!mini} tickFormatter={yFmt} tick={AXIS_TICK} axisLine={false} tickLine={false} width={phone ? 44 : 56} />;
  const signColor = (row: Row, key: string, fallback: string) => {
    if (!p.signed) return fallback;
    const v = (histogram ? row.bin : row[key]) as number;
    return v < 0 ? NEG : POS;
  };

  if (p.type === "line" || p.type === "area") {
    const Chart = p.type === "line" ? LineChart : AreaChart;
    return (
      <Chart {...size} data={p.rows} margin={margin}>
        {grid}{xAxis}{yAxis}{zero}{!mini && tooltip}{legend}
        {p.series.map((s) =>
          p.type === "line" ? (
            <Line key={s.key} dataKey={s.key} name={s.label} stroke={s.color} strokeWidth={2} dot={p.rows.length <= 24 && !mini ? { r: 2.5 } : false} connectNulls isAnimationActive={false} />
          ) : (
            <Area key={s.key} dataKey={s.key} name={s.label} stroke={s.color} fill={s.color} fillOpacity={0.15} strokeWidth={2} stackId={spec.stacked ? "a" : undefined} connectNulls isAnimationActive={false} />
          ),
        )}
      </Chart>
    );
  }

  if (p.type === "scatter") {
    return (
      <ScatterChart {...size} margin={margin}>
        {grid}
        <XAxis dataKey={p.x} type="number" name={p.x} hide={!!mini} tickFormatter={(v) => formatValue(v, spec.x_unit, true)} tick={AXIS_TICK} axisLine={false} tickLine={false} domain={["auto", "auto"]} />
        <YAxis type="number" dataKey={p.series[0].key} hide={!!mini} tickFormatter={yFmt} tick={AXIS_TICK} axisLine={false} tickLine={false} width={phone ? 44 : 56} domain={["auto", "auto"]} />
        <ZAxis range={[28, 28]} />
        {zero}
        {!mini && (
          <Tooltip
            content={({ active, payload }: any) => {
              const row = payload?.[0]?.payload as Row | undefined;
              if (!active || !row) return null;
              const name = Object.entries(row).find(([k, v]) => typeof v === "string" && k !== p.x)?.[1];
              return (
                <div className="rounded-md border border-border bg-popover px-2.5 py-2 text-[11px] font-mono shadow-xl">
                  {name && <p className="mb-1 font-sans font-medium">{name}</p>}
                  <p>{p.x}: {formatValue(row[p.x] as number, spec.x_unit)}</p>
                  {p.series.map((s) => row[s.key] != null && <p key={s.key}>{s.label}: {formatValue(row[s.key] as number, spec.unit)}</p>)}
                </div>
              );
            }}
          />
        )}
        {legend}
        {p.series.map((s) => (
          <Scatter key={s.key} name={s.label} data={p.rows.filter((r) => r[s.key] != null).map((r) => ({ ...r, [p.series[0].key]: r[s.key] }))} fill={s.color} isAnimationActive={false}>
            {p.signed && p.rows.map((r, i) => <Cell key={i} fill={(r[s.key] as number) < 0 ? NEG : POS} />)}
          </Scatter>
        ))}
      </ScatterChart>
    );
  }

  const horizontal = p.type === "hbar";
  return (
    <BarChart {...size} data={p.rows} layout={horizontal ? "vertical" : "horizontal"} margin={margin} barCategoryGap={histogram ? 1 : "20%"}>
      {!mini && <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="3 5" vertical={horizontal} horizontal={!horizontal} />}
      {horizontal ? (
        <>
          <XAxis type="number" hide={!!mini} domain={valueDomain?.domain} ticks={valueDomain?.ticks} tickFormatter={yFmt} tick={AXIS_TICK} axisLine={false} tickLine={false} />
          <YAxis type="category" dataKey={p.x} hide={!!mini} tick={lineTick(xFmt, labelChars, true)} axisLine={false} tickLine={false} width={labelWidth} interval={0} />
          {p.hasNegative && <ReferenceLine x={0} stroke="hsl(var(--muted-foreground))" />}
        </>
      ) : (
        <>
          {xAxis}
          <YAxis hide={!!mini} domain={valueDomain?.domain} ticks={valueDomain?.ticks} tickFormatter={yFmt} tick={AXIS_TICK} axisLine={false} tickLine={false} width={phone ? 44 : 56} />
          {zero}
        </>
      )}
      {!mini && tooltip}
      {legend}
      {p.series.map((s) => (
        <Bar key={s.key} dataKey={s.key} name={s.label} fill={s.color} stackId={spec.stacked ? "a" : undefined} radius={histogram || spec.stacked ? 0 : 3} isAnimationActive={false}>
          {p.signed && p.rows.map((r, i) => <Cell key={i} fill={signColor(r, s.key, s.color)} />)}
        </Bar>
      ))}
    </BarChart>
  );
}

/** A chart with its title and note, sized for the page (phone and desktop). */
export function FindingsChart({ spec, raw }: { spec?: ChartSpec; raw?: string }) {
  const parsed = useMemo(() => (spec ? { spec } : parseChartSpec(raw ?? "")), [spec, raw]);
  const prepared = useMemo(() => (parsed.spec ? prepare(parsed.spec) : parsed.error ?? "No chart data."), [parsed]);
  const s = parsed.spec;

  if (!s || typeof prepared === "string") {
    return <div className="my-4 rounded-lg border border-dashed border-red-500/50 p-3 text-xs text-red-500">Chart not shown. {typeof prepared === "string" ? prepared : parsed.error}</div>;
  }
  const rowsTall = prepared.type === "hbar" ? Math.max(160, prepared.rows.length * 24 + 40) : undefined;
  const height = s.height ?? rowsTall ?? 260;

  return (
    <figure className="not-prose my-5 rounded-xl border border-border bg-card px-2 pb-3 pt-3 sm:px-4">
      {(s.title || s.subtitle) && (
        <figcaption className="mb-2 px-2 sm:px-0">
          {s.title && <p className="text-sm font-semibold leading-snug">{s.title}</p>}
          {s.subtitle && <p className="text-xs text-muted-foreground">{s.subtitle}</p>}
        </figcaption>
      )}
      <div style={{ height }} role="img" aria-label={s.title ?? "Chart"}>
        <ResponsiveContainer width="100%" height="100%">
          <Plot spec={s} p={prepared} />
        </ResponsiveContainer>
      </div>
      {s.note && <p className="mt-2 px-2 text-[11px] leading-snug text-muted-foreground sm:px-0">{s.note}</p>}
    </figure>
  );
}

/** A small chart without axes for the cards on the Findings list. */
export function FindingsSparkChart({ spec }: { spec: ChartSpec }) {
  const prepared = useMemo(() => prepare(spec), [spec]);
  if (typeof prepared === "string") return null;
  return (
    <div className="h-14 w-full" aria-hidden>
      <ResponsiveContainer width="100%" height="100%">
        <Plot spec={spec} p={prepared} mini />
      </ResponsiveContainer>
    </div>
  );
}
