import labRules from "./lab_rules.json";

export type LabRuleKind = "taker" | "maker";

interface LabRuleText {
  kind: LabRuleKind;
  title: string;
  does: string;
  when: string;
  why: string;
}

export interface LabBotDescription extends LabRuleText {
  rule: string;
  coin: string;
  window: string;
  common: string;
}

const RULES = labRules.rules as Record<string, LabRuleText>;
const COMMON = labRules.common as Record<LabRuleKind, string>;
const SETTINGS = labRules.settings as { min_bid: string; fav_only: string; scratch: Record<string, string> };

const WINDOW_TEXT: Record<string, string> = {
  "5m": "5-minute",
  "15m": "15-minute",
  "1h": "1-hour",
  "4h": "4-hour",
};

/** The stale-ask limit as text: "fair minus 3c", "fair", "fair plus 2c". */
function limitText(marginCents: number): string {
  if (marginCents === 0) return "fair";
  return marginCents > 0 ? `fair minus ${marginCents}c` : `fair plus ${-marginCents}c`;
}

/** A bot setting as a number, or the rule's default. */
function setting(parameters: Record<string, number | null> | null | undefined, key: string, fallback: number): number {
  const value = parameters?.[key];
  return typeof value === "number" ? value : fallback;
}

/** Plain description of a strategy-lab bot such as `btc_lab_fairvalue_5m`, or null for other bots.
 * `parameters` are the bot's saved settings: the stale-ask limit (margin_cents, default 3), the lowest bid
 * (min_bid_cents), the exit (scratch 0, 1 or 2), the trailbid band and microbid's fav_only. */
export function describeLabBot(
  stratName: string,
  usdc: number | null,
  parameters?: Record<string, number | null> | null,
): LabBotDescription | null {
  const match = /^([a-z0-9]+)_lab_([a-z0-9]+)_([a-z0-9]+)$/.exec(String(stratName || "").trim().toLowerCase());
  if (!match) return null;
  const [, coin, rule, interval] = match;
  const text = RULES[rule];
  if (!text) return null;
  const values: Record<string, string> = {
    coin: coin.toUpperCase(),
    window: WINDOW_TEXT[interval] ?? interval,
    usdc: usdc == null ? "$—" : `$${Number(usdc).toFixed(2).replace(/\.00$/, "")}`,
    limit: limitText(setting(parameters, "margin_cents", 3)),
    band_low: String(setting(parameters, "band_low_cents", 10)),
    band_high: String(setting(parameters, "band_high_cents", 45)),
    min_bid_cents: String(setting(parameters, "min_bid_cents", 0)),
  };
  values.min_bid = setting(parameters, "min_bid_cents", 0) > 0 ? SETTINGS.min_bid : "";
  values.fav_only = setting(parameters, "fav_only", 0) === 1 ? SETTINGS.fav_only : "";
  values.scratch = SETTINGS.scratch[String(setting(parameters, "scratch", 0))] ?? "";
  // Settings texts hold placeholders too, and an empty setting leaves no trailing space.
  const fill = (s: string): string =>
    s.replace(/\{(\w+)\}/g, (all, key) => (key in values ? fill(values[key]) : all)).replace(/ +$/, "").replace(/  +/g, " ");
  return {
    rule,
    coin: values.coin,
    window: values.window,
    kind: text.kind,
    title: fill(text.title),
    does: fill(text.does),
    when: fill(text.when),
    why: fill(text.why),
    common: COMMON[text.kind],
  };
}
