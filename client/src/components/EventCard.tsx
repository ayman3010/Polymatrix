import { Bookmark } from "lucide-react";
import { Link } from "wouter";

interface EventCardProps {
  event: {
    id: string;
    title: string;
    slug?: string;
    image?: string;
    icon?: string;
    volume?: number;
    markets: Array<{
      id: string;
      groupItemTitle: string;
      outcomePrices: string;
      active: boolean;
    }>;
  };
  onClick?: () => void;
}

export function EventCard({ event, onClick }: EventCardProps) {
  const displayMarkets = event.markets?.slice(0, 2) || [];
  const totalVolume = event.volume
    ? event.volume >= 1000000
      ? (event.volume / 1000000).toFixed(1) + "M"
      : event.volume >= 1000
      ? (event.volume / 1000).toFixed(1) + "K"
      : event.volume.toFixed(0)
    : "0";

  const cardContent = (
    <div
      className="bg-card border border-border hover:border-muted-foreground/30 transition-colors p-4 flex flex-col gap-4 cursor-pointer rounded-lg"
      data-testid={`card-event-${event.id}`}
    >
      {/* Header: Icon + Title */}
      <div className="flex items-center gap-2 overflow-hidden">
        {event.icon ? (
          <img
            src={event.icon}
            alt=""
            className="w-5 h-5 rounded-full bg-muted object-cover shrink-0"
            data-testid={`img-event-icon-${event.id}`}
          />
        ) : event.image ? (
          <img
            src={event.image}
            alt=""
            className="w-5 h-5 rounded-full bg-muted object-cover shrink-0"
            data-testid={`img-event-image-${event.id}`}
          />
        ) : (
          <div className="w-5 h-5 rounded-full bg-muted shrink-0" />
        )}
        <h3
          className="text-sm font-semibold truncate text-foreground"
          data-testid={`text-event-title-${event.id}`}
        >
          {event.title}
        </h3>
      </div>

      {/* Markets: Spatial fill bars */}
      <div className="flex flex-col gap-5">
        {displayMarkets.map((market) => {
          let yesProb = 50;
          try {
            const prices = JSON.parse(market.outcomePrices).map(
              (p: string) => parseFloat(p) * 100
            );
            yesProb = Math.round(prices[0]);
          } catch (e) {}
          const noProb = 100 - yesProb;

          return (
            <div key={market.id} className="flex flex-col">
              {/* Probability Fill Bar */}
              <div className="w-full h-7 rounded-md overflow-hidden flex relative">
                <div
                  className="bg-green-900/40 dark:bg-green-900/50 h-full"
                  style={{ width: `${yesProb}%` }}
                />
                <div
                  className="bg-red-900/40 dark:bg-red-900/50 h-full"
                  style={{ width: `${noProb}%` }}
                />
                {/* Overlay: Yes/No % */}
                <div className="absolute inset-0 flex items-center justify-between px-2 pointer-events-none">
                  <span className="shrink-0 text-green-400 text-xs font-bold whitespace-nowrap">
                    Yes {yesProb}%
                  </span>
                  <span className="flex-1 min-w-0 text-foreground text-xs font-medium truncate text-center mx-2">
                    {market.groupItemTitle}
                  </span>
                  <span className="shrink-0 text-red-400 text-xs font-bold whitespace-nowrap">
                    No {noProb}%
                  </span>
                </div>
              </div>
            </div>
          );
        })}
      </div>

      {/* Footer */}
      <div className="flex items-center justify-between pt-3 border-t border-border/50">
        <div className="flex items-center gap-4">
          <div className="flex items-center gap-1.5">
            <span className="relative flex h-2 w-2">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-red-400 opacity-75" />
              <span className="relative inline-flex rounded-full h-2 w-2 bg-red-500" />
            </span>
            <span className="text-[11px] font-bold uppercase tracking-wider text-muted-foreground">
              Live
            </span>
          </div>
          <span className="text-[11px] text-muted-foreground font-medium">
            ${totalVolume} Vol.
          </span>
        </div>
        <button
          className="text-muted-foreground/50 hover:text-muted-foreground transition-colors"
          onClick={(e) => e.stopPropagation()}
        >
          <Bookmark className="w-4 h-4" />
        </button>
      </div>
    </div>
  );

  if (onClick) {
    return (
      <div
        onClick={(e) => {
          e.preventDefault();
          e.stopPropagation();
          onClick();
        }}
        className="w-full"
      >
        {cardContent}
      </div>
    );
  }

  return <Link href={`/event/${event.slug}`}>{cardContent}</Link>;
}
