import { useState, useEffect } from "react";
import { useLocation, useSearch } from "wouter";
import { useQuery } from "@tanstack/react-query";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Avatar, AvatarImage, AvatarFallback } from "@/components/ui/avatar";
import { Calendar, TrendingUp, User, Tag, Loader2 } from "lucide-react";
import Navbar from "@/components/Navbar";
import SwipePages from "@/components/SwipePages";
import { useIsPhone } from "@/lib/native";
import { EventCard } from "@/components/EventCard";
import apiClient from "@/lib/apiClient";
import { isWalletQuery, parseWalletAddress } from "@/lib/wallet";

const RESULT_TABS = ["events", "markets", "traders", "tags"];

function queryFromSearch(search: string) {
  const raw = search.startsWith("?") ? search.slice(1) : search;
  return new URLSearchParams(raw).get("q") || "";
}

export default function SearchResults() {
  const [, navigate] = useLocation();
  // The path stays /search when only the query changes, so the search string is the source of truth.
  const query = queryFromSearch(useSearch());
  const [resultTab, setResultTab] = useState<string>("events");
  const isPhone = useIsPhone();

  useEffect(() => {
    if (!isWalletQuery(query)) return;
    const wallet = parseWalletAddress(query);
    if (wallet) navigate(`/trader/${wallet}`);
  }, [query, navigate]);

  const { data: searchResults, isLoading, error } = useQuery({
    queryKey: ["search", query],
    queryFn: async () => {
      const results = await apiClient.publicSearch(query, {
        limit_per_type: 50,
        search_tags: true,
        search_profiles: true,
        events_status: "active",
        keep_closed_markets: 0
      });
      return results;
    },
    enabled: !!query && query.length > 0 && !isWalletQuery(query),
  });

  if (error) {
    console.error("Search error:", error);
  }

  const events = searchResults?.events || [];
  // Extract markets from events, ensuring each market has a slug
  const markets = events.flatMap((event: any) => 
    (event.markets || []).map((market: any) => ({
      ...market,
      slug: market.slug || market.marketSlug || event.slug, // Use market-slug or fallback to event-slug
      eventSlug: event.slug // Keep reference to parent event
    })).filter((market: any) => market.slug) // Only include markets with valid slugs
  );
  
  // Check multiple possible field names for profiles
  const profiles = searchResults?.profiles || 
                   searchResults?.profilesList || 
                   searchResults?.users || 
                   [];
  const tags = searchResults?.tags || [];
  
  const handleEventClick = (eventSlug: string) => {
    if (eventSlug) {
      navigate(`/event/${eventSlug}`);
    } else {
      console.warn("Event slug missing, cannot navigate");
    }
  };

  const handleMarketClick = (marketSlug: string) => {
    if (marketSlug) {
      navigate(`/market/${marketSlug}`);
    } else {
      console.warn("Market slug missing, cannot navigate");
    }
  };

  const handleProfileClick = (profileId: string) => {
    // Validate that we have a wallet address format
    if (!profileId || profileId === "undefined" || profileId.startsWith("profile-") || profileId.startsWith("name-") || profileId.startsWith("slug-")) {
      console.warn("Profile ID missing or invalid wallet address, cannot navigate:", profileId);
      return;
    }
    
    // Check if it's a wallet address format
    const isWalletAddress = profileId.startsWith("0x") && profileId.length === 42;
    if (!isWalletAddress) {
      console.warn("Profile ID is not a wallet address format:", profileId);
      return;
    }
    
    navigate(`/trader/${profileId}`);
  };

  const handleTagClick = (tagSlug: string) => {
    if (tagSlug) {
      navigate(`/events?tag=${tagSlug}`);
    } else {
      console.warn("Tag slug missing, cannot navigate");
    }
  };

  // Show message if no query
  if (!query || query.trim().length === 0) {
    return (
      <div className="min-h-screen bg-background text-foreground">
        <Navbar />
        <div className="max-w-7xl mx-auto px-3 sm:px-6 lg:px-8 pt-3 pb-6">
          <div className="text-center py-12">
            <h1 className="text-2xl font-bold mb-2">No search query provided</h1>
            <p className="text-muted-foreground">Please enter a search term to see results.</p>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-screen overflow-x-hidden bg-background text-foreground">
      <Navbar />
      
      <div className="max-w-7xl mx-auto px-3 sm:px-6 lg:px-8 pt-3 pb-6">
        <div className="mb-6 min-w-0">
          <h1 className="text-3xl font-bold mb-2 break-all">
            Search results for "{query}"
          </h1>
          <p className="text-muted-foreground">
            Found {events.length} events, {markets.length} markets, {profiles.length} traders, {tags.length} tags
          </p>
          {error && (
            <div className="mt-2 text-sm text-destructive">
              Error: {error instanceof Error ? error.message : "Failed to fetch search results"}
            </div>
          )}
        </div>

        {isLoading ? (
          <div className="flex items-center justify-center py-12">
            <Loader2 className="h-8 w-8 animate-spin" />
            <span className="ml-2">Searching...</span>
          </div>
        ) : (
          <Tabs value={resultTab} onValueChange={setResultTab} className="w-full">
            <TabsList id="search-tabs" className="grid w-full grid-cols-4">
              <TabsTrigger value="events">
                Events ({events.length})
              </TabsTrigger>
              <TabsTrigger value="markets">
                Markets ({markets.length})
              </TabsTrigger>
              <TabsTrigger value="traders">
                Traders ({profiles.length})
              </TabsTrigger>
              <TabsTrigger value="tags">
                Tags ({tags.length})
              </TabsTrigger>
            </TabsList>

            {/* Phones: the four result lists slide side by side with the finger. */}
            <SwipePages tabsId="search-tabs" index={RESULT_TABS.indexOf(resultTab)} onIndexChange={(i) => setResultTab(RESULT_TABS[i])}>
            <TabsContent value="events" className="mt-6" forceMount={isPhone || undefined}>
              {events.length > 0 ? (
                <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">
                  {events.map((event: any) => {
                    const eventSlug = event.slug || event.eventSlug;
                    if (!eventSlug) return null;
                    
                    return (
                      <EventCard 
                        key={event.id || eventSlug} 
                        event={event}
                        onClick={() => handleEventClick(eventSlug)}
                      />
                    );
                  })}
                </div>
              ) : (
                <div className="text-center py-12 text-muted-foreground">
                  No events found
                </div>
              )}
            </TabsContent>

            <TabsContent value="markets" className="mt-6" forceMount={isPhone || undefined}>
              {markets.length > 0 ? (
                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  {markets.map((market: any) => {
                    const marketSlug = market.slug || market.marketSlug;
                    if (!marketSlug) {
                      console.warn("Market missing slug:", market);
                      return null;
                    }
                    
                    return (
                      <Card 
                        key={market.id || market.conditionId || marketSlug}
                        className="cursor-pointer hover:bg-accent transition-colors"
                        onClick={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          handleMarketClick(marketSlug);
                        }}
                      >
                        <CardContent className="p-4">
                          <div className="flex items-start gap-3">
                            <TrendingUp className="h-5 w-5 text-emerald-500 mt-1 flex-shrink-0" />
                            <div className="flex-1 min-w-0">
                              <h3 className="font-semibold mb-2">{market.question || market.groupItemTitle}</h3>
                              {market.bestBid !== undefined && market.bestAsk !== undefined && (
                                <div className="text-sm text-muted-foreground">
                                  Bid: {market.bestBid.toFixed(2)} | Ask: {market.bestAsk.toFixed(2)}
                                </div>
                              )}
                              <Badge variant="outline" className="mt-2">
                                {marketSlug}
                              </Badge>
                            </div>
                          </div>
                        </CardContent>
                      </Card>
                    );
                  })}
                </div>
              ) : (
                <div className="text-center py-12 text-muted-foreground">
                  No markets found
                </div>
              )}
            </TabsContent>

            <TabsContent value="traders" className="mt-6" forceMount={isPhone || undefined}>
              {profiles.length > 0 ? (
                <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                  {profiles.map((profile: any, index: number) => {
                    // Prioritize wallet address for navigation
                    const walletAddress = profile.walletAddress || 
                                         profile.wallet || 
                                         profile.address ||
                                         profile.proxyWallet;  // Some profiles use proxyWallet
                    
                    const profileId = walletAddress ||  // Prioritize wallet address
                                     profile.id || 
                                     profile.userId ||
                                     (profile.slug ? `slug-${profile.slug}` : null) ||
                                     `profile-${index}`;
                    const profileName = profile.name || profile.pseudonym || profile.username || "Unknown";
                    
                    return (
                      <Card
                        key={profileId}
                        className="cursor-pointer hover:bg-accent transition-colors"
                        onClick={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          // Prioritize wallet address for navigation
                          const validId = walletAddress || 
                                        profile.id || 
                                        profile.walletAddress || 
                                        profile.wallet || 
                                        profile.address ||
                                        profile.proxyWallet ||
                                        profile.userId;
                          if (validId) {
                            handleProfileClick(validId);
                          } else {
                            console.warn("Profile missing valid ID, cannot navigate:", {
                              profile,
                              availableFields: Object.keys(profile)
                            });
                          }
                        }}
                      >
                        <CardContent className="p-4">
                          <div className="flex items-center gap-3">
                            <Avatar className="h-12 w-12">
                              <AvatarImage src={profile.profileImage || profile.avatar} />
                              <AvatarFallback>
                                {profileName.substring(0, 2).toUpperCase()}
                              </AvatarFallback>
                            </Avatar>
                            <div className="flex-1 min-w-0">
                              <h3 className="font-semibold">{profileName}</h3>
                              {profile.pseudonym && profile.pseudonym !== profileName && (
                                <p className="text-sm text-muted-foreground">@{profile.pseudonym}</p>
                              )}
                              {profile.walletActivated && (
                                <Badge variant="outline" className="mt-1 text-xs">Verified</Badge>
                              )}
                            </div>
                          </div>
                        </CardContent>
                      </Card>
                    );
                  })}
                </div>
              ) : (
                <div className="text-center py-12 text-muted-foreground">
                  No traders found
                </div>
              )}
            </TabsContent>

            <TabsContent value="tags" className="mt-6" forceMount={isPhone || undefined}>
              {tags.length > 0 ? (
                <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 gap-4">
                  {tags.map((tag: any) => {
                    const tagSlug = tag.slug || tag.label?.toLowerCase().replace(/\s+/g, '-');
                    return (
                      <Card
                        key={tag.id || tagSlug}
                        className="cursor-pointer hover:bg-accent transition-colors"
                        onClick={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          if (tagSlug) {
                            handleTagClick(tagSlug);
                          } else {
                            console.warn("Tag missing slug, cannot navigate:", tag);
                          }
                        }}
                      >
                        <CardContent className="p-4">
                          <div className="flex items-center gap-3">
                            <Tag className="h-5 w-5 text-orange-500" />
                            <div className="flex-1 min-w-0">
                              <h3 className="font-semibold">{tag.label}</h3>
                              {tag.event_count !== undefined && (
                                <p className="text-sm text-muted-foreground">
                                  {tag.event_count} event{tag.event_count !== 1 ? "s" : ""}
                                </p>
                              )}
                            </div>
                          </div>
                        </CardContent>
                      </Card>
                    );
                  })}
                </div>
              ) : (
                <div className="text-center py-12 text-muted-foreground">
                  No tags found
                </div>
              )}
            </TabsContent>
            </SwipePages>
          </Tabs>
        )}
      </div>
    </div>
  );
}
