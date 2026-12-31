import { useRoute, Link } from "wouter";
import { FedOutlook, FedNewsList } from "@/components/FedOutlook";
import { isFedText } from "@/lib/fed";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useMemo, useState } from "react";
import Navbar from "@/components/Navbar";
import { Button } from "@/components/ui/button";
import { Avatar, AvatarImage, AvatarFallback } from "@/components/ui/avatar";
import { SiPolygon } from "react-icons/si";
import { ChevronRight, Info } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { FedWatchChart } from "@/components/FedWatchChart";

export default function EventPage() {
  const [, params] = useRoute("/event/:slug");
  const slug = params?.slug;
  const chartContainerRef = useRef<HTMLDivElement>(null);

  const { data: event, isLoading } = useQuery({
    queryKey: ["event", slug],
    queryFn: async () => {
      const response = await fetch(`/api/events/${slug}/event`);
      if (!response.ok) throw new Error("Failed to fetch event");
      return response.json();
    },
    enabled: !!slug,
  });

  const isFedEvent = useMemo(() => {
    if (!event?.title) return false;
    return isFedText(event.title) || event.title.toLowerCase().includes("interest rate");
  }, [event?.title]);

  const chartSymbol = useMemo(() => {
    if (!event?.title) return "BTCUSD";
    const title = event.title.toLowerCase();
    if (
      title.includes("fed") ||
      title.includes("interest rate") ||
      title.includes("fomc")
    )
      return "CBOT:ZQ1!";
    if (title.includes("ethereum") || title.includes("eth")) return "ETHUSD";
    return "BTCUSD";
  }, [event?.title]);

  useEffect(() => {
    // Skip TradingView chart for Fed events
    if (isFedEvent || !chartContainerRef.current || isLoading) return;

    chartContainerRef.current.innerHTML = "";

    const script = document.createElement("script");
    script.src =
      "https://s3.tradingview.com/external-embedding/embed-widget-advanced-chart.js";
    script.type = "text/javascript";
    script.async = true;

    const isFedSymbol = chartSymbol === "CBOT:ZQ1!";

    script.textContent = JSON.stringify({
      autosize: true,
      symbol: isFedSymbol ? chartSymbol : `BINANCE:${chartSymbol}`,
      interval: "D",
      timezone: "Etc/UTC",
      theme: "dark",
      style: "1",
      locale: "en",
      backgroundColor: "rgba(15, 17, 26, 1)",
      gridColor: "rgba(30, 35, 50, 0.5)",
      allow_symbol_change: true,
      calendar: false,
      hide_volume: true,
      support_host: "https://www.tradingview.com",
    });

    chartContainerRef.current.appendChild(script);

    return () => {
      if (chartContainerRef.current) {
        chartContainerRef.current.innerHTML = "";
      }
    };
  }, [chartSymbol, isLoading, isFedEvent]);

  const { data: predictions, isLoading: isLoadingPredictions } = useQuery({
    queryKey: ["predictions", slug],
    queryFn: async () => {
      const response = await fetch(`/api/events/${slug}/predictions`);
      if (!response.ok) throw new Error("Failed to fetch event BS predictions");
      return response.json();
    },
    enabled: !!slug,
  });

  // Countdown timer - must be before any conditional returns
  const [timeLeft, setTimeLeft] = useState({ days: 0, hours: 0, minutes: 0 });

  useEffect(() => {
    if (!event?.endDate) return;

    const calculateTimeLeft = () => {
      const now = new Date().getTime();
      const endDate = new Date(event.endDate).getTime();
      const difference = endDate - now;

      if (difference <= 0) {
        setTimeLeft({ days: 0, hours: 0, minutes: 0 });
        return;
      }

      const days = Math.floor(difference / (1000 * 60 * 60 * 24));
      const hours = Math.floor((difference % (1000 * 60 * 60 * 24)) / (1000 * 60 * 60));
      const minutes = Math.floor((difference % (1000 * 60 * 60)) / (1000 * 60));

      setTimeLeft({ days, hours, minutes });
    };

    calculateTimeLeft();
    const interval = setInterval(calculateTimeLeft, 1000);

    return () => clearInterval(interval);
  }, [event?.endDate]);

  if (isLoading) {
    return (
      <div className="min-h-screen bg-background text-foreground">
        <Navbar />
        <div className="w-full px-4 sm:px-6 lg:px-8 animate-pulse space-y-8">
          <div className="h-12 bg-muted rounded w-3/4" />
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div className="space-y-4">
              {[1, 2, 3, 4, 5].map((i) => (
                <div key={i} className="h-16 bg-muted rounded" />
              ))}
            </div>
            <div className="h-[500px] bg-muted rounded" />
          </div>
        </div>
      </div>
    );
  }

  if (!event) return null;

  const formatDate = (dateStr: string) => {
    return new Date(dateStr).toLocaleDateString("en-US", {
      month: "short",
      day: "numeric",
      year: "numeric",
    });
  };

  const formatVolume = (vol: number) => {
    return new Intl.NumberFormat("en-US", {
      style: "currency",
      currency: "USD",
      maximumFractionDigits: 0,
    }).format(vol);
  };

  return (
    <div className="min-h-screen bg-background text-foreground font-sans">
      <Navbar />

      <div className="w-full px-4 sm:px-6 lg:px-8 space-y-6 pt-3">
        {/* Header Section */}
        <div className="space-y-6">
          <div className="flex flex-col md:flex-row md:items-center justify-between gap-6">
            <div className="flex gap-4 items-center">
              <Avatar className="w-16 h-16 rounded-xl border border-border shadow-xl">
                <AvatarImage src={event.icon || event.image} />
                <AvatarFallback>BT</AvatarFallback>
              </Avatar>
              <div className="space-y-1">
                <a
                  className="text-3xl sm:text-4xl font-bold leading-tight tracking-tight"
                  data-testid="text-event-title"
                  href={`https://polymarket.com/event/${event.slug}`}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {event.title}
                </a>
                <div className="flex items-center gap-4 text-sm text-muted-foreground font-medium">
                  <span className="text-foreground" data-testid="text-total-volume">
                    {formatVolume(event.volume)} Vol.
                  </span>
                  <span className="flex items-center gap-1.5">
                    <Info className="h-3.5 w-3.5 text-muted-foreground" />
                    <span data-testid="text-end-date">
                      {formatDate(event.endDate)}
                    </span>
                  </span>
                </div>
              </div>
            </div>

            <div className="flex items-center gap-8 self-end md:self-center">
              <div className="flex gap-6">
                <div className="text-center">
                  <div className="text-3xl font-bold">{String(timeLeft.days).padStart(2, '0')}</div>
                  <div className="text-[10px] uppercase text-muted-foreground font-bold tracking-widest">
                    Days
                  </div>
                </div>
                <div className="text-center">
                  <div className="text-3xl font-bold">{String(timeLeft.hours).padStart(2, '0')}</div>
                  <div className="text-[10px] uppercase text-muted-foreground font-bold tracking-widest">
                    Hrs
                  </div>
                </div>
                <div className="text-center">
                  <div className="text-3xl font-bold">{String(timeLeft.minutes).padStart(2, '0')}</div>
                  <div className="text-[10px] uppercase text-muted-foreground font-bold tracking-widest">
                    Mins
                  </div>
                </div>
              </div>
              <div className="text-right">
                <div className="text-[10px] text-muted-foreground font-bold italic max-w-[180px] leading-tight">
                  * AI predictions are experimental and currently in
                  development.
                </div>
              </div>
            </div>
          </div>
        </div>

        {isFedEvent && <FedOutlook />}

        {/* Two Column Layout */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* Left: Markets List */}
          <div className="space-y-4">
            <div className="grid grid-cols-[1fr,80px,80px,220px] max-sm:grid-cols-[1fr,72px] max-sm:[&>*:nth-child(n+3)]:hidden gap-6 px-4 text-[11px] font-bold uppercase tracking-widest text-muted-foreground border-b border-border pb-3">
              <div>Outcome</div>
              <div className="text-center">Chance</div>
              <div className="text-center text-emerald-500">BS*</div>
              <div className="text-right">Action</div>
            </div>

            <div className="divide-y divide-border/40 max-h-[600px] overflow-y-auto pr-2 custom-scrollbar">
              {event.markets
                ?.filter((market: any) => !market.closed)
                ?.sort((a: any, b: any) => {
                  const parseNum = (s?: string) => {
                    if (!s) return NaN;
                    // remove the first two chars (arrow + space), then strip commas and any non-number chars
                    const cleaned = s
                      .substring(2)
                      .replace(/[^0-9.-]/g, "")
                      .trim();
                    return cleaned === "" ? NaN : Number(cleaned);
                  };

                  const numA = parseNum(a.groupItemTitle);
                  const numB = parseNum(b.groupItemTitle);
                  if (isNaN(numA) && isNaN(numB)) return 0;
                  if (isNaN(numA)) return 1;
                  if (isNaN(numB)) return -1;
                  return numB - numA;
                })
                .map((market: any, idx: number) => {
                  let prices = [0, 0];
                  try {
                    prices = JSON.parse(market.outcomePrices).map((p: string) =>
                      parseFloat(p)
                    );
                  } catch (e) {}

                  const marketPrice = prices[0] * 100;
                  const predictionData = predictions?.[market.id];
                  const marketPrediction =
                    predictionData?.theoretical_touch_price != null
                      ? predictionData.theoretical_touch_price * 100
                      : NaN;
                  const prediction = isNaN(marketPrediction) ? NaN : marketPrediction;

                  return (
                    <div
                      key={market.id}
                      className="grid grid-cols-[1fr,80px,80px,220px] max-sm:grid-cols-[1fr,72px] max-sm:[&>*:nth-child(n+3)]:hidden max-sm:gap-3 gap-6 py-5 px-4 items-center hover:bg-muted/25 rounded-xl transition-all group"
                    >
                      <div className="space-y-1.5 min-w-0">
                        <Link href={`/market/${market.slug}`}>
                          <div className="font-bold text-base flex items-center gap-1 hover:text-emerald-400 cursor-pointer truncate transition-colors">
                            {market.groupItemTitle}
                          </div>
                        </Link>
                        <div className="text-xs text-muted-foreground font-medium tracking-wide">
                          {formatVolume(market.volumeNum)} Vol.
                        </div>
                      </div>

                      <div className="flex flex-col items-center justify-center">
                        <div className="text-xl font-bold tracking-tight">
                          {marketPrice.toFixed(0)}%
                        </div>
                      </div>

                      <div className="flex flex-col items-center justify-center">
                        <div className="text-xl font-bold text-emerald-400 tracking-tight">
                          {isLoadingPredictions ? (
                            <div className="h-5 w-12 bg-muted rounded animate-pulse" />
                          ) : isNaN(prediction) ? (
                            "NaN"
                          ) : (
                            prediction.toFixed(0) + "%"
                          )}
                        </div>
                      </div>

                      <div className="flex gap-2">
                        <Link
                          href={`/market/${market.slug}`}
                          className="flex-1"
                        >
                          <Button
                            className="w-full bg-emerald-500/10 hover:bg-emerald-500/20 text-emerald-400 border border-emerald-500/20 h-10 text-xs font-bold no-default-hover-elevate shadow-sm"
                            data-testid={`button-buy-yes-${market.id}`}
                          >
                            Yes {(prices[0] * 100).toFixed(0)}¢
                          </Button>
                        </Link>
                        <Link
                          href={`/market/${market.slug}`}
                          className="flex-1"
                        >
                          <Button
                            className="w-full bg-red-500/10 hover:bg-red-500/20 text-red-400 border border-red-500/20 h-10 text-xs font-bold no-default-hover-elevate shadow-sm"
                            data-testid={`button-buy-no-${market.id}`}
                          >
                            No {(prices[1] * 100).toFixed(0)}¢
                          </Button>
                        </Link>
                      </div>
                    </div>
                  );
                })}
            </div>
            {/* Trump feed card */}
            <div className="mt-4 px-4 text-[10px] text-muted-foreground font-bold italic border-t border-border/50 pt-4">
              * AI predictions are based on historical data and sentiment
              analysis.
            </div>
          </div>

          {/* Right: Charts */}
          <div className="space-y-6">
            {/* FedWatch Chart - Only for Fed events */}
            {isFedEvent && (
              <Card>
                <CardHeader className="pb-2 border-b border-border">
                  <CardTitle className="text-sm font-bold uppercase tracking-widest text-muted-foreground">
                    Latest from the Fed
                  </CardTitle>
                </CardHeader>
                <CardContent className="pt-0">
                  <FedNewsList which="fed" limit={6} />
                </CardContent>
              </Card>
            )}
            {isFedEvent && <FedWatchChart />}
            
            {/* TradingView Chart - Only for non-Fed events */}
            {!isFedEvent && (
              <Card className="h-[650px]">
                <CardHeader className="pb-2 border-b border-border">
                  <CardTitle className="text-sm font-bold uppercase tracking-widest text-muted-foreground flex items-center justify-between">
                    <span>
                      {chartSymbol === "CBOT:ZQ1!"
                        ? "30-Day Fed Funds Futures"
                        : chartSymbol === "ETHUSD"
                        ? "Ethereum"
                        : "Bitcoin"}{" "}
                      Price
                    </span>
                    <span className="text-[10px] text-emerald-500 font-bold">
                      LIVE
                    </span>
                  </CardTitle>
                </CardHeader>
                <CardContent className="p-0 h-[calc(100%-60px)]">
                  <div
                    ref={chartContainerRef}
                    className="tradingview-widget-container h-full w-full"
                    data-testid="tradingview-chart"
                  />
                </CardContent>
              </Card>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
