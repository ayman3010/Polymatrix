import { useEffect } from "react";
import { useRoute } from "wouter";
import { ExternalLink } from "lucide-react";
import Navbar from "@/components/Navbar";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Skeleton } from "@/components/ui/skeleton";
import { displayPostText, TrumpMediaBlock, TRUMP_AVATAR_FALLBACK, useTrumpFeed } from "@/components/TrumpFeed";

// One Truth Social post, full screen, opened from the app Home feed.
export default function AppPost() {
  const [, params] = useRoute("/feed/post/:id");
  const { data, isLoading } = useTrumpFeed();
  const id = params?.id ? decodeURIComponent(params.id) : "";
  const post = data?.find((p) => p.id === id);
  // Open at the top, not at the feed's scroll position.
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [id]);
  const avatar = post?.avatar || data?.find((p) => p.avatar)?.avatar || TRUMP_AVATAR_FALLBACK;

  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      {isLoading && !post ? (
        <div className="px-4 py-4 space-y-3">
          <Skeleton className="h-10 w-1/2" />
          <Skeleton className="h-24 w-full" />
        </div>
      ) : !post ? (
        <p className="px-4 py-10 text-center text-[15px] text-muted-foreground">This post is no longer in the feed.</p>
      ) : (
        <article className="px-4 py-4 space-y-3 max-w-2xl mx-auto">
          <div className="flex items-center gap-3">
            <Avatar className="h-11 w-11">
              <AvatarImage src={avatar} alt="" className="object-cover" />
              <AvatarFallback>DT</AvatarFallback>
            </Avatar>
            <div>
              <p className="text-[15px] font-bold">Donald J. Trump</p>
              <p className="text-[13px] text-muted-foreground">@realDonaldTrump</p>
            </div>
          </div>
          {displayPostText(post) && <p className="text-[17px] leading-relaxed break-words select-text">{displayPostText(post)}</p>}
          <TrumpMediaBlock post={post} />
          <p className="text-[13px] text-muted-foreground border-b border-border pb-3">
            {new Date(post.timestamp).toLocaleString("en-US", { dateStyle: "medium", timeStyle: "short" })} · Truth Social
          </p>
          {post.url && (
            <a href={post.url} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1.5 text-[15px] text-primary">
              Open on Truth Social <ExternalLink className="h-4 w-4" />
            </a>
          )}
        </article>
      )}
    </div>
  );
}
