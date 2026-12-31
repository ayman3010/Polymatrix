import { Fragment, type ReactNode } from "react";
import { Bot, BookOpen, Code2, Microscope, Users } from "lucide-react";
import type { ResearchBrief, Verdict } from "@/lib/researchDocs";
import { FindingsChart } from "@/components/FindingsChart";
import { renderTex, splitTex } from "@/lib/tex";

/** Result of a study. One quiet color each: green, amber, violet, red, gray. */
export const VERDICTS: Record<Verdict, { label: string; className: string; dot: string }> = {
  works: { label: "Works", className: "border-emerald-500/30 text-emerald-700 dark:text-emerald-400", dot: "bg-emerald-500" },
  promising: { label: "Promising", className: "border-amber-500/30 text-amber-700 dark:text-amber-400", dot: "bg-amber-500" },
  mixed: { label: "Mixed", className: "border-violet-500/30 text-violet-700 dark:text-violet-400", dot: "bg-violet-500" },
  fails: { label: "Fails", className: "border-red-500/30 text-red-700 dark:text-red-400", dot: "bg-red-500" },
  reference: { label: "Reference", className: "border-border text-muted-foreground", dot: "bg-muted-foreground/60" },
};

export const VERDICT_ORDER: Verdict[] = ["works", "promising", "mixed", "fails", "reference"];

