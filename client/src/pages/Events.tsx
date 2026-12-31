import { useState, useMemo, useRef, useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import apiClient from "@/lib/apiClient";
import Navbar from "@/components/Navbar";
import { MacroDashboard } from "@/components/MacroDashboard";
import { FedOutlook } from "@/components/FedOutlook";
import { FedSpotlightMobile, FedSpotlightRail } from "@/components/FedSpotlight";
import { PhoneFedContext, PhoneMacroList } from "@/components/PhoneMacro";
import { isFedTag, isFedText } from "@/lib/fed";
import { Button } from "@/components/ui/button";
import { EventCard } from "@/components/EventCard";

export default function Events() {
  const [eventsPerPage] = useState(18);
  const [displayedEventsCount, setDisplayedEventsCount] = useState(eventsPerPage);
  const eventsContainerRef = useRef<HTMLDivElement>(null);

  const { data: events = [], isLoading: isEventsLoading } = useQuery<any[]>({
    queryKey: ["events"],
    queryFn: () => apiClient.getEvents(),
    enabled: true,
    staleTime: 5 * 60 * 1000,
  });

  // The Fed tab shows only Fed-related events: a "fed" tag (e.g. fed-rates) or a Fed word in the title.
  const filteredEvents = useMemo(() => {
    return events.filter((event: any) =>
      isFedText(event.title) || (event.tags || []).some((t: any) => isFedTag(t.slug || t.name || "")),
    );
  }, [events]);

  const displayedEvents = useMemo(() => {
    return filteredEvents.slice(0, displayedEventsCount);
  }, [filteredEvents, displayedEventsCount]);

  const hasMoreEvents = displayedEventsCount < filteredEvents.length;

  const loadMoreEvents = () => {
    setDisplayedEventsCount(prev => Math.min(prev + eventsPerPage, filteredEvents.length));
  };

  useEffect(() => {
    const container = eventsContainerRef.current;
    if (!container) return;
    const handleScroll = () => {
      const { scrollTop, scrollHeight, clientHeight } = container;
      if (scrollHeight - scrollTop - clientHeight < 200) {
        if (displayedEventsCount < filteredEvents.length && !isEventsLoading) {
          loadMoreEvents();
        }
      }
    };
    container.addEventListener('scroll', handleScroll);
    return () => container.removeEventListener('scroll', handleScroll);
  }, [displayedEventsCount, filteredEvents.length, isEventsLoading]);

  return (
    <div className="h-[calc(100vh-3.5rem)] h-[calc(100dvh-3.5rem)] bg-background text-foreground flex flex-col overflow-hidden max-md:h-auto max-md:min-h-screen max-md:overflow-visible">
      <Navbar />

      <div className="flex-1 w-full max-w-7xl mx-auto px-4 sm:px-6 pt-3 overflow-hidden max-md:px-0 max-md:pt-0 max-md:overflow-visible">
        <div className="flex h-full gap-8 max-md:h-auto max-md:gap-0">
          {/* Left: Active Markets */}
          <div ref={eventsContainerRef} className="flex min-w-0 flex-1 flex-col gap-6 overflow-y-auto custom-scrollbar pb-6 min-h-0 max-md:overflow-visible max-md:gap-4">
            <FedSpotlightMobile />
            {/* Phones: full-width rows that show every stat; desktop keeps the cards. */}
            <div className="md:hidden">
              <PhoneMacroList />
              <PhoneFedContext />
            </div>
            <div className="hidden md:block">
              <MacroDashboard />
            </div>
            <div className="hidden md:block">
              <FedOutlook />
            </div>

            {isEventsLoading ? (
              <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4 max-md:px-3">
                {[1, 2, 3, 4, 5, 6, 7, 8].map((i) => (
                  <div
                    key={i}
                    className="h-[200px] rounded-lg bg-card border border-border animate-pulse"
                  />
                ))}
              </div>
            ) : filteredEvents && filteredEvents.length > 0 ? (
              <>
                <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4 pr-2 max-md:px-3">
                  {displayedEvents.map((ev: any) => (
                    <EventCard key={ev.id} event={ev} />
                  ))}
                </div>
                {hasMoreEvents && (
                  <div className="flex justify-center pt-4">
                    <Button
                      onClick={loadMoreEvents}
                      variant="outline"
                    >
                      Load More ({filteredEvents.length - displayedEventsCount} remaining)
                    </Button>
                  </div>
                )}
              </>
            ) : (
              <div className="text-center py-24 bg-card/30 rounded-lg border border-dashed border-border">
                <div className="text-sm text-muted-foreground">
                  No Fed events available at the moment.
                </div>
              </div>
            )}
          </div>

          <FedSpotlightRail />
        </div>
      </div>
    </div>
  );
}
