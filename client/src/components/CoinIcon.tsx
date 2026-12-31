import {
  SiBitcoin,
  SiEthereum,
  SiSolana,
  SiXrp,
  SiDogecoin,
  SiHyper,
  SiBinance,
} from "react-icons/si";

export type CoinSymbol = "BTC" | "ETH" | "XRP" | "SOL" | "DOGE" | "HYPE" | "BNB";

const COIN_CONFIG: Record<
  CoinSymbol,
  { icon: React.ElementType; bg: string; text: string; label: string }
> = {
  BTC: {
    icon: SiBitcoin,
    bg: "bg-orange-500/15",
    text: "text-orange-500",
    label: "Bitcoin",
  },
  ETH: {
    icon: SiEthereum,
    bg: "bg-blue-500/15",
    text: "text-blue-500",
    label: "Ethereum",
  },
  XRP: {
    icon: SiXrp,
    bg: "bg-sky-500/15",
    text: "text-sky-500",
    label: "XRP",
  },
  SOL: {
    icon: SiSolana,
    bg: "bg-purple-500/15",
    text: "text-purple-500",
    label: "Solana",
  },
  DOGE: {
    icon: SiDogecoin,
    bg: "bg-yellow-500/15",
    text: "text-yellow-500",
    label: "Dogecoin",
  },
  HYPE: {
    icon: SiHyper,
    bg: "bg-emerald-500/15",
    text: "text-emerald-500",
    label: "HYPE",
  },
  BNB: {
    icon: SiBinance,
    bg: "bg-amber-400/15",
    text: "text-amber-400",
    label: "BNB",
  },
};

const FALLBACK_COLORS = "bg-muted text-muted-foreground";

interface CoinIconProps {
  coin: string;
  size?: "sm" | "md" | "lg";
}

export default function CoinIcon({ coin, size = "sm" }: CoinIconProps) {
  const upper = coin.toUpperCase() as CoinSymbol;
  const config = COIN_CONFIG[upper];

  const sizeClasses = {
    sm: { wrapper: "w-7 h-7", icon: "w-3.5 h-3.5" },
    md: { wrapper: "w-9 h-9", icon: "w-5 h-5" },
    lg: { wrapper: "w-12 h-12", icon: "w-6 h-6" },
  };

  const { wrapper, icon: iconSize } = sizeClasses[size];

  if (!config) {
    return (
      <div
        className={`flex items-center justify-center rounded-full shrink-0 ${wrapper} ${FALLBACK_COLORS}`}
        title={coin}
      >
        <span className="text-[10px] font-bold">{coin.slice(0, 3).toUpperCase()}</span>
      </div>
    );
  }

  const Icon = config.icon;

  return (
    <div
      className={`flex items-center justify-center rounded-full shrink-0 ${wrapper} ${config.bg} ${config.text}`}
      title={config.label}
    >
      <Icon className={iconSize} />
    </div>
  );
}

export function coinSymbolFromName(strat_name: string): string {
  const n = strat_name.toLowerCase();
  // The name starts with its coin (eth_lab_btclead_5m is an ETH bot).
  const head = n.split("_")[0].replace(/usdt$/, "");
  if (["btc", "eth", "sol", "xrp", "doge", "hype", "bnb"].includes(head)) return head.toUpperCase();
  if (n.includes("doge")) return "DOGE";
  if (n.includes("hype")) return "HYPE";
  if (n.includes("btc") || n.includes("bitcoin")) return "BTC";
  if (n.includes("eth") || n.includes("ethereum")) return "ETH";
  if (n.includes("xrp") || n.includes("ripple")) return "XRP";
  if (n.includes("sol") || n.includes("solana")) return "SOL";
  if (n.includes("bnb") || n.includes("binance")) return "BNB";
  return strat_name.slice(0, 3).toUpperCase();
}
