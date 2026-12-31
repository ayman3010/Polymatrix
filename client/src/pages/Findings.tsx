import { useEffect, useLayoutEffect, useMemo, useRef, useState, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import { Link, useLocation, useRoute } from "wouter";
import { useQuery } from "@tanstack/react-query";
import { ArrowLeft, ChevronLeft, ChevronRight, FileText, Loader2, Search } from "lucide-react";
import Navbar from "@/components/Navbar";
import { Input } from "@/components/ui/input";
import {
  BriefPanel, GroupIcon, VERDICTS, VERDICT_ORDER, VerdictBadge, groupStyleFor,
} from "@/components/ResearchBrief";
import { renderMarkdown } from "@/lib/markdown";
import { FindingsChart, FindingsSparkChart } from "@/components/FindingsChart";
import {
  findDoc,
  docTimestamp,
  formatDocUpdated,
  loadDocMarkdown,
  researchDocs,
  researchGroups,
  extractReferences,
  resolveDocLink,
  type ResearchDoc,
  type Verdict,
} from "@/lib/researchDocs";

type SortMode = "topic" | "newest";

const groupTitle = (id: string) => researchGroups.find((g) => g.id === id)?.title ?? id;

const sortKey = (d: ResearchDoc) => docTimestamp(d);

const byNewest = (a: ResearchDoc, b: ResearchDoc) => sortKey(b).localeCompare(sortKey(a)) || a.title.localeCompare(b.title);

const byPinnedThenNewest = (a: ResearchDoc, b: ResearchDoc) => Number(!!b.pinned) - Number(!!a.pinned) || byNewest(a, b);

function sourceLabel(doc: ResearchDoc) {
  return doc.path.startsWith("docs/research/") ? doc.path.slice("docs/research/".length) : doc.path;
}

// Quick filters. Tags come from the words in each title, summary and brief, so new reports get them too.
const docText = (d: ResearchDoc) => `${d.title} ${d.summary} ${d.brief?.points.join(" ") ?? ""}`;

const TIMEFRAMES: { id: string; label: string; re: RegExp }[] = [
  { id: "5m", label: "5 min", re: /\b5\s?m(in)?\b|5-minute/i },
  { id: "15m", label: "15 min", re: /\b15\s?m(in)?\b|15-minute/i },
  { id: "1h", label: "1 hour", re: /\b1\s?h\b|hourly|1-hour/i },
  { id: "4h", label: "4 hour", re: /\b4\s?h\b|4-hour/i },
  { id: "daily", label: "Daily", re: /\bdaily\b/i },
];

const SIDES: { id: string; label: string; re: RegExp }[] = [
  { id: "maker", label: "Maker", re: /\bmak(er|ers|ing)\b/i },
  { id: "taker", label: "Taker", re: /\btak(er|ers)\b/i },
];

const DAY_MS = 86_400_000;
const AGES: { id: string; label: string; days: number }[] = [
  { id: "3d", label: "Last 3 days", days: 3 },
  { id: "7d", label: "Last 7 days", days: 7 },
  { id: "30d", label: "Last 30 days", days: 30 },
];

const ageDays = (d: ResearchDoc) => (Date.now() - new Date(`${d.date}T00:00:00Z`).getTime()) / DAY_MS;

interface Filters {
  group: string;
  verdict: Verdict | "all";
  timeframe: string;
  side: string;
  age: string;
}

const NO_FILTERS: Filters = { group: "all", verdict: "all", timeframe: "all", side: "all", age: "all" };

function matches(d: ResearchDoc, f: Filters, skip?: keyof Filters): boolean {
  if (skip !== "group" && f.group !== "all" && d.group !== f.group) return false;
  if (skip !== "verdict" && f.verdict !== "all" && (d.brief?.verdict ?? "reference") !== f.verdict) return false;
  if (skip !== "timeframe" && f.timeframe !== "all" && !TIMEFRAMES.find((t) => t.id === f.timeframe)!.re.test(docText(d))) return false;
  if (skip !== "side" && f.side !== "all" && !SIDES.find((t) => t.id === f.side)!.re.test(`${d.title} ${d.summary}`)) return false;
  if (skip !== "age" && f.age !== "all" && ageDays(d) > AGES.find((a) => a.id === f.age)!.days) return false;
  return true;
}

function DocCard({ doc, showGroup }: { doc: ResearchDoc; showGroup?: boolean }) {
  return (
    <Link
      href={`/findings/${doc.id}`}
      className={`group flex flex-col gap-2 rounded-xl border border-l-4 border-border bg-card p-4 transition-colors hover:bg-muted/30 ${groupStyleFor(doc.group).stripe}`}
      data-testid={`card-finding-${doc.id}`}
    >
      <div className="flex items-center gap-2 text-[11px] uppercase tracking-wider text-muted-foreground">
        <span className="font-mono normal-case tracking-normal">{formatDocUpdated(doc)}</span>
        {showGroup && (
          <>
            <span aria-hidden>·</span>
            <span className={`truncate font-medium ${groupStyleFor(doc.group).text}`}>{groupTitle(doc.group)}</span>
          </>
        )}
        <span className="ml-auto" />
        <VerdictBadge verdict={doc.brief?.verdict ?? "reference"} />
      </div>
      <h3 className="font-semibold leading-snug group-hover:underline underline-offset-2">{doc.title}</h3>
      {doc.brief?.chart && <FindingsSparkChart spec={doc.brief.chart} />}
      <p className="text-sm text-muted-foreground leading-relaxed">{doc.summary}</p>
    </Link>
  );
}

function FindingsIndex() {
  const [query, setQuery] = useState("");
  const [filters, setFilters] = useState<Filters>(NO_FILTERS);
  const [sort, setSort] = useState<SortMode>("topic");
  const set = <K extends keyof Filters>(key: K, value: Filters[K]) => setFilters((f) => ({ ...f, [key]: value }));
  const active = (Object.keys(NO_FILTERS) as (keyof Filters)[]).some((k) => filters[k] !== NO_FILTERS[k]);

  const searched = useMemo(() => {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    return researchDocs.filter((d) => {
      const hay = `${d.title} ${d.summary} ${d.path} ${groupTitle(d.group)} ${d.brief?.points.join(" ") ?? ""}`.toLowerCase();
      return words.every((w) => hay.includes(w));
    });
  }, [query]);

  const filtered = useMemo(() => searched.filter((d) => matches(d, filters)), [searched, filters]);

  // Each chip shows how many documents it gives with the other filters kept.
  const countFor = (key: keyof Filters, value: string) =>
    searched.filter((d) => matches(d, { ...filters, [key]: value } as Filters, undefined)).length;


  // activeColors replaces the default selected colors, so two background classes never compete.
  const chipClass = (active: boolean, activeColors = "border-foreground bg-foreground text-background") =>
    `h-8 shrink-0 rounded-full border px-3 text-xs font-medium transition-colors ${
      active ? activeColors : "border-border text-muted-foreground hover:text-foreground hover:border-foreground/40"
    }`;

  return (
    <div className="max-w-7xl mx-auto px-4 pt-3 pb-4 sm:px-6 space-y-4 [&>h1:first-child+*]:!mt-0">
      <h1 className="sr-only">Reports</h1>

      <div className="flex flex-col gap-3 sm:flex-row sm:items-center">
        <div className="relative flex-1 sm:max-w-md">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
          <Input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search titles and summaries"
            className="pl-9"
            data-testid="input-findings-search"
          />
        </div>
        <div className="flex rounded-lg border border-border p-0.5 text-xs font-medium self-start sm:self-auto">
          {(["topic", "newest"] as const).map((mode) => (
            <button
              key={mode}
              type="button"
              onClick={() => setSort(mode)}
              className={`h-8 rounded-md px-3 transition-colors ${
                sort === mode ? "bg-muted text-foreground" : "text-muted-foreground hover:text-foreground"
              }`}
            >
              {mode === "topic" ? "By topic" : "Newest first"}
            </button>
          ))}
        </div>
      </div>

      {/* One plain set of quick filters. "All" clears every filter. */}
      <div className="-mx-4 flex gap-2 overflow-x-auto px-4 pb-1 sm:mx-0 sm:flex-wrap sm:px-0">
        <button type="button" className={chipClass(!active)} onClick={() => setFilters(NO_FILTERS)}>
          All ({searched.length})
        </button>
        {researchGroups.map((g) => {
          const on = filters.group === g.id;
          return (
            <button
              key={g.id}
              type="button"
              className={`${chipClass(on, groupStyleFor(g.id).chip)} inline-flex items-center gap-1.5`}
              onClick={() => set("group", on ? "all" : g.id)}
            >
              <span className={`h-2 w-2 rounded-full ${on ? "bg-white" : groupStyleFor(g.id).dot}`} />
              {g.title} ({countFor("group", g.id)})
            </button>
          );
        })}
        {VERDICT_ORDER.map((v) => {
          const on = filters.verdict === v;
          return (
            <button key={v} type="button" className={`${chipClass(on)} inline-flex items-center gap-1.5`} onClick={() => set("verdict", on ? "all" : v)}>
              <span className={`h-2 w-2 rounded-full ${on ? "bg-background" : VERDICTS[v].dot}`} />
              {VERDICTS[v].label} ({countFor("verdict", v)})
            </button>
          );
        })}
        {TIMEFRAMES.map((t) => {
          const on = filters.timeframe === t.id;
          return (
            <button key={t.id} type="button" className={chipClass(on)} onClick={() => set("timeframe", on ? "all" : t.id)}>
              {t.label} ({countFor("timeframe", t.id)})
            </button>
          );
        })}
        {SIDES.map((t) => {
          const on = filters.side === t.id;
          return (
            <button key={t.id} type="button" className={chipClass(on)} onClick={() => set("side", on ? "all" : t.id)}>
              {t.label} ({countFor("side", t.id)})
            </button>
          );
        })}
        {AGES.map((a) => {
          const on = filters.age === a.id;
          return (
            <button key={a.id} type="button" className={chipClass(on)} onClick={() => set("age", on ? "all" : a.id)}>
              {a.label} ({countFor("age", a.id)})
            </button>
          );
        })}
      </div>

      {filtered.length === 0 ? (
        <p className="py-12 text-center text-sm text-muted-foreground">No document matches these filters.</p>
      ) : sort === "newest" ? (
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {[...filtered].sort(byNewest).map((d) => (
            <DocCard key={d.id} doc={d} showGroup />
          ))}
        </div>
      ) : (
        researchGroups.map((g) => {
          const docs = filtered.filter((d) => d.group === g.id).sort(byPinnedThenNewest);
          if (!docs.length) return null;
          return (
            <section key={g.id} className="space-y-3">
              <div className="flex items-center gap-3">
                <GroupIcon group={g.id} />
                <h2 className={`text-sm font-semibold uppercase tracking-wider ${groupStyleFor(g.id).text}`}>{g.title}</h2>
              </div>
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                {docs.map((d) => (
                  <DocCard key={d.id} doc={d} />
                ))}
              </div>
            </section>
          );
        })
      )}
    </div>
  );
}

// Typography for the rendered Markdown. Wide tables and code scroll inside their own box on a phone.
const ARTICLE_CLASS = [
  "prose prose-sm sm:prose-base dark:prose-invert max-w-none break-words",
  "prose-headings:scroll-mt-20 prose-headings:tracking-tight prose-h1:text-xl prose-h2:text-lg sm:prose-h2:text-xl prose-h3:text-base",
  "prose-a:underline-offset-2 prose-code:before:content-none prose-code:after:content-none",
  "prose-code:rounded prose-code:bg-muted prose-code:px-1 prose-code:py-0.5 prose-code:font-normal prose-code:text-[0.85em]",
  "prose-pre:bg-muted prose-pre:text-foreground prose-pre:overflow-x-auto [&_pre_code]:bg-transparent [&_pre_code]:p-0",
  "[&_.md-table]:my-4 [&_.md-table]:overflow-x-auto [&_.md-table]:rounded-lg [&_.md-table]:border [&_.md-table]:border-border",
  "[&_table]:my-0 [&_table]:w-full [&_table]:text-[0.8rem] sm:[&_table]:text-sm",
  "[&_th]:bg-muted/60 [&_th]:px-3 [&_th]:py-2 [&_th]:whitespace-nowrap [&_td]:px-3 [&_td]:py-1.5 [&_td]:align-top",
  "[&_td]:font-mono [&_td]:tabular-nums [&_td]:text-[0.95em] [&_td:first-child]:font-sans",
  "[&_tbody_tr]:border-border",
].join(" ");

function FindingsDoc({ doc }: { doc: ResearchDoc }) {
  const [, navigate] = useLocation();
  const articleRef = useRef<HTMLElement>(null);
  const showFull = true;

  const { data: markdown, isLoading, error } = useQuery({
    queryKey: ["research-doc", doc.path],
    queryFn: () => loadDocMarkdown(doc),
    staleTime: Infinity,
  });

  const rendered = useMemo(() => {
    if (!markdown) return null;
    // The page header shows the title, so drop the file's own first heading.
    const lines = markdown.split("\n");
    const h1 = lines.findIndex((l) => l.trim());
    let originalTitle: string | null = null;
    if (h1 >= 0 && /^#\s/.test(lines[h1])) {
      originalTitle = lines[h1].replace(/^#\s+/, "").trim();
      lines.splice(h1, 1);
    }
    const result = renderMarkdown(lines.join("\n"), (href) => resolveDocLink(doc.path, href));
    return { ...result, originalTitle };
  }, [markdown, doc.path]);

  // Each ```chart block leaves an empty <div data-chart> in the html. A portal draws the chart into it.
  const [chartSlots, setChartSlots] = useState<HTMLElement[]>([]);
  useLayoutEffect(() => {
    setChartSlots(Array.from(articleRef.current?.querySelectorAll<HTMLElement>("[data-chart]") ?? []));
  }, [rendered]);

  useEffect(() => {
    window.scrollTo({ top: 0 });
  }, [doc.id]);

  useEffect(() => {
    if (!rendered || !window.location.hash) return;
    document.getElementById(decodeURIComponent(window.location.hash.slice(1)))?.scrollIntoView();
  }, [rendered]);

  const onArticleClick = (e: MouseEvent<HTMLElement>) => {
    const anchor = (e.target as HTMLElement).closest("a");
    if (!anchor || e.metaKey || e.ctrlKey || e.shiftKey) return;
    const href = anchor.getAttribute("href") ?? "";
    if (href.startsWith("/findings/")) {
      e.preventDefault();
      navigate(href);
    } else if (href.startsWith("#")) {
      e.preventDefault();
      document.getElementById(decodeURIComponent(href.slice(1)))?.scrollIntoView({ behavior: "smooth" });
    }
  };

  const references = useMemo(() => (markdown ? extractReferences(markdown) : []), [markdown]);
  const toc = [
    ...(rendered?.headings ?? []).filter((h) => h.level === 2),
    ...(references.length ? [{ level: 2, id: "external-references", text: "External references" }] : []),
  ];
  const siblings = researchDocs.filter((d) => d.group === doc.group).sort(byPinnedThenNewest);
  const index = siblings.findIndex((d) => d.id === doc.id);
  const newer = index > 0 ? siblings[index - 1] : undefined;
  const older = index >= 0 && index < siblings.length - 1 ? siblings[index + 1] : undefined;

  const tocLinks = (
    <ul className="space-y-1.5 text-sm">
      {toc.map((h) => (
        <li key={h.id}>
          <a
            href={`#${h.id}`}
            onClick={(e) => {
              e.preventDefault();
              document.getElementById(h.id)?.scrollIntoView({ behavior: "smooth" });
            }}
            className="block text-muted-foreground hover:text-foreground leading-snug"
          >
            {h.text}
          </a>
        </li>
      ))}
    </ul>
  );

  return (
    <div className="max-w-7xl mx-auto px-4 pt-3 pb-4 sm:px-6">
      <Link
        href="/findings"
        className="inline-flex items-center gap-1.5 text-xs font-medium uppercase tracking-wider text-muted-foreground hover:text-foreground"
      >
        <ArrowLeft className="h-3.5 w-3.5" /> All findings
      </Link>

      <div className={`mt-4 ${showFull && toc.length > 1 ? "lg:grid lg:grid-cols-[minmax(0,1fr)_240px] lg:gap-10" : "max-w-4xl"}`}>
        <div className="min-w-0">
          <header className="space-y-2 border-b border-border pb-4">
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
              <span className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 font-medium ${groupStyleFor(doc.group).tile}`}>
                <span className={`h-1.5 w-1.5 rounded-full ${groupStyleFor(doc.group).dot}`} />
                {groupTitle(doc.group)}
              </span>
              <VerdictBadge verdict={doc.brief?.verdict ?? "reference"} />
              <span className="font-mono">Updated {formatDocUpdated(doc)}</span>
            </div>
            <h1 className="text-2xl sm:text-3xl font-bold tracking-tight leading-tight">{doc.title}</h1>
            {showFull && rendered?.originalTitle && rendered.originalTitle !== doc.title && (
              <p className="text-sm text-muted-foreground break-words">{rendered.originalTitle}</p>
            )}
            <p className="text-sm leading-relaxed">{doc.summary}</p>
            <p className="flex items-center gap-1.5 text-[11px] text-muted-foreground font-mono break-all">
              <FileText className="h-3 w-3 shrink-0" /> {sourceLabel(doc)}
            </p>
          </header>

          {doc.brief && <BriefPanel brief={doc.brief} />}

          {showFull && toc.length > 1 && (
            <details className="mt-4 rounded-lg border border-border px-4 py-3 lg:hidden">
              <summary className="cursor-pointer text-sm font-medium">Contents</summary>
              <div className="mt-3">{tocLinks}</div>
            </details>
          )}

          {showFull && isLoading && (
            <div className="flex items-center gap-2 py-12 text-sm text-muted-foreground">
              <Loader2 className="h-4 w-4 animate-spin" /> Loading the document
            </div>
          )}
          {showFull && error && <p className="py-12 text-sm text-red-500">The document did not load: {String(error)}</p>}
          {showFull && rendered && (
            <article
              ref={articleRef}
              onClick={onArticleClick}
              className={`${ARTICLE_CLASS} mt-6`}
              dangerouslySetInnerHTML={{ __html: rendered.html }}
            />
          )}
          {rendered &&
            chartSlots.map((el) =>
              el.isConnected
                ? createPortal(<FindingsChart raw={rendered.charts[Number(el.dataset.chart)]} />, el, `${doc.id}-${el.dataset.chart}`)
                : null,
            )}

          {references.length > 0 && (
            <section className="mt-10 border-t border-border pt-6" aria-labelledby="external-references">
              <h2 id="external-references" className="text-sm font-semibold uppercase tracking-wider">
                External references ({references.length})
              </h2>
              <ol className="mt-3 list-decimal space-y-1.5 pl-6 text-sm marker:text-muted-foreground">
                {references.map((r) => (
                  <li key={r.url} className="break-words">
                    <a href={r.url} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2 hover:text-foreground">
                      {r.label}
                    </a>
                    <span className="ml-2 text-xs text-muted-foreground">{r.domain}</span>
                  </li>
                ))}
              </ol>
            </section>
          )}

          {(newer || older) && (
            <nav className="mt-10 grid gap-3 border-t border-border pt-6 sm:grid-cols-2">
              {newer ? (
                <Link href={`/findings/${newer.id}`} className="rounded-lg border border-border p-3 hover:bg-muted/30">
                  <span className="flex items-center gap-1 text-[11px] uppercase tracking-wider text-muted-foreground">
                    <ChevronLeft className="h-3 w-3" /> Newer in {groupTitle(doc.group)}
                  </span>
                  <span className="mt-1 block text-sm font-medium">{newer.title}</span>
                </Link>
              ) : (
                <span />
              )}
              {older && (
                <Link
                  href={`/findings/${older.id}`}
                  className="rounded-lg border border-border p-3 hover:bg-muted/30 sm:text-right"
                >
                  <span className="flex items-center gap-1 text-[11px] uppercase tracking-wider text-muted-foreground sm:justify-end">
                    Older in {groupTitle(doc.group)} <ChevronRight className="h-3 w-3" />
                  </span>
                  <span className="mt-1 block text-sm font-medium">{older.title}</span>
                </Link>
              )}
            </nav>
          )}
        </div>

        {showFull && toc.length > 1 && (
          <aside className="hidden lg:block">
            <div className="sticky top-20 max-h-[calc(100vh-6rem)] overflow-y-auto">
              <p className="mb-3 text-xs font-semibold uppercase tracking-wider">Contents</p>
              {tocLinks}
            </div>
          </aside>
        )}
      </div>
    </div>
  );
}

export default function Findings() {
  const [matchDoc, params] = useRoute<{ "*": string }>("/findings/*");
  const docId = matchDoc ? decodeURIComponent(params?.["*"] ?? "").replace(/\/$/, "") : "";
  const doc = docId ? findDoc(docId) : undefined;

  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      {docId && !doc ? (
        <div className="max-w-7xl mx-auto px-4 py-12 sm:p-6 text-center space-y-3">
          <p className="text-sm text-muted-foreground">This document is not in the Findings list.</p>
          <Link href="/findings" className="text-sm underline underline-offset-2">
            Go to all findings
          </Link>
        </div>
      ) : doc ? (
        <FindingsDoc doc={doc} />
      ) : (
        <FindingsIndex />
      )}
    </div>
  );
}
