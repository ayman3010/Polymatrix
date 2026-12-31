import { useEffect, useRef, useState } from "react";
import { NumberTicker } from "@/components/beui/number-ticker";

// A number that rolls to its new value and flashes green (up) or red (down) when it changes,
// like a trading dashboard.
export function LiveValue({
  value,
  format,
  decimals = 2,
  className = "",
}: {
  value: number | null | undefined;
  format: (value: number) => string;
  decimals?: number;
  className?: string;
}) {
  const previous = useRef(value);
  const [flash, setFlash] = useState<"up" | "down" | null>(null);
  useEffect(() => {
    const before = previous.current;
    previous.current = value;
    if (before == null || value == null || before === value) return;
    setFlash(value > before ? "up" : "down");
    const timer = window.setTimeout(() => setFlash(null), 1200);
    return () => window.clearTimeout(timer);
  }, [value]);
  if (value == null) return <span className={className}>—</span>;
  return (
    <span
      className={`rounded px-0.5 -mx-0.5 transition-colors duration-700 ${
        flash === "up" ? "bg-emerald-500/25" : flash === "down" ? "bg-rose-500/25" : "bg-transparent"
      } ${className}`}
    >
      <NumberTicker value={value} decimals={decimals} format={format} startOnView={false} duration={0.4} />
    </span>
  );
}
