import { useState, useEffect, useRef } from "react";
import { useLocation, useSearch } from "wouter";
import { useQuery } from "@tanstack/react-query";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Home, Users, CalendarDays, Search, Loader2, Moon, Sun, Menu, LineChart, Activity, Bot, BookOpen, UserRound, ChevronLeft, Settings, LogOut, LogIn, UserPlus, Star, Bell, type LucideIcon } from "lucide-react";
import PullToRefresh from "@/components/PullToRefresh";
import { avatarInitials } from "@/lib/avatar";
import { Switch } from "@/components/ui/switch";
import { haptic, useIsPhone } from "@/lib/native";
import SearchBar, { type SearchResult } from "@/components/SearchBar";
import { useTheme } from "@/context/ThemeContext";
import apiClient from "@/lib/apiClient";
import { AUTH_CHANGED_EVENT, logout } from "@/lib/authSession";
import { isWalletQuery, parseWalletAddress } from "@/lib/wallet";
import SignInDialog from "@/components/SignInDialog";
import SignUpDialog from "@/components/SignUpDialog";
import UserProfile from "@/components/UserProfile";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet";

const NAV_ITEMS = [
  { route: "home", icon: Home, label: "Home" },
  { route: "markets", icon: Activity, label: "updown markets" },
  { route: "events", icon: CalendarDays, label: "Fed" },
  { route: "traders", icon: Users, label: "Traders" },
  { route: "replay", icon: LineChart, label: "Lab" },
  { route: "bots", icon: Bot, label: "bots" },
  { route: "findings", icon: BookOpen, label: "Reports" },
];

const preloadTab: Record<string, () => Promise<unknown>> = {
  home: () => import("@/pages/Home"),
  markets: () => import("@/pages/Markets"),
  events: () => import("@/pages/Events"),
  traders: () => import("@/pages/Traders"),
  replay: () => import("@/pages/Replay"),
  bots: () => import("@/pages/Bots"),
  findings: () => import("@/pages/Findings"),
};

function preload(route: string) {
  void preloadTab[route]?.().catch(() => {});
}

// Phones get an X-style bottom tab bar. Crypto and Fed live inside the Home tab; Fed also stays in the account drawer.
const PHONE_TABS = [
  { tab: "home", path: "/", icon: Home, label: "Home" },
  { tab: "search", path: "/search", icon: Search, label: "Search" },
  { tab: "traders", path: "/traders", icon: Users, label: "Traders" },
  { tab: "replay", path: "/replay", icon: LineChart, label: "Past markets" },
  { tab: "bots", path: "/bots", icon: Bot, label: "Trading bots" },
  { tab: "findings", path: "/findings", icon: BookOpen, label: "Reports" },
];
const MORE_ROUTES = NAV_ITEMS.filter(({ route }) => route === "events");
// Each tab keeps its last page and scroll position, like a native tab bar.
const lastPathByTab: Record<string, string> = {};
const scrollByPath: Record<string, number> = {};

function phoneTabFor(location: string) {
  if (location === "/" || location.startsWith("/feed/") || location.startsWith("/markets") || location.startsWith("/market/") || location.startsWith("/events") || location.startsWith("/event/")) return "home";
  if (location.startsWith("/search")) return "search";
  if (location.startsWith("/traders") || location.startsWith("/trader/")) return "traders";
  if (location.startsWith("/replay") || location.startsWith("/backtesting")) return "replay";
  if (location.startsWith("/bots")) return "bots";
  if (location.startsWith("/findings")) return "findings";
  return "";
}

// Pages below a tab root get a back button in the phone top bar. The value is the parent page,
// used when there is no history (the app opened on a deep link).
function backTarget(location: string, search: string): string | null {
  if (location.startsWith("/trader/")) return "/traders";
  if (location.startsWith("/market/") || location.startsWith("/event/") || location.startsWith("/feed/")) return "/";
  if (location.startsWith("/findings/")) return "/findings";
  if (location.startsWith("/search") && new URLSearchParams(search).get("q")) return "/search";
  if (location.startsWith("/settings") || location.startsWith("/me") || location.startsWith("/pricing") || location.startsWith("/terms") || location.startsWith("/privacy")) return "/";
  return null;
}

