import { Search, X, TrendingUp, User, Tag, Calendar, Loader2 } from "lucide-react";
import { Input } from "@/components/ui/input";
import { useState, useEffect, type ReactNode } from "react";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Command, CommandEmpty, CommandGroup, CommandItem, CommandList } from "@/components/ui/command";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Badge } from "@/components/ui/badge";
import apiClient from "@/lib/apiClient";
import { useDebounce } from "@/hooks/useDebounce";
import { isWalletQuery, parseWalletAddress, shortenWallet } from "@/lib/wallet";
import { cn } from "@/lib/classNames";

function walletSearchResult(wallet: string): SearchResult {
  return {
    type: "profile",
    data: {
      id: wallet,
      name: "Trader",
      walletAddress: wallet,
      walletActivated: true,
    },
  };
}

export interface TraderSuggestion {
  id: string;
  name: string;
  username: string;
  avatar?: string;
  positionsValue: number;
  totalPredictions: number;
}

export interface EventSuggestion {
  id: string;
  slug: string;
  title: string;
  description?: string;
  active?: boolean;
  volume?: number;
  markets?: Array<{ id: string; question: string }>;
}

export interface MarketSuggestion {
  id: string;
  slug: string;
  question: string;
  conditionId?: string;
  active?: boolean;
  bestBid?: number;
  bestAsk?: number;
}

export interface TagSuggestion {
  id: string;
  label: string;
  slug: string;
  event_count?: number;
}

export interface ProfileSuggestion {
  id: string;
  name: string;
  pseudonym?: string;
  profileImage?: string;
  walletActivated?: boolean;
  walletAddress?: string; // Wallet address for navigation
}

export type SearchResult = 
  | { type: "event"; data: EventSuggestion }
  | { type: "market"; data: MarketSuggestion }
  | { type: "profile"; data: ProfileSuggestion }
  | { type: "tag"; data: TagSuggestion };

interface SearchBarProps {
  onSelectResult?: (result: SearchResult) => void;
  onSearchChange?: (query: string) => void;
  onSubmit?: (query: string) => void;
  suggestions?: TraderSuggestion[]; // Legacy prop for backward compatibility
  placeholder?: string;
  variant?: "default" | "hero";
  rightSlot?: ReactNode;
  className?: string;
}

