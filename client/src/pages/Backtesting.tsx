import { backtestingApi as api, executionDefaults, executionErrors, executionPayload, executionSummary, executionValues, isActiveStatus, isParameterVisible, parameterErrors, parameterPayload, parameterValues, type StrategyReplayJob } from "@/lib/backtestingApi";
import ExecutionSettingsFields from "@/components/ExecutionSettingsFields";
import { useCallback, useEffect, useRef, useState } from "react";
import { useLocation } from "wouter";
import { Pencil } from "lucide-react";
import ReplayMarketSearch, { parseReplaySlugs, ReplaySelectedMarkets, toggleReplaySlug } from "@/components/ReplayMarketSearch";
import { RunResult } from "@/components/RunResult";
import StrategyParameterFields, { FieldLabel } from "@/components/StrategyParameterFields";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useCachedSearch } from "@/hooks/useCachedSearch";
import { useStrategies } from "@/hooks/useStrategies";
import { cn } from "@/lib/classNames";

type Job = StrategyReplayJob;

export default function Backtesting({ active = true }: { active?: boolean }) {
  const search = useCachedSearch(active);
  const [, navigate] = useLocation();
  const params = new URLSearchParams(search);
  const strategy = params.get("strategy") || "staleask";
  const selected = parseReplaySlugs([...params.getAll("slug"), ...params.getAll("market")]);
  const selectionKey = selected.join(",");
  const [query, setQuery] = useState("");
  const [jobs, setJobs] = useState<Record<string, Job>>({});
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [paramsOpen, setParamsOpen] = useState(false);
  const generation = useRef(0);
  useEffect(() => { generation.current++; setPending(false); setError(""); }, [selectionKey]);
  useEffect(() => () => { generation.current++; }, []);
  const catalog = useStrategies({ chartSupportedOnly: true, retry: 8 });
  const searchMarkets = useCallback(async (query: string) => {
    const data = await api<{ markets: { slug: string; label: string }[] }>(`/markets?q=${encodeURIComponent(query)}&strategy=${encodeURIComponent(strategy)}`);
    return { markets: data.markets.map((m) => ({ slug: m.slug, title: m.label })) };
  }, [strategy]);
  const selectedStrategy = catalog.data?.strategies.find((s) => s.id === strategy);
  const fields = selectedStrategy?.parameters ?? [];
  const values = parameterValues(fields, Object.fromEntries(fields.map((f) => [f.key, params.get(`p.${f.key}`)])));
  const executionFields = catalog.data?.execution_fields ?? [];
  // Execution settings live in the URL as x.<key>; unset keys use the strategy family default.
  const executionChosen = Object.fromEntries(executionFields.filter((f) => params.has(`x.${f.key}`)).map((f) => [f.key, params.get(`x.${f.key}`) ?? ""]));
  const execution = executionValues(executionFields, executionDefaults(selectedStrategy), executionChosen);
  const parameterSignature = JSON.stringify([values, executionChosen]);
  useEffect(() => { setJobs({}); setError(""); setPending(false); generation.current++; }, [strategy, parameterSignature]);
  const errors = [...parameterErrors(fields, values, strategy), ...executionErrors(executionFields, execution)];
  const choose = (id: string, slugs: string[]) => {
    const next = new URLSearchParams({ strategy: id });
    slugs.forEach((slug) => next.append("slug", slug));
    if (id === strategy) fields.forEach((f) => { if (params.has(`p.${f.key}`)) next.set(`p.${f.key}`, values[f.key]); });
    executionFields.forEach((f) => { if (params.has(`x.${f.key}`)) next.set(`x.${f.key}`, params.get(`x.${f.key}`) ?? ""); });
    navigate(`/replay/strategy?${next}`);
  };
  const toggleMarket = (slug: string) => choose(strategy, toggleReplaySlug(selected, slug));
  const addMarkets = () => {
    const slugs = parseReplaySlugs(query);
    if (!slugs.length) { setError("Paste a valid market slug or select a search result."); return; }
    choose(strategy, Array.from(new Set([...selected, ...slugs])));
    setQuery("");
    setError("");
  };
  const setParameter = (key: string, value: string) => {
    const next = new URLSearchParams(search);
    next.set("strategy", strategy);
    next.set(`p.${key}`, value);
    navigate(`/replay/strategy?${next}`, { replace: true });
  };
  const setExecution = (key: string, value: string) => {
    const next = new URLSearchParams(search);
    next.set("strategy", strategy);
    next.set(`x.${key}`, value);
    navigate(`/replay/strategy?${next}`, { replace: true });
  };
  const resetParameters = () => {
    const next = new URLSearchParams({ strategy });
    selected.forEach((slug) => next.append("slug", slug));
    navigate(`/replay/strategy?${next}`, { replace: true });
  };
  const run = useCallback(async () => {
    if (errors.length || !selectedStrategy || !selected.length) return;
    const current = ++generation.current;
    setPending(true);
    setError("");
    setJobs({});
    const numeric = parameterPayload(fields, values);
    const executionBody = executionPayload(executionFields, executionChosen);
    try {
      const remaining = [...selected];
      const worker = async () => {
        while (remaining.length) {
          const slug = remaining.shift()!;
          if (current !== generation.current) break;
          try {
            let next = await api<Job>("/runs", { strategy, market: slug, book_policy: "book_first", parameters: numeric, execution: executionBody });
            if (current !== generation.current) break;
            setJobs((prev) => ({ ...prev, [slug]: next }));
            // Two submission lanes keep the bounded worker pool busy without flooding it.
            while (isActiveStatus(next.status) && current === generation.current) {
              await new Promise((resolve) => setTimeout(resolve, 2000));
              if (current !== generation.current) break;
              next = await api<Job>(`/runs/${next.id}`);
            }
          } catch (e) {
            if (current === generation.current) setError((prev) => `${prev}${prev ? " · " : ""}${slug}: ${String(e)}`);
          }
        }
      };
      await Promise.all([worker(), worker()]);
    } finally {
      if (current === generation.current) setPending(false);
    }
  }, [fields, errors.length, values, selected, strategy, selectedStrategy, executionFields, parameterSignature]);
  const autoRunKey = params.get("run") === "1" ? `${strategy}|${selectionKey}|${parameterSignature}` : "";
  const autoStarted = useRef("");
  useEffect(() => {
    if (!active || !autoRunKey || autoStarted.current === autoRunKey) return;
    if (!selected.length || !selectedStrategy || errors.length) return;
    autoStarted.current = autoRunKey;
    const next = new URLSearchParams(search);
    next.delete("run");
    next.delete("book_policy");
    navigate(`/replay/strategy?${next}`, { replace: true });
    void run();
  }, [active, autoRunKey, selectedStrategy, navigate, errors.length, run, search, selected.length]);
  return (
    <div className="space-y-6">
      <div className="max-w-7xl mx-auto px-3 sm:px-6 space-y-6">
        <div className="flex flex-col gap-3 lg:flex-row lg:items-end">
          <div className="flex gap-2 items-end lg:w-auto shrink-0">
            <label className="space-y-1.5 lg:w-72 min-w-0 flex-1">
              <FieldLabel>Strategy</FieldLabel>
              <Select value={strategy} onValueChange={(id) => choose(id, selected)} disabled={!catalog.data?.strategies.length}>
                <SelectTrigger data-testid="select-backtest-strategy">
                  <SelectValue placeholder={catalog.isLoading ? "Loading strategies…" : "Select a strategy"} />
                </SelectTrigger>
                <SelectContent>
                  {catalog.data?.strategies.map((item) => (
                    <SelectItem key={item.id} value={item.id}>{item.name}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </label>
            {(fields.length > 0 || executionFields.length > 0) && (
              <Button
                type="button"
                variant="outline"
                size="icon"
                className="shrink-0"
                onClick={() => setParamsOpen(true)}
                aria-label="Edit strategy parameters"
                data-testid="button-edit-strategy-parameters"
              >
                <Pencil />
              </Button>
            )}
          </div>
          <div className="flex flex-1 min-w-0 gap-2 items-end">
            <div className="flex-1 min-w-0 space-y-1.5">
              <FieldLabel>Markets</FieldLabel>
              <ReplayMarketSearch
                value={query}
                onChange={setQuery}
                onToggle={toggleMarket}
                selectedSlugs={selected}
                showChips={false}
                searchMarkets={searchMarkets}
                searchKey={`backtestMarkets:${strategy}`}
                emptyMessage="No recorded markets found."
                placeholder="Search recorded markets by asset/date or paste a market slug…"
              />
            </div>
            <Button type="button" variant="outline" className="shrink-0" onClick={addMarkets}>Add markets</Button>
          </div>
        </div>
        {catalog.error && <p role="alert" className="text-sm text-destructive">{String(catalog.error)}</p>}
        {selectedStrategy && <p className="text-sm text-muted-foreground">{selectedStrategy.description}</p>}
        {fields.length > 0 && (
          <p className="text-xs text-muted-foreground truncate">
            {fields.filter((field) => isParameterVisible(field, values, fields)).map((field) => {
              const value = values[field.key];
              const option = field.options?.find((item) => String(item.value) === value);
              return `${field.label} ${field.nullable && value === "" ? "disabled" : option ? option.label : value}`;
            }).join(" · ")}
          </p>
        )}
        {executionFields.length > 0 && (
          <p className="text-xs text-muted-foreground truncate" data-testid="text-execution-summary">
            Execution: {executionSummary(Object.fromEntries(Object.entries(execution).map(([k, v]) => [k, Number(v)])))}
          </p>
        )}
        <ReplaySelectedMarkets slugs={selected} onToggle={toggleMarket} />

        <Dialog open={paramsOpen} onOpenChange={setParamsOpen}>
          <DialogContent className="max-w-lg sm:max-w-xl max-h-[85vh] overflow-y-auto" data-testid="dialog-strategy-parameters">
            <DialogHeader>
              <DialogTitle>Strategy and execution settings</DialogTitle>
              <DialogDescription className="sr-only">
                Hold purchases to resolution. Actual fills can be smaller than the target. Changing parameters clears the displayed run.
              </DialogDescription>
            </DialogHeader>
            <StrategyParameterFields fields={fields} values={values} onChange={setParameter} className="gap-4 lg:grid-cols-2" />
            <ExecutionSettingsFields fields={executionFields} values={execution} onChange={setExecution} gridClassName="gap-4 lg:grid-cols-2" />
            {errors.map((message) => <p key={message} role="alert" className="text-sm text-destructive">{message}</p>)}
            <DialogFooter>
              <Button type="button" variant="ghost" onClick={resetParameters}>Reset defaults</Button>
              <Button type="button" onClick={() => setParamsOpen(false)}>Done</Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>

        <div className="flex gap-2">
          <Button disabled={!selected.length || pending || !selectedStrategy || errors.length > 0} onClick={() => run()}>
            {pending ? "Running selected markets…" : `Run ${selected.length || ""} market${selected.length === 1 ? "" : "s"}`}
          </Button>
        </div>
        {errors.map((message) => <p key={message} role="alert" className="text-sm text-destructive">{message}</p>)}
        {error && <p role="alert" className="text-destructive">{error}</p>}
      </div>

      <div className="px-4 sm:px-6 lg:px-8 2xl:px-12">
        {selected.length === 0 ? (
          <div className="rounded-xl border border-border bg-card p-8 text-sm text-muted-foreground">
            Select a strategy, then click one or more recorded markets to backtest.
          </div>
        ) : (
          <div className={cn(
            "grid gap-4 items-start",
            // Columns adapt to available width: each chart keeps at least ~620px.
            "grid-cols-[repeat(auto-fit,minmax(min(100%,620px),1fr))]",
          )}>
            {selected.map((slug) => (
              <div key={slug} className="space-y-4 min-w-0">
                {jobs[slug] && <RunResult job={jobs[slug]} eager={selected.length === 1} />}
                {pending && !jobs[slug] && (
                  <p className="text-sm text-muted-foreground break-all">{slug} · waiting to submit</p>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