function phoneTitle(location: string) {
  if (location.startsWith("/trader/")) return "Trader";
  if (location.startsWith("/feed/post/")) return "Post";
  if (location.startsWith("/market/")) return "Market";
  if (location.startsWith("/event/")) return "Event";
  if (location.startsWith("/markets")) return "Markets";
  if (location.startsWith("/events")) return "Fed news";
  if (location.startsWith("/traders")) return "Traders";
  if (location.startsWith("/replay") || location.startsWith("/backtesting")) return "Past markets";
  if (location.startsWith("/bots")) return "Trading bots";
  if (location.startsWith("/findings")) return "Reports";
  if (location.startsWith("/pricing")) return "Pricing";
  if (location.startsWith("/terms")) return "Terms";
  if (location.startsWith("/privacy")) return "Privacy";
  if (location.startsWith("/settings")) return "Settings";
  if (location.startsWith("/me")) return "Account";
  if (location.startsWith("/search")) return "Search";
  return "";
}

const FEED_TABS = new Set(["home", "traders", "bots"]);

function readStoredSession() {
  const token = localStorage.getItem("access_token");
  const wallet = localStorage.getItem("wallet_address");
  if (!token || !wallet) {
    return { isAuthenticated: false, walletAddress: null as string | null };
  }
  return { isAuthenticated: true, walletAddress: wallet };
}

// Pages provide the phone navbar; App keeps one desktop navbar mounted across routes.
// tabBarOnly: render only the phone tab bar (for pages with their own header, such as phone search).
// title: phone top-bar title for a page with its own name (for example a market question).
export default function Navbar({ tabBarOnly = false, title, desktopOnly = false }: { tabBarOnly?: boolean; title?: string; desktopOnly?: boolean } = {}) {
  const isPhone = useIsPhone();
  if (desktopOnly === isPhone) return null;
  return <NavbarContent tabBarOnly={tabBarOnly} title={title} />;
}

