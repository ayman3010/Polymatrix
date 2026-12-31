interface StatCardProps {
  label: string;
  value: string;
  className?: string;
  valueClassName?: string;
}

export default function StatCard({ label, value, className = "", valueClassName = "text-foreground" }: StatCardProps) {
  return (
    <div className={`border border-border bg-card p-3 sm:p-4 ${className}`}>
      <div className="text-[10px] text-muted-foreground uppercase tracking-widest font-medium mb-1.5 leading-tight">
        {label}
      </div>
      <div
        className={`text-sm sm:text-lg font-mono font-semibold leading-tight break-all ${valueClassName}`}
        data-testid={`text-${label.toLowerCase().replace(/\s+/g, '-')}`}
      >
        {value}
      </div>
    </div>
  );
}
