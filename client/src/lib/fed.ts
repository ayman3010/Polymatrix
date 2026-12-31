// Fed-related text: a Fed word in a title or slug, or a "fed" tag (e.g. fed-rates).
const FED_WORDS = /\b(fed|federal reserve|fomc|powell)\b/i;

export function isFedText(text: string | undefined | null): boolean {
  return FED_WORDS.test((text || "").replace(/-/g, " "));
}

export function isFedTag(tag: string): boolean {
  return /(^|-)fed(-|$)/.test(tag.toLowerCase());
}

export type FedMeeting = { date: string; sep: boolean };
export type FedRelease = { name: string; date: string; time: string | null; source: string; href: string };
export type FedOutlookData = {
  updatedAt: string;
  fomc: { upcoming: FedMeeting[]; source: string; href: string } | null;
  rates: {
    sources: string;
    effr?: number;
    effrAsOf?: string;
    targetFrom?: number;
    targetTo?: number;
    bill3m?: number;
    bill3mAsOf?: string;
    yield2y?: number;
    yield2yAsOf?: string;
    billSpread?: number;
  } | null;
  releases: FedRelease[];
};
export type FedNewsItem = {
  title: string;
  url: string;
  publishedAt: string | null;
  kind: string;
  source: string | null;
  sourceUrl?: string | null;
};
export type FedNewsData = { updatedAt: string; fed: FedNewsItem[]; news: FedNewsItem[] };

export function mergeFedNews(data: Partial<Pick<FedNewsData, "fed" | "news">> | undefined): FedNewsItem[] {
  const seen = new Set<string>();
  const normalizedTitle = (title: string) =>
    title.toLowerCase().replace(/[^a-z0-9 ]/g, "").replace(/\s+/g, " ").trim();

  return [...(data?.fed ?? []), ...(data?.news ?? [])]
    .sort((a, b) => (b.publishedAt ?? "").localeCompare(a.publishedAt ?? ""))
    .filter((item) => {
      const title = normalizedTitle(item.title);
      if (seen.has(item.url) || seen.has(title)) return false;
      seen.add(item.url);
      seen.add(title);
      return true;
    });
}

// Calendar dates (YYYY-MM-DD) are shown as dates, not converted between time zones.
export function shortDate(iso: string): string {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" });
}

export function daysUntil(iso: string, now = new Date()): number {
  const [y, m, d] = iso.split("-").map(Number);
  const today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  return Math.round((Date.UTC(y, m - 1, d) - today) / 86_400_000);
}

export function inDays(n: number): string {
  if (n <= 0) return "today";
  if (n === 1) return "tomorrow";
  return `in ${n} days`;
}

export function timeAgo(iso: string | null): string {
  if (!iso) return "";
  const mins = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60_000));
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}
