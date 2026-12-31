import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { Check, ChevronDown, Search, Wallet, X } from "lucide-react";
import apiClient from "@/lib/apiClient";
import { Input } from "@/components/ui/input";
import { FieldLabel } from "@/components/StrategyParameterFields";
import { cn } from "@/lib/classNames";
import { shortMarketLabel } from "@/lib/marketLabel";

export type ReplayMarketOption = {
  slug: string;
  title: string;
  pnl?: number;
  status?: string;
};

function formatUsd(value: number) {
  const sign = value > 0 ? "+" : value < 0 ? "−" : "";
  return `${sign}$${Math.abs(value).toFixed(2)}`;
}

export function isCryptoMinuteSlug(value: string) {
  return /^(btc|eth|sol|xrp)-updown-(5|15)m-\d+$/.test((value || "").trim().toLowerCase());
}

export function parseReplaySlugs(raw: string | string[] | null | undefined): string[] {
  const chunks = Array.isArray(raw) ? raw : [String(raw || "")];
  const parts = chunks.flatMap((item) => String(item).split(/[\s,]+/));
  const slugs: string[] = [];
  const seen = new Set<string>();
  for (const part of parts) {
    const slug = part.trim().toLowerCase();
    if (!isCryptoMinuteSlug(slug) || seen.has(slug)) continue;
    seen.add(slug);
    slugs.push(slug);
  }
  return slugs;
}

export function toggleReplaySlug(slugs: string[], slug: string): string[] {
  const next = slug.trim().toLowerCase();
  if (!isCryptoMinuteSlug(next)) return slugs;
  if (slugs.includes(next)) return slugs.filter((item) => item !== next);
  return [...slugs, next];
}

export function parseMarketInput(raw: string) {
  const value = raw.trim();
  if (!value) return "";
  try {
    const url = new URL(value);
    const parts = url.pathname.split("/").filter(Boolean);
    const last = parts[parts.length - 1] || "";
    return last.toLowerCase();
  } catch {
    return value.toLowerCase();
  }
}

export function WalletField({
  label,
  value,
  onChange,
  testId,
  className,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  testId?: string;
  className?: string;
}) {
  return (
    <label className={cn("space-y-1.5", className)}>
      <FieldLabel>{label}</FieldLabel>
      <div className="relative">
        <Wallet className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
        <Input
          value={value}
          onChange={(event) => onChange(event.target.value)}
          placeholder="0x…"
          className="pl-10 font-mono max-sm:h-10 max-sm:rounded-full max-sm:border-0 max-sm:bg-muted max-sm:text-[15px]"
          autoComplete="off"
          spellCheck={false}
          data-testid={testId}
        />
      </div>
    </label>
  );
}

export function ReplaySelectedMarkets({
  slugs,
  onToggle,
}: {
  slugs: string[];
  onToggle: (slug: string) => void;
}) {
  if (!slugs.length) return null;
  return (
    <div className="flex flex-wrap gap-1.5 max-sm:flex-nowrap max-sm:overflow-x-auto max-sm:-mx-1 max-sm:px-1">
      {slugs.map((slug) => (
        <button
          key={slug}
          type="button"
          onClick={() => onToggle(slug)}
          className="inline-flex max-w-full items-center gap-1 rounded border border-border bg-muted/40 px-2 py-0.5 font-mono text-[11px] text-foreground hover:bg-muted max-sm:shrink-0 max-sm:rounded-full max-sm:border-0 max-sm:bg-muted max-sm:h-8 max-sm:px-3 max-sm:font-sans max-sm:text-[13px] max-sm:font-medium"
          title="Remove market"
        >
          <span className="truncate max-sm:hidden">{slug}</span>
          <span className="sm:hidden whitespace-nowrap">{shortMarketLabel(slug)}</span>
          <X className="h-3 w-3 shrink-0 text-muted-foreground max-sm:h-3.5 max-sm:w-3.5" />
        </button>
      ))}
    </div>
  );
}

