// Small Markdown-to-HTML renderer for the Findings pages.
// It covers the syntax the research docs use (headings, lists, tables, code, quotes,
// links, emphasis, LaTeX math in $...$ and $$...$$). All source text is HTML-escaped first, so the
// output only holds tags that this file and KaTeX write.

import { INLINE_TEX, renderTex } from "@/lib/tex";

export interface MarkdownHeading {
  level: number;
  text: string;
  id: string;
}

export interface MarkdownResult {
  html: string;
  headings: MarkdownHeading[];
  /** Raw JSON of each ```chart block. The html holds an empty <div data-chart="i"> for each one. */
  charts: string[];
}

/** Returns the href to use for a link, or null to show the link text only. */
export type LinkResolver = (href: string) => string | null;

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function slugify(text: string): string {
  return text
    .toLowerCase()
    .replace(/<[^>]+>/g, "")
    .replace(/&[a-z]+;/g, "")
    .replace(/[^\w\s-]/g, "")
    .trim()
    .replace(/\s+/g, "-")
    .slice(0, 80);
}

function defaultResolver(href: string): string | null {
  return /^(https?:|mailto:)/i.test(href) ? href : null;
}

function renderInline(src: string, resolve: LinkResolver): string {
  // Pull out code spans first so that nothing inside them is formatted.
  const codes: string[] = [];
  let text = src.replace(/(`+)([\s\S]*?[^`])\1(?!`)/g, (_, _ticks, code: string) => {
    codes.push(`<code>${escapeHtml(code.trim())}</code>`);
    return `\u0000${codes.length - 1}\u0000`;
  });
  // Then math, which KaTeX renders from the raw source.
  text = text.replace(INLINE_TEX, (_, pre: string, tex: string) => {
    codes.push(renderTex(tex));
    return `${pre}\u0000${codes.length - 1}\u0000`;
  });

  const links: string[] = [];
  const keepLink = (html: string) => {
    links.push(html);
    return `\u0001${links.length - 1}\u0001`;
  };

  text = escapeHtml(text);

  // [text](url "title")
  text = text.replace(/\[([^\[\]]+)\]\(\s*([^)\s]+)(?:\s+&quot;[^)]*&quot;)?\s*\)/g, (_, label: string, rawHref: string) => {
    const href = resolve(rawHref.replace(/&amp;/g, "&"));
    const inner = formatEmphasis(label);
    if (!href) return keepLink(inner);
    const external = /^https?:/i.test(href);
    return keepLink(
      `<a href="${escapeHtml(href)}"${external ? ' target="_blank" rel="noopener noreferrer"' : ""}>${inner}</a>`,
    );
  });

  // Bare URLs.
  text = text.replace(/(^|[\s(])(https?:\/\/[^\s<)]+[^\s<).,;:!?'"])/g, (_, pre: string, url: string) => {
    const href = url.replace(/&amp;/g, "&");
    return `${pre}${keepLink(`<a href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${url}</a>`)}`;
  });

  text = formatEmphasis(text);
  text = text.replace(/\u0001(\d+)\u0001/g, (_, i) => links[Number(i)]);
  return text.replace(/\u0000(\d+)\u0000/g, (_, i) => codes[Number(i)]);
}

function formatEmphasis(text: string): string {
  return text
    .replace(/\*\*(?=\S)([\s\S]*?\S)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^\w])__(?=\S)([\s\S]*?\S)__(?!\w)/g, "$1<strong>$2</strong>")
    .replace(/(^|[^\w*])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/(^|[^\w])_(?=[^\s_])([^_\n]*?[^\s_])_(?!\w)/g, "$1<em>$2</em>")
    .replace(/~~(?=\S)([\s\S]*?\S)~~/g, "<del>$1</del>");
}

function splitTableRow(line: string): string[] {
  let row = line.trim();
  if (row.startsWith("|")) row = row.slice(1);
  if (row.endsWith("|") && !row.endsWith("\\|")) row = row.slice(0, -1);
  const cells: string[] = [];
  let cell = "";
  let inCode = false;
  for (let i = 0; i < row.length; i++) {
    const ch = row[i];
    if (ch === "`") inCode = !inCode;
    if (ch === "\\" && row[i + 1] === "|") {
      cell += "|";
      i++;
    } else if (ch === "|" && !inCode) {
      cells.push(cell.trim());
      cell = "";
    } else {
      cell += ch;
    }
  }
  cells.push(cell.trim());
  return cells;
}