function NavbarContent({ tabBarOnly, title }: { tabBarOnly: boolean; title?: string }) {
  const [location, navigate] = useLocation();
  useEffect(() => {
    if (!window.matchMedia("(min-width: 768px)").matches) return;
    const id = setTimeout(() => Object.keys(preloadTab).forEach(preload), 500);
    return () => clearTimeout(id);
  }, []);
  const search = useSearch();
  const parentPage = backTarget(location, search);
  const goBack = () => {
    if (window.history.length > 1) window.history.back();
    else if (parentPage) navigate(parentPage);
  };
  const [searchQuery, setSearchQuery] = useState("");
  const [isSearching, setIsSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const { theme, toggleTheme } = useTheme();
  const [signInOpen, setSignInOpen] = useState(false);
  const [signUpOpen, setSignUpOpen] = useState(false);
  // Browser Back leaves the account form. The listener is only attached while a form is open.
  useEffect(() => {
    if (!signInOpen && !signUpOpen) return;
    const close = () => {
      setSignInOpen(false);
      setSignUpOpen(false);
    };
    window.addEventListener("popstate", close);
    return () => window.removeEventListener("popstate", close);
  }, [signInOpen, signUpOpen]);
  const [isAuthenticated, setIsAuthenticated] = useState(
    () => readStoredSession().isAuthenticated,
  );
  const [walletAddress, setWalletAddress] = useState<string | null>(
    () => readStoredSession().walletAddress,
  );
  const [isMobileMenuOpen, setIsMobileMenuOpen] = useState(false);
  const [isMoreOpen, setIsMoreOpen] = useState(false);
  const [profileWallet, setProfileWallet] = useState<string | null>(() => localStorage.getItem("profile_wallet"));
  const drawerSwipe = useRef<number | null>(null);

  // Read the session again after each login, logout or expiry (also from another mounted navbar).
  const [sessionVersion, setSessionVersion] = useState(0);
  useEffect(() => {
    const onChanged = () => setSessionVersion((v) => v + 1);
    window.addEventListener(AUTH_CHANGED_EVENT, onChanged);
    return () => window.removeEventListener(AUTH_CHANGED_EVENT, onChanged);
  }, []);

  useEffect(() => {
    let cancelled = false;
    const token = localStorage.getItem("access_token");
    const wallet = localStorage.getItem("wallet_address");
    setProfileWallet(localStorage.getItem("profile_wallet"));
    if (!token || !wallet) {
      setIsAuthenticated(false);
      setWalletAddress(null);
      return;
    }
    setIsAuthenticated(true);
    setWalletAddress(wallet);

    // Keep the stored session visible while this check runs. Each page mounts
    // its own navbar, so waiting here flashes Log In on every navigation.
    // An expired token is refreshed in fetchJson; only a rejected session clears it there.
    // A network or server error (for example while the app restarts) keeps the session.
    apiClient.getCurrentUser(token)
      .then((me: { profile_wallet?: string }) => {
        if (cancelled) return;
        setWalletAddress(localStorage.getItem("wallet_address") || wallet);
        // The Polymarket profile (picture, pseudonym, positions) lives on the proxy wallet.
        if (me?.profile_wallet) {
          localStorage.setItem("profile_wallet", me.profile_wallet);
          setProfileWallet(me.profile_wallet);
        }
      })
      .catch(() => {});

    return () => {
      cancelled = true;
    };
  }, [sessionVersion]);

  useEffect(() => {
    const handleAuthExpired = () => {
      setIsAuthenticated(false);
      setWalletAddress(null);
      setProfileWallet(null);
    };
    window.addEventListener("auth:expired", handleAuthExpired);
    return () => window.removeEventListener("auth:expired", handleAuthExpired);
  }, []);

  const handleAuthSuccess = (data: any) => {
    setIsAuthenticated(true);
    setWalletAddress(data.wallet_address || localStorage.getItem("wallet_address"));
  };

  const handleLogout = () => logout();

  const getActiveRoute = () => {
    if (location === "/") return "home";
    if (location.startsWith("/markets") || location.startsWith("/market/")) return "markets";
    if (location.startsWith("/events") || location.startsWith("/event/")) return "events";
    if (location.startsWith("/bots")) return "bots";
    if (location.startsWith("/findings")) return "findings";
    if (location.startsWith("/traders") || location.startsWith("/trader/"))
      return "traders";
    if (location.startsWith("/replay") || location.startsWith("/backtesting")) return "replay";
    return "";
  };

  const activeRoute = getActiveRoute();

  const handleNavClick = (route: string) => {
    setIsMobileMenuOpen(false);
    setIsMoreOpen(false);
    window.scrollTo(0, 0);
    switch (route) {
      case "home": navigate("/"); break;
      case "markets": navigate("/markets"); break;
      case "events": navigate("/events"); break;
      case "bots": navigate("/bots"); break;
      case "findings": navigate("/findings"); break;
      case "traders": navigate("/traders"); break;
      case "replay":
        if (!location.startsWith("/replay")) navigate("/replay");
        break;
    }
  };

  // Phone tab bar: switch tabs keeping each tab's page and scroll; tap the active tab to go to its root, then to the top.
  const handlePhoneTab = (path: string, tab: string) => {
    const current = phoneTabFor(location);
    haptic();
    scrollByPath[location] = window.scrollY;
    if (tab === current) {
      if (location !== path) navigate(path);
      else window.scrollTo({ top: 0, behavior: "smooth" });
      return;
    }
    if (current) lastPathByTab[current] = location;
    const target = lastPathByTab[tab] ?? path;
    navigate(target);
    const y = scrollByPath[target] ?? 0;
    requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, y)));
  };

  const handleSearchResult = (result: SearchResult) => {
    setSearchError(null);
    setIsMobileMenuOpen(false);

    switch (result.type) {
      case "event":
        if (!result.data.slug) {
          setSearchError("Invalid event. Missing slug.");
          return;
        }
        navigate(`/event/${result.data.slug}`);
        break;
      case "market":
        const marketSlug = result.data.slug;
        if (!marketSlug) {
          setSearchError("Invalid market. Missing slug.");
          return;
        }
        navigate(`/market/${marketSlug}`);
        break;
      case "profile":
        const traderId = result.data.walletAddress || result.data.id;
        if (!traderId || traderId === "undefined" || traderId.startsWith("profile-") || traderId.startsWith("name-")) {
          setSearchError("Invalid trader ID. Please try selecting a different result.");
          return;
        }
        const isWalletAddress = traderId.startsWith("0x") && traderId.length === 42;
        if (!isWalletAddress) {
          setSearchError("Invalid trader ID format. Expected wallet address.");
          return;
        }
        // Go straight to the trader page; it shows its own loading state.
        navigate(`/trader/${traderId}`);
        break;
      case "tag":
        if (!result.data.slug) {
          setSearchError("Invalid tag. Missing slug.");
          return;
        }
        navigate(`/events?tag=${result.data.slug}`);
        break;
    }
  };

  const handleSearch = async () => {
    const query = searchQuery.trim();
    if (!query) {
      setSearchError("Please enter a search query");
      return;
    }
    setIsSearching(true);
    setSearchError(null);
    setIsMobileMenuOpen(false);

    if (isWalletQuery(query)) {
      const wallet = parseWalletAddress(query);
      if (!wallet) {
        setSearchError("Enter a full 0x wallet address.");
        setIsSearching(false);
        return;
      }
      navigate(`/trader/${wallet}`);
      setIsSearching(false);
      return;
    }
    try {
      await new Promise(resolve => setTimeout(resolve, 300));
      navigate(`/search?q=${encodeURIComponent(query)}`);
    } finally {
      setIsSearching(false);
    }
  };

  const navLinkClass = (route: string) =>
    `relative h-14 flex items-center px-2.5 text-xs font-medium tracking-wider uppercase transition-colors gap-2 ${
      activeRoute === route
        ? "text-foreground after:absolute after:bottom-0 after:left-0 after:right-0 after:h-px after:bg-foreground"
        : "text-muted-foreground hover:text-foreground"
    }`;

  return (
    <>
    <div hidden={tabBarOnly} className="border-b border-border bg-background/95 backdrop-blur supports-[backdrop-filter]:bg-background/60 sticky top-0 z-50 pt-[env(safe-area-inset-top)]">
      <div className="max-w-7xl mx-auto px-3 sm:px-6">
        {/* Phone top bar (X style): back or account on the left, page name or logo in the centre, search on the right. */}
        <div className="md:hidden grid grid-cols-[2.5rem_1fr_2.5rem] items-center h-12">
          {parentPage ? (
            <button
              onClick={goBack}
              aria-label="Back"
              className="h-9 w-9 -ml-2 flex items-center justify-center text-foreground"
              data-testid="button-phone-back"
            >
              <ChevronLeft className="h-6 w-6" />
            </button>
          ) : (
            <button
              onClick={() => setIsMoreOpen(true)}
              aria-label="Account and more pages"
              className="h-8 w-8 flex items-center justify-center rounded-full bg-muted text-muted-foreground"
              data-testid="button-phone-account"
            >
              <UserRound className="h-[18px] w-[18px]" />
            </button>
          )}
          {title ? (
            <span className="justify-self-center text-center text-[15px] font-bold leading-tight line-clamp-2" data-testid="text-phone-title">
              {title}
            </span>
          ) : phoneTitle(location) ? (
            <span className="justify-self-center text-[17px] font-bold truncate" data-testid="text-phone-title">
              {phoneTitle(location)}
            </span>
          ) : (
            <button onClick={() => handlePhoneTab("/", "home")} aria-label="Home" className="justify-self-center">
              <img src="/polymatrix-logo.png" alt="PolyMatrix" className="h-8 w-8" />
            </button>
          )}
          {phoneTabFor(location) !== "search" ? (
            <button
              onClick={() => handlePhoneTab("/search", "search")}
              aria-label="Search"
              className="h-9 w-9 flex items-center justify-center justify-self-end text-foreground"
              data-testid="button-phone-search"
            >
              <Search className="h-5 w-5" />
            </button>
          ) : <span />}
        </div>

        <div className="hidden md:flex items-center gap-4 h-14">

          {/* Logo */}
          <button
            onClick={() => navigate("/")}
            onPointerEnter={() => preload("home")}
            onFocus={() => preload("home")}
            className="hover:opacity-70 transition-opacity cursor-pointer flex-shrink-0"
            title="Go to home"
          >
            <img src="/polymatrix-logo.png" alt="" className="h-8 w-8" />
          </button>

          {/* Desktop nav */}
          <nav className="hidden md:flex items-center h-14 gap-0.5">
            {NAV_ITEMS.filter(({ route }) => route !== "home").map(({ route, icon: Icon, label }) => (
              <button key={route} onClick={() => handleNavClick(route)} onPointerEnter={() => preload(route)} onFocus={() => preload(route)} onPointerDown={() => preload(route)} className={navLinkClass(route)}>
                <Icon className="h-3 w-3" />
                {label}
              </button>
            ))}
          </nav>

          {/* Search */}
          <div className="flex items-center flex-1 max-w-md ml-1">
            <SearchBar
              variant="hero"
              className="max-w-none"
              onSearchChange={setSearchQuery}
              onSelectResult={handleSearchResult}
              onSubmit={() => { void handleSearch(); }}
              rightSlot={
                <button
                  type="button"
                  onClick={handleSearch}
                  disabled={isSearching || !searchQuery.trim()}
                  data-testid="button-navbar-search"
                  aria-label="Search"
                  className="bg-foreground text-background hover:bg-foreground/90 transition-colors h-7 px-3 rounded-lg text-xs font-medium flex items-center gap-1.5 disabled:opacity-40"
                >
                  {isSearching ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Search className="h-3.5 w-3.5" />
                  )}
                </button>
              }
            />
          </div>

          {/* Right actions */}
          <div className="flex items-center gap-2 ml-auto">
            <nav aria-label="Pricing, terms, and privacy" className="hidden xl:flex items-center gap-3 mr-1">
              <button type="button" onClick={() => navigate("/pricing")} className="text-xs text-muted-foreground hover:text-foreground">Pricing</button>
              <button type="button" onClick={() => navigate("/terms")} className="text-xs text-muted-foreground hover:text-foreground">Terms</button>
              <button type="button" onClick={() => navigate("/privacy")} className="text-xs text-muted-foreground hover:text-foreground">Privacy</button>
            </nav>
            <div className="hidden lg:flex items-center gap-2">
              <button
                onClick={toggleTheme}
                title={`Switch to ${theme === "light" ? "dark" : "light"} mode`}
                className="h-9 w-9 flex items-center justify-center rounded-lg text-muted-foreground hover:text-foreground hover:bg-muted/50 transition-colors"
              >
                {theme === "light" ? <Moon className="h-4 w-4" /> : <Sun className="h-4 w-4" />}
              </button>

              {isAuthenticated && walletAddress ? (
                <UserProfile walletAddress={profileWallet || walletAddress} onLogout={handleLogout} />
              ) : (
                <>
                  <button
                    onClick={() => setSignInOpen(true)}
                    className="h-9 px-4 text-xs font-medium text-muted-foreground hover:text-foreground transition-colors tracking-wide uppercase"
                  >
                    Log In
                  </button>
                  <button
                    onClick={() => setSignUpOpen(true)}
                    className="h-9 px-4 bg-foreground text-background text-xs font-medium rounded-lg hover:bg-foreground/90 transition-colors tracking-wide uppercase"
                  >
                    Sign Up
                  </button>
                </>
              )}
            </div>

            {/* Tablet menu (phones use the bottom tab bar) */}
            <div className="hidden md:block lg:hidden">
              <Sheet open={isMobileMenuOpen} onOpenChange={setIsMobileMenuOpen}>
                <SheetTrigger asChild>
                  <button className="h-9 w-9 flex items-center justify-center rounded-lg text-muted-foreground hover:text-foreground hover:bg-muted/50 transition-colors">
                    <Menu className="h-4 w-4" />
                  </button>
                </SheetTrigger>
                <SheetContent side="right" className="w-[280px] sm:w-[320px] bg-background border-border pt-[calc(1.5rem+env(safe-area-inset-top))]">
                  <SheetHeader className="text-left mb-6">
                    <SheetTitle className="text-xs font-medium uppercase tracking-widest text-muted-foreground">Menu</SheetTitle>
                  </SheetHeader>
                  <div className="flex flex-col gap-6">
                    <nav className="flex flex-col gap-1">
                      {NAV_ITEMS.map(({ route, icon: Icon, label }) => (
                        <button
                          key={route}
                          onClick={() => handleNavClick(route)}
                          onPointerEnter={() => preload(route)}
                          onFocus={() => preload(route)}
                          className={`flex items-center gap-3 px-3 h-10 rounded-lg text-sm font-medium transition-colors text-left ${
                            activeRoute === route
                              ? "bg-muted text-foreground"
                              : "text-muted-foreground hover:text-foreground hover:bg-muted/50"
                          }`}
                        >
                          <Icon className="h-4 w-4" />
                          {label}
                        </button>
                      ))}
                    </nav>

                    <div className="h-px bg-border" />

                    <div className="flex flex-col gap-2">
                      <button
                        onClick={toggleTheme}
                        className="flex items-center gap-3 px-3 h-10 rounded-lg text-sm font-medium text-muted-foreground hover:text-foreground hover:bg-muted/50 transition-colors text-left"
                      >
                        {theme === "light" ? <Moon className="h-4 w-4" /> : <Sun className="h-4 w-4" />}
                        {theme === "light" ? "Dark mode" : "Light mode"}
                      </button>

                      {isAuthenticated && walletAddress ? (
                        <div className="flex flex-col gap-2 pt-1">
                          <p className="text-[11px] text-muted-foreground uppercase tracking-wider px-3">Signed in as</p>
                          <UserProfile walletAddress={profileWallet || walletAddress} onLogout={handleLogout} />
                        </div>
                      ) : (
                        <div className="grid grid-cols-2 gap-2 mt-1">
                          <button
                            onClick={() => { setIsMobileMenuOpen(false); setSignInOpen(true); }}
                            className="h-10 rounded-lg border border-border text-sm font-medium text-muted-foreground hover:text-foreground transition-colors"
                          >
                            Log In
                          </button>
                          <button
                            onClick={() => { setIsMobileMenuOpen(false); setSignUpOpen(true); }}
                            className="h-10 rounded-lg bg-foreground text-background text-sm font-medium hover:bg-foreground/90 transition-colors"
                          >
                            Sign Up
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                </SheetContent>
              </Sheet>
            </div>
          </div>
        </div>
      </div>

      <SignInDialog open={signInOpen} onOpenChange={setSignInOpen} onSuccess={handleAuthSuccess} onSignUp={() => { setSignInOpen(false); setSignUpOpen(true); }} />
      <SignUpDialog open={signUpOpen} onOpenChange={setSignUpOpen} onSuccess={handleAuthSuccess} onLogIn={() => { setSignUpOpen(false); setSignInOpen(true); }} />

      {searchError && (
        <div className="max-w-7xl mx-auto px-3 sm:px-6 pb-2">
          <p className="text-xs text-destructive">{searchError}</p>
        </div>
      )}
    </div>

    {/* Phone tab bar: icons only, like the X app. It is outside the top bar: the top bar's backdrop blur would trap a fixed child. */}
    <nav
      className="md:hidden fixed bottom-0 inset-x-0 z-50 border-t border-border bg-background/85 backdrop-blur-md pb-[env(safe-area-inset-bottom)]"
      data-testid="nav-tab-bar"
    >
      <div className="grid grid-cols-6 h-[52px]">
        {PHONE_TABS.map(({ tab, path, icon: Icon, label }) => {
          const active = phoneTabFor(location) === tab;
          return (
            <button
              key={tab}
              onClick={() => handlePhoneTab(path, tab)}
              aria-label={label}
              aria-current={active ? "page" : undefined}
              className="flex items-center justify-center text-foreground"
              data-testid={`tab-${tab}`}
            >
              <Icon className="h-[26px] w-[26px]" strokeWidth={active ? 2.6 : 1.5} />
            </button>
          );
        })}
      </div>
    </nav>
    {FEED_TABS.has(phoneTabFor(location)) && <PullToRefresh />}

    {/* Phone account drawer, like the X side menu: who you are at the top, plain 48px rows, notifications and log out pinned at the bottom. */}
    <Sheet open={isMoreOpen} onOpenChange={setIsMoreOpen}>
      <SheetContent
        side="left"
        className="md:hidden w-[80%] max-w-[320px] bg-background border-0 p-0 pt-[calc(1rem+env(safe-area-inset-top))] pb-[calc(0.75rem+env(safe-area-inset-bottom))] flex flex-col [&>button.absolute]:hidden"
        onTouchStart={(e) => { drawerSwipe.current = e.touches[0].clientX; }}
        onTouchEnd={(e) => {
          const start = drawerSwipe.current;
          drawerSwipe.current = null;
          if (start != null && start - e.changedTouches[0].clientX > 60) setIsMoreOpen(false);
        }}
      >
        <SheetHeader className="sr-only">
          <SheetTitle>Menu</SheetTitle>
        </SheetHeader>
        <PhoneDrawerIdentity
          walletAddress={isAuthenticated ? profileWallet || walletAddress : null}
          onOpenProfile={() => { setIsMoreOpen(false); if (walletAddress) navigate(`/trader/${profileWallet || walletAddress}`); }}
        />
        <div className="h-px bg-border my-2" />
        <nav className="flex flex-col">
          {isAuthenticated && walletAddress && (
            <DrawerRow icon={UserRound} label="Profile" onClick={() => { setIsMoreOpen(false); navigate(`/trader/${profileWallet || walletAddress}`); }} />
          )}
          <DrawerRow icon={Star} label="Favorites" onClick={() => { setIsMoreOpen(false); navigate("/traders?view=favorites"); }} />
          {MORE_ROUTES.map(({ route, icon, label }) => (
            <DrawerRow key={route} icon={icon} label={label} active={activeRoute === route} onClick={() => handleNavClick(route)} />
          ))}
          {isAuthenticated && (
            <DrawerRow icon={Settings} label="Settings" onClick={() => { setIsMoreOpen(false); navigate("/settings"); }} />
          )}
          <DrawerRow icon={BookOpen} label="Pricing" onClick={() => { setIsMoreOpen(false); navigate("/pricing"); }} />
          <DrawerRow icon={BookOpen} label="Terms" onClick={() => { setIsMoreOpen(false); navigate("/terms"); }} />
          <DrawerRow icon={BookOpen} label="Privacy" onClick={() => { setIsMoreOpen(false); navigate("/privacy"); }} />
        </nav>
        <div className="h-px bg-border my-2" />
        <div className="flex items-center gap-4 h-12 px-5">
          {theme === "light" ? <Sun className="h-5 w-5" strokeWidth={1.9} /> : <Moon className="h-5 w-5" strokeWidth={1.9} />}
          <span className="flex-1 text-[17px] font-semibold">Dark mode</span>
          <Switch checked={theme !== "light"} onCheckedChange={toggleTheme} aria-label="Dark mode" />
        </div>
        <div className="mt-auto">
          <div className="h-px bg-border mb-1" />
          {isAuthenticated ? (
            <>
              <DrawerRow icon={Bell} label="Notifications" onClick={() => { setIsMoreOpen(false); navigate("/me"); }} />
              <DrawerRow icon={LogOut} label="Log out" muted onClick={() => { setIsMoreOpen(false); handleLogout(); }} />
            </>
          ) : (
            <>
              <DrawerRow icon={LogIn} label="Log in" onClick={() => { setIsMoreOpen(false); setSignInOpen(true); }} />
              <DrawerRow icon={UserPlus} label="Sign up" muted onClick={() => { setIsMoreOpen(false); setSignUpOpen(true); }} />
            </>
          )}
        </div>
      </SheetContent>
    </Sheet>
    </>
  );
}

