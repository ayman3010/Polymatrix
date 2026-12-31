// Short names for crypto Up/Down minute markets, for small screens.
// "btc-updown-5m-1791849300" -> "BTC 5m · Oct 12, 7:55 PM" (start time in the viewer's time zone).
const SLUG = /^([a-z]+)-updown-(\d+m)-(\d{9,11})$/;

export function shortMarketLabel(slug: string, fallback?: string): string {
  const match = SLUG.exec(slug || "");
  if (!match) return fallback || slug;
  const [, asset, frame, start] = match;
  const when = new Date(Number(start) * 1000).toLocaleString("en-US", {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
  return `${asset.toUpperCase()} ${frame} · ${when}`;
}
