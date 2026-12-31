import { Link } from "wouter";
import Navbar from "@/components/Navbar";

export type LegalPage = "pricing" | "terms" | "privacy";

const PAGES: Record<LegalPage, { title: string; paragraphs: string[] }> = {
  pricing: {
    title: "Pricing",
    paragraphs: [
      "PolyMatrix is free. You can look up traders, open live markets, and replay past markets without an account and without paying.",
      "An account is also free. It is only for running bots and saving orders. There is no subscription and no fee from PolyMatrix.",
      "If a bot trades for real, it uses the funds in your own wallet. PolyMatrix does not hold that money.",
    ],
  },
  terms: {
    title: "Terms",
    paragraphs: [
      "PolyMatrix is a research tool for crypto up-or-down markets and Fed markets. Nothing on this site is financial advice.",
      "Replay, backtest, and paper-bot results use recorded or simulated fills. Real trading results can be lower.",
      "You are responsible for any live order a bot sends. Do not give PolyMatrix the private key of a wallet that holds more than the funds that bot will trade.",
      "You can use the site without an account. If you create an account, you must use your own email and a password you can remember.",
    ],
  },
  privacy: {
    title: "Privacy",
    paragraphs: [
      "Looking up a market or a trader does not require an account. A search is sent to this app so it can ask Polymarket for matching markets and traders.",
      "If you create an account, PolyMatrix stores your email, a hash of your password, your username if you set one, and your wallet address.",
      "Sign up does not ask for a private key. If you later add a trading key in Settings, that key is encrypted before it is stored, and it is used only so your bots can sign orders.",
      "You can log out at any time. Logging out removes the session from this browser.",
    ],
  },
};

export function LegalLinks({ onNavigate, className }: { onNavigate?: () => void; className?: string }) {
  const item = "text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline";
  return (
    <nav aria-label="Pricing, terms, and privacy" className={className}>
      <Link href="/pricing" onClick={onNavigate} className={item}>Pricing</Link>
      <Link href="/terms" onClick={onNavigate} className={item}>Terms</Link>
      <Link href="/privacy" onClick={onNavigate} className={item}>Privacy</Link>
    </nav>
  );
}

export default function Legal({ page }: { page: LegalPage }) {
  const doc = PAGES[page];
  return (
    <div className="min-h-screen bg-background text-foreground">
      <Navbar />
      <main className="max-w-2xl mx-auto px-3 sm:px-6 pt-3 pb-16">
        <h1 className="text-2xl font-semibold tracking-tight mb-4">{doc.title}</h1>
        {doc.paragraphs.map((paragraph) => (
          <p key={paragraph} className="text-sm text-muted-foreground leading-relaxed mb-3">{paragraph}</p>
        ))}
        <LegalLinks className="flex gap-4 mt-8" />
      </main>
    </div>
  );
}
