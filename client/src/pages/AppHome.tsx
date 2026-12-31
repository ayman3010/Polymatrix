import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation } from "wouter";
import Navbar from "@/components/Navbar";
import { SourceIcon, useFedNews } from "@/components/FedOutlook";
import { PhoneFedContext, PhoneMacroList } from "@/components/PhoneMacro";
import { EventCard } from "@/components/EventCard";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { CryptoMarketsView } from "@/pages/Markets";
import {
  displayPostText,
  TrumpMediaBlock,
  TRUMP_AVATAR_FALLBACK,
  useTrumpFeed,
  type TrumpPost,
} from "@/components/TrumpFeed";
import apiClient from "@/lib/apiClient";
import { isFedTag, isFedText, mergeFedNews, timeAgo, type FedNewsItem } from "@/lib/fed";
import SwipePages from "@/components/SwipePages";
import { useIsPhone } from "@/lib/native";

const HOME_TABS: HomeTab[] = ["feed", "macro", "crypto", "fed"];

type HomeTab = "feed" | "macro" | "crypto" | "fed";
const TAB_KEY = "app_home_tab";

function readTab(): HomeTab {
  try {
    const t = sessionStorage.getItem(TAB_KEY);
    return t === "macro" || t === "crypto" || t === "fed" ? t : "feed";
  } catch {
    return "feed";
  }
}

type FeedEntry =
  | { kind: "trump"; at: string; post: TrumpPost }
  | { kind: "news"; at: string; item: FedNewsItem };

function FeedSkeleton() {
  return (
    <div className="divide-y divide-border">
      {[0, 1, 2, 3, 4, 5].map((i) => (
        <div key={i} className="flex gap-3 px-4 py-3">
          <Skeleton className="h-10 w-10 rounded-full shrink-0" />
          <div className="flex-1 space-y-2">
            <Skeleton className="h-4 w-1/2" />
            <Skeleton className="h-4 w-full" />
            <Skeleton className="h-4 w-4/5" />
          </div>
        </div>
      ))}
    </div>
  );
}

// One time-ordered feed: Fed wire stories and Trump posts, written as X-style posts.
function NewsFeed() {
  const [, navigate] = useLocation();
  const news = useFedNews();
  const trump = useTrumpFeed();
  const trumpAvatar = trump.data?.find((p) => p.avatar)?.avatar || TRUMP_AVATAR_FALLBACK;

  const entries = useMemo<FeedEntry[]>(() => {
    const stories = mergeFedNews(news.data);
    return [
      ...stories.map((item) => ({ kind: "news" as const, at: item.publishedAt ?? "", item })),
      ...(trump.data ?? []).map((post) => ({ kind: "trump" as const, at: post.timestamp, post })),
    ].sort((a, b) => new Date(b.at || 0).getTime() - new Date(a.at || 0).getTime());
  }, [news.data, trump.data]);

  if ((news.isLoading || trump.isLoading) && entries.length === 0) return <FeedSkeleton />;
  if (entries.length === 0) {
    return <p className="px-4 py-10 text-center text-[15px] text-muted-foreground">No recent Fed or Trump posts.</p>;
  }

  return (
    <ul className="divide-y divide-border" data-testid="list-home-feed">
      {entries.map((entry) =>
        entry.kind === "trump" ? (
          <li key={`t-${entry.post.id}`}>
            <div
              role="link"
              tabIndex={0}
              onClick={(e) => {
                if (!(e.target as HTMLElement).closest("a")) navigate(`/feed/post/${encodeURIComponent(entry.post.id)}`);
              }}
              className="flex gap-3 px-4 py-3 cursor-pointer"
            >
            <Avatar className="h-10 w-10 shrink-0">
              <AvatarImage src={entry.post.avatar || trumpAvatar} alt="" className="object-cover" />
              <AvatarFallback>DT</AvatarFallback>
            </Avatar>
            <div className="min-w-0 flex-1 space-y-1.5">
              <div className="flex items-center gap-1 text-[15px] min-w-0">
                <span className="font-bold truncate">Donald J. Trump</span>
                <span className="text-muted-foreground truncate">@realDonaldTrump · {timeAgo(entry.post.timestamp)}</span>
              </div>
              {displayPostText(entry.post) && (
                <p className="text-[15px] leading-snug break-words select-text">{displayPostText(entry.post)}</p>
              )}
              <TrumpMediaBlock post={entry.post} />
              <p className="text-[13px] text-muted-foreground">Truth Social</p>
            </div>
            </div>
          </li>
        ) : (
          <li key={`n-${entry.item.url}`}>
            <a href={entry.item.url} target="_blank" rel="noopener noreferrer" className="flex gap-3 px-4 py-3">
              <span className="h-10 w-10 shrink-0 flex items-center justify-center">
                <SourceIcon item={entry.item} />
              </span>
              <div className="min-w-0 flex-1 space-y-1">
                <div className="flex items-center gap-1 text-[15px] min-w-0">
                  <span className="font-bold truncate">
                    {entry.item.kind === "Fed speech" ? "Fed speech" : entry.item.kind === "Fed press release" ? "Federal Reserve" : entry.item.source || "News"}
                  </span>
                  {entry.item.publishedAt && <span className="text-muted-foreground shrink-0">· {timeAgo(entry.item.publishedAt)}</span>}
                </div>
                <p className="text-[15px] leading-snug">{entry.item.title}</p>
                <p className="text-[13px] text-muted-foreground">{entry.item.kind === "News" ? "News" : "Fed"}</p>
              </div>
            </a>
          </li>
        ),
      )}
    </ul>
  );
}

