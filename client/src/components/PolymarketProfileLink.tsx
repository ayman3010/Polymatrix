import { ExternalLink } from "lucide-react";
import { Button } from "@/components/ui/button";

export default function PolymarketProfileLink({ wallet }: { wallet: string }) {
  return (
    <Button
      asChild
      variant="ghost"
      size="icon"
      className="h-8 w-8 shrink-0 text-muted-foreground"
    >
      <a
        href={`https://polymarket.com/profile/${wallet}`}
        target="_blank"
        rel="noopener noreferrer"
        aria-label="Open Polymarket profile"
        title="Open on Polymarket"
        data-testid={`link-polymarket-${wallet}`}
        onClick={(event) => event.stopPropagation()}
      >
        <ExternalLink className="w-4 h-4" />
      </a>
    </Button>
  );
}
