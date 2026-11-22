// SPDX-License-Identifier: Apache-2.0
// D-189 parity: compare.ts computes from the shared fixtures (src/fixtures/compare/, written by
// harness/tests/compare_fixtures.py) exactly the comparison obench.report.compare wrote (expected.json): every key
// and text equal, every number within 1e-9 relative (the two runtimes' log and exp may differ in the last bit).
// npm test: node --experimental-strip-types --test (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { compare, compareFromHash, hashWithCompare, pageHtml, reason, uniqueNames } from "./compare.ts";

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

test("the fixtures cover what the comparison must handle", () => {
  const m = compare(docs, NAMES);
  assert.deepEqual(m.tiers.map((t: any) => t.tier), ["S", "M"]);
  assert.deepEqual(m.tiers[0].common.ids, ["Q1", "Q2", "Q3", "Q5"]);
  assert.ok(m.tiers[0].warnings.some((w: string) => w.includes("different code trees")));
  assert.ok(m.tiers[1].warnings.some((w: string) => w.includes("manifests differ")));
  assert.ok(m.tiers[1].warnings.some((w: string) => w.startsWith("old-m-os37: its campaign-report.json lacks")));
  assert.equal(m.tiers[1].runs[0].common.lo, null);                 // no per_stack_log_sd: no CI
  assert.ok(m.tiers[0].runs[1].common.lo < m.tiers[0].runs[1].common.geomean);
  assert.equal(m.tiers[0].runs[1].flavour.dedicated_managers, false);
  assert.equal(m.tiers[0].runs[2].flavour.dedicated_managers, true);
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

test("reasons as the concise view words them", () => {
  assert.equal(reason(["answer gate: TC-VAL-02 G-20: empty answers in 2 of 3 literal sets", null]),
    "Too many empty answers: 2 of 3 literal sets returned no rows (G-20, limit 25%). (round 1)");
  assert.equal(reason([]), "Not kept by every round's answer gate.");
});

test("the selection is kept in the URL hash beside the campaign", () => {
  const h = hashWithCompare("#c=d1-a&view=report", ["d1-a", "d2-b"]);
  assert.equal(h, "#c=d1-a&view=compare&cmp=d1-a,d2-b");
  assert.deepEqual(compareFromHash(h), ["d1-a", "d2-b"]);
  assert.deepEqual(compareFromHash("#cmp=ok,Bad_id,../x"), ["ok"]);
  assert.deepEqual(uniqueNames(["a", "a", "b"]), ["a", "a (2)", "b"]);
});