function FedMarkets() {
  const { data: events = [], isLoading } = useQuery<any[]>({
    queryKey: ["events"],
    queryFn: () => apiClient.getEvents(),
    staleTime: 5 * 60 * 1000,
  });
  const fedEvents = useMemo(
    () =>
      events.filter(
        (event: any) => isFedText(event.title) || (event.tags || []).some((t: any) => isFedTag(t.slug || t.name || "")),
      ),
    [events],
  );

  return (
    <div className="space-y-3 px-3 pt-3">
      {isLoading ? (
        <div className="space-y-3">
          {[0, 1, 2].map((i) => <Skeleton key={i} className="h-40 w-full rounded-lg" />)}
        </div>
      ) : fedEvents.length ? (
        <div className="grid grid-cols-1 gap-3">
          {fedEvents.map((ev: any) => <EventCard key={ev.id} event={ev} />)}
        </div>
      ) : (
        <p className="py-10 text-center text-[15px] text-muted-foreground">No Fed markets at the moment.</p>
      )}
    </div>
  );
}

// Phone Home: Feed (Fed wire and Trump posts), Macro (macro data and Fed decision context), Crypto and Fed markets, as X-style tabs.
export default function AppHome() {
  const [tab, setTab] = useState<HomeTab>(readTab);
  const isPhone = useIsPhone();
  const changeTab = (next: string) => {
    setTab(next as HomeTab);
    try {
      sessionStorage.setItem(TAB_KEY, next);
    } catch {
      // The tab choice is a convenience only.
    }
    // On phones each tab keeps its own scroll position (SwipePages).
    if (!isPhone) window.scrollTo(0, 0);
  };
  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      <Tabs value={tab} onValueChange={changeTab}>
        <TabsList id="home-tabs" className="sticky top-[calc(3rem+env(safe-area-inset-top))] z-40 bg-background/95 backdrop-blur max-sm:bg-background/95">
          <TabsTrigger value="feed" data-testid="tab-home-feed">Feed</TabsTrigger>
          <TabsTrigger value="macro" data-testid="tab-home-macro">Macro</TabsTrigger>
          <TabsTrigger value="crypto" data-testid="tab-home-crypto">Crypto</TabsTrigger>
          <TabsTrigger value="fed" data-testid="tab-home-fed">Fed</TabsTrigger>
        </TabsList>
      </Tabs>

      {/* The four pages slide side by side with the finger. */}
      <SwipePages tabsId="home-tabs" index={HOME_TABS.indexOf(tab)} onIndexChange={(i) => changeTab(HOME_TABS[i])}>
        <NewsFeed />
        <div>
          <PhoneMacroList />
          <PhoneFedContext />
        </div>
        <div className="px-3 space-y-3">
          <CryptoMarketsView />
        </div>
        <FedMarkets />
      </SwipePages>
    </div>
  );
}
