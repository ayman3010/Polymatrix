import { Star } from "lucide-react";
import { useToast } from "@/hooks/use-toast";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/classNames";
import { useFavoriteTraders, type FavoriteTrader } from "@/hooks/useFavoriteTraders";

export default function FavoriteButton({ trader }: { trader: FavoriteTrader }) {
  const { isFavorite, toggleFavorite, signedIn } = useFavoriteTraders();
  const { toast } = useToast();
  const active = isFavorite(trader.wallet);
  return (
    <Button
      variant="ghost"
      size="icon"
      className="h-8 w-8 shrink-0"
      aria-label={active ? "Remove from favorites" : "Add to favorites"}
      aria-pressed={active}
      data-testid={`button-favorite-${trader.wallet}`}
      onClick={(event) => {
        event.stopPropagation();
        if (!signedIn) {
          toast({ title: "Sign in to save favorite traders" });
          return;
        }
        toggleFavorite(trader);
      }}
    >
      <Star
        className={cn("w-4 h-4", active ? "fill-amber-400 text-amber-400" : "text-muted-foreground")}
      />
    </Button>
  );
}
