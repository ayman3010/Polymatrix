import { useEffect, useMemo, useState, type ReactNode } from "react";
import { AnimatePresence, motion } from "framer-motion";
import { ChevronsRight, ExternalLink, Landmark, X } from "lucide-react";
import { LiveDot, SourceIcon, useFedNews } from "@/components/FedOutlook";
import {
  spotlightPostContent,
  TrumpMediaBlock,
  TRUMP_AVATAR_FALLBACK,
  useTrumpFeed,
  type TrumpPost,
} from "@/components/TrumpFeed";
import { mergeFedNews, timeAgo, type FedNewsItem } from "@/lib/fed";

const SPRING = { type: "spring", stiffness: 380, damping: 38, mass: 0.9 } as const;
const NEW_MS = 3 * 60 * 60 * 1000;
const OPEN_KEY = "fed_spotlight_open";

type Filter = "all" | "fed" | "trump";
type Entry =
  | { kind: "fed"; key: string; at: string | null; item: FedNewsItem }
  | { kind: "trump"; key: string; at: string; post: TrumpPost };

const KIND_STYLE: Record<string, { label: string; className: string }> = {
  "Fed speech": { label: "Speech", className: "bg-violet-500/15 text-violet-500" },
  "Fed press release": { label: "Release", className: "bg-sky-500/15 text-sky-500" },
  News: { label: "News", className: "bg-muted text-muted-foreground" },
};

function readOpen() {
  try {
    return localStorage.getItem(OPEN_KEY) !== "false";
  } catch {
    return true;
  }
}

function useNow() {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, []);
  return now;
}

function useSpotlightData() {
  const fed = useFedNews();
  const trump = useTrumpFeed();
  const fedItems = useMemo(() => mergeFedNews(fed.data), [fed.data]);
  const trumpItems = trump.data ?? [];
  const avatar = trumpItems.find((post) => post.avatar)?.avatar || TRUMP_AVATAR_FALLBACK;
  const entries = useMemo<Entry[]>(
    () =>
      [
        ...fedItems.map((item): Entry => ({ kind: "fed", key: `fed-${item.url}`, at: item.publishedAt, item })),
        ...trumpItems.map((post): Entry => ({ kind: "trump", key: `trump-${post.id}`, at: post.timestamp, post })),
      ].sort((a, b) => (b.at ?? "").localeCompare(a.at ?? "")),
    [fedItems, trumpItems],
  );
  return { fedItems, trumpItems, entries, avatar };
}

export function FedSpotlightRail() {
  const data = useSpotlightData();
  const now = useNow();
  const [open, setOpen] = useState(readOpen);
  const [filter, setFilter] = useState<Filter>("all");

  const setRailOpen = (next: boolean) => {
    setOpen(next);
    try {
      localStorage.setItem(OPEN_KEY, String(next));
    } catch {
      // Remembering this preference is optional.
    }
  };
  const openWith = (next: Filter) => {
    setFilter(next);
    setRailOpen(true);
  };

  return (
    <motion.aside
      initial={false}
      animate={{ width: open ? 392 : 76 }}
      transition={SPRING}
      className="relative hidden h-full shrink-0 overflow-visible border-l border-border/60 bg-card lg:block"
    >
      <AnimatePresence initial={false} mode="popLayout">
        {open ? (
          <motion.div
            key="open"
            className="absolute inset-y-0 right-0 flex w-[392px] flex-col"
            initial={{ opacity: 0, x: 24 }}
            animate={{ opacity: 1, x: 0 }}
            exit={{ opacity: 0, x: 24 }}
            transition={SPRING}
          >
            <Feed {...data} now={now} filter={filter} onFilter={setFilter} onClose={() => setRailOpen(false)} />
          </motion.div>
        ) : (
          <motion.div
            key="closed"
            className="absolute inset-0"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.18 }}
          >
            <Rail {...data} now={now} onOpen={openWith} />
          </motion.div>
        )}
      </AnimatePresence>
    </motion.aside>
  );
}

