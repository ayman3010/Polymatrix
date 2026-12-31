import { BookOpen } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";

const TERMS: { term: string; meaning: string }[] = [
  { term: "Recorded market", meaning: "A market with full order book history in the PolyMatrix archive (PMData L2). Replay and backtests run only on these markets." },
  { term: "FAK", meaning: "Fill-and-kill. The order fills what it can at once at the limit price or better. The rest is cancelled." },
  { term: "Data delay", meaning: "The time between a book change on Polymarket and the moment the strategy sees it." },
  { term: "Order delay", meaning: "The time between the strategy decision and the moment the order reaches the book." },
  { term: "Displayed depth", meaning: "The size shown at each price level. 100% means a fill can take all of it; a lower value assumes other traders take part of it first." },
  { term: "Taker fee", meaning: "The Polymarket fee on an order that takes liquidity: 0.07 × p × (1 − p) per share at price p." },
  { term: "Rebate", meaning: "The part of taker fees that Polymarket pays back to makers whose orders were filled." },
  { term: "Simulated fill", meaning: "A fill computed from the recorded book. No order is sent and no money is used." },
];

export default function ResearchGlossary() {
  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" className="gap-1.5 text-muted-foreground" data-testid="button-research-glossary">
          <BookOpen className="h-3.5 w-3.5" />
          Terms
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-96 max-w-[calc(100vw-2rem)]">
        <dl className="space-y-2.5 text-xs">
          {TERMS.map(({ term, meaning }) => (
            <div key={term}>
              <dt className="font-medium text-foreground">{term}</dt>
              <dd className="text-muted-foreground">{meaning}</dd>
            </div>
          ))}
        </dl>
      </PopoverContent>
    </Popover>
  );
}
