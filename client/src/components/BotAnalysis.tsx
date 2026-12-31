import { useMemo } from "react";
import { useLocation, useSearch } from "wouter";
import { useQuery } from "@tanstack/react-query";
import {
  Area, Bar, BarChart, Cell, ComposedChart, Line, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from "recharts";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { StatusBar } from "@/components/beui/charts/status-bar";
import BotTrades from "@/components/BotTrades";
import { type BotData, botDisplayName } from "@/components/BotCard";
import { useBots } from "@/hooks/useBots";
import apiClient, { type BotAnalysis as Analysis, type BotAnalysisGroup } from "@/lib/apiClient";

type Scope = "all" | "run";

const GREEN = "#10b981";
const RED = "#f43f5e";
const BLUE = "#60a5fa";
const AMBER = "#fbbf24";
const AXIS = { fontSize: 10 };
const TOOLTIP = {
  contentStyle: { background: "hsl(var(--card))", border: "1px solid hsl(var(--border))", fontSize: 12 },
};
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

const usd = (v: number | null | undefined, sign = true) =>
  v == null ? "—" : `${sign && v > 0 ? "+" : v < 0 ? "-" : ""}$${Math.abs(v).toFixed(2)}`;
const pct = (v: number | null | undefined, digits = 1, sign = false) =>
  v == null ? "—" : `${sign && v > 0 ? "+" : ""}${(v * 100).toFixed(digits)}%`;
const num = (v: number | null | undefined, digits = 2, sign = false) =>
  v == null ? "—" : `${sign && v > 0 ? "+" : ""}${v.toFixed(digits)}`;
const tone = (v: number | null | undefined) =>
  v == null ? "" : v > 0 ? "text-emerald-500" : v < 0 ? "text-rose-500" : "";

function Tile({ label, value, sub, className = "" }: { label: string; value: string; sub?: string; className?: string }) {
  return (
    <Card>
      <CardContent className="p-3 space-y-1">
        <div className="text-[11px] text-muted-foreground">{label}</div>
        <div className={`font-mono text-xl font-semibold ${className}`}>{value}</div>
        {sub ? <div className="text-[11px] text-muted-foreground font-mono">{sub}</div> : null}
      </CardContent>
    </Card>
  );
}

function ChartCard({ title, children, height = "h-56" }: { title: string; children: React.ReactNode; height?: string }) {
  return (
    <Card>
      <CardContent className="p-4 space-y-2">
        <div className="text-xs font-medium">{title}</div>
        <div className={height}>
          <ResponsiveContainer width="100%" height="100%">{children as React.ReactElement}</ResponsiveContainer>
        </div>
      </CardContent>
    </Card>
  );
}

function StatList({ title, rows }: { title: string; rows: [string, string, string?][] }) {
  return (
    <Card>
      <CardContent className="p-4">
        <div className="text-xs font-medium mb-2">{title}</div>
        <dl className="divide-y divide-border/50">
          {rows.map(([label, value, cls]) => (
            <div key={label} className="flex items-center justify-between gap-3 py-1.5 text-xs">
              <dt className="text-muted-foreground">{label}</dt>
              <dd className={`font-mono ${cls ?? ""}`}>{value}</dd>
            </div>
          ))}
        </dl>
      </CardContent>
    </Card>
  );
}

function GroupTable({ title, groups, label = (k) => k }: {
  title: string;
  groups: BotAnalysisGroup[];
  label?: (key: string) => string;
}) {
  if (!groups.length) return null;
  return (
    <Card>
      <CardContent className="p-0">
        <div className="px-4 pt-3 text-xs font-medium">{title}</div>
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead />
              <TableHead className="text-right">Fills</TableHead>
              <TableHead className="text-right">Win rate</TableHead>
              <TableHead className="text-right">Avg price</TableHead>
              <TableHead className="text-right">P&L</TableHead>
              <TableHead className="text-right">ROI</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {groups.map((g) => (
              <TableRow key={String(g.key)}>
                <TableCell className="text-xs">{label(String(g.key))}</TableCell>
                <TableCell className="text-right font-mono text-xs">{g.fills}</TableCell>
                <TableCell className="text-right font-mono text-xs">{pct(g.win_rate)}</TableCell>
                <TableCell className="text-right font-mono text-xs">
                  {g.avg_price == null ? "—" : `${(g.avg_price * 100).toFixed(1)}¢`}
                </TableCell>
                <TableCell className={`text-right font-mono text-xs ${tone(g.pnl)}`}>{usd(g.pnl)}</TableCell>
                <TableCell className={`text-right font-mono text-xs ${tone(g.roi)}`}>{pct(g.roi, 1, true)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </CardContent>
    </Card>
  );
}

function botOrder(a: BotData, b: BotData) {
  if (a.is_active !== b.is_active) return b.is_active - a.is_active;
  return botDisplayName(a).localeCompare(botDisplayName(b));
}

// Pick one bot and see every stat on its fills: returns, risk, edge test and breakdowns.
export default function BotAnalysis({ enabled }: { enabled: boolean }) {
  const [location, navigate] = useLocation();
  const params = new URLSearchParams(useSearch());
  const { data: bots, isLoading: botsLoading } = useBots(enabled);
  const list = useMemo(() => (bots ?? []).filter((b) => !b.archived_at).sort(botOrder), [bots]);
  const botId = params.get("bot") ?? list[0]?.strat_instance_id ?? null;
  const scope: Scope = params.get("scope") === "run" ? "run" : "all";
  const setParam = (key: string, value: string | null) => {
    const next = new URLSearchParams(params);
    if (value == null) next.delete(key);
    else next.set(key, value);
    if (key !== "bot" && botId) next.set("bot", botId);
    const query = next.toString();
    navigate(query ? `${location}?${query}` : location, { replace: true });
  };

  const { data, isLoading, isError } = useQuery<Analysis>({
    queryKey: ["bot-analysis", botId, scope],
    queryFn: () => apiClient.getBotAnalysis(botId!, scope),
    enabled: enabled && !!botId,
    refetchInterval: 60_000,
  });

  const s = data?.summary;
  const equity = useMemo(() => (data?.equity ?? []).map((p) => ({ ...p, t: Date.parse(p.at) })), [data]);
  const calibration = useMemo(() => (data?.by_price ?? []).map((g) => ({
    label: g.label ?? String(g.key),
    winRate: +(g.win_rate * 100).toFixed(1),
    price: g.avg_price == null ? null : +(g.avg_price * 100).toFixed(1),
    roi: g.roi == null ? null : +(g.roi * 100).toFixed(1),
    fills: g.fills,
  })), [data]);
  const statusData = useMemo(() => (data?.recent_markets ?? []).map((m) => ({
    id: m.slug,
    label: m.slug,
    status: m.pnl > 0 ? "won" : "lost",
    description: `${usd(m.pnl)} on $${m.cost.toFixed(2)} · ${pct(m.ret, 1, true)}`,
  })), [data]);

  const chip = (active: boolean) =>
    `rounded px-2 py-1 text-[11px] max-md:flex-1 max-md:py-1.5 ${
      active ? "bg-muted text-foreground" : "text-muted-foreground hover:text-foreground"
    }`;

  return (
    <div className="space-y-3">
      <div className="flex items-center gap-2 max-md:flex-col max-md:items-stretch">
        <Select value={botId ?? undefined} onValueChange={(v) => setParam("bot", v)} disabled={botsLoading || !list.length}>
          <SelectTrigger className="md:w-[360px]" data-testid="select-analysis-bot" aria-label="Bot">
            <SelectValue placeholder={botsLoading ? "Loading bots…" : "No bots"} />
          </SelectTrigger>
          <SelectContent>
            {list.map((b) => (
              <SelectItem key={b.strat_instance_id} value={b.strat_instance_id}>
                <span className="inline-flex items-center gap-2">
                  <span className={`h-1.5 w-1.5 rounded-full ${b.is_active === 1 ? "bg-emerald-400" : "bg-amber-400"}`} />
                  {botDisplayName(b)}
                  <span className="text-[10px] text-muted-foreground">{b.live_trading ? "Live" : "Paper"}</span>
                </span>
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <div className="flex rounded-md border border-border bg-background/60 p-0.5" aria-label="Fills in scope">
          <button type="button" className={chip(scope === "all")} aria-pressed={scope === "all"}
            onClick={() => setParam("scope", null)} data-testid="button-analysis-scope-all">All fills</button>
          <button type="button" className={chip(scope === "run")} aria-pressed={scope === "run"}
            onClick={() => setParam("scope", "run")} data-testid="button-analysis-scope-run">Current run</button>
        </div>
      </div>

      {!botId ? (
        botsLoading ? <Skeleton className="h-40" /> : <div className="text-sm text-muted-foreground py-12 text-center">No bots yet.</div>
      ) : isLoading ? (
        <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-6 gap-2">
          {Array.from({ length: 12 }, (_, i) => <Skeleton key={i} className="h-20" />)}
        </div>
      ) : isError || !data || !s ? (
        <div className="text-sm text-muted-foreground py-12 text-center">The analysis did not load.</div>
      ) : s.fills === 0 ? (
        <BotTrades key={botId} botId={botId} scope={scope} />
      ) : (
        <>
          <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-6 gap-2" data-testid="analysis-tiles">
            <Tile label="Net P&L" value={usd(s.pnl)} sub={`before fees ${usd(s.pnl_before_fees)}`} className={tone(s.pnl)} />
            <Tile label="ROI after fees" value={pct(s.roi, 2, true)} sub={`on $${s.cost.toFixed(0)} deployed`} className={tone(s.roi)} />
            <Tile label="Markets" value={String(s.markets)} sub={`${s.settled_fills} fills · ${s.open_fills} open`} />
            <Tile label="Win rate" value={pct(s.win_rate)} sub={`break-even ${pct(s.breakeven_win_rate)}`}
              className={s.win_rate != null && s.breakeven_win_rate != null ? tone(s.win_rate - s.breakeven_win_rate) : ""} />
            <Tile label="Edge per $ / market" value={pct(s.edge_per_dollar, 2, true)} sub={`sd ${pct(s.sd_per_dollar, 0)}`} className={tone(s.edge_per_dollar)} />
            <Tile label="t-stat" value={num(s.t, 2, true)} sub={`corrected ${num(s.deflated_t, 2, true)} (${s.trials} bots)`}
              className={s.t != null && s.t >= 2 ? "text-emerald-500" : tone(Math.min(s.t ?? 0, 0))} />
            <Tile label="Markets / needed" value={`${s.markets} / ${s.n_needed?.toLocaleString() ?? "—"}`}
              sub={s.n_needed ? `${Math.min(100, (s.markets / s.n_needed) * 100).toFixed(0)}% of power` : undefined} />
            <Tile label="Daily return vol" value={pct(s.daily_vol, 2)} sub={`${s.vol_days} days · ${pct(s.annual_vol, 0)} a year`} />
            <Tile label="Max drawdown" value={usd(s.max_drawdown)} sub={`${s.max_drawdown_markets} markets under peak`}
              className={s.max_drawdown < 0 ? "text-rose-500" : ""} />
            <Tile label="Profit factor" value={num(s.profit_factor)} sub={`payoff ${num(s.payoff_ratio)}`}
              className={s.profit_factor == null ? "" : tone(s.profit_factor - 1)} />
            <Tile label="Sharpe / market" value={num(s.sharpe_per_market, 3, true)} sub={`Sortino ${num(s.sortino_per_market, 3, true)}`} />
            <Tile label="P&L per day" value={usd(s.pnl_per_day)} sub={`${num(s.markets_per_day, 0)} markets/day`} className={tone(s.pnl_per_day)} />
          </div>

          {statusData.length ? (
            <Card>
              <CardContent className="p-4">
                <StatusBar
                  label="Last markets"
                  data={statusData}
                  statuses={[
                    { id: "won", label: "Won", color: "#059669" },
                    { id: "lost", label: "Lost", color: "#e11d48" },
                  ]}
                />
              </CardContent>
            </Card>
          ) : null}

          <BotTrades key={botId} botId={botId} scope={scope} />

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            <ChartCard title="Cumulative P&L and drawdown ($)">
              <ComposedChart data={equity} margin={{ top: 4, right: 8, bottom: 0, left: -8 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="t" type="number" domain={["dataMin", "dataMax"]} scale="time" tick={AXIS}
                  stroke="hsl(var(--muted-foreground))" minTickGap={32}
                  tickFormatter={(t) => new Date(t).toISOString().slice(5, 10)} />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={48} />
                <Tooltip {...TOOLTIP} labelFormatter={(t) => new Date(Number(t)).toISOString().slice(0, 23).replace("T", " ")}
                  formatter={(v: number, name: string) => [usd(v), name]} />
                <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" strokeDasharray="3 3" />
                <Area dataKey="drawdown" name="Drawdown" stroke={RED} fill={RED} fillOpacity={0.15} isAnimationActive={false} />
                <Line dataKey="pnl" name="P&L" stroke={BLUE} dot={false} strokeWidth={2} isAnimationActive={false} />
              </ComposedChart>
            </ChartCard>
            <ChartCard title="Daily P&L ($)">
              <BarChart data={data.daily} margin={{ top: 4, right: 8, bottom: 0, left: -8 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="day" tick={AXIS} stroke="hsl(var(--muted-foreground))" tickFormatter={(d) => d.slice(5)} minTickGap={16} />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={48} />
                <Tooltip {...TOOLTIP} formatter={(v: number, name: string) => [usd(v), name]} />
                <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" />
                <Bar dataKey="pnl" name="P&L" isAnimationActive={false}>
                  {data.daily.map((d) => <Cell key={d.day} fill={d.pnl >= 0 ? GREEN : RED} />)}
                </Bar>
              </BarChart>
            </ChartCard>
            <ChartCard title="Win rate vs price paid (%)">
              <ComposedChart data={calibration} margin={{ top: 4, right: 8, bottom: 0, left: -12 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="label" tick={AXIS} stroke="hsl(var(--muted-foreground))" minTickGap={8} />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={40} domain={[0, 100]} />
                <Tooltip {...TOOLTIP} formatter={(v: number, name: string) => [`${v}%`, name]} />
                <Bar dataKey="winRate" name="Win rate" fill={BLUE} fillOpacity={0.7} isAnimationActive={false} />
                <Line dataKey="price" name="Avg price (break-even)" stroke={AMBER} strokeWidth={2} dot={{ r: 2 }} isAnimationActive={false} />
              </ComposedChart>
            </ChartCard>
            <ChartCard title="ROI by price paid (%)">
              <BarChart data={calibration} margin={{ top: 4, right: 8, bottom: 0, left: -12 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="label" tick={AXIS} stroke="hsl(var(--muted-foreground))" minTickGap={8} />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={40} />
                <Tooltip {...TOOLTIP} formatter={(v: number, name: string) => [`${v}%`, name]} />
                <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" />
                <Bar dataKey="roi" name="ROI" isAnimationActive={false}>
                  {calibration.map((d) => <Cell key={d.label} fill={(d.roi ?? 0) >= 0 ? GREEN : RED} />)}
                </Bar>
              </BarChart>
            </ChartCard>
            <ChartCard title="Return per market (%, count)">
              <BarChart data={data.return_hist.map((b) => ({ ...b, mid: +((b.from + b.to) / 2).toFixed(1) }))}
                margin={{ top: 4, right: 8, bottom: 0, left: -12 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="mid" tick={AXIS} stroke="hsl(var(--muted-foreground))" minTickGap={12} />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={40} allowDecimals={false} />
                <Tooltip {...TOOLTIP} labelFormatter={(m) => `${m}%`} />
                <Bar dataKey="count" name="Markets" isAnimationActive={false}>
                  {data.return_hist.map((b) => <Cell key={b.from} fill={b.to <= 0 ? RED : b.from >= 0 ? GREEN : AMBER} />)}
                </Bar>
              </BarChart>
            </ChartCard>
            <ChartCard title="P&L by hour of day, UTC ($)">
              <BarChart data={data.by_hour} margin={{ top: 4, right: 8, bottom: 0, left: -8 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="key" tick={AXIS} stroke="hsl(var(--muted-foreground))" />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={48} />
                <Tooltip {...TOOLTIP} labelFormatter={(h) => `${h}:00 UTC`}
                  formatter={(v: number, name: string) => [usd(v), name]} />
                <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" />
                <Bar dataKey="pnl" name="P&L" isAnimationActive={false}>
                  {data.by_hour.map((d) => <Cell key={d.key} fill={d.pnl >= 0 ? GREEN : RED} />)}
                </Bar>
              </BarChart>
            </ChartCard>
            <ChartCard title="ROI by entry time before market end (%)">
              <BarChart data={data.by_entry.map((g) => ({ ...g, roiPct: g.roi == null ? null : +(g.roi * 100).toFixed(1) }))}
                margin={{ top: 4, right: 8, bottom: 0, left: -12 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="key" tick={AXIS} stroke="hsl(var(--muted-foreground))" />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={40} />
                <Tooltip {...TOOLTIP} formatter={(v: number, name: string) => [`${v}%`, name]} />
                <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" />
                <Bar dataKey="roiPct" name="ROI" isAnimationActive={false}>
                  {data.by_entry.map((g) => <Cell key={g.key} fill={(g.roi ?? 0) >= 0 ? GREEN : RED} />)}
                </Bar>
              </BarChart>
            </ChartCard>
            <ChartCard title="P&L by weekday, UTC ($)">
              <BarChart data={data.by_weekday.map((d) => ({ ...d, day: WEEKDAYS[d.key] }))} margin={{ top: 4, right: 8, bottom: 0, left: -8 }}>
                <CartesianGrid vertical={false} stroke="hsl(var(--border))" />
                <XAxis dataKey="day" tick={AXIS} stroke="hsl(var(--muted-foreground))" />
                <YAxis tick={AXIS} stroke="hsl(var(--muted-foreground))" width={48} />
                <Tooltip {...TOOLTIP} formatter={(v: number, name: string) => [usd(v), name]} />
                <ReferenceLine y={0} stroke="hsl(var(--muted-foreground))" />
                <Bar dataKey="pnl" name="P&L" isAnimationActive={false}>
                  {data.by_weekday.map((d) => <Cell key={d.key} fill={d.pnl >= 0 ? GREEN : RED} />)}
                </Bar>
              </BarChart>
            </ChartCard>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-3">
            <StatList title="Returns" rows={[
              ["Net P&L", usd(s.pnl), tone(s.pnl)],
              ["Fees paid", usd(-s.fees)],
              ["Rebates", usd(s.rebates)],
              ["Expectancy / market", usd(s.expectancy), tone(s.expectancy)],
              ["Edge per $ / market", pct(s.edge_per_dollar, 2, true), tone(s.edge_per_dollar)],
              ["Mean daily log return", pct(s.daily_mean_log, 2, true)],
              ["Kelly fraction", pct(s.kelly, 1, true)],
              ["P&L per day", usd(s.pnl_per_day), tone(s.pnl_per_day)],
            ]} />
            <StatList title="Risk" rows={[
              ["Daily return vol", pct(s.daily_vol, 2)],
              ["Annual return vol", pct(s.annual_vol, 0)],
              ["Sd per $", pct(s.sd_per_dollar)],
              ["Skew", num(s.skew)],
              ["Excess kurtosis", num(s.excess_kurtosis)],
              ["VaR 95% / market", pct(s.var_95, 1, true)],
              ["CVaR 95% / market", pct(s.cvar_95, 1, true)],
              ["Recovery factor", num(s.recovery_factor)],
            ]} />
            <StatList title="Wins and losses" rows={[
              ["Win rate (markets)", pct(s.win_rate)],
              ["Win rate (fills)", pct(s.fill_win_rate)],
              ["Avg win", usd(s.avg_win), "text-emerald-500"],
              ["Avg loss", usd(s.avg_loss), "text-rose-500"],
              ["Largest win", usd(s.largest_win)],
              ["Largest loss", usd(s.largest_loss)],
              ["Longest win / loss streak", `${s.longest_win_streak} / ${s.longest_loss_streak}`],
              ["Current streak", s.current_streak > 0 ? `${s.current_streak} won` : s.current_streak < 0 ? `${-s.current_streak} lost` : "—"],
            ]} />
            <StatList title="Activity" rows={[
              ["Markets per day", num(s.markets_per_day, 1)],
              ["USDC deployed per day", usd(s.cost_per_day, false)],
              ["Avg stake / market", usd(s.avg_cost_per_market, false)],
              ["Avg / median price", `${num(s.avg_price == null ? null : s.avg_price * 100, 1)}¢ / ${num(s.median_price == null ? null : s.median_price * 100, 1)}¢`],
              ["Avg entry before end", s.avg_seconds_before_end == null ? "—" : `${s.avg_seconds_before_end.toFixed(0)} s`],
              ["Open fills", `${s.open_fills} · ${usd(s.open_cost, false)}`],
              ["Live fills", String(s.live_fills)],
              ["First / last settled", `${s.first_settled?.slice(5, 10) ?? "—"} / ${s.last_settled?.slice(5, 10) ?? "—"}`],
            ]} />
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            <GroupTable title="By market series" groups={data.by_series} />
            <GroupTable title="By outcome" groups={data.by_outcome} label={(k) => k.charAt(0).toUpperCase() + k.slice(1)} />
            <GroupTable title="Maker / taker" groups={data.by_liquidity} label={(k) => k.charAt(0).toUpperCase() + k.slice(1)} />
            <GroupTable title="Paper / live" groups={data.by_mode} label={(k) => k.charAt(0).toUpperCase() + k.slice(1)} />
          </div>
        </>
      )}
    </div>
  );
}
