import { useState, useMemo } from "react";
import { Slider } from "@/components/ui/slider";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { RotateCcw } from "lucide-react";
import { cn } from "@/lib/classNames";

interface PnLSimulatorProps {
  shares: number;
  avgPrice: number;
  originalExitPrice: number;
  onSimulationChange?: (simulatedExitPrice: number) => void;
}

export default function PnLSimulator({
  shares,
  avgPrice,
  originalExitPrice,
  onSimulationChange,
}: PnLSimulatorProps) {
  const [simulatedExitPrice, setSimulatedExitPrice] =
    useState(originalExitPrice);

  // Calculate simulated values
  const simulated = useMemo(() => {
    const exitPrice = simulatedExitPrice;
    const value = (shares * exitPrice) / 100;
    const pnl = value - (shares * avgPrice) / 100;
    const pnlPercent = ((exitPrice - avgPrice) / avgPrice) * 100;

    return {
      exitPrice,
      value,
      pnl,
      pnlPercent,
    };
  }, [simulatedExitPrice, shares, avgPrice]);

  const isProfit = simulated.pnl >= 0;
  const hasChanged = simulatedExitPrice !== originalExitPrice;

  const handleSliderChange = (value: number[]) => {
    const newPrice = value[0];
    setSimulatedExitPrice(newPrice);
    setInputValue(newPrice.toString());
    onSimulationChange?.(newPrice);
  };

  const [inputValue, setInputValue] = useState(originalExitPrice.toString());

  // Sync input value when original price changes
  useState(() => {
    setInputValue(originalExitPrice.toString());
  });

  const handleInputChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const value = e.target.value;
    setInputValue(value);
  };

  const handleInputBlur = () => {
    // Allow empty string - treat as 0
    if (inputValue === '' || inputValue === '.') {
      setInputValue('0');
      setSimulatedExitPrice(0);
      onSimulationChange?.(0);
      return;
    }
    
    const numValue = parseFloat(inputValue);
    
    if (isNaN(numValue)) {
      setInputValue(simulatedExitPrice.toString());
      return;
    }
    
    // Clamp value between 0 and 100
    const clampedValue = Math.max(0, Math.min(100, numValue));
    setSimulatedExitPrice(clampedValue);
    setInputValue(clampedValue.toString());
    onSimulationChange?.(clampedValue);
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') {
      e.currentTarget.blur();
    }
  };

  const handleReset = () => {
    setSimulatedExitPrice(originalExitPrice);
    setInputValue(originalExitPrice.toString());
    onSimulationChange?.(originalExitPrice);
  };

  return (
    <div className="space-y-4">
      <div className="space-y-2">
        <label className="text-sm font-medium text-muted-foreground">
          Exit Price
          {hasChanged && (
            <span className="ml-2 text-xs font-normal text-amber-600">
              (was {originalExitPrice}¢)
            </span>
          )}
        </label>
        <div className="flex items-center gap-2">
          <Input
            type="text"
            inputMode="decimal"
            value={inputValue}
            onChange={handleInputChange}
            onBlur={handleInputBlur}
            onKeyDown={handleKeyDown}
            className="w-24 h-9"
            placeholder="0"
            data-testid="input-simulated-price"
          />
          <span className="text-sm text-muted-foreground">¢</span>
        </div>
        <Slider
          min={0}
          max={100}
          step={0.1}
          value={[simulatedExitPrice]}
          onValueChange={handleSliderChange}
          className="w-full"
        />
        <div className="flex justify-between text-xs text-muted-foreground">
          <span>0¢</span>
          <span>100¢</span>
        </div>
      </div>

      <div className="grid grid-cols-3 gap-3 p-3 bg-muted/30 rounded-lg">
        <div>
          <div className="text-xs text-muted-foreground mb-1">Exit</div>
          <div className="font-mono font-medium text-sm">
            {simulated.exitPrice}¢
          </div>
        </div>
        <div>
          <div className="text-xs text-muted-foreground mb-1">Value</div>
          <div className="font-mono font-medium text-sm">
            ${simulated.value.toFixed(2)}
          </div>
        </div>
        <div>
          <div className="text-xs text-muted-foreground mb-1">P/L</div>
          <div
            className={cn(
              "font-mono font-medium text-sm",
              isProfit ? "text-emerald-600" : "text-red-600"
            )}
          >
            {isProfit ? "+" : ""}${simulated.pnl.toFixed(2)}
          </div>
        </div>
      </div>

      <div className="flex items-center justify-between p-3 bg-muted/30 rounded-lg">
        <div>
          <div className="text-xs text-muted-foreground mb-1">
            Simulated P/L Change
          </div>
          <div
            className={cn(
              "font-mono font-medium",
              isProfit ? "text-emerald-600" : "text-red-600"
            )}
          >
            {isProfit ? "+" : ""}
            {simulated.pnlPercent.toFixed(2)}%
          </div>
        </div>
        <Button
          variant="outline"
          size="sm"
          onClick={handleReset}
          disabled={!hasChanged}
          className="h-8"
        >
          <RotateCcw className="h-3 w-3 mr-1" />
          Reset
        </Button>
      </div>
    </div>
  );
}
