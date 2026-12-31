import { ArrowRight } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { apiClient } from "@/lib/apiClient";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/classNames";

export interface MacroStat {
  id: string;
  category: string;
  name: string;
  value: number;
  valueDisplay: string;
  trend: number | null;
  trendDisplay: string;
  direction: "up" | "down" | "flat";
  asOf?: string | null;
  accent: string;
  href: string;
  source: string;
}

interface MacroDashboardResponse {
  updatedAt: string;
  stats: MacroStat[];
}

function trendClass(direction: MacroStat["direction"]) {
  if (direction === "up") {
    return "text-emerald-400 bg-emerald-400/10 border-emerald-400/20";
  }
  if (direction === "down") {
    return "text-rose-400 bg-rose-400/10 border-rose-400/20";
  }
  return "text-muted-foreground bg-muted/50 border-border";
}

function MacroStatCard({ stat }: { stat: MacroStat }) {
  return (
    <a
      href={stat.href}
      target="_blank"
      rel="noopener noreferrer"
      className={cn(
        "flex-1 min-w-[140px] bg-background rounded-lg border border-border border-l-2 p-3 transition-all duration-200 hover:border-border hover:-translate-y-0.5 cursor-pointer relative group flex flex-col justify-between h-[110px] no-underline hover-elevate",
        stat.accent,
      )}
      data-testid={`link-macro-${stat.name.toLowerCase().replace(/\s+/g, "-")}`}
    >
      <div className="flex justify-between items-start gap-2">
        <div className="text-[10px] font-semibold tracking-widest text-muted-foreground uppercase">
          {stat.category}
        </div>
        <div className={cn("text-[10px] font-medium px-1.5 py-0.5 rounded border whitespace-nowrap", trendClass(stat.direction))}>
          {stat.trendDisplay}
        </div>
      </div>

      <div>
        <div className="text-xl font-bold text-foreground tracking-tight leading-none mb-0.5 font-mono">
          {stat.valueDisplay}
        </div>
        <div className="text-xs text-muted-foreground font-medium">
          {stat.name}
        </div>
      </div>

      <div>
        <span className="text-[10px] text-muted-foreground transition-colors">
          via {stat.source} <ArrowRight className="w-2.5 h-2.5 inline" />
        </span>
      </div>
    </a>
  );
}

export function useMacroDashboard() {
  return useQuery<MacroDashboardResponse>({
    queryKey: ["macroDashboard"],
    queryFn: () => apiClient.getMacroDashboard(),
    refetchInterval: 15 * 60 * 1000,
    staleTime: 5 * 60 * 1000,
  });
}

export function MacroDashboard() {
  const { data, isLoading, error } = useMacroDashboard();

  return (
    <div className="w-full bg-card px-4 py-4 rounded-xl border border-border">
      <div className="flex items-center justify-between mb-3">
        <h2 className="text-[11px] font-bold text-muted-foreground uppercase tracking-wider">
          Macro Dashboard
        </h2>
      </div>

      {isLoading ? (
        <div className="flex flex-row gap-3 overflow-x-auto pb-1">
          {Array.from({ length: 5 }).map((_, index) => (
            <Skeleton key={index} className="h-[110px] min-w-[140px] flex-1 rounded-lg" />
          ))}
        </div>
      ) : error || !data?.stats?.length ? (
        <div className="text-sm text-muted-foreground py-6 text-center">
          {error ? "Failed to load live macro data." : "No macro data available."}
        </div>
      ) : (
        <div className="flex flex-row gap-3 overflow-x-auto pb-1">
          {data.stats.map((stat) => (
            <MacroStatCard key={stat.id} stat={stat} />
          ))}
        </div>
      )}
    </div>
  );
}