const TABLE_SEPARATOR = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;
const LIST_ITEM = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;
const FENCE = /^\s*(`{3,}|~{3,})\s*([\w+-]*)/;
const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
const HR = /^\s*([-*_])(\s*\1){2,}\s*$/;

function indentWidth(s: string): number {
  return s.replace(/\t/g, "    ").length;
}

export function renderMarkdown(source: string, resolve: LinkResolver = defaultResolver): MarkdownResult {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const headings: MarkdownHeading[] = [];
  const charts: string[] = [];
  const usedIds = new Map<string, number>();

  const headingId = (text: string) => {
    const base = slugify(text) || "section";
    const n = usedIds.get(base) ?? 0;
    usedIds.set(base, n + 1);
    return n ? `${base}-${n}` : base;
  };

  function renderBlocks(block: string[]): string {
    const out: string[] = [];
    let i = 0;

    const isBlockStart = (line: string, next?: string) =>
      line.trim().startsWith("$$") ||
      HEADING.test(line) ||
      FENCE.test(line) ||
      HR.test(line) ||
      /^\s*>/.test(line) ||
      LIST_ITEM.test(line) ||
      (line.includes("|") && next !== undefined && TABLE_SEPARATOR.test(next));

    while (i < block.length) {
      const line = block[i];

      if (!line.trim()) {
        i++;
        continue;
      }

      // $$ display math: on one line, or from a line that starts with $$ to the next line that ends with $$.
      if (line.trim().startsWith("$$")) {
        const math: string[] = [line.trim().slice(2)];
        while (!math[math.length - 1].trimEnd().endsWith("$$") || (math.length === 1 && math[0].trim() === "")) {
          i++;
          if (i >= block.length) break;
          math.push(block[i]);
        }
        i++;
        const tex = math.join("\n").trimEnd().replace(/\$\$$/, "");
        out.push(`<div class="md-math">${renderTex(tex, true)}</div>`);
        continue;
      }

      const fence = line.match(FENCE);
      if (fence) {
        const marker = fence[1];
        const code: string[] = [];
        i++;
        while (i < block.length && !block[i].trim().startsWith(marker)) {
          code.push(block[i]);
          i++;
        }
        i++;
        if (fence[2] === "chart") {
          charts.push(code.join("\n"));
          out.push(`<div class="md-chart" data-chart="${charts.length - 1}"></div>`);
        } else {
          out.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
        }
        continue;
      }

      const heading = line.match(HEADING);
      if (heading) {
        const level = heading[1].length;
        const inner = renderInline(heading[2], resolve);
        const id = headingId(inner);
        headings.push({ level, text: inner.replace(/<[^>]+>/g, ""), id });
        out.push(`<h${level} id="${id}">${inner}</h${level}>`);
        i++;
        continue;
      }

      if (HR.test(line)) {
        out.push("<hr />");
        i++;
        continue;
      }

      if (line.includes("|") && i + 1 < block.length && TABLE_SEPARATOR.test(block[i + 1])) {
        const header = splitTableRow(line);
        const aligns = splitTableRow(block[i + 1]).map((c) =>
          c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : "",
        );
        const cell = (tag: string, text: string, col: number) => {
          // Mark signed numbers so the page can color gains and losses.
          const sign = tag === "td" ? text.trim().replace(/^\*+/, "").match(/^([+\-−])\s?[$€]?\d/) : null;
          const cls = sign ? ` class="${sign[1] === "+" ? "md-pos" : "md-neg"}"` : "";
          return `<${tag}${cls}${aligns[col] ? ` style="text-align:${aligns[col]}"` : ""}>${renderInline(text, resolve)}</${tag}>`;
        };
        const rows: string[] = [];
        i += 2;
        while (i < block.length && block[i].trim() && block[i].includes("|")) {
          const cells = splitTableRow(block[i]);
          rows.push(`<tr>${header.map((_, c) => cell("td", cells[c] ?? "", c)).join("")}</tr>`);
          i++;
        }
        out.push(
          `<div class="md-table"><table><thead><tr>${header.map((h, c) => cell("th", h, c)).join("")}</tr></thead>` +
            `<tbody>${rows.join("")}</tbody></table></div>`,
        );
        continue;
      }

      if (/^\s*>/.test(line)) {
        const quote: string[] = [];
        while (i < block.length && /^\s*>/.test(block[i])) {
          quote.push(block[i].replace(/^\s*>\s?/, ""));
          i++;
        }
        out.push(`<blockquote>${renderBlocks(quote)}</blockquote>`);
        continue;
      }

      const item = line.match(LIST_ITEM);
      if (item) {
        const baseIndent = indentWidth(item[1]);
        const contentIndent = baseIndent + item[2].length + 1;
        const ordered = /\d/.test(item[2]);
        const start = ordered ? parseInt(item[2], 10) : 1;
        const items: string[][] = [];
        let tight = true;
        while (i < block.length) {
          const m = block[i].match(LIST_ITEM);
          if (m && indentWidth(m[1]) === baseIndent && /\d/.test(m[2]) === ordered) {
            items.push([m[3]]);
            i++;
            continue;
          }
          if (!block[i].trim()) {
            // A blank line ends the list unless the next line continues it.
            const next = block[i + 1];
            const nm = next?.match(LIST_ITEM);
            const continues =
              next !== undefined &&
              ((nm && indentWidth(nm[1]) >= baseIndent) || (!nm && indentWidth(next.match(/^\s*/)![0]) > baseIndent && next.trim()));
            if (!continues) break;
            if (nm && indentWidth(nm[1]) === baseIndent) tight = false;
            items[items.length - 1].push("");
            i++;
            continue;
          }
          const lead = indentWidth(block[i].match(/^\s*/)![0]);
          if (lead > baseIndent || (!m && !isBlockStart(block[i]))) {
            // Nested content or a lazy continuation line of the current item.
            const expanded = block[i].replace(/\t/g, "    ");
            items[items.length - 1].push(expanded.slice(Math.min(lead, contentIndent)));
            i++;
            continue;
          }
          break;
        }
        const tag = ordered ? "ol" : "ul";
        const startAttr = ordered && start !== 1 ? ` start="${start}"` : "";
        const lis = items.map((itemLines) => {
          const body = renderBlocks(itemLines);
          const unwrapped = tight ? body.replace(/^<p>([\s\S]*?)<\/p>/, "$1") : body;
          return `<li>${unwrapped}</li>`;
        });
        out.push(`<${tag}${startAttr}>${lis.join("")}</${tag}>`);
        continue;
      }

      // Paragraph: collect lines up to a blank line or a new block.
      const para: string[] = [line];
      i++;
      while (i < block.length && block[i].trim() && !isBlockStart(block[i], block[i + 1])) {
        para.push(block[i]);
        i++;
      }
      // Two trailing spaces or a trailing backslash make a hard line break.
      const joined = para
        .map((l, idx) => {
          const hard = idx < para.length - 1 && / {2,}$|\\$/.test(l);
          const trimmed = l.trim().replace(/\\$/, "");
          return hard ? `${trimmed}\u0002` : trimmed;
        })
        .join(" ");
      out.push(`<p>${renderInline(joined, resolve).replace(/\u0002/g, "<br />")}</p>`);
    }

    return out.join("\n");
  }

  return { html: wrapSections(renderBlocks(lines)), headings, charts };
}

/** Puts each h2 and the blocks under it in a <section>, and the text before the first h2 in an intro block. */
function wrapSections(html: string): string {
  const parts = html.split(/(?=<h2 id=)/);
  return parts
    .map((part, i) => {
      if (!part.trim()) return "";
      if (i === 0 && !part.startsWith("<h2")) return `<div class="md-intro">${part}</div>`;
      return `<section class="md-section">${part}</section>`;
    })
    .join("\n");
}
