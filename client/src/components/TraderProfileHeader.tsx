import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { ExternalLink } from "lucide-react";
import type React from "react";
import { cn } from "@/lib/classNames";

type TradeStyle = {
  role: "taker" | "maker" | "mixed" | string;
  takerShare?: number;
  sampleSize?: number;
  takerFills?: number;
  makerFills?: number;
};

interface TraderProfileHeaderProps {
  name?: string;
  username: string;
  avatar?: string;
  joinedDate: string;
  views: number;
  verified?: boolean;
  tradeStyle?: TradeStyle | null;
  // Buttons on the right of the name row (phones put share and favorite here).
  actions?: React.ReactNode;
}

export default function TraderProfileHeader({
  name,
  username,
  avatar,
  verified = false,
  tradeStyle,
  actions,
}: TraderProfileHeaderProps) {
  const displayName = name || username || "Unknown trader";
  const isWalletAddress = displayName.startsWith("0x") && displayName.length === 42;
  const role = String(tradeStyle?.role || "").toLowerCase();
  const styleLabel =
    role === "taker" ? "Mostly taker" : role === "maker" ? "Mostly maker" : role === "mixed" ? "Mixed" : null;
  const takerPct = Math.round((Number(tradeStyle?.takerShare) || 0) * 100);

  return (
    <div className="flex items-center gap-4 max-sm:gap-3 max-sm:px-1">
      <Avatar className="h-12 w-12 sm:h-16 sm:w-16 flex-shrink-0 border-2 border-border">
        <AvatarImage src={avatar} alt={displayName} />
        <AvatarFallback className="text-sm sm:text-lg font-mono bg-muted text-muted-foreground">
          {displayName.substring(0, 2).toUpperCase()}
        </AvatarFallback>
      </Avatar>

      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2 flex-wrap max-sm:flex-nowrap max-sm:min-w-0">
          <h1
            className="text-base sm:text-xl font-bold leading-tight font-mono tracking-tight truncate"
            data-testid="text-trader-name"
          >
            {isWalletAddress
              ? `${displayName.slice(0, 6)}…${displayName.slice(-4)}`
              : `@${displayName}`}
          </h1>
          {verified && (
            <Badge variant="secondary" className="text-xs shrink-0">
              Verified
            </Badge>
          )}
          {styleLabel && (
            <Tooltip>
              <TooltipTrigger asChild>
                <span
                  className={cn(
                    "inline-flex items-center rounded-md border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide shrink-0",
                    role === "taker" && "border-emerald-500/30 bg-emerald-500/10 text-emerald-500",
                    role === "maker" && "border-amber-500/30 bg-amber-500/10 text-amber-500",
                    role === "mixed" && "border-border text-muted-foreground",
                  )}
                  data-testid="badge-trade-style"
                >
                  {styleLabel}
                </span>
              </TooltipTrigger>
              <TooltipContent className="max-w-xs text-xs">
                Based on the last {tradeStyle?.sampleSize?.toLocaleString()} fills
                {tradeStyle?.takerShare != null ? `: ${takerPct}% taker by size` : ""}.
                Unmatched fills in that sample are makers.
              </TooltipContent>
            </Tooltip>
          )}
        </div>
        <div className="flex items-center gap-3 mt-1 flex-wrap max-sm:flex-nowrap max-sm:min-w-0">
          {username && !isWalletAddress && (
            <span className="text-xs sm:text-sm text-muted-foreground font-mono truncate">
              {username}
            </span>
          )}
          {isWalletAddress && (
            <span
              className="text-xs text-muted-foreground font-mono truncate max-w-[200px] sm:max-w-xs"
              title={displayName}
              data-testid="text-wallet-address"
            >
              {displayName}
            </span>
          )}
          <a
            href={`https://polymarket.com/profile/@${displayName}`}
            target="_blank"
            rel="noopener noreferrer"
            className="text-xs text-primary hover:underline flex items-center gap-1 shrink-0"
            data-testid="link-polymarket-profile"
          >
            Polymarket
            <ExternalLink className="h-3 w-3" />
          </a>
        </div>
      </div>
      {actions}
    </div>
  );
}
