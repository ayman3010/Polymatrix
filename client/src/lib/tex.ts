// LaTeX math for the Findings pages (KaTeX). `$...$` is inline math and `$$...$$` is display math.
// A `$` opens math only when the next character is not a space, and closes it only when the character
// before it is not a space and the next one is not a digit, so "$5 to $10" and "($)" stay plain text.
import katex from "katex";
import "katex/dist/katex.min.css";

export function renderTex(tex: string, display = false): string {
  return katex.renderToString(tex, { displayMode: display, throwOnError: false, output: "html" });
}

export const INLINE_TEX = /(^|[^\\$])\$(?=[^\s)])([^$\n]*?[^\s(])\$(?!\d)/g;

/** Splits text into plain parts and inline math parts. */
export function splitTex(text: string): { tex: boolean; text: string }[] {
  const parts: { tex: boolean; text: string }[] = [];
  let last = 0;
  const re = new RegExp(INLINE_TEX.source, "g");
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    const start = m.index! + m[1].length;
    if (start > last) parts.push({ tex: false, text: text.slice(last, start) });
    parts.push({ tex: true, text: m[2] });
    last = m.index! + m[0].length;
  }
  if (last < text.length) parts.push({ tex: false, text: text.slice(last) });
  return parts;
}
