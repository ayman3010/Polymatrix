import { lazy, Suspense, useDeferredValue, useEffect } from "react";
import { Switch, Route, useLocation, useSearch } from "wouter";
import { queryClient } from "./lib/queryClient";
import { QueryClientProvider } from "@tanstack/react-query";
import { Toaster } from "@/components/ui/toaster";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ThemeProvider } from "@/context/ThemeContext";
import NotFound from "@/pages/not-found";
import { useIsPhone } from "@/lib/native";
import Navbar from "@/components/Navbar";

const Home = lazy(() => import("@/pages/Home"));
const Events = lazy(() => import("@/pages/Events"));
const Traders = lazy(() => import("@/pages/Traders"));
const Trader = lazy(() => import("@/pages/Trader"));
const EventPage = lazy(() => import("@/pages/Event"));
const MarketPage = lazy(() => import("@/pages/Market"));
const SearchResults = lazy(() => import("@/pages/SearchResults"));
const Settings = lazy(() => import("@/pages/Settings"));
const Me = lazy(() => import("@/pages/Me"));
const Replay = lazy(() => import("@/pages/Replay"));
const Markets = lazy(() => import("@/pages/Markets"));
const Bots = lazy(() => import("@/pages/Bots"));
const Findings = lazy(() => import("@/pages/Findings"));
const AppHome = lazy(() => import("@/pages/AppHome"));
const AppSearch = lazy(() => import("@/pages/AppSearch"));
const AppPost = lazy(() => import("@/pages/AppPost"));
const LegalPage = lazy(() => import("@/pages/Legal"));

function BootScreen() {
  return (
    <div className="min-h-screen md:min-h-[calc(100vh-3.5rem)] flex items-center justify-center bg-background text-foreground">
      <p className="text-sm">Loading PolyMatrix…</p>
    </div>
  );
}

// Phones get the app Home (feed, crypto and Fed tabs) and a full-page search; desktop keeps the web pages.
function HomeRoute() {
  return useIsPhone() ? <AppHome /> : <Home />;
}

function SearchRoute() {
  const search = useSearch();
  const isPhone = useIsPhone();
  return isPhone && !new URLSearchParams(search).get("q") ? <AppSearch /> : <SearchResults />;
}

function RedirectToReplayStrategy() {
  const search = useSearch();
  const [, navigate] = useLocation();
  useEffect(() => {
    const target = new URLSearchParams(search).get("tab") === "simulate" ? "/replay/simulate" : "/replay/strategy";
    navigate(search ? `${target}?${search}` : target, { replace: true });
  }, [navigate, search]);
  return null;
}

function Router() {
  const [location] = useLocation();
  const deferredLocation = useDeferredValue(location);
  // A detail page (market, event, trader) slides in on phones, like a pushed screen.
  const detail = deferredLocation.match(/^\/(market|event|trader|feed\/post)\/[^/]+/);
  return (
    <div key={detail ? detail[0] : "page"} className={detail ? "page-push" : undefined}>
    <Switch location={deferredLocation}>
      <Route path="/" component={HomeRoute} />
      <Route path="/markets" component={Markets} />
      <Route path="/bots/:tab?" component={Bots} />
      <Route path="/findings" component={Findings} />
      <Route path="/findings/*" component={Findings} />
      <Route path="/events" component={Events} />
      <Route path="/traders" component={Traders} />
      <Route path="/traders/updown" component={Traders} />
      <Route path="/replay/strategy" component={Replay} />
      <Route path="/replay/simulate" component={Replay} />
      <Route path="/replay/compare" component={Replay} />
      <Route path="/replay/models" component={Replay} />
      <Route path="/replay/backtesting" component={RedirectToReplayStrategy} />
      <Route path="/replay" component={Replay} />
      <Route path="/backtesting" component={RedirectToReplayStrategy} />
      <Route path="/market/:slug" component={MarketPage} />
      <Route path="/event/:slug" component={EventPage} />
      <Route path="/trader/:traderId/positions/:positionsTab" component={Trader} />
      <Route path="/trader/:traderId/:tab" component={Trader} />
      <Route path="/trader/:traderId" component={Trader} />
      <Route path="/search" component={SearchRoute} />
      <Route path="/feed/post/:id" component={AppPost} />
      <Route path="/settings" component={Settings} />
      <Route path="/me" component={Me} />
      <Route path="/pricing">{() => <LegalPage page="pricing" />}</Route>
      <Route path="/terms">{() => <LegalPage page="terms" />}</Route>
      <Route path="/privacy">{() => <LegalPage page="privacy" />}</Route>
      <Route component={NotFound} />
    </Switch>
    </div>
  );
}

function App() {
  return (
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <TooltipProvider>
          <Toaster />
          <Navbar desktopOnly />
          <Suspense fallback={<BootScreen />}>
            <Router />
          </Suspense>
        </TooltipProvider>
      </QueryClientProvider>
    </ThemeProvider>
  );
}

export default App;
