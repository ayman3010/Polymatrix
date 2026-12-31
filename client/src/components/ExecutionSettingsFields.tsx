import StrategyParameterFields, { FieldLabel } from "@/components/StrategyParameterFields";
import type { ExecutionField } from "@/lib/backtestingApi";
import { cn } from "@/lib/classNames";

/** Delays and fill assumptions (taker fees are always on) shared by every strategy; advanced ones fold away. */
export default function ExecutionSettingsFields({
  fields,
  values,
  onChange,
  className,
  gridClassName = "sm:grid-cols-1 lg:grid-cols-1",
}: {
  fields: ExecutionField[];
  values: Record<string, string>;
  onChange: (key: string, value: string) => void;
  className?: string;
  gridClassName?: string;
}) {
  if (!fields.length) return null;
  const asParameters = (list: ExecutionField[]) => list.map((field) => ({ ...field, default: null }));
  const main = fields.filter((field) => !field.advanced);
  const advanced = fields.filter((field) => field.advanced);
  return (
    <div className={cn("space-y-3", className)} data-testid="execution-settings">
      <FieldLabel>Execution</FieldLabel>
      <StrategyParameterFields className={gridClassName} fields={asParameters(main)} values={values} required onChange={onChange} />
      {advanced.length > 0 && (
        <details className="rounded-md border border-border px-3 py-2">
          <summary className="cursor-pointer text-sm text-muted-foreground">Advanced execution</summary>
          <StrategyParameterFields className={cn("mt-3", gridClassName)} fields={asParameters(advanced)} values={values} required onChange={onChange} />
        </details>
      )}
    </div>
  );
}
