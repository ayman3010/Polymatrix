import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ExternalLink, ImageIcon, Play } from "lucide-react";

export type TrumpMedia = {
  id?: string;
  type?: string;
  url?: string;
  preview_url?: string;
  description?: string;
};

export type TrumpCard = {
  url?: string;
  title?: string;
  description?: string;
  image?: string;
};

export type TrumpPost = {
  id: string;
  title?: string;
  text?: string;
  url?: string;
  timestamp: string;
  media?: TrumpMedia[];
  card?: TrumpCard | null;
  avatar?: string | null;
};

export const TRUMP_AVATAR_FALLBACK =
  "https://upload.wikimedia.org/wikipedia/commons/5/56/Donald_Trump_official_portrait.jpg";

export function displayPostText(post: TrumpPost): string {
  const text = (post.text || "").trim();
  if (text) return text;
  const title = (post.title || "").trim();
  if (title && !title.startsWith("[No Title]")) return title;
  return "";
}

export function spotlightPostContent(post: TrumpPost): { text: string; link?: string } {
  const raw = displayPostText(post);
  const trailingUrl = raw.match(/https?:\/\/\S+$/)?.[0];
  const text = trailingUrl
    ? raw.slice(0, -trailingUrl.length).replace(/[\s:]+$/, "")
    : raw;
  return { text, link: post.card?.url || trailingUrl };
}

export function useTrumpFeed() {
  return useQuery<TrumpPost[]>({
    queryKey: ["trumpFeed"],
    queryFn: async () => {
      const res = await fetch("/api/events/trump?limit=50&days_prior=3");
      if (!res.ok) throw new Error("Failed to fetch trump feed");
      return res.json();
    },
    refetchInterval: 30000,
  });
}

export function TrumpMediaBlock({ post }: { post: TrumpPost }) {
  const media = (post.media || []).filter((item) => item.url);
  const [failedUrls, setFailedUrls] = useState<Record<string, boolean>>({});

  const markFailed = (url: string) => {
    setFailedUrls((prev) => (prev[url] ? prev : { ...prev, [url]: true }));
  };

  return (
    <div className="space-y-2">
      {media.length > 0 && (
        <div className={`grid gap-2 ${media.length > 1 ? "grid-cols-2" : "grid-cols-1"}`}>
          {media.map((item) => {
            const key = item.id || item.url || "";
            const failed = !!(item.url && failedUrls[item.url]);
            const isVideo = item.type === "video" || item.type === "gifv";

            if (failed && isVideo && item.preview_url) {
              return (
                <a
                  key={key}
                  href={item.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  onClick={(e) => e.stopPropagation()}
                  className="relative block overflow-hidden rounded-md border border-border/50 bg-black"
                >
                  <img src={item.preview_url} alt="Video preview" className="max-h-72 w-full object-contain" loading="lazy" />
                  <span className="absolute inset-0 flex items-center justify-center">
                    <span className="flex items-center gap-1.5 rounded-full bg-black/70 px-3 py-1.5 text-xs font-medium text-white">
                      <Play className="h-3.5 w-3.5" /> Open video
                    </span>
                  </span>
                </a>
              );
            }

            if (failed) {
              return (
                <a
                  key={key}
                  href={item.url || post.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="flex items-center gap-2 rounded-md border border-border/60 bg-muted/30 px-3 py-2 text-xs text-muted-foreground hover:text-foreground"
                  onClick={(e) => e.stopPropagation()}
                >
                  {isVideo ? <Play className="h-3.5 w-3.5" /> : <ImageIcon className="h-3.5 w-3.5" />}
                  <span className="truncate">{isVideo ? "Open video" : "Open image"}</span>
                  <ExternalLink className="ml-auto h-3 w-3 shrink-0" />
                </a>
              );
            }

            if (isVideo) {
              return (
                <video
                  key={key}
                  src={item.url}
                  poster={item.preview_url || undefined}
                  controls
                  playsInline
                  preload={item.preview_url ? "none" : "metadata"}
                  className="max-h-72 w-full rounded-md border border-border/50 bg-black object-contain"
                  onError={() => item.url && markFailed(item.url)}
                  onClick={(e) => e.stopPropagation()}
                />
              );
            }

            return (
              <a
                key={key}
                href={item.url}
                target="_blank"
                rel="noopener noreferrer"
                onClick={(e) => e.stopPropagation()}
                className="block overflow-hidden rounded-md border border-border/50 bg-muted/20"
              >
                <img
                  src={item.preview_url || item.url}
                  alt={item.description || "Truth Social image"}
                  className="max-h-72 w-full object-contain"
                  loading="lazy"
                  onError={(e) => {
                    if (item.preview_url && e.currentTarget.src !== item.url && item.url) {
                      e.currentTarget.src = item.url;
                      return;
                    }
                    if (item.url) markFailed(item.url);
                  }}
                />
              </a>
            );
          })}
        </div>
      )}

      {post.card?.url && (
        <a
          href={post.card.url}
          target="_blank"
          rel="noopener noreferrer"
          onClick={(e) => e.stopPropagation()}
          className="flex gap-2 overflow-hidden rounded-md border border-border/60 bg-muted/20 hover:bg-muted/30"
        >
          {post.card.image && <img src={post.card.image} alt="" className="h-16 w-16 shrink-0 object-cover" />}
          <div className="min-w-0 flex-1 px-2 py-1.5">
            <div className="truncate text-xs font-medium text-foreground">{post.card.title || post.card.url}</div>
            {post.card.description && (
              <div className="line-clamp-2 text-[11px] text-muted-foreground">{post.card.description}</div>
            )}
          </div>
        </a>
      )}
    </div>
  );
}
