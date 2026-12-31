// Catalog and loaders for the Findings tab.
// This edition bundles only the research notes in the public catalog.
import type { ChartSpec } from "@/components/FindingsChart";
import catalogRaw from "../../../docs/research/catalog.json?raw";

export interface ResearchGroup {
  id: string;
  title: string;
  description: string;
}

export type Verdict = "works" | "promising" | "fails" | "mixed" | "reference";

/** Plain-language summary shown above the full document. */
export interface ResearchBrief {
  verdict: Verdict;
  verdict_label: string;
  key_numbers: { value: string; label: string }[];
  points: string[];
  formulas?: { expr: string; where?: string }[];
  next?: string;
  /** Headline chart for the summary card and the list card. Same format as a ```chart block. */
  chart?: ChartSpec;
}

export interface ResearchDoc {
  /** Repo-relative path of the Markdown file. */
  path: string;
  title: string;
  group: string;
  date: string;
  /** Exact UTC time (ISO), so docs of the same day sort in the right order. */
  time?: string;
  /** UTC time (ISO) of the last change to the file; set by scripts/sync_research_docs.py. */
  updated?: string;
  summary: string;
  brief?: ResearchBrief;
  /** Shown first in its group. */
  pinned?: boolean;
  /** URL segment after /findings/. */
  id: string;
}

interface Catalog {
  groups: ResearchGroup[];
  docs: Omit<ResearchDoc, "id">[];
}

const SHARED_PREFIX = "docs/research/";
const CODE_PREFIX = "research/";

export function docIdFromPath(path: string): string {
  const noExt = path.replace(/\.md$/, "");
  if (noExt.startsWith(SHARED_PREFIX)) return noExt.slice(SHARED_PREFIX.length);
  if (noExt.startsWith(CODE_PREFIX)) return `code/${noExt.slice(CODE_PREFIX.length)}`;
  return noExt;
}

const catalog = JSON.parse(catalogRaw) as Catalog;

export const researchGroups: ResearchGroup[] = catalog.groups;
// A formula written as a plain string (not { expr }) crashed the page, so accept both forms.
const normalizeBrief = (b: ResearchBrief | undefined): ResearchBrief | undefined =>
  b && { ...b, formulas: b.formulas?.map((f) => (typeof f === "string" ? { expr: f } : f)) };

export const researchDocs: ResearchDoc[] = catalog.docs.map((d) => ({ ...d, brief: normalizeBrief(d.brief), id: docIdFromPath(d.path) }));

const docsById = new Map(researchDocs.map((d) => [d.id, d]));
const docsByPath = new Map(researchDocs.map((d) => [d.path, d]));

export function findDoc(id: string): ResearchDoc | undefined {
  return docsById.get(id);
}

export function findDocByPath(path: string): ResearchDoc | undefined {
  return docsByPath.get(path);
}

// Each file becomes its own chunk, so the index page loads none of the Markdown.
const loaders: Record<string, () => Promise<string>> = {
  ...import.meta.glob<string>("../../../docs/research/**/*.md", { query: "?raw", import: "default" }),
};

export function loadDocMarkdown(doc: ResearchDoc): Promise<string> {
  const load = loaders[`../../../${doc.path}`];
  if (!load) return Promise.reject(new Error(`No file for ${doc.path}`));
  return load();
}

/** Resolves a link inside a doc: in-app path for a catalogued doc, the URL for a web link, else null. */
export function resolveDocLink(fromPath: string, href: string): string | null {
  if (/^(https?:|mailto:)/i.test(href)) return href;
  if (href.startsWith("#")) return href;
  const [target, hash] = href.split("#");
  if (!target.endsWith(".md")) return null;
  const parts = fromPath.split("/").slice(0, -1);
  for (const seg of target.split("/")) {
    if (seg === "..") parts.pop();
    else if (seg && seg !== ".") parts.push(seg);
  }
  const doc = findDocByPath(parts.join("/"));
  if (!doc) return null;
  return `/findings/${doc.id}${hash ? `#${hash}` : ""}`;
}

/** When the doc last changed: `updated`, else its exact `time`, else its date. */
export function docTimestamp(doc: Pick<ResearchDoc, "date" | "time" | "updated">): string {
  return doc.updated ?? doc.time ?? `${doc.date}T12:00:00Z`;
}

/** "Oct 16, 2026 · 14:03 UTC" from the last change, or the date alone without a known time. */
export function formatDocUpdated(doc: Pick<ResearchDoc, "date" | "time" | "updated">): string {
  const iso = doc.updated ?? doc.time;
  const d = iso ? new Date(iso) : null;
  if (!d || Number.isNaN(d.getTime())) return formatDocDate(doc.date);
  const hm = d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "UTC" });
  return `${formatDocDate(d.toISOString().slice(0, 10))} · ${hm} UTC`;
}

export function formatDocDate(date: string): string {
  const d = new Date(`${date}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return date;
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
}

export interface ExternalReference {
  url: string;
  label: string;
  domain: string;
}

/** Every outside web link in a document, once each, in order of first use. */
export function extractReferences(markdown: string): ExternalReference[] {
  const refs = new Map<string, ExternalReference>();
  const add = (rawUrl: string, label?: string) => {
    const url = rawUrl.replace(/[.,;:]+$/, "");
    let domain = "";
    try {
      domain = new URL(url).hostname.replace(/^www\./, "");
    } catch {
      return;
    }
    if (domain.endsWith("claude.ai")) return;
    const clean = label?.replace(/[*_`]/g, "").trim();
    const existing = refs.get(url);
    if (!existing) refs.set(url, { url, label: clean || domain, domain });
    else if (existing.label === domain && clean) existing.label = clean;
  };
  const linked = /\[([^\[\]\n]+)\]\((https?:\/\/[^)\s]+)\)/g;
  const bare = /(?<![(\w])https?:\/\/[^\s<>)\]"'`]+/g;
  let m: RegExpExecArray | null;
  while ((m = linked.exec(markdown))) add(m[2], m[1]);
  while ((m = bare.exec(markdown))) add(m[0]);
  return Array.from(refs.values());
}
