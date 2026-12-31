import type { ReactNode } from "react";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/classNames";
import { isParameterVisible, type StrategyParameter } from "@/lib/backtestingApi";

export const SELECT_CLASS = "h-10 w-full rounded-lg border border-input bg-background px-3 text-sm transition-colors duration-150 motion-reduce:transition-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2";

export function FieldLabel({ children }: { children: ReactNode }) {
  return (
    <span className="text-[10px] font-bold uppercase tracking-widest text-muted-foreground">
      {children}
    </span>
  );
}

export default function StrategyParameterFields({
  fields,
  values,
  onChange,
  required,
  className,
}: {
  fields: StrategyParameter[];
  values: Record<string, string>;
  onChange: (key: string, value: string) => void;
  required?: boolean;
  className?: string;
}) {
  if (!fields.length) return null;
  return (
    <div className={cn("grid sm:grid-cols-2 lg:grid-cols-4 gap-3", className)}>
      {fields.filter((field) => isParameterVisible(field, values, fields)).map((field) => (
        <label key={field.key} className="text-sm space-y-1">
          {field.label}
          {field.options ? <select className={SELECT_CLASS}
            value={values[field.key] ?? String(field.default ?? "")}
            onChange={event => onChange(field.key, event.target.value)}>
            {field.options.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
          </select> : <Input
            required={required && !field.nullable}
            type="number"
            min={field.min}
            max={field.max}
            step={field.step}
            value={values[field.key] ?? String(field.default ?? "")}
            placeholder={field.nullable ? "Disabled" : undefined}
            onChange={(event) => onChange(field.key, event.target.value)}
          />}
          {field.help && <span className="block text-xs text-muted-foreground">{field.help}</span>}
        </label>
      ))}
    </div>
  );
}
