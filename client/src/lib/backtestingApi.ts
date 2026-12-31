export type StrategyParameter = {
  key: string;
  label: string;
  default: number | null;
  min: number;
  max: number;
  step: number;
  options?: { value: number; label: string }[];
  nullable?: boolean;
  help?: string;
  /** Show the field only while another parameter has one of these values (e.g. a sizing mode). */
  visible_when?: { key: string; values: number[] };
};

export function isParameterVisible(field: StrategyParameter, values: Record<string, string>, fields: StrategyParameter[] = []) {
  const rule = field.visible_when;
  if (!rule) return true;
  const controller = fields.find((other) => other.key === rule.key);
  const raw = values[rule.key] ?? String(controller?.default ?? "");
  return rule.values.includes(Number(raw));
}

export type ExecutionField = {
  key: string;
  label: string;
  min: number;
  max: number;
  step: number;
  options?: { value: number; label: string }[];
  help?: string;
  advanced?: boolean;
  /** What a stored run without this key means (it ran before the field existed); new runs take the default. */
  absent?: number;
};

/** Delays (ms), fee mode, usable depth and account limits applied to a run. */
export type ExecutionSettings = Record<string, number>;

export type StrategyInfo = {
  id: string;
  name: string;
  description: string;
  parameters: StrategyParameter[];
  chart_supported?: boolean;
  available_start?: string;
  available_end?: string;
  availability?: string;
  /** Family defaults keyed by decision mode, or "default" when the strategy has none. */
  execution_defaults?: Record<string, ExecutionSettings>;
  /** Last day the strategy's models or defaults were fitted on; later days are out-of-sample. */
  trained_through?: string;
};

export type StrategyCatalog = { strategies: StrategyInfo[]; execution_fields?: ExecutionField[] };

export type StrategyReplayJob = {
  id: string;
  status: string;
  error?: string;
  strategy: string;
  market: string;
  book_policy: string;
  parameters?: Record<string, number | null>;
  execution?: ExecutionSettings;
};

export type SimulationJob = {
  id: string;
  status: string;
  error?: string;
  strategy: string;
  start: string;
  end: string;
  series: string;
  parameters?: Record<string, number | null>;
  book_policy?: string;
  execution?: ExecutionSettings;
  progress?: {
    stage: string;
    completed_markets: number;
    total_markets: number;
    events?: number;
    elapsed_seconds?: number;
  };
};

export function isActiveStatus(status?: string) {
  return status === "queued" || status === "running";
}

export function pollWhileActive<T extends { status?: string }>(query: { state: { data?: T } }) {
  return isActiveStatus(query.state.data?.status) ? 1500 : false;
}

export function parameterValues(
  fields: StrategyParameter[],
  stored: Record<string, string | null | undefined> = {},
): Record<string, string> {
  return Object.fromEntries(fields.map((field) => [field.key, stored[field.key] ?? String(field.default ?? "")]));
}

export function parameterPayload(fields: StrategyParameter[], values: Record<string, string>) {
  return Object.fromEntries(fields.map((field) => {
    const raw = values[field.key] ?? String(field.default ?? "");
    return [field.key, field.nullable && raw.trim() === "" ? null : Number(raw)];
  }));
}

export function parameterErrors(
  fields: StrategyParameter[],
  values: Record<string, string>,
  strategyId?: string,
): string[] {
  const errors = fields.filter((field) => {
    const raw = values[field.key] ?? "";
    if (field.nullable && raw.trim() === "") return false;
    const value = Number(raw);
    return raw.trim() === "" || !Number.isFinite(value) || value < field.min || value > field.max
      || Math.abs(value / field.step - Math.round(value / field.step)) > 1e-7;
  }).map((field) => `${field.label}: enter ${field.min}–${field.max} in steps of ${field.step}.`);
  if (["updown", "updown-v2"].includes(strategyId ?? "")
      && Number(values.low_cents) >= Number(values.high_cents)) {
    errors.push("Initial lower bound must be below upper bound.");
  }
  if (strategyId === "updown-v2" && values.min_acceleration_cents_per_s2?.trim() !== ""
      && Number(values.acceleration_horizon_seconds) >= Number(values.monitoring_seconds)) {
    errors.push("Acceleration horizon must be shorter than monitoring when the filter is enabled.");
  }
  return errors;
}