function DrawerRow({
  icon: Icon,
  label,
  onClick,
  active = false,
  muted = false,
}: {
  icon: LucideIcon;
  label: string;
  onClick: () => void;
  active?: boolean;
  muted?: boolean;
}) {
  return (
    <button
      onClick={onClick}
      className={`flex items-center gap-4 h-12 px-5 text-[17px] text-left active:bg-muted ${active ? "font-bold" : "font-semibold"} ${
        muted ? "text-muted-foreground" : "text-foreground"
      }`}
    >
      <Icon className="h-5 w-5" strokeWidth={active ? 2.6 : 1.9} />
      {label}
    </button>
  );
}

// Top of the phone drawer: avatar, name and short wallet (signed out: the app name).
function PhoneDrawerIdentity({ walletAddress, onOpenProfile }: { walletAddress: string | null; onOpenProfile: () => void }) {
  const { data } = useQuery<{ avatar?: string; name?: string; username?: string }>({
    queryKey: ["publicProfile", walletAddress],
    queryFn: () => apiClient.getPublicProfile(walletAddress!),
    enabled: !!walletAddress,
    staleTime: 5 * 60 * 1000,
    retry: false,
  });
  if (!walletAddress) {
    return (
      <div className="px-5 pb-1 space-y-3">
        <div className="h-10 w-10 rounded-full bg-muted flex items-center justify-center">
          <UserRound className="h-5 w-5 text-muted-foreground" />
        </div>
        <div>
          <p className="text-[17px] font-bold leading-tight">Guest</p>
          <p className="text-[15px] text-muted-foreground">Not logged in</p>
        </div>
      </div>
    );
  }
  const short = `${walletAddress.slice(0, 6)}…${walletAddress.slice(-4)}`;
  const name = data?.username || data?.name;
  return (
    <button onClick={onOpenProfile} className="px-5 pb-1 text-left space-y-3">
      <Avatar className="h-10 w-10">
        <AvatarImage src={data?.avatar || undefined} alt="" />
        <AvatarFallback className="text-sm">
          {avatarInitials({ pseudonym: data?.username, name: data?.name, wallet: walletAddress })}
        </AvatarFallback>
      </Avatar>
      <span className="block">
        <span className={`block text-[17px] font-bold leading-tight truncate ${name ? "" : "font-mono"}`}>{name || short}</span>
        {name && <span className="block text-[15px] text-muted-foreground font-mono">{short}</span>}
      </span>
    </button>
  );
}
