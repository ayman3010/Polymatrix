interface DataSourceProps {
  source: string;
  // React Query dataUpdatedAt (ms). 0 or undefined means no data yet.
  updatedAt?: number | null;
  className?: string;
}

export function formatUtcTime(ms: number) {
  return new Date(ms).toISOString().slice(11, 19) + " UTC";
}

export default function DataSource({ source, updatedAt, className = "" }: DataSourceProps) {
  return (
    <p className={`text-[11px] text-muted-foreground ${className}`} data-testid="text-data-source">
      Source: {source}
      {updatedAt ? <> · <span className="whitespace-nowrap">Updated: <span className="font-mono">{formatUtcTime(updatedAt)}</span></span></> : null}
    </p>
  );
}
