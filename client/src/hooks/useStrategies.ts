import { useQuery } from "@tanstack/react-query";
import { backtestingApi as api, type StrategyCatalog } from "@/lib/backtestingApi";

export function useStrategies({
  enabled = true,
  chartSupportedOnly = false,
  retry,
}: {
  enabled?: boolean;
  chartSupportedOnly?: boolean;
  retry?: number;
} = {}) {
  return useQuery({
    queryKey: ["backtestStrategies"],
    queryFn: () => api<StrategyCatalog>("/strategies"),
    select: chartSupportedOnly
      ? (data: StrategyCatalog) => ({
          ...data,
          strategies: data.strategies.filter((item) => item.chart_supported !== false),
        })
      : undefined,
    enabled,
    staleTime: 0,
    refetchOnMount: "always" as const,
    ...(retry != null
      ? { retry, retryDelay: (attempt: number) => Math.min(500 * 2 ** attempt, 4000) }
      : {}),
  });
}