export function VerdictBadge({ verdict }: { verdict: Verdict }) {
  const v = VERDICTS[verdict] ?? VERDICTS.reference;
  return (
    <span className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium normal-case tracking-normal ${v.className}`}>
      <span className={`h-1.5 w-1.5 rounded-full ${v.dot}`} />
      {v.label}
    </span>
  );
}

/** One color per topic group. Verdict colors (green, amber, violet, red) stay for results only. */
export interface GroupStyle {
  icon: typeof Bot;
  /** Left stripe on cards. */
  stripe: string;
  /** Icon tile and small dots. */
  tile: string;
  dot: string;
  text: string;
  /** Selected filter chip. */
  chip: string;
  /** Left accent on the section cards of a full report. */
  section: string;
}

const groupStyle = (icon: typeof Bot, c: { stripe: string; tile: string; dot: string; text: string; chip: string; section: string }): GroupStyle => ({ icon, ...c });

export const GROUP_STYLES: Record<string, GroupStyle> = {
  "strategy-lab": groupStyle(Bot, {
    stripe: "border-l-blue-500", section: "[&_.md-section]:border-l-blue-500", tile: "bg-blue-500/15 text-blue-600 dark:text-blue-400", dot: "bg-blue-500",
    text: "text-blue-600 dark:text-blue-400", chip: "border-blue-500 bg-blue-500 text-white",
  }),
  traders: groupStyle(Users, {
    stripe: "border-l-pink-500", section: "[&_.md-section]:border-l-pink-500", tile: "bg-pink-500/15 text-pink-600 dark:text-pink-400", dot: "bg-pink-500",
    text: "text-pink-600 dark:text-pink-400", chip: "border-pink-500 bg-pink-500 text-white",
  }),
  "edge-research": groupStyle(Microscope, {
    stripe: "border-l-cyan-500", section: "[&_.md-section]:border-l-cyan-500", tile: "bg-cyan-500/15 text-cyan-600 dark:text-cyan-400", dot: "bg-cyan-500",
    text: "text-cyan-600 dark:text-cyan-400", chip: "border-cyan-500 bg-cyan-500 text-white",
  }),
  literature: groupStyle(BookOpen, {
    stripe: "border-l-orange-500", section: "[&_.md-section]:border-l-orange-500", tile: "bg-orange-500/15 text-orange-600 dark:text-orange-400", dot: "bg-orange-500",
    text: "text-orange-600 dark:text-orange-400", chip: "border-orange-500 bg-orange-500 text-white",
  }),
  "repo-reports": groupStyle(Code2, {
    stripe: "border-l-slate-400", section: "[&_.md-section]:border-l-slate-400", tile: "bg-slate-500/15 text-slate-600 dark:text-slate-300", dot: "bg-slate-400",
    text: "text-slate-600 dark:text-slate-300", chip: "border-slate-500 bg-slate-500 text-white",
  }),
};

export const groupStyleFor = (id: string): GroupStyle => GROUP_STYLES[id] ?? GROUP_STYLES["repo-reports"];

export function GroupIcon({ group, size = "md" }: { group: string; size?: "sm" | "md" }) {
  const g = groupStyleFor(group);
  const Icon = g.icon;
  return (
    <span className={`inline-flex shrink-0 items-center justify-center rounded-md ${g.tile} ${size === "md" ? "h-7 w-7" : "h-5 w-5"}`}>
      <Icon className={size === "md" ? "h-4 w-4" : "h-3 w-3"} />
    </span>
  );
}

/** Writes p_up as p<sub>up</sub> and x^2 as x<sup>2</sup>. Everything else stays plain text. */
export function MathText({ text }: { text: string }) {
  const pieces = splitTex(text);
  if (pieces.some((p) => p.tex)) {
    return (
      <>
        {pieces.map((p, i) =>
          p.tex ? <span key={i} dangerouslySetInnerHTML={{ __html: renderTex(p.text) }} /> : <PlainMath key={i} text={p.text} />,
        )}
      </>
    );
  }
  return <PlainMath text={text} />;
}

function PlainMath({ text }: { text: string }) {
  const parts: ReactNode[] = [];
  const re = /([A-Za-zα-ωΑ-Ω0-9)\]])([_^])(\{[^}]+\}|[A-Za-z0-9α-ω.]+)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let k = 0;
  while ((m = re.exec(text))) {
    parts.push(text.slice(last, m.index + 1));
    const inner = m[3].replace(/^\{|\}$/g, "");
    parts.push(m[2] === "_" ? <sub key={k++}>{inner}</sub> : <sup key={k++}>{inner}</sup>);
    last = m.index + m[0].length;
  }
  parts.push(text.slice(last));
  return (
    <>
      {parts.map((p, i) => (
        <Fragment key={i}>{p}</Fragment>
      ))}
    </>
  );
}

export function FormulaBox({ expr, where }: { expr: string; where?: string }) {
  return (
    <div className="rounded-md bg-muted/50 px-3 py-2">
      {/^\$[^$]+\$$/.test(expr.trim()) ? (
        <div className="overflow-x-auto text-sm" dangerouslySetInnerHTML={{ __html: renderTex(expr.trim().slice(1, -1), true) }} />
      ) : (
        <p className="font-mono text-sm break-words">
          <MathText text={expr} />
        </p>
      )}
      {where && (
        <p className="mt-1 text-xs text-muted-foreground">
          <MathText text={where} />
        </p>
      )}
    </div>
  );
}

/** Plain summary above the full report: key numbers, short points, formulas and the next step. */
export function BriefPanel({ brief }: { brief: ResearchBrief }) {
  return (
    <section className="mt-6 space-y-4 rounded-xl border border-border bg-card p-4 sm:p-5">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">Summary</h2>
        <span className="inline-flex min-w-0 items-center gap-2 text-xs text-muted-foreground">
          <VerdictBadge verdict={brief.verdict} />
          <span>{brief.verdict_label}</span>
        </span>
      </div>

      {brief.key_numbers.length > 0 && (
        <dl className="grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-3">
          {brief.key_numbers.map((n) => (
            <div key={n.label} className="min-w-0">
              <dt className="font-mono text-lg font-semibold tabular-nums">{n.value}</dt>
              <dd className="text-xs text-muted-foreground leading-snug">{n.label}</dd>
            </div>
          ))}
        </dl>
      )}

      {brief.chart && <FindingsChart spec={brief.chart} />}

      <ul className="list-disc space-y-1.5 pl-5 text-sm leading-relaxed marker:text-muted-foreground">
        {brief.points.map((p) => (
          <li key={p}>
            <MathText text={p} />
          </li>
        ))}
      </ul>

      {brief.formulas && brief.formulas.length > 0 && (
        <div className="grid gap-2 sm:grid-cols-2">
          {brief.formulas.map((f) => (
            <FormulaBox key={f.expr} expr={f.expr} where={f.where} />
          ))}
        </div>
      )}

      {brief.next && (
        <p className="text-sm">
          <span className="font-medium">Next step: </span>
          <span className="text-muted-foreground">{brief.next}</span>
        </p>
      )}
    </section>
  );
}