export function executionDefaults(strategy?: StrategyInfo, mode?: string | null): ExecutionSettings {
  const defaults = strategy?.execution_defaults;
  if (!defaults) return {};
  return (mode && defaults[mode]) || defaults.default || Object.values(defaults)[0] || {};
}

/** Form strings for each execution field: stored value, else (for a stored run) the field's `absent` value,
 * else the strategy family default. */
export function executionValues(
  fields: ExecutionField[],
  defaults: ExecutionSettings,
  stored: Record<string, string | null | undefined> = {},
): Record<string, string> {
  const saved = Object.values(stored).some((value) => value != null && value !== "");
  return Object.fromEntries(fields.map((field) => [field.key, stored[field.key]
    ?? String((saved ? field.absent : undefined) ?? defaults[field.key] ?? "")]));
}

export function executionErrors(fields: ExecutionField[], values: Record<string, string>): string[] {
  return fields.filter((field) => {
    const raw = values[field.key] ?? "";
    const value = Number(raw);
    return raw.trim() === "" || !Number.isFinite(value) || value < field.min || value > field.max
      || Math.abs(value / field.step - Math.round(value / field.step)) > 1e-7;
  }).map((field) => `${field.label}: enter ${field.min}–${field.max}.`);
}

export function executionPayload(fields: ExecutionField[], values: Record<string, string>): ExecutionSettings {
  return Object.fromEntries(fields.filter((field) => (values[field.key] ?? "") !== "")
    .map((field) => [field.key, Number(values[field.key])]));
}

/** One-line description of the settings a run used, for result headers. */
export function executionSummary(settings?: ExecutionSettings): string {
  if (!settings) return "";
  return [
    `data delay ${settings.data_delay_ms} ms`,
    `order delay ${settings.order_delay_ms} ms`,
    ...(settings.taker_delay_ms === undefined ? [] : [settings.taker_delay_ms < 0 ? [
      settings.hold_model === 4 ? "taker matched after the price run"
        : settings.hold_model === 1 ? "taker hold from the regression model" : "measured taker hold",
      ...(settings.hold_model === 2 ? ["by book activity"] : []),
      ...(settings.hold_model === 3 ? ["by Binance move and book activity"] : []),
      ...(settings.hold_floor_pct ? [`slowest ${100 - settings.hold_floor_pct}%`] : []),
    ].join(", ") : `taker delay ${settings.taker_delay_ms} ms`]),
    "taker fees on",                    // the engine always charges them
    `${settings.usable_depth_pct}% of displayed depth`,
  ].join(" · ");
}

export async function backtestingApi<T>(path: string, body?: unknown): Promise<T> {
  const unavailable = "Cannot reach the Backtesting API. Make sure the Flask backend is running on port 5001, then reload this page.";
  let response: Response;
  try {
    // The public box deploy (APP_PUBLIC=1) runs backtests only for a signed-in user.
    const token = localStorage.getItem("access_token");
    const auth: Record<string, string> = token ? {Authorization: `Bearer ${token}`} : {};
    response = await fetch(`/api/backtesting${path}`, body ? {method:"POST",headers:{"Content-Type":"application/json",...auth},body:JSON.stringify(body)} : undefined);
  } catch {
    throw new Error(unavailable);
  }
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    throw new Error(response.ok
      ? "The Backtesting API returned an invalid response. Check the backend logs and reload this page."
      : `${unavailable} (HTTP ${response.status})`);
  }
  if (!response.ok) throw new Error(typeof data?.error === "string" ? data.error : `Backtesting request failed (HTTP ${response.status})`);
  return data as T;
}
