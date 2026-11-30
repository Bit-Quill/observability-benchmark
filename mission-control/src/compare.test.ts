// SPDX-License-Identifier: Apache-2.0
// D-189 parity: compare.ts computes from the shared fixtures (src/fixtures/compare/, written by
// harness/tests/compare_fixtures.py) exactly the comparison obench.report.compare wrote (expected.json): every key
// and text equal, every number within 1e-9 relative (the two runtimes' log and exp may differ in the last bit).
// npm test: node --experimental-strip-types --test (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { compare, pageHtml, workloadsOf } from "./compare.ts";

const NAMES = ["flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr", "old-m-os37", "flv-m-os39"];
const fx = (n: string) => JSON.parse(readFileSync(new URL(`./fixtures/compare/${n}.json`, import.meta.url), "utf-8"));
const docs = NAMES.map(fx);
const expected = fx("expected");

function same(a: any, b: any, path: string) {
  if (typeof a === "number" && typeof b === "number") {
    assert.ok(Math.abs(a - b) <= 1e-9 * Math.max(Math.abs(a), Math.abs(b), 1e-300), `${path}: ${a} != ${b}`);
    return;
  }
  if (a === null || b === null || typeof a !== "object" || typeof b !== "object") {
    assert.equal(a, b, path);
    return;
  }
  assert.equal(Array.isArray(a), Array.isArray(b), path);
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const k of keys) {
    assert.ok(k in a, `${path}.${k} missing from compare.ts`);
    assert.ok(k in b, `${path}.${k} missing from compare.py`);
    same(a[k], b[k], `${path}.${k}`);
  }
}

test("compare.ts gives every number and text of compare.py's comparison of the shared fixtures", () => {
  const got = JSON.parse(JSON.stringify(compare(docs, NAMES)));
  same(got, expected, "model");
});

const REAL = ["S", "M"].flatMap((t) => ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"].map((c) => `${c}-${t}`));

test("compare.ts gives compare.py's comparison of the real-data fixtures too (D-197)", () => {
  const rd = REAL.map((n) => fx(`real/${n}`));
  same(JSON.parse(JSON.stringify(compare(rd, REAL))), fx("expected-real"), "real");
});

test("the downloaded page: the model as JSON with no '<', the renderer inline, nothing from outside", () => {
  const evil = JSON.parse(JSON.stringify(docs[0]));
  evil.runs[0].record.name = "<img src=x onerror=alert(1)></script>";
  const m = compare([evil, docs[1]]);
  const page = pageHtml(m, ".cmpd{}", "export function renderCompare(){}", "");
  const js = /<script type="application\/json" id="cmpd-model">([\s\S]*?)<\/script>/.exec(page)!;
  assert.ok(!js[1].includes("<"));
  assert.deepEqual(JSON.parse(js[1]), JSON.parse(JSON.stringify(m)));
  assert.equal((page.match(/<\/script>/g) || []).length, 2);
  assert.ok(!page.includes("<img") && !/(src|href)="https?:/.test(page));
});

test("D-293: campaigns that sent different ClickHouse texts of Q30/Q32 leave them out of the common set, as compare.py", () => {
  const a = fx("real/flv1-os37-S"), b = fx("real/flv1-os39-nomgr-S");
  const base = compare([a, b], ["A", "B"]).tiers[0];
  assert.ok(base.common.ids.includes("Q30") && base.common.ids.includes("Q32"));
  // the same text everywhere (recorded, or inferred for a report built before D-293): unchanged
  same(JSON.parse(JSON.stringify(compare([{ ...a, ch_text_forms: { Q30: ["D-293"], Q32: ["D-293"] } }, b], ["A", "B"]))),
    JSON.parse(JSON.stringify(compare([a, b], ["A", "B"]))), "same");
  const t = compare([{ ...a, ch_text_forms: { Q30: ["current"], Q32: ["current"] } }, b], ["A", "B"]).tiers[0];
  assert.deepEqual(t.common.ids, base.common.ids.filter((x: string) => x !== "Q30" && x !== "Q32"));
  const rows = Object.fromEntries(t.queries.map((q: any) => [q.id, q]));
  for (const q of ["Q30", "Q32"]) {
    assert.equal(rows[q].common, false);
    assert.ok(rows[q].ch_text_differs.startsWith("ClickHouse text differs (D-293): A sent the D-293 text (Body ILIKE)"));
    assert.ok(t.warnings.some((w: string) => w.startsWith(`${q} left out of the common set: ClickHouse text differs (D-293)`)));
  }
  assert.ok(!("ch_text_differs" in rows[t.common.ids[0]]));
});

test("campaigns of two workloads are never compared on one page (D-309)", () => {
  assert.deepEqual(workloadsOf([{}, { workload: { id: "w2" } }]), ["w1", "w2"]);
  assert.deepEqual(workloadsOf([{ workload: { id: "w2" } }, { workload: { id: "w2" } }]), ["w2"]);
  assert.throws(() => compare([{}, { workload: { id: "w2" } }]), /cannot be compared on one page/);
});