export default function ReplayMarketSearch({
  traderId,
  value,
  onChange,
  onToggle,
  selectedSlugs = [],
  showChips = true,
  placeholder = "Search BTC/ETH/SOL 5m or BTC 15m markets…",
  inputClassName,
  testId,
  searchMarkets,
  searchKey = "localReplayMarkets",
  emptyMessage = "No matching crypto minute markets this trader traded.",
}: {
  traderId?: string;
  value: string;
  onChange: (value: string) => void;
  onToggle: (slug: string) => void;
  selectedSlugs?: string[];
  showChips?: boolean;
  placeholder?: string;
  inputClassName?: string;
  testId?: string;
  searchMarkets?: (query: string) => Promise<{ markets: ReplayMarketOption[]; message?: string }>;
  searchKey?: string;
  emptyMessage?: string;
}) {
  const [open, setOpen] = useState(false);
  const [debounced, setDebounced] = useState(value.trim());
  const [active, setActive] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const listId = useId();

  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value.trim()), 250);
    return () => window.clearTimeout(timer);
  }, [value]);

  const canSearch = Boolean(traderId || searchMarkets);
  const { data, isFetching, error } = useQuery<{ markets: ReplayMarketOption[]; message?: string }>({
    queryKey: [searchMarkets ? searchKey : "traderReplayMarkets", traderId, debounced],
    queryFn: () => searchMarkets ? searchMarkets(debounced) : apiClient.searchTraderReplayMarkets(traderId!, debounced),
    enabled: canSearch && open,
    staleTime: 30_000,
  });

  const markets = value.trim() === debounced ? data?.markets ?? [] : [];
  const typed = value.trim();
  const showMenu = open && canSearch;

  useEffect(() => {
    setActive(0);
  }, [debounced, markets.length]);

  useEffect(() => {
    if (!canSearch || !debounced) return;
    setOpen(true);
  }, [debounced, canSearch]);

  useEffect(() => {
    const onPointerDown = (event: Event) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, []);

  const choose = (slug: string) => {
    onToggle(slug);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Escape") {
      setOpen(false);
      return;
    }
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setOpen(true);
      if (markets.length) setActive((index) => (index + 1) % markets.length);
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      setOpen(true);
      if (markets.length) setActive((index) => (index - 1 + markets.length) % markets.length);
      return;
    }
    if (event.key !== "Enter") return;
    const typedSlug = value.trim().toLowerCase();
    if (showMenu && markets.length) {
      event.preventDefault();
      choose(markets[Math.min(active, markets.length - 1)].slug);
      return;
    }
    const match = markets.find((market) => market.slug === typedSlug);
    if (match) {
      event.preventDefault();
      choose(match.slug);
      return;
    }
    if (isCryptoMinuteSlug(typedSlug)) {
      event.preventDefault();
      choose(typedSlug);
    }
  };

  return (
    // Phones: an open search becomes a full-screen picker (field and Done at the top, results below).
    <div
      ref={rootRef}
      className={cn(
        "relative",
        showMenu && "max-sm:fixed max-sm:inset-0 max-sm:z-[60] max-sm:flex max-sm:flex-col max-sm:bg-background max-sm:px-3 max-sm:pt-[calc(env(safe-area-inset-top)+8px)]",
      )}
    >
      <div className={cn("relative", showMenu && "max-sm:flex max-sm:items-center max-sm:gap-3")}>
        <Search className={cn("absolute left-3 top-1/2 z-10 h-4 w-4 -translate-y-1/2 text-muted-foreground", showMenu && "max-sm:left-3")} />
        <Input
          value={value}
          onChange={(event) => {
            onChange(event.target.value);
            setOpen(true);
          }}
          onFocus={() => setOpen(true)}
          onKeyDown={onKeyDown}
          placeholder={canSearch ? placeholder : "Enter a wallet first, then search markets"}
          className={cn("pl-10 pr-9 max-sm:h-10 max-sm:rounded-full max-sm:border-0 max-sm:bg-muted max-sm:pr-4 max-sm:text-[15px]", inputClassName)}
          autoComplete="off"
          spellCheck={false}
          role="combobox"
          aria-expanded={showMenu}
          aria-controls={listId}
          aria-autocomplete="list"
          data-testid={testId}
        />
        <ChevronDown className="pointer-events-none absolute right-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground max-sm:hidden" />
        {showMenu && (
          <button
            type="button"
            onClick={() => setOpen(false)}
            className="sm:hidden shrink-0 text-[15px] font-semibold text-primary"
            data-testid="button-replay-search-done"
          >
            Done
          </button>
        )}
      </div>
      {showMenu && (
          <div
            id={listId}
            role="listbox"
            aria-multiselectable="true"
            className="absolute left-0 right-0 top-[calc(100%+4px)] z-50 overflow-hidden rounded-md border border-border bg-popover shadow-md max-sm:static max-sm:mt-3 max-sm:flex-1 max-sm:min-h-0 max-sm:rounded-none max-sm:border-0 max-sm:-mx-3 max-sm:bg-background max-sm:shadow-none"
          >
            <div className="max-h-96 overflow-y-auto max-sm:max-h-none max-sm:h-full max-sm:divide-y max-sm:divide-border">
              {error ? (
                <div role="alert" className="px-3 py-2 text-xs text-destructive">{String(error)}</div>
              ) : (isFetching || typed !== debounced) && markets.length === 0 ? (
                <div className="px-3 py-2 text-xs text-muted-foreground">Searching…</div>
              ) : markets.length === 0 ? (
                <div className="px-3 py-2 text-xs text-muted-foreground">
                  {canSearch
                    ? data?.message || emptyMessage
                    : "Enter a wallet to search markets."}
                </div>
              ) : (
                <>
                  <div className="sticky top-0 z-10 border-b border-border bg-popover px-3 py-1.5 text-[11px] text-muted-foreground">
                    {markets.length} market{markets.length === 1 ? "" : "s"}
                    {selectedSlugs.length > 0
                      ? ` · ${selectedSlugs.length} selected`
                      : " · click to add"}
                  </div>
                  {markets.map((market, index) => {
                    const selected = selectedSlugs.includes(market.slug);
                    return (
                      <button
                        key={market.slug}
                        type="button"
                        role="option"
                        aria-selected={selected}
                        onMouseEnter={() => setActive(index)}
                        onMouseDown={(event) => event.preventDefault()}
                        onClick={() => choose(market.slug)}
                        className={cn(
                          "flex w-full items-start gap-2 px-3 py-2 text-left hover:bg-muted/60 max-sm:min-h-[52px] max-sm:items-center max-sm:py-2.5",
                          index === active && "bg-muted/60",
                          selected && "bg-muted",
                        )}
                      >
                        <Check
                          className={cn(
                            "mt-0.5 h-3.5 w-3.5 shrink-0",
                            selected ? "text-foreground" : "text-transparent",
                          )}
                        />
                        <span className="min-w-0 flex-1">
                          <span className="block text-sm font-medium max-sm:hidden">{market.title}</span>
                          <span className="sm:hidden block text-[15px] font-medium">{shortMarketLabel(market.slug, market.title)}</span>
                          <span className="font-mono text-[11px] text-muted-foreground max-sm:hidden">
                            {market.slug}{market.status ? ` · ${market.status}` : ""}{market.pnl !== undefined ? ` · ${formatUsd(market.pnl)}` : ""}
                          </span>
                          {(market.status || market.pnl !== undefined) && (
                            <span className="sm:hidden text-[13px] text-muted-foreground">
                              {market.status ?? ""}
                              {market.pnl !== undefined && (
                                <span className={cn("ml-2 font-mono", market.pnl >= 0 ? "text-emerald-500" : "text-rose-500")}>
                                  {formatUsd(market.pnl)}
                                </span>
                              )}
                            </span>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </>
              )}
            </div>
          </div>
        )}
      {showChips && <div className="mt-2"><ReplaySelectedMarkets slugs={selectedSlugs} onToggle={onToggle} /></div>}
    </div>
  );
}
