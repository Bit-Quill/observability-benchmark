// SPDX-License-Identifier: Apache-2.0
// D-189 parity: compare.ts computes from the shared fixtures (src/fixtures/compare/, written by
// harness/tests/compare_fixtures.py) exactly the comparison obench.report.compare wrote (expected.json): every key
// and text equal, every number within 1e-9 relative (the two runtimes' log and exp may differ in the last bit).
// npm test: node --experimental-strip-types --test (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { compare, compareFromHash, flavour, hashWithCompare, pageHtml, reason, runLabels, takeaway, uniqueNames, workloadsOf } from "./compare.ts";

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

test("D-253: a direct interval with 1 and a normalised one without says both, as compare.py (test_d253_pair_title.py)", () => {
  const runs = ["OS 3.7", "OS 3.9, no dedicated managers", "OS 3.9, dedicated managers"].map((label) => ({ label, failures: [] }));
  const t: any = { tier: "S", ch_name: "ClickStack", runs, view_pairs: [[1, 0], [2, 0], [2, 1]], pairs: [
    { x: 1, y: 0, os: 1.0335, os_lo: 1.0063, os_hi: 1.0616, normalised: 1.0362, normalised_lo: 0.9960, normalised_hi: 1.0781 },
    { x: 2, y: 0, os: 0.5, os_lo: 0.48, os_hi: 0.52, normalised: 0.5, normalised_lo: 0.49, normalised_hi: 0.51 },
    { x: 2, y: 1, os: 1.018, os_lo: 0.9921, os_hi: 1.0444, normalised: 1.059, normalised_lo: 1.0271, normalised_hi: 1.0934 }] };
  assert.equal(takeaway(t), "On tier S, OS 3.9, no dedicated managers is 3% slower than OS 3.7 (direct; normalised by ClickStack the same "
    + "within spread); OS 3.9, dedicated managers is 2.0\u00d7 faster than OS 3.7; OS 3.9, dedicated managers is the "
    + "same within measurement spread as OS 3.9, no dedicated managers (95% CI 0.992-1.044; normalised by "
    + "ClickStack 6% slower, 95% CI 1.027-1.093)");
  t.pairs[2] = { ...t.pairs[2], normalised: 0.8, normalised_lo: 0.7, normalised_hi: 0.9 };
  assert.ok(takeaway(t).endsWith(" (95% CI 0.992-1.044; normalised by ClickStack 1.2\u00d7 faster, 95% CI 0.700-0.900)"));
  t.pairs[2] = { ...t.pairs[2], normalised_lo: null, normalised_hi: null };
  assert.ok(takeaway(t).endsWith(" (95% CI 0.992-1.044)"));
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

test("D-346: campaigns that sent different ClickHouse orders of a newest-N text leave it out of the common set, as compare.py", () => {
  const a = fx("real/flv1-os37-S"), b = fx("real/flv1-os39-nomgr-S");
  const base = compare([a, b], ["A", "B"]).tiers[0];
  // a report built after D-346 that sent the sort key's order for Q6, against one built before it (earlier form)
  const now = { ...a, ch_text_forms: { Q30: ["D-293"], Q32: ["D-293"], Q6: ["current"] }, ch_text_decisions: ["D-293", "D-346"] };
  const t = compare([now, b], ["A", "B"]).tiers[0];
  const rows = Object.fromEntries(t.queries.map((q: any) => [q.id, q]));
  if (base.common.ids.includes("Q6")) assert.deepEqual(t.common.ids, base.common.ids.filter((x: string) => x !== "Q6"));
  assert.equal(rows["Q6"].ch_text_differs,
    "ClickHouse text differs (D-346): A sent the D-346 text (the sort key's order); B sent the text before D-346 (ORDER BY Timestamp)");
  assert.ok(!("ch_text_differs" in (rows["Q30"] || {})));
});

test("D-299: the logs layout tells two campaigns of one version apart, as compare.py", () => {
  const doc = (rid: string, lay: string | null) => ({ runs: [{ run_id: rid }], systems: {
    hardware: { [rid]: { os: { masters: { count: 3 } }, region: "r", az_id: "a" } },
    versions: { [rid]: { os_version_number: "3.9.0" } },
    ...(lay ? { os_logs_layout: { [rid]: { layout: lay } } } : {}) } });
  const fs = [flavour(doc("x", "single")), flavour(doc("y", "daily"))];
  assert.equal(fs[0].logs_layout, "single");
  assert.ok(fs[1].label.endsWith("; logs: one index per day"));
  assert.deepEqual(runLabels(fs.map((f, i) => ({ flavour: f, name: "ab"[i] }))).map((x) => x[1]), ["3.9 own single", "3.9 own daily"]);
  const old = flavour(doc("z", null));
  assert.equal(old.logs_layout, undefined);
  assert.ok(!old.label.includes("logs:"));
});

test("campaigns of two workloads are never compared on one page (D-309)", () => {
  assert.deepEqual(workloadsOf([{}, { workload: { id: "w2" } }]), ["w1", "w2"]);
  assert.deepEqual(workloadsOf([{ workload: { id: "w2" } }, { workload: { id: "w2" } }]), ["w2"]);
  assert.throws(() => compare([{}, { workload: { id: "w2" } }]), /cannot be compared on one page/);
});
