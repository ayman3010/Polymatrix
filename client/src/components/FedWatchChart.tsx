import { useQuery } from "@tanstack/react-query";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer, Cell, LabelList } from "recharts";

interface FedWatchData {
  meeting_date: string | null;
  current_rate: string;
  probabilities: Array<{
    rate_range: string;
    probability: number;
  }>;
}

export function FedWatchChart() {
  const { data, isLoading, error } = useQuery<FedWatchData>({
    queryKey: ["fedwatch"],
    queryFn: async () => {
      const response = await fetch("/api/events/fedwatch");
      if (!response.ok) throw new Error("Failed to fetch FedWatch data");
      return response.json();
    },
    refetchInterval: 300000, // Refresh every 5 minutes
  });

  if (isLoading) {
    return (
      <Card>
        <CardHeader className="pb-2 border-b border-border">
          <CardTitle className="text-sm font-bold uppercase tracking-widest text-muted-foreground">
            Target Rate Probabilities
          </CardTitle>
        </CardHeader>
        <CardContent className="p-4">
          <div className="h-[450px] flex items-center justify-center">
            <div className="text-muted-foreground text-sm">Loading FedWatch data...</div>
          </div>
        </CardContent>
      </Card>
    );
  }

  if (error || !data || !data.probabilities || data.probabilities.length === 0) {
    return (
      <Card>
        <CardHeader className="pb-2 border-b border-border">
          <CardTitle className="text-sm font-bold uppercase tracking-widest text-muted-foreground">
            Target Rate Probabilities
          </CardTitle>
        </CardHeader>
        <CardContent className="p-4">
          <div className="h-[450px] flex items-center justify-center">
            <div className="text-muted-foreground text-sm">
              {error ? "Failed to load FedWatch data" : "No probability data available"}
            </div>
          </div>
        </CardContent>
      </Card>
    );
  }

  // Format data for chart
  const chartData = data.probabilities.map((item) => ({
    rate: item.rate_range,
    probability: item.probability,
  }));

  // Get max probability for color scaling
  const maxProb = Math.max(...chartData.map((d) => d.probability));

  // Custom tooltip
  const CustomTooltip = ({ active, payload }: any) => {
    if (active && payload && payload.length) {
      return (
        <div className="bg-popover border border-border rounded-lg p-3 shadow-lg">
          <p className="text-foreground font-semibold">{`${payload[0].payload.rate}`}</p>
          <p className="text-emerald-400 font-bold">{`${payload[0].value.toFixed(1)}%`}</p>
        </div>
      );
    }
    return null;
  };

  return (
    <Card>
      <CardHeader className="pb-2 border-b border-border">
        <CardTitle className="text-sm font-bold uppercase tracking-widest text-muted-foreground flex items-center justify-between">
          <span>
            {data.meeting_date
              ? `Target Rate Probabilities for ${new Date(data.meeting_date).toLocaleDateString("en-US", {
                  month: "short",
                  day: "numeric",
                  year: "numeric",
                })} Fed Meeting`
              : "Target Rate Probabilities"}{" "}
            <a 
              href="https://www.investing.com/central-banks/fed-rate-monitor" 
              target="_blank" 
              rel="noopener noreferrer" 
              className="text-muted-foreground hover:text-foreground hover:underline"
            >
              (INVESTING.COM)
            </a>
          </span>
        </CardTitle>
        {data.current_rate && data.current_rate !== "Unknown" && (
          <div className="text-xs text-muted-foreground mt-1">
            Current target rate is {data.current_rate}
          </div>
        )}
      </CardHeader>
      <CardContent className="p-4">
        <ResponsiveContainer width="100%" height={450}>
          <BarChart data={chartData} margin={{ top: 30, right: 30, left: 20, bottom: 20 }}>
            <XAxis
              dataKey="rate"
              tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 12 }}
              angle={-45}
              textAnchor="end"
              height={80}
            />
            <YAxis
              tick={{ fill: "hsl(var(--muted-foreground))", fontSize: 12 }}
              label={{ value: "Probability", angle: -90, position: "insideLeft", fill: "hsl(var(--muted-foreground))" }}
              domain={[0, 100]}
            />
            <Tooltip content={<CustomTooltip />} />
            <Bar dataKey="probability" radius={[4, 4, 0, 0]}>
              {chartData.map((entry, index) => {
                // Color based on probability (higher = more intense primary color)
                const intensity = entry.probability / maxProb;
                const opacity = 0.5 + intensity * 0.5;
                const color = `hsl(var(--primary) / ${opacity})`;
                return <Cell key={`cell-${index}`} fill={color} />;
              })}
              <LabelList
                dataKey="probability"
                position="top"
                formatter={(value: number) => `${value.toFixed(1)}%`}
                style={{ fill: "hsl(var(--foreground))", fontSize: 12, fontWeight: "bold" }}
              />
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </CardContent>
    </Card>
  );
}