export function FedSpotlightMobile() {
  const data = useSpotlightData();
  const now = useNow();
  const [viewer, setViewer] = useState(false);
  const [filter, setFilter] = useState<Filter>("all");
  const openWith = (next: Filter) => {
    setFilter(next);
    setViewer(true);
  };

  return (
    <div className="lg:hidden">
      <StoryRow {...data} now={now} onOpen={openWith} />
      <AnimatePresence>
        {viewer && (
          <motion.div
            className="fixed inset-0 z-50 flex flex-col bg-card"
            initial={{ y: "100%", borderRadius: 32 }}
            animate={{ y: 0, borderRadius: 0 }}
            exit={{ y: "100%", borderRadius: 32 }}
            transition={SPRING}
          >
            <Feed {...data} now={now} filter={filter} onFilter={setFilter} onClose={() => setViewer(false)} phone />
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

type FeedData = ReturnType<typeof useSpotlightData>;

function Feed({
  fedItems,
  trumpItems,
  entries,
  avatar,
  now,
  filter,
  onFilter,
  onClose,
  phone = false,
}: FeedData & {
  now: number;
  filter: Filter;
  onFilter: (filter: Filter) => void;
  onClose: () => void;
  phone?: boolean;
}) {
  const rows = entries.filter((entry) => filter === "all" || entry.kind === filter);
  const groups = useMemo(() => groupByDay(rows, now), [rows, now]);
  const latestTrump = trumpItems[0];
  const latestTrumpText = latestTrump ? spotlightPostContent(latestTrump).text : undefined;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex shrink-0 items-center gap-2 px-4 pb-2 pt-3.5">
        <LiveDot />
        <h2 className="text-[15px] font-semibold tracking-tight">Live</h2>
        <div className="ml-2 flex rounded-full bg-background/70 p-0.5 text-[11.5px] font-semibold">
          {(["all", "fed", "trump"] as Filter[]).map((item) => (
            <button
              key={item}
              type="button"
              onClick={() => onFilter(item)}
              className={`relative rounded-full px-3 py-1 ${filter === item ? "text-foreground" : "text-muted-foreground hover:text-foreground"}`}
            >
              {filter === item && (
                <motion.span
                  layoutId={phone ? "spotlight-filter-phone" : "spotlight-filter"}
                  transition={SPRING}
                  className="absolute inset-0 rounded-full bg-card ring-1 ring-border"
                />
              )}
              <span className="relative">{item === "all" ? "All" : item === "fed" ? "Fed" : "Trump"}</span>
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={onClose}
          data-testid="button-toggle-feed"
          title={phone ? "Close" : "Hide"}
          className="ml-auto flex h-8 w-8 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          {phone ? <X className="h-4 w-4" /> : <ChevronsRight className="h-4 w-4" />}
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain custom-scrollbar">
        <div className="grid grid-cols-2 gap-2 px-3 pb-3">
          <LatestCard
            active={filter === "fed"}
            onClick={() => onFilter(filter === "fed" ? "all" : "fed")}
            avatar={<SourceIcon item={fedItems[0] ?? emptyFedItem} size={22} />}
            label="Fed wire"
            time={shortAgo(fedItems[0]?.publishedAt, now)}
            text={fedItems[0]?.title}
            accent="from-sky-500/15"
          />
          <LatestCard
            active={filter === "trump"}
            onClick={() => onFilter(filter === "trump" ? "all" : "trump")}
            avatar={<TrumpAvatar src={avatar} size={22} />}
            label="Trump"
            time={shortAgo(latestTrump?.timestamp, now)}
            text={latestTrumpText}
            accent="from-orange-500/15"
          />
        </div>

        {groups.map(([day, dayEntries]) => (
          <section key={day}>
            <div className="sticky top-0 z-10 bg-card/95 px-4 py-1.5 text-[10.5px] font-semibold uppercase tracking-[0.14em] text-muted-foreground backdrop-blur">
              {day}
            </div>
            <ol className="relative px-3 pb-2">
              <span className="absolute bottom-0 left-[58px] top-0 w-px bg-border/60" />
              <AnimatePresence initial={false}>
                {dayEntries.map((entry) => (
                  <motion.li
                    key={entry.key}
                    layout="position"
                    initial={{ opacity: 0, y: 6 }}
                    animate={{ opacity: 1, y: 0 }}
                    exit={{ opacity: 0 }}
                    transition={SPRING}
                  >
                    <TimelineRow entry={entry} now={now} avatar={avatar} />
                  </motion.li>
                ))}
              </AnimatePresence>
            </ol>
          </section>
        ))}
        <div className="h-16" />
      </div>
    </div>
  );
}

const emptyFedItem: FedNewsItem = {
  kind: "Fed press release",
  title: "",
  url: "",
  source: "Federal Reserve",
  sourceUrl: null,
  publishedAt: null,
};

function LatestCard({
  active,
  onClick,
  avatar,
  label,
  time,
  text,
  accent,
}: {
  active: boolean;
  onClick: () => void;
  avatar: ReactNode;
  label: string;
  time: string;
  text?: string;
  accent: string;
}) {
  return (
    <motion.button
      type="button"
      onClick={onClick}
      whileTap={{ scale: 0.98 }}
      className={`flex h-[118px] flex-col rounded-xl border bg-gradient-to-b ${accent} to-transparent p-2.5 text-left transition-colors ${
        active ? "border-foreground/25" : "border-border/60 hover:border-foreground/15"
      }`}
    >
      <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
        {avatar}
        <span className="font-semibold text-foreground/90">{label}</span>
        <span className="ml-auto">{time}</span>
      </span>
      <span className="mt-1.5 line-clamp-4 text-[12px] leading-snug text-foreground/95">{text || "No recent items"}</span>
    </motion.button>
  );
}

function TimelineRow({ entry, now, avatar }: { entry: Entry; now: number; avatar: string }) {
  const fresh = isFresh(entry.at, now);
  const dot = entry.kind === "fed" ? "bg-sky-400" : "bg-orange-400";
  return (
    <article className="group grid grid-cols-[40px_16px_1fr] items-start gap-x-1 rounded-xl py-2.5 pr-2 transition-colors hover:bg-muted/30">
      <span className={`pt-0.5 text-right font-mono text-[10.5px] ${fresh ? "text-foreground" : "text-muted-foreground"}`}>
        {clock(entry.at)}
      </span>
      <span className="relative flex justify-center pt-1.5">
        <span className={`h-2 w-2 rounded-full ${dot} ring-4 ring-card`} />
      </span>
      <div className="min-w-0 pl-1">
        {entry.kind === "fed" ? (
          <a href={entry.item.url} target="_blank" rel="noreferrer" className="block">
            <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
              <SourceIcon item={entry.item} size={16} />
              <span className="truncate font-medium text-foreground/80">{entry.item.source || "Federal Reserve"}</span>
              <span className={`rounded-full px-1.5 text-[10px] ${(KIND_STYLE[entry.item.kind] ?? KIND_STYLE.News).className}`}>
                {(KIND_STYLE[entry.item.kind] ?? KIND_STYLE.News).label}
              </span>
            </span>
            <span className="mt-0.5 line-clamp-3 block text-[13px] leading-snug">{entry.item.title}</span>
          </a>
        ) : (
          <TrumpRow post={entry.post} avatar={avatar} />
        )}
      </div>
    </article>
  );
}

function TrumpRow({ post, avatar }: { post: TrumpPost; avatar: string }) {
  const content = spotlightPostContent(post);
  return (
    <>
      <a href={post.url} target="_blank" rel="noreferrer" className="block">
        <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
          <TrumpAvatar src={post.avatar || avatar} size={16} />
          <span className="font-medium text-foreground/80">Donald J. Trump</span>
          <span>Truth Social</span>
        </span>
        <span className="mt-0.5 line-clamp-4 block text-[13px] leading-snug">{content.text || "Media post"}</span>
      </a>
      <TrumpMediaBlock post={{ ...post, card: null }} />
      {content.link && <LinkChip href={content.link} />}
    </>
  );
}

function LinkChip({ href }: { href: string }) {
  const domain = host(href);
  return (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      className="mt-2 flex items-center gap-2 rounded-xl border border-border/70 bg-background/40 px-2.5 py-2 text-[12px] text-muted-foreground transition-colors hover:border-border hover:text-foreground"
    >
      {domain && <img src={`https://www.google.com/s2/favicons?domain=${domain}&sz=64`} alt="" className="h-4 w-4 rounded-sm" />}
      <span className="truncate">{domain || href}</span>
      <ExternalLink className="ml-auto h-3 w-3 shrink-0" />
    </a>
  );
}

function Rail({
  fedItems,
  trumpItems,
  avatar,
  now,
  onOpen,
}: FeedData & { now: number; onOpen: (filter: Filter) => void }) {
  const [peek, setPeek] = useState<"fed" | "trump" | null>(null);
  const fedNew = fedItems.filter((item) => isFresh(item.publishedAt, now)).length;
  const trumpNew = trumpItems.filter((post) => isFresh(post.timestamp, now)).length;

  return (
    <div className="flex h-full flex-col items-center gap-5 py-4" onMouseLeave={() => setPeek(null)}>
      <button
        type="button"
        onClick={() => onOpen("all")}
        data-testid="button-toggle-feed"
        title="Expand the news panel"
        className="rounded-full p-1"
      >
        <LiveDot />
      </button>
      <StoryButton
        unread={fedNew}
        label="Fed"
        onHover={() => setPeek("fed")}
        onClick={() => onOpen("fed")}
        ring="from-sky-400 via-cyan-300 to-indigo-500"
      >
        <span className="flex h-11 w-11 items-center justify-center rounded-full bg-sky-950 text-sky-300">
          <Landmark className="h-5 w-5" />
        </span>
      </StoryButton>
      <StoryButton
        unread={trumpNew}
        label="Trump"
        onHover={() => setPeek("trump")}
        onClick={() => onOpen("trump")}
        ring="from-orange-400 via-rose-400 to-amber-300"
      >
        <TrumpAvatar src={avatar} size={44} />
      </StoryButton>

      <AnimatePresence>
        {peek && (
          <motion.div
            key={peek}
            initial={{ opacity: 0, x: 12, scale: 0.97 }}
            animate={{ opacity: 1, x: 0, scale: 1 }}
            exit={{ opacity: 0, x: 12, scale: 0.97 }}
            transition={SPRING}
            className="absolute right-[84px] top-14 z-40 w-80 rounded-2xl border border-border/70 bg-popover p-2 shadow-2xl"
          >
            <div className="px-2 pb-1 pt-1 text-[10.5px] font-semibold uppercase tracking-[0.14em] text-muted-foreground">
              {peek === "fed" ? "Fed wire · latest" : "Truth Social · latest"}
            </div>
            {(peek === "fed"
              ? fedItems.slice(0, 3).map((item) => ({ key: item.url, at: item.publishedAt, text: item.title }))
              : trumpItems.slice(0, 3).map((post) => ({ key: post.id, at: post.timestamp, text: spotlightPostContent(post).text }))
            ).map((item) => (
              <div key={item.key} className="rounded-xl px-2 py-2 hover:bg-muted/40">
                <div className="text-[10.5px] text-muted-foreground">{shortAgo(item.at, now)}</div>
                <div className="line-clamp-2 text-[12.5px] leading-snug">{item.text || "Media post"}</div>
              </div>
            ))}
            <button
              type="button"
              onClick={() => onOpen(peek)}
              className="mt-1 w-full rounded-xl bg-muted py-1.5 text-[11.5px] font-semibold hover:bg-muted/80"
            >
              Open {peek === "fed" ? "Fed wire" : "Trump feed"}
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

function StoryButton({
  unread,
  label,
  ring,
  onHover,
  onClick,
  children,
}: {
  unread: number;
  label: string;
  ring: string;
  onHover: () => void;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button type="button" onMouseEnter={onHover} onFocus={onHover} onClick={onClick} className="flex flex-col items-center gap-1">
      <motion.span
        whileHover={{ scale: 1.06 }}
        whileTap={{ scale: 0.95 }}
        transition={SPRING}
        className={`relative rounded-full p-[2.5px] ${unread ? `bg-gradient-to-tr ${ring}` : "bg-border"}`}
      >
        <span className="block rounded-full bg-card p-[2px]">{children}</span>
        {unread > 0 && (
          <span className="absolute -right-1 -top-1 rounded-full bg-foreground px-1.5 text-[10px] font-bold leading-4 text-background">
            {unread}
          </span>
        )}
      </motion.span>
      <span className="text-[10px] font-medium text-muted-foreground">{label}</span>
    </button>
  );
}

function StoryRow({
  fedItems,
  trumpItems,
  entries,
  avatar,
  now,
  onOpen,
}: FeedData & { now: number; onOpen: (filter: Filter) => void }) {
  const fedNew = fedItems.filter((item) => isFresh(item.publishedAt, now)).length;
  const trumpNew = trumpItems.filter((post) => isFresh(post.timestamp, now)).length;
  const latest = entries[0];
  const latestText =
    latest?.kind === "fed" ? latest.item.title : latest?.kind === "trump" ? spotlightPostContent(latest.post).text : "Loading…";
  return (
    <div className="flex items-center gap-3 border-b border-border/60 px-3 py-3">
      <StoryButton unread={fedNew} label="Fed" ring="from-sky-400 via-cyan-300 to-indigo-500" onHover={() => {}} onClick={() => onOpen("fed")}>
        <span className="flex h-11 w-11 items-center justify-center rounded-full bg-sky-950 text-sky-300">
          <Landmark className="h-5 w-5" />
        </span>
      </StoryButton>
      <StoryButton unread={trumpNew} label="Trump" ring="from-orange-400 via-rose-400 to-amber-300" onHover={() => {}} onClick={() => onOpen("trump")}>
        <TrumpAvatar src={avatar} size={44} />
      </StoryButton>
      <button type="button" onClick={() => onOpen("all")} className="min-w-0 flex-1 rounded-xl border border-border/60 bg-card px-3 py-2 text-left">
        <span className="flex items-center gap-1.5 text-[10.5px] text-muted-foreground">
          <LiveDot /> Latest · {shortAgo(latest?.at, now)}
        </span>
        <span className="mt-0.5 line-clamp-2 text-[12px] leading-snug">{latestText}</span>
      </button>
    </div>
  );
}

function TrumpAvatar({ src, size }: { src: string; size: number }) {
  return <img src={src} alt="Donald J. Trump" className="shrink-0 rounded-full object-cover object-top" style={{ width: size, height: size }} />;
}

function isFresh(iso: string | null | undefined, now: number) {
  return !!iso && now - new Date(iso).getTime() < NEW_MS;
}

function shortAgo(iso: string | null | undefined, now: number) {
  if (!iso) return "";
  const value = timeAgo(iso);
  return value.replace(" ago", "").replace(/^0m$/, "now");
}

function clock(iso: string | null | undefined) {
  if (!iso) return "--:--";
  return new Date(iso).toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", hour12: false });
}

function host(url: string) {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return null;
  }
}

function groupByDay(rows: Entry[], now: number): [string, Entry[]][] {
  const today = new Date(now).toDateString();
  const yesterday = new Date(now - 86_400_000).toDateString();
  const groups = new Map<string, Entry[]>();
  for (const row of rows) {
    const date = row.at ? new Date(row.at).toDateString() : "";
    const label =
      date === today
        ? "Today"
        : date === yesterday
          ? "Yesterday"
          : row.at
            ? new Date(row.at).toLocaleDateString("en-US", { weekday: "long", month: "short", day: "numeric" })
            : "Earlier";
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label)!.push(row);
  }
  return Array.from(groups.entries());
}
