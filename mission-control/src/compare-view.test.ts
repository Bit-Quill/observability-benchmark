// SPDX-License-Identifier: Apache-2.0
// D-197: the comparison view's renderer (compare-view.js), on the shared synthetic fixtures: well-formed
// markup and SVG, no NaN / undefined / null / None in the text, no inline style or script (the dashboard's CSP),
// escaped values, the 1-, 2- and 4-campaign layouts, the panel with and without the timed executions.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { compare, takeaway } from "./compare.ts";
import { queryPanel, renderCompare } from "./compare-view.js";
import { JSDOM } from "jsdom";
import type { WindowLike } from "dompurify";
import { safeHtml } from "./safe-html.ts";

const fx = (n: string) => JSON.parse(readFileSync(new URL(`./fixtures/compare/${n}.json`, import.meta.url), "utf-8"));
const NAMES = ["flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr", "old-m-os37", "flv-m-os39"];
const docs = NAMES.map(fx);

const VOID = new Set(["br", "img", "input", "meta", "link", "hr", "col", "area", "base", "wbr", "source"]);
// every element closed in order; the self-closing SVG shapes allowed
function wellFormed(html: string): string | null {
  const st: string[] = [];
  const re = /<(\/?)([a-zA-Z][a-zA-Z0-9]*)((?:[^>"']|"[^"]*"|'[^']*')*?)(\/?)>/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(html))) {
    const [, close, tag0, , self] = m;
    const tag = tag0.toLowerCase();
    if (self || VOID.has(tag)) continue;
    if (close) {
      const top = st.pop();
      if (top !== tag) return `</${tag}> closes <${top}> at ${m.index}: ${html.slice(Math.max(0, m.index - 80), m.index + 20)}`;
    } else st.push(tag);
  }
  return st.length ? `unclosed ${st.join(",")}` : null;
}
const text = (h: string) => h.replace(/<[^>]*>/g, " ");

function check(html: string, what: string) {
  assert.equal(wellFormed(html), null, what);
  assert.ok(!/\bNaN\b|\bundefined\b|\bnull\b|\bNone\b|Infinity/.test(text(html)), `${what}: ${(/.{0,60}(NaN|undefined|null|None|Infinity).{0,60}/.exec(text(html)) || [""])[0]}`);
  assert.ok(!/NaN|undefined|Infinity/.test(html), `${what}: in an attribute`);
  const bare = html.replace(/"[^"]*"/g, '""');          // attribute names only, not what the values say
  assert.ok(!/<script|<[^>]*\s(style|on[a-z]+)=|javascript:/i.test(bare), `${what}: CSP`);
}

test("the two-tier comparison (S and M) renders well-formed, with every query and each tier's takeaway", () => {
  const m = compare(docs, NAMES);
  const h = renderCompare(m);
  check(h, "two tiers");
  assert.equal((h.match(/<section class="cmpd-tier"/g) || []).length, 2);
  for (const t of m.tiers) for (const q of t.queries) assert.ok(h.includes(`data-q="${q.id}"`), q.id);
  for (const t of m.tiers) assert.ok(h.includes(t.takeaway.replace(/'/g, "&#x27;")), t.tier);
  // two campaigns whose reports record D-197's timed executions: their panels draw them
  const timed = compare([docs[0], docs[2]], [NAMES[0], NAMES[2]]);
  assert.ok(!queryPanel(timed, 0, "Q3").includes("built before D-197"));
});

test("1, 2 and 4 campaigns, and a report without the D-188/D-189/D-197 fields", () => {
  for (const k of [1, 2, 4]) {
    const ds = [...docs.slice(0, 3), docs[1]].slice(0, k);
    const m = compare(ds, ds.map((_, i) => `c${i}`));
    const h = renderCompare(m);
    check(h, `${k} campaigns`);
    const t = m.tiers[0];
    assert.equal(t.view_pairs.length, k === 1 ? 0 : k === 2 ? 1 : 5);
    assert.equal((h.match(/class="card fcard/g) || []).length, k);
    if (k === 1) assert.ok(!h.includes("every query ranked") && !h.includes("every campaign against"));
  }
  const m = compare(docs, NAMES);
  check(renderCompare(m), "synthetic, two tiers");
  for (const [ti, t] of m.tiers.entries()) for (const q of t.queries) check(queryPanel(m, ti, q.id), `panel ${q.id}`);
  const p = queryPanel(m, 0, "Q1");
  assert.ok((p.match(/<circle [^>]*r="2"/g) || []).length >= 20 && p.includes("built before D-197"));
});

test("values are escaped", () => {
  const evil = JSON.parse(JSON.stringify(docs[0]));
  evil.runs[0].record.name = "<img src=x onerror=alert(1)>";
  evil.catalog.titles.Q1 = '"><svg onload=alert(1)>';
  const m = compare([evil, docs[1]]);
  const h = renderCompare(m) + queryPanel(m, 0, "Q1");
  assert.ok(!h.includes("<img") && !h.includes("<svg onload"));
  check(h, "escaped");
});

test("the renderer can be inlined in a page: no closing script tag and no HTML comment opener in its source", () => {
  const src = readFileSync(new URL("./compare-view.js", import.meta.url), "utf-8");
  assert.ok(!/<\/script/i.test(src) && !src.includes("<!--"));
  assert.ok(!/^\s*import\s/m.test(src));
});

test("safeHtml drops script code but keeps every element of the view", () => {
  const win = new JSDOM("").window as unknown as WindowLike;
  const bad = safeHtml('<img src=x onerror=alert(1)><a href="javascript:alert(1)">y</a><script>alert(1)</script>', win);
  assert.ok(!/onerror|javascript:|<script/i.test(bad), bad);
  const h = renderCompare(compare(docs, NAMES));
  // elements plus their attributes: a dropped data-* or SVG attribute would break the view
  const count = (x: string) => [...new JSDOM(`<main>${x}</main>`).window.document.querySelectorAll("main *")]
    .reduce((n, e) => n + 1 + e.attributes.length, 0);
  assert.equal(count(safeHtml(h, win)), count(h));
});
