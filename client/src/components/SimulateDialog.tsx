
import { useEffect, useRef, useState, useMemo } from "react";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Slider } from "@/components/ui/slider";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { ChevronLeft, RotateCcw } from "lucide-react";
import { useIsPhone } from "@/lib/native";
import { cn } from "@/lib/classNames";
import type { Position } from "./PositionsTable";

interface SimulateDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  positions: Position[];
  realizedPnl: number;
}

interface PositionSimulation {
  id: string;
  market: string;
  shares: number;
  avgPrice: number;
  originalExitPrice: number;
  simulatedExitPrice: number;
}

export default function SimulateDialog({
  open,
  onOpenChange,
  positions,
  realizedPnl,
}: SimulateDialogProps) {
  const isPhone = useIsPhone();
  // Phones: the calculator is a full screen with its own history entry, so the back button and the
  // iOS edge swipe close it and return to Positions instead of leaving the trader page.
  useEffect(() => {
    if (!open || !isPhone) return;
    window.history.pushState({ simulate: true }, "");
    const onPop = () => onOpenChange(false);
    window.addEventListener("popstate", onPop);
    return () => {
      window.removeEventListener("popstate", onPop);
      if (window.history.state?.simulate) window.history.back();
    };
  }, [open, isPhone, onOpenChange]);
  // A swipe to the right that starts at the left edge closes the calculator, like an iOS back swipe.
  const edgeSwipe = useRef<{ x: number; y: number } | null>(null);
  const [simulations, setSimulations] = useState<PositionSimulation[]>(() =>
    positions.map((p) => ({
      id: p.id,
      market: p.market,
      shares: p.shares,
      avgPrice: p.avgPrice,
      originalExitPrice: p.exitPrice,
      simulatedExitPrice: p.exitPrice,
    }))
  );

  const [inputValues, setInputValues] = useState<Record<string, string>>(() =>
    positions.reduce((acc, p) => ({ ...acc, [p.id]: p.exitPrice.toString() }), {})
  );

  const totalSimulatedPnL = useMemo(() => {
    return simulations.reduce((total, sim) => {
      const value = (sim.shares * sim.simulatedExitPrice) / 100;
      const pnl = value - (sim.shares * sim.avgPrice) / 100;
      return total + pnl;
    }, 0);
  }, [simulations]);

  const totalSimulatedValue = useMemo(() => {
    return simulations.reduce((total, sim) => {
      const value = (sim.shares * sim.simulatedExitPrice) / 100;
      return total + value;
    }, 0);
  }, [simulations]);

  const handleSliderChange = (id: string, value: number[]) => {
    const newPrice = value[0];
    setSimulations((prev) =>
      prev.map((sim) =>
        sim.id === id ? { ...sim, simulatedExitPrice: newPrice } : sim
      )
    );
    setInputValues((prev) => ({ ...prev, [id]: newPrice.toString() }));
  };

  const handleInputChange = (id: string, value: string) => {
    setInputValues((prev) => ({ ...prev, [id]: value }));
  };

  const handleInputBlur = (id: string) => {
    const value = inputValues[id];
    if (value === "" || value === ".") {
      setInputValues((prev) => ({ ...prev, [id]: "0" }));
      setSimulations((prev) =>
        prev.map((sim) => (sim.id === id ? { ...sim, simulatedExitPrice: 0 } : sim))
      );
      return;
    }

    const numValue = parseFloat(value);
    if (isNaN(numValue)) {
      const currentSim = simulations.find((s) => s.id === id);
      setInputValues((prev) => ({
        ...prev,
        [id]: currentSim?.simulatedExitPrice.toString() || "0",
      }));
      return;
    }

    const clampedValue = Math.max(0, Math.min(100, numValue));
    setSimulations((prev) =>
      prev.map((sim) =>
        sim.id === id ? { ...sim, simulatedExitPrice: clampedValue } : sim
      )
    );
    setInputValues((prev) => ({ ...prev, [id]: clampedValue.toString() }));
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter") {
      e.currentTarget.blur();
    }
  };

  const handleReset = (id: string) => {
    setSimulations((prev) =>
      prev.map((sim) =>
        sim.id === id
          ? { ...sim, simulatedExitPrice: sim.originalExitPrice }
          : sim
      )
    );
    setInputValues((prev) => {
      const sim = simulations.find((s) => s.id === id);
      return { ...prev, [id]: sim?.originalExitPrice.toString() || "0" };
    });
  };

  const handleResetAll = () => {
    setSimulations((prev) =>
      prev.map((sim) => ({
        ...sim,
        simulatedExitPrice: sim.originalExitPrice,
      }))
    );
    setInputValues(
      simulations.reduce(
        (acc, sim) => ({ ...acc, [sim.id]: sim.originalExitPrice.toString() }),
        {}
      )
    );
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="w-full max-w-4xl mx-auto h-[100dvh] sm:h-auto sm:max-h-[85vh] flex flex-col p-0 gap-0 rounded-none sm:rounded-lg overflow-hidden max-sm:border-0 max-sm:pt-[env(safe-area-inset-top)] max-sm:pb-[env(safe-area-inset-bottom)] max-sm:[&>button.absolute]:hidden"
        onTouchStart={(e) => {
          const t = e.touches[0];
          edgeSwipe.current = isPhone && t.clientX < 40 ? { x: t.clientX, y: t.clientY } : null;
        }}
        onTouchEnd={(e) => {
          const start = edgeSwipe.current;
          edgeSwipe.current = null;
          const t = e.changedTouches[0];
          if (start && t.clientX - start.x > 80 && Math.abs(t.clientY - start.y) < 60) onOpenChange(false);
        }}
      >
        <DialogHeader className="flex-shrink-0 px-4 pt-4 pb-3 border-b max-sm:pt-2 max-sm:pb-2">
          <div className="flex items-center justify-between gap-3">
            <button
              type="button"
              onClick={() => onOpenChange(false)}
              aria-label="Back to positions"
              className="sm:hidden -ml-2 h-9 w-9 flex items-center justify-center text-foreground"
              data-testid="button-simulate-back"
            >
              <ChevronLeft className="h-6 w-6" />
            </button>
            <DialogTitle className="text-base sm:text-lg leading-tight max-sm:flex-1 max-sm:text-[17px] max-sm:font-bold">
              Simulate All Positions
            </DialogTitle>
            <Button variant="outline" size="sm" onClick={handleResetAll} className="shrink-0">
              <RotateCcw className="h-3 w-3 mr-1" />
              Reset All
            </Button>
          </div>
        </DialogHeader>

        {/* Summary stats */}
        <div className="flex-shrink-0 px-4 py-3 border-b bg-muted/30">
          <div className="grid grid-cols-3 gap-2">
            <div className="min-w-0">
              <div className="text-[10px] sm:text-xs text-muted-foreground mb-0.5 uppercase tracking-wide font-semibold truncate">
                Sim Value
              </div>
              <div className="text-sm sm:text-xl font-bold font-mono truncate">
                ${totalSimulatedValue.toFixed(2)}
              </div>
            </div>
            <div className="min-w-0">
              <div className="text-[10px] sm:text-xs text-muted-foreground mb-0.5 uppercase tracking-wide font-semibold truncate">
                Position P/L
              </div>
              <div
                className={cn(
                  "text-sm sm:text-xl font-bold font-mono truncate",
                  totalSimulatedPnL >= 0 ? "text-emerald-600" : "text-red-600"
                )}
              >
                {totalSimulatedPnL >= 0 ? "+" : ""}${totalSimulatedPnL.toFixed(2)}
              </div>
            </div>
            <div className="min-w-0">
              <div className="text-[10px] sm:text-xs text-muted-foreground mb-0.5 uppercase tracking-wide font-semibold truncate">
                All Time P/L
              </div>
              <div
                className={cn(
                  "text-sm sm:text-xl font-bold font-mono truncate",
                  realizedPnl + totalSimulatedPnL >= 0 ? "text-emerald-600" : "text-red-600"
                )}
              >
                {realizedPnl + totalSimulatedPnL >= 0 ? "+" : ""}$
                {(realizedPnl + totalSimulatedPnL).toFixed(2)}
              </div>
            </div>
          </div>
        </div>

        {/* Position list */}
        <div className="flex-1 overflow-y-auto px-4 py-3 space-y-3">
          {simulations.map((sim) => {
            const value = (sim.shares * sim.simulatedExitPrice) / 100;
            const pnl = value - (sim.shares * sim.avgPrice) / 100;
            const isProfit = pnl >= 0;
            const hasChanged = sim.simulatedExitPrice !== sim.originalExitPrice;

            return (
              <div key={sim.id} className="p-3 border rounded-lg space-y-2">
                {/* Market name + controls */}
                <div className="flex items-start justify-between gap-2">
                  <div className="flex-1 min-w-0">
                    <h4 className="font-medium text-xs line-clamp-2 mb-0.5 leading-snug">
                      {sim.market}
                    </h4>
                    <div className="text-xs text-muted-foreground">
                      {sim.shares.toLocaleString()} @ {sim.avgPrice}¢
                    </div>
                  </div>
                  <div className="flex items-center gap-1 flex-shrink-0">
                    <Input
                      type="text"
                      inputMode="decimal"
                      value={inputValues[sim.id]}
                      onChange={(e) => handleInputChange(sim.id, e.target.value)}
                      onBlur={() => handleInputBlur(sim.id)}
                      onKeyDown={handleKeyDown}
                      className="w-14 h-7 text-xs px-2"
                      placeholder="0"
                    />
                    <span className="text-xs text-muted-foreground">¢</span>
                    <Button
                      variant="ghost"
                      size="icon"
                      onClick={() => handleReset(sim.id)}
                      disabled={!hasChanged}
                      className="h-7 w-7 shrink-0"
                    >
                      <RotateCcw className="h-3 w-3" />
                    </Button>
                  </div>
                </div>

                {/* Changed indicator + slider */}
                <div className="space-y-1.5">
                  {hasChanged && (
                    <div className="text-xs text-amber-600">
                      Original: {sim.originalExitPrice}¢
                    </div>
                  )}
                  <Slider
                    min={0}
                    max={100}
                    step={0.1}
                    value={[sim.simulatedExitPrice]}
                    onValueChange={(value) => handleSliderChange(sim.id, value)}
                    className="w-full"
                  />
                </div>

                {/* Value + P/L */}
                <div className="grid grid-cols-2 gap-2 pt-1.5 border-t">
                  <div>
                    <div className="text-xs text-muted-foreground">Value</div>
                    <div className="font-mono font-medium text-xs">
                      ${value.toFixed(2)}
                    </div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">P/L</div>
                    <div
                      className={cn(
                        "font-mono font-medium text-xs",
                        isProfit ? "text-emerald-600" : "text-red-600"
                      )}
                    >
                      {isProfit ? "+" : ""}${pnl.toFixed(2)}
                    </div>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </DialogContent>
    </Dialog>
  );
}
