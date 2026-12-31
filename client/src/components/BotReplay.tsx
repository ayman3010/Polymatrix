import { useQuery } from "@tanstack/react-query";
import { botDisplayName } from "@/components/BotCard";
import { MarketReplayChart, type ReplayResponse } from "@/components/MarketReplayChart";
import { FieldLabel, SELECT_CLASS } from "@/components/StrategyParameterFields";
import { useBots } from "@/hooks/useBots";
import apiClient from "@/lib/apiClient";
import { useSignedIn } from "@/lib/authSession";

export function useReplayBots(active: boolean) {
  const signedIn = useSignedIn();
  const query = useBots(active && signedIn === true);
  return { ...query, signedIn };
}

export function BotReplaySelector({ value, onChange, bots, className, label = "Saved bot", testId = "select-replay-bot" }: {
  value: string;
  onChange: (id: string) => void;
  bots: ReturnType<typeof useReplayBots>;
  className?: string;
  label?: string;
  testId?: string;
}) {
  const items = bots.signedIn ? bots.data ?? [] : [];
  return (
    <div className={className}>
      <label className="block space-y-1.5">
        <FieldLabel>{label}</FieldLabel>
        <select aria-label={label} data-testid={testId} className={SELECT_CLASS}
          value={value} onChange={(event) => onChange(event.target.value)}
          disabled={!bots.signedIn || bots.isPending || !!bots.error}>
          <option value="">Choose a bot</option>
          {value && !items.some((bot) => bot.strat_instance_id === value) && <option value={value}>Selected bot</option>}
          {items.map((bot) => <option key={bot.strat_instance_id} value={bot.strat_instance_id}>
            {botDisplayName(bot)}{bot.archived_at ? " (archived)" : ""}
          </option>)}
        </select>
      </label>
      {bots.signedIn === false ? <p className="mt-1 text-xs text-muted-foreground">Sign in to replay your saved bots.</p>
        : bots.error ? <p role="alert" className="mt-1 text-xs text-destructive">{String(bots.error)}</p>
        : bots.isPending ? <p className="mt-1 text-xs text-muted-foreground">Loading bots…</p>
        : !items.length ? <p className="mt-1 text-xs text-muted-foreground">No saved bots yet.</p> : null}
    </div>
  );
}

export function BotMarketReplayChart({ botId, slug, active = true, onRemove }: {
  botId: string;
  slug: string;
  active?: boolean;
  onRemove?: () => void;
}) {
  const query = useQuery<ReplayResponse>({
    queryKey: ["botReplay", botId, slug],
    queryFn: () => apiClient.getBotMarketReplay(botId, slug),
    enabled: active && !!botId && !!slug,
    staleTime: 60_000,
  });
  return <MarketReplayChart identity={`bot:${botId}`} slug={slug} onRemove={onRemove}
    replay={query.data} loadingReplay={query.isFetching} replayError={query.error}
    loadBook={(trade, outcome) => apiClient.getBotMarketReplayBook(botId, slug, trade.t, outcome)} />;
}