export default function SearchBar({ onSelectResult, onSearchChange, onSubmit, suggestions = [], placeholder, variant = "default", rightSlot, className }: SearchBarProps) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [searchResults, setSearchResults] = useState<SearchResult[]>([]);
  const [isSearching, setIsSearching] = useState(false);
  const [isSelectingResult, setIsSelectingResult] = useState(false); // Flag to prevent search when selecting
  
  // Debounce search query
  const debouncedQuery = useDebounce(value, 300);

  // Legacy support: if suggestions prop is provided, use it
  const hasLegacySuggestions = suggestions.length > 0;

  // Perform search when debounced query changes or when value changes (for button click)
  useEffect(() => {
    // Don't search if we're currently selecting a result
    if (isSelectingResult) {
      return;
    }
    
    const queryToSearch = debouncedQuery.trim();
    if (!queryToSearch || queryToSearch.length < 2) {
      setSearchResults([]);
      return;
    }

    if (isWalletQuery(queryToSearch)) {
      const wallet = parseWalletAddress(queryToSearch);
      if (!wallet) {
        setSearchResults([]);
        setIsSearching(false);
        return;
      }
      let cancelled = false;
      setSearchResults([walletSearchResult(wallet)]);
      setOpen(true);
      setIsSearching(true);
      apiClient.getTrader(wallet)
        .then((profile: { name?: string; username?: string; avatar?: string; walletAddress?: string }) => {
          if (cancelled) return;
          const address = parseWalletAddress(profile.walletAddress || "") || wallet;
          const name = profile.name && !profile.name.startsWith("0x") ? profile.name : "Trader";
          setSearchResults([{
            type: "profile",
            data: {
              id: address,
              name,
              pseudonym: profile.username,
              profileImage: profile.avatar,
              walletAddress: address,
              walletActivated: true,
            },
          }]);
        })
        .catch(() => {
          if (!cancelled) setSearchResults([walletSearchResult(wallet)]);
        })
        .finally(() => {
          if (!cancelled) setIsSearching(false);
        });
      return () => {
        cancelled = true;
      };
    }

    setIsSearching(true);
    apiClient.publicSearch(queryToSearch, {
      limit_per_type: 10, // Show more results per type when button is clicked
      search_tags: true,
      search_profiles: true,
      events_status: "active",
      keep_closed_markets: 0
    })
      .then((response) => {
        const results: SearchResult[] = [];
        
        // Check if profiles array exists but is empty
        if (response.profiles === null || response.profiles === undefined) {
          console.warn("Profiles field is null/undefined in response");
        } else if (Array.isArray(response.profiles) && response.profiles.length === 0) {
        }
        
        // Add events
        if (response.events && Array.isArray(response.events)) {
          response.events.forEach((event: any) => {
            // Use event.slug (event-slug) for navigation
            const eventSlug = event.slug || event.eventSlug;
            if (!eventSlug) {
              console.warn("Event missing slug:", event);
              return; // Skip events without slug
            }
            
            results.push({
              type: "event",
              data: {
                id: event.id || eventSlug,
                slug: eventSlug,
                title: event.title,
                description: event.description,
                active: event.active,
                volume: event.volume,
                markets: event.markets
              }
            });
          });
        }
        
        // Add markets from events (extract nested markets)
        if (response.events && Array.isArray(response.events)) {
          response.events.forEach((event: any) => {
            if (event.markets && Array.isArray(event.markets)) {
              event.markets.forEach((market: any) => {
                // Use market.slug if available, otherwise fall back to event.slug
                const marketSlug = market.slug || market.marketSlug || event.slug;
                if (!marketSlug) {
                  console.warn("Market missing slug:", market);
                  return; // Skip markets without slug
                }
                
                results.push({
                  type: "market",
                  data: {
                    id: market.id || market.conditionId,
                    slug: marketSlug,
                    question: market.question,
                    conditionId: market.conditionId,
                    active: market.active,
                    bestBid: market.bestBid,
                    bestAsk: market.bestAsk
                  }
                });
              });
            }
          });
        }
        
        // Add profiles - check multiple possible field names
        const profilesData = response.profiles || response.profilesList || response.users || [];
        if (profilesData && Array.isArray(profilesData)) {
          profilesData.forEach((profile: any, index: number) => {
            
            // Profile ID - prioritize wallet address fields for navigation
            // Check wallet address fields first, then other ID fields
            const walletAddress = profile.walletAddress || 
                                 profile.wallet || 
                                 profile.address ||
                                 profile.proxyWallet;  // Some profiles use proxyWallet
            
            const profileId = walletAddress ||  // Prioritize wallet address
                              profile.id || 
                              profile.userId ||
                              profile.user_id ||
                              profile.slug ||
                              (profile.name ? `name-${profile.name.toLowerCase().replace(/\s+/g, '-')}` : null) ||
                              `profile-${index}`;
            
            const profileName = profile.name || 
                               profile.pseudonym || 
                               profile.username ||
                               profile.displayName ||
                               profile.userName ||
                               "Unknown";
            
            // Only skip if we truly have no way to identify this profile
            if (!profileId || profileId === `profile-${index}` && !profileName) {
              console.warn(`Profile ${index} missing both ID and name. Available fields:`, Object.keys(profile));
              return; // Skip profiles without any identifying information
            }

            results.push({
              type: "profile",
              data: {
                id: profileId,
                name: profileName,
                pseudonym: profile.pseudonym || profile.username,
                profileImage: profile.profileImage || profile.avatar || profile.image,
                walletActivated: profile.walletActivated !== undefined ? profile.walletActivated : true,
                walletAddress: walletAddress || undefined
              }
            });
          });
        } else {
        }
        
        // Add tags
        if (response.tags && Array.isArray(response.tags)) {
          response.tags.forEach((tag: any) => {
            results.push({
              type: "tag",
              data: {
                id: tag.id,
                label: tag.label,
                slug: tag.slug,
                event_count: tag.event_count
              }
            });
          });
        }
        
        setSearchResults(results);
        if (results.length > 0) {
          setOpen(true);
        }
      })
      .catch((error) => {
        console.error("Search error:", error);
        setSearchResults([]);
      })
      .finally(() => {
        setIsSearching(false);
      });
  }, [debouncedQuery]);

  // Close popover when search results become empty
  useEffect(() => {
    if (searchResults.length === 0 && !isSearching && open && !hasLegacySuggestions) {
      setOpen(false);
    }
  }, [searchResults, isSearching, open, hasLegacySuggestions]);

  // Legacy handler for trader suggestions
  const handleSelectTrader = (trader: TraderSuggestion) => {
    setValue(trader.name);
    setOpen(false);
    // Convert to SearchResult format for consistency
    onSelectResult?.({
      type: "profile",
      data: {
        id: trader.id,
        name: trader.name,
        pseudonym: trader.username,
        profileImage: trader.avatar
      }
    });
  };

  const handleSelectResult = (result: SearchResult) => {
    // Validate result has required data
    if (result.type === "profile") {
      if (!result.data.id || result.data.id === "undefined") {
        console.error("Profile result missing ID:", result.data);
        return;
      }
    }
    
    // Set flag to prevent search from triggering
    setIsSelectingResult(true);
    
    // Close popover immediately
    setOpen(false);
    
    // Update value (this won't trigger search because of the flag)
    setValue(
      result.type === "event" ? result.data.title :
      result.type === "market" ? result.data.question :
      result.type === "profile" ? result.data.name :
      result.type === "tag" ? result.data.label : ""
    );
    
    // Call the handler immediately to navigate
    onSelectResult?.(result);
    
    // Reset flag after a short delay to allow navigation
    setTimeout(() => {
      setIsSelectingResult(false);
    }, 100);
  };

  const submitQuery = (raw: string) => {
    setOpen(false);
    const wallet = parseWalletAddress(raw);
    if (wallet) {
      handleSelectResult(walletSearchResult(wallet));
      return;
    }
    onSubmit?.(raw.trim());
  };

  const handleInputChange = (newValue: string) => {
    setValue(newValue);
    onSearchChange?.(newValue);
    if (newValue.length >= 2) {
      setOpen(true);
    } else {
      setSearchResults([]);
    }
  };


  const hasResults = hasLegacySuggestions ? suggestions.length > 0 : searchResults.length > 0;
  const shouldShowPopover = open && value.length > 0 && (hasResults || isSearching);

  // Group results by type
  const events = searchResults.filter(r => r.type === "event");
  const markets = searchResults.filter(r => r.type === "market");
  const profiles = searchResults.filter(r => r.type === "profile");
  const tags = searchResults.filter(r => r.type === "tag");

  const getResultIcon = (type: SearchResult["type"]) => {
    switch (type) {
      case "event":
        return <Calendar className="h-4 w-4 text-blue-500" />;
      case "market":
        return <TrendingUp className="h-4 w-4 text-emerald-500" />;
      case "profile":
        return <User className="h-4 w-4 text-purple-500" />;
      case "tag":
        return <Tag className="h-4 w-4 text-orange-500" />;
    }
  };

  const renderResultItem = (result: SearchResult) => {
    switch (result.type) {
      case "event":
        return (
          <CommandItem
            key={`event-${result.data.id}`}
            value={`event-${result.data.id}`}
            onSelect={() => handleSelectResult(result)}
            className="flex items-start gap-3 py-3 cursor-pointer"
            onMouseDown={(e) => {
              // Prevent input from losing focus when clicking
              e.preventDefault();
            }}
          >
            {getResultIcon("event")}
            <div className="flex-1 min-w-0">
              <div className="font-medium text-sm">{result.data.title}</div>
              {result.data.description && (
                <div className="text-xs text-muted-foreground line-clamp-1">
                  {result.data.description}
                </div>
              )}
              {result.data.markets && result.data.markets.length > 0 && (
                <div className="text-xs text-muted-foreground mt-1">
                  {result.data.markets.length} market{result.data.markets.length !== 1 ? "s" : ""}
                </div>
              )}
            </div>
            {result.data.volume && (
              <Badge variant="outline" className="text-xs">
                ${(result.data.volume / 1000).toFixed(0)}k
              </Badge>
            )}
          </CommandItem>
        );
      case "market":
        return (
          <CommandItem
            key={`market-${result.data.id}`}
            value={`market-${result.data.id}`}
            onSelect={() => handleSelectResult(result)}
            className="flex items-start gap-3 py-3 cursor-pointer"
            onMouseDown={(e) => {
              e.preventDefault();
            }}
          >
            {getResultIcon("market")}
            <div className="flex-1 min-w-0">
              <div className="font-medium text-sm">{result.data.question}</div>
              {result.data.bestBid !== undefined && result.data.bestAsk !== undefined && (
                <div className="text-xs text-muted-foreground mt-1">
                  Bid: {result.data.bestBid.toFixed(2)} | Ask: {result.data.bestAsk.toFixed(2)}
                </div>
              )}
            </div>
          </CommandItem>
        );
      case "profile":
        // Ensure we have valid data before rendering
        if (!result.data.id || !result.data.name) {
          console.warn("Profile missing required data:", result.data);
          return null;
        }
        
        return (
          <CommandItem
            key={`profile-${result.data.id}`}
            value={`profile-${result.data.id}`}
            onSelect={() => {
              handleSelectResult(result);
            }}
            className="flex items-center gap-3 py-3 cursor-pointer"
            onMouseDown={(e) => {
              e.preventDefault();
            }}
          >
            <Avatar className="h-10 w-10">
              <AvatarImage src={result.data.profileImage} alt={result.data.name} />
              <AvatarFallback>
                {(result.data.name || "U").substring(0, 2).toUpperCase()}
              </AvatarFallback>
            </Avatar>
            <div className="flex-1 min-w-0">
              <div className="font-medium text-sm">
                {result.data.name && !result.data.name.startsWith("0x") ? result.data.name : "Trader"}
              </div>
              {(result.data.walletAddress || result.data.pseudonym) && (
                <div className="text-xs text-muted-foreground font-mono truncate">
                  {result.data.walletAddress
                    ? shortenWallet(result.data.walletAddress)
                    : `@${result.data.pseudonym}`}
                </div>
              )}
            </div>
            {result.data.walletActivated && (
              <Badge variant="outline" className="text-xs">Verified</Badge>
            )}
          </CommandItem>
        );
      case "tag":
        return (
          <CommandItem
            key={`tag-${result.data.id}`}
            value={`tag-${result.data.id}`}
            onSelect={() => handleSelectResult(result)}
            className="flex items-center gap-3 py-3 cursor-pointer"
            onMouseDown={(e) => {
              e.preventDefault();
            }}
          >
            {getResultIcon("tag")}
            <div className="flex-1 min-w-0">
              <div className="font-medium text-sm">{result.data.label}</div>
              {result.data.event_count !== undefined && (
                <div className="text-xs text-muted-foreground">
                  {result.data.event_count} event{result.data.event_count !== 1 ? "s" : ""}
                </div>
              )}
            </div>
          </CommandItem>
        );
    }
  };

  return (
    <div className={cn("w-full max-w-2xl", className)}>
      <Popover open={shouldShowPopover} onOpenChange={setOpen} modal={false}>
        <PopoverTrigger asChild>
          {variant === "hero" ? (
            <div className="relative flex items-center bg-card border border-border rounded-xl overflow-hidden transition-colors focus-within:border-primary/50">
              <div className="pl-4 pr-2 text-muted-foreground flex-shrink-0">
                <Search className="h-4 w-4" />
              </div>
              <Input
                data-testid="input-search"
                type="search"
                placeholder={placeholder ?? "Search markets and traders"}
                className="flex-1 h-10 border-none bg-transparent shadow-none px-1 text-sm focus-visible:ring-0 focus-visible:ring-offset-0"
                value={value}
                onChange={(e) => handleInputChange(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    submitQuery(value);
                  }
                }}
                onFocus={() => {
                  if (value.length >= 2 && searchResults.length > 0) {
                    setOpen(true);
                  }
                }}
                autoComplete="off"
              />
              {value && (
                <button
                  type="button"
                  data-testid="button-clear-search"
                  aria-label="Clear search"
                  onClick={() => {
                    setValue("");
                    setOpen(false);
                    setSearchResults([]);
                  }}
                  className="px-1 text-muted-foreground hover:text-foreground flex-shrink-0"
                >
                  {isSearching ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <X className="h-4 w-4" />
                  )}
                </button>
              )}
              {rightSlot && <div className="pr-1.5 flex-shrink-0">{rightSlot}</div>}
            </div>
          ) : (
            <div className="relative">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground pointer-events-none" />
              <Input
                data-testid="input-search"
                type="search"
                placeholder={placeholder ?? "Search markets and traders"}
                className="pl-10 pr-10 h-10 text-sm rounded-md"
                value={value}
                onChange={(e) => handleInputChange(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    submitQuery(value);
                  }
                }}
                onFocus={() => {
                  if (value.length >= 2 && searchResults.length > 0) {
                    setOpen(true);
                  }
                }}
                autoComplete="off"
              />
              {value && (
                <button
                  type="button"
                  data-testid="button-clear-search"
                  aria-label="Clear search"
                  onClick={() => {
                    setValue("");
                    setOpen(false);
                    setSearchResults([]);
                  }}
                  className="absolute right-3 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                >
                  {isSearching ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <X className="h-4 w-4" />
                  )}
                </button>
              )}
            </div>
          )}
        </PopoverTrigger>
        <PopoverContent 
          className="w-[var(--radix-popover-trigger-width)] p-0 max-h-[400px]" 
          align="start"
          onOpenAutoFocus={(e) => e.preventDefault()}
          onEscapeKeyDown={() => setOpen(false)}
          onInteractOutside={(e) => {
            // Don't close when clicking on input or inside popover
            const target = e.target as HTMLElement;
            if (target?.closest('input') || target?.closest('[role="dialog"]')) {
              e.preventDefault();
            }
          }}
          sideOffset={4}
        >
          <Command shouldFilter={false} className="rounded-lg">
            <CommandList className="max-h-[400px]">
              {isSearching && searchResults.length === 0 ? (
                <CommandEmpty>
                  <div className="flex items-center justify-center py-4">
                    <Loader2 className="h-4 w-4 animate-spin mr-2" />
                    <span>Searching...</span>
                  </div>
                </CommandEmpty>
              ) : hasLegacySuggestions ? (
                <>
                  <CommandEmpty>No traders found.</CommandEmpty>
                  <CommandGroup heading="Traders">
                    {suggestions.map((trader) => (
                      <CommandItem
                        key={trader.id}
                        onSelect={() => handleSelectTrader(trader)}
                        className="flex items-center gap-3 py-3 cursor-pointer"
                        data-testid={`item-trader-${trader.id}`}
                      >
                        <Avatar className="h-10 w-10">
                          <AvatarImage src={trader.avatar} alt={trader.name} />
                          <AvatarFallback>{trader.name.substring(0, 2).toUpperCase()}</AvatarFallback>
                        </Avatar>
                        <div className="flex-1 min-w-0">
                          <div className="font-medium text-sm">{trader.name}</div>
                          <div className="text-xs text-muted-foreground">@{trader.username}</div>
                        </div>
                        <div className="text-right">
                          <div className="text-sm font-mono font-medium">
                            ${trader.positionsValue.toLocaleString()}
                          </div>
                          <div className="text-xs text-muted-foreground">
                            {trader.totalPredictions} predictions
                          </div>
                        </div>
                      </CommandItem>
                    ))}
                  </CommandGroup>
                </>
              ) : searchResults.length === 0 ? (
                <CommandEmpty>
                  {value.length < 2 ? "Type at least 2 characters to search" : "No results found"}
                </CommandEmpty>
              ) : (
                <>
                  {events.length > 0 && (
                    <CommandGroup heading="Events">
                      {events.map(renderResultItem)}
                    </CommandGroup>
                  )}
                  {markets.length > 0 && (
                    <CommandGroup heading="Markets">
                      {markets.map(renderResultItem)}
                    </CommandGroup>
                  )}
                  {profiles.length > 0 && (
                    <CommandGroup heading="Traders">
                      {profiles.map(renderResultItem)}
                    </CommandGroup>
                  )}
                  {tags.length > 0 && (
                    <CommandGroup heading="Tags">
                      {tags.map(renderResultItem)}
                    </CommandGroup>
                  )}
                </>
              )}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </div>
  );
}
