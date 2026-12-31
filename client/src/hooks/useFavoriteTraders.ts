import { useCallback } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import apiClient from "@/lib/apiClient";
import { useSignedIn } from "@/lib/authSession";

export type FavoriteTrader = {
  wallet: string;
  name: string;
  avatar: string | null;
};

const QUERY_KEY = ["favoriteTraders"];

const same = (a: string, b: string) => a.toLowerCase() === b.toLowerCase();

/** Favorites are stored per user in the DB; signed-out users have none. */
export function useFavoriteTraders() {
  const queryClient = useQueryClient();
  const signedIn = useSignedIn();

  const { data } = useQuery<FavoriteTrader[]>({
    queryKey: QUERY_KEY,
    queryFn: async () => (await apiClient.getFavoriteTraders()).favorites,
    enabled: signedIn,
    staleTime: 60_000,
  });

  const mutation = useMutation({
    mutationFn: (args: { trader: FavoriteTrader; add: boolean }) =>
      args.add
        ? apiClient.addFavoriteTrader(args.trader)
        : apiClient.removeFavoriteTrader(args.trader.wallet),
    onMutate: async ({ trader, add }) => {
      await queryClient.cancelQueries({ queryKey: QUERY_KEY });
      const previous = queryClient.getQueryData<FavoriteTrader[]>(QUERY_KEY) ?? [];
      const rest = previous.filter((f) => !same(f.wallet, trader.wallet));
      queryClient.setQueryData(QUERY_KEY, add ? [...rest, trader] : rest);
      return { previous };
    },
    onError: (_err, _args, context) => queryClient.setQueryData(QUERY_KEY, context?.previous),
    onSettled: () => queryClient.invalidateQueries({ queryKey: QUERY_KEY }),
  });

  const favorites = signedIn ? (data ?? []) : [];

  const isFavorite = useCallback(
    (wallet?: string | null) => !!wallet && favorites.some((f) => same(f.wallet, wallet)),
    [favorites],
  );

  const toggleFavorite = useCallback(
    (trader: FavoriteTrader) => {
      if (!signedIn) return;
      mutation.mutate({ trader, add: !favorites.some((f) => same(f.wallet, trader.wallet)) });
    },
    [favorites, signedIn, mutation],
  );

  return { favorites, signedIn, isFavorite, toggleFavorite };
}
