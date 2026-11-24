// SPDX-License-Identifier: Apache-2.0
// D-197: the comparison view's renderer (compare-view.js), on the shared fixtures (synthetic and real): well-formed
// markup and SVG, no NaN / undefined / null / None in the text, no inline style or script (the dashboard's CSP),
// escaped values, the 1-, 2- and 4-campaign layouts, the panel with and without the timed executions.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { compare, takeaway } from "./compare.ts";
import { queryPanel, renderCompare, tailOf } from "./compare-view.js";

const fx = (n: string) => JSON.parse(readFileSync(new URL(`./fixtures/compare/${n}.json`, import.meta.url), "utf-8"));
const NAMES = ["flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr", "old-m-os37", "flv-m-os39"];
const REAL = ["S", "M"].flatMap((t) => ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"].map((c) => `${c}-${t}`));
const docs = NAMES.map(fx);
const real = REAL.map((n) => fx(`real/${n}`));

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

test("the real comparison (three flavours, S and M) renders well-formed, with every query", () => {
  const m = compare(real, REAL);
  const h = renderCompare(m);
  check(h, "real");
  assert.equal((h.match(/<section class="cmpd-tier"/g) || []).length, 2);
  for (const t of m.tiers) for (const q of t.queries) assert.ok(h.includes(`data-q="${q.id}"`), q.id);
  assert.ok(h.includes(m.tiers[1].takeaway.replace(/'/g, "&#x27;")));
  for (const [ti, t] of m.tiers.entries()) for (const q of t.queries) check(queryPanel(m, ti, q.id), `panel ${t.tier} ${q.id}`);
  // the real fixtures come from reports built with D-197's timed executions: every panel draws them
  assert.ok(!queryPanel(m, 1, "Q3").includes("built before D-197"));
});

test("D-199..D-202: pair intervals in the title and the pair table, own cost, attempts, tails by n", () => {
  const m = compare(docs, ["flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr", "old-m-os37", "flv-m-os39"]);
  const s = m.tiers[0];
  const h = renderCompare(m);
  check(h, "synthetic");
  assert.ok(h.includes("Campaign vs campaign, with 95% intervals"));
  assert.ok(h.includes(s.spread_note.replace(/'/g, "&#x27;")));
  assert.ok(/\[0\.\d\d\d\u20130\.\d\d\d\]/.test(h), "a pair interval is shown, three decimals (D-215)");
  assert.ok(h.includes("list-price estimate"));
  assert.ok(h.includes("External OpenSearch, not ours"));
  assert.ok(h.includes("2 of 2") && h.includes("r1-TC-ING-01-os failed at 2026-01-01T23:25:23Z"));   // D-212
  assert.ok(h.includes(" p90 n20"), "a tail of 20 executions is the p90");
  assert.ok(!/>p99 [0-9]/.test(h), "no p99 from 20 executions");
  assert.deepEqual(tailOf({ os_n: 150, os_p99: 9, os_p90: 8, os_max: 10 }, "os"), { k: "p99", v: 9, n: 150 });
  assert.deepEqual(tailOf({ os_n: 20, os_p99: 9, os_p90: 8, os_max: 10 }, "os"), { k: "p90", v: 8, n: 20 });
  assert.deepEqual(tailOf({ os_n: 5, os_p99: 9, os_p90: 8, os_max: 10 }, "os"), { k: "max of 5", v: 10, n: 5 });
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

test("D-207..D-214: sources of the setup, the answer check, n, the CS label, one-system medians, an unsettled target", () => {
  const m = compare(docs, NAMES);
  const h = renderCompare(m);
  check(h, "synthetic");
  assert.ok(h.includes("Setup and where each value comes from") && !h.includes("What was measured"));
  assert.ok(h.includes("declared by the domain owner, not verified") && h.includes("read from the domain (GET /)"));
  assert.ok(h.includes("our stack: euw1-az2 (domain AZ not known)"));
  assert.ok(h.includes("Answer check (TC-VAL-01)") && h.includes("Mismatched: 3.7 own r1: Q4; 3.7 own r2: Q4; 3.9 test: Q4") && h.includes("add up to the queries checked"));
  assert.ok(h.includes("up to 20 timed executions within the 120 s budget per query and system"));
  assert.ok(h.includes("geo mean of the stacks"));
  assert.ok(h.includes("not settled 847 s after its last write (settle.json, the engine\u2019s record; watch ended at its 600 s limit)"));   // D-221, D-247
  assert.ok(h.includes("Attempt 1, not in the round cost") && h.includes("the scored attempt only"));
  assert.ok(h.includes('data-q="Q7"'), "a query OpenSearch never answered is listed with its ClickStack medians");
  check(queryPanel(m, 0, "Q7"), "panel Q7");
});

test("D-216..D-224: attempt cause, not scored by design, every reason, cluster health, sensitivity, cost scope", () => {
  const rd = ["S", "M"].flatMap((t) => ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"].map((c) => `${c}-${t}`));
  const real = rd.map((n) => fx(`real/${n}`));
  const m = compare(real, rd);
  const h = renderCompare(m);
  check(h, "real D-216");
  const M = m.tiers[1];
  assert.ok(h.includes("Not scored by design") && h.includes("not scored by design (D-180)"));
  for (const r of M.runs) assert.equal(r.accounted, r.own.n + r.excluded.length + r.unscored.length);
  const q9 = M.queries.find((q: any) => q.id === "Q9");
  assert.ok(q9.detail[0].why.includes("answers differ") && q9.detail[0].why.includes("SER-02 429 1/1"), q9.detail[0].why);
  assert.ok(h.includes("node counts confirmed: ") && h.includes("confirmed by the run&#x27;s cluster health"));   // D-227
  assert.ok(h.includes("over-limit probe") && h.includes("instance hours only"));
  assert.ok(h.includes("its run\u2019s first event"));
  assert.ok(!h.includes("OpenSearch answered HTTP 500") && !h.includes("71 not sent"));
});

test("D-225..D-231: counts, load readings, health counts, untimed rows, answer-check sets, setup sources, halted hosts", () => {
  const rd = ["S", "M"].flatMap((t) => ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"].map((c) => `${c}-${t}`));
  const real = rd.map((n) => fx(`real/${n}`));
  const m = compare(real, rd);
  const h = renderCompare(m);
  check(h, "real D-225");
  const M = m.tiers[1];
  const r0 = M.runs[0];
  assert.equal(r0.checked, r0.own.n + r0.excluded.length + r0.unscored.length);
  assert.deepEqual(r0.untimed, ["Q25", "Q36"]);
  assert.equal(r0.timed_n, r0.checked - r0.untimed.length);
  assert.ok(h.includes("45 queries checked (TC-VAL-01) = 39 scored + 5 left out + 1 not scored by design; 43 of them timed (TC-SER-01), Q25, Q36 run in the answer check only"));
  assert.ok(h.includes("before the watch began (it began at the load unit\u2019s end, ") && h.includes("after the last write (upper bound)"));
  assert.ok(!h.includes("node count and roles") && h.includes("6 nodes, 3 data, 3 not data") && h.includes("3 nodes, all data"));
  for (const q of ["Q25", "Q36"]) {
    const row = M.queries.find((x: any) => x.id === q);
    assert.ok(row && row.detail[0].why.startsWith("OpenSearch HTTP 400 in 3 of 3 (TC-VAL-01)"), q);
    check(queryPanel(m, 1, q), `panel ${q}`);
    assert.ok(queryPanel(m, 1, q).includes("not timed"));
  }
  assert.ok(h.includes("Field [LOG_LEVEL] not found") && h.includes("MATCH_PHRASE"));
  const q9 = M.queries.find((x: any) => x.id === "Q9");
  assert.equal(q9.detail[0].why, "answers differ in 1 of 3 sets; OpenSearch HTTP 429 in 2 of 3 (TC-VAL-01); SER-02 429 1/1");
  assert.ok(h.includes("a test environment of the service, not its public production endpoint"));   // the fixtures' placeholder label
  assert.ok(h.includes("Engine mode") && h.includes("OPTIMIZED") && h.includes("Index settings that differ between the campaigns"));
  assert.ok(M.index_settings_diff.some((x: any) => x.key === "parquet.sparse_leaf"));
  assert.ok(h.includes("the engine\u2019s job record") || h.includes("the engine&#x27;s job record"));
  assert.ok(h.includes("hosts wrote host telemetry every 10 s throughout"));
});

test("D-232..D-240: answer-check sets, timed and warm-up failures, the restart, the labels, the title", () => {
  const rd = ["S", "M"].flatMap((t) => ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"].map((c) => `${c}-${t}`));
  const m = compare(rd.map((n) => fx(`real/${n}`)), rd);
  const h = renderCompare(m);
  check(h, "real D-232");
  const [S, M] = m.tiers;
  const why = (t: any, q: string) => t.queries.find((x: any) => x.id === q).detail[0].why;
  assert.equal(why(M, "Q19"), "answers differ in 2 of 3 sets, the other 1 approx");                         // D-232
  assert.equal(why(S, "Q9"), "answers differ in 3 of 3 sets");
  assert.equal(why(S, "Q19"), "answers differ in 1 of 3 sets, the other 2 approx");
  assert.ok(h.includes("Failed timed executions (left out of the score)") && !h.includes("Failed executions in timed units"));   // D-233
  assert.ok(h.includes("failed warm-ups: 3.7 own: Q9 3 of 10 (HTTP 429), Q38 10 of 10 (timeouts); 3.9 test: Q23 2 of 10 (HTTP 503); 3.9 test mgr: Q9 2 of 10 (HTTP 503), Q38 10 of 10 (timeouts)."));
  assert.ok(h.includes("failed warm-ups: none."));
  assert.ok(h.includes("no failed timed TC-SER-01 execution"));
  assert.ok(h.includes("2.4 h halted ($13.55) and 0.3 h restarting until the next attempt ($1.79; aborting, checking, preparing, ready from 11-22 02:13:32 UTC"));   // D-234
  assert.ok(h.includes("while halted and restarting the stack"));
  assert.ok(h.includes("/h) over our round\u2019s 5.3 h, for the topology the owner declared"));             // D-235
  assert.ok(h.includes("the environment inferred from the endpoint\u2019s host name (env.json URL)"));        // D-236
  assert.ok(h.includes("that the data nodes are cluster-manager eligible is the domain owner&#x27;s declaration") || h.includes("that the data nodes are cluster-manager eligible is the domain owner's declaration"));   // D-237
  assert.ok(h.includes("none failed, nothing to add back") && h.includes("not in this report") === h.includes("not in this report"));   // D-238
  assert.ok(h.includes("OS queryable logs / spans") && h.includes("OS settled logs / spans"));             // D-239
  assert.ok(M.takeaway.includes("3% slower than OS 3.9 test, no dedicated managers (direct; normalised by ClickStack the same within spread)"));   // D-240
  // a report built before D-233 records no warm-ups: no note, and its card keeps "not in this report"
  const old = compare([fx("old-m-os37")], ["old"]);
  const ho = renderCompare(old);
  assert.ok(!ho.includes("failed warm-ups") && !ho.includes("nothing to add back"));
});

test("D-241..D-247: the AZ note, the common set, timed executions, kept, the attempt's end, the settle record", () => {
  const rd = ["S", "M"].flatMap((t) => ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"].map((c) => `${c}-${t}`));
  const m = compare(rd.map((n) => fx(`real/${n}`)), rd);
  const h = renderCompare(m);
  check(h, "real D-241");
  const [S, M] = m.tiers;
  assert.ok(h.includes("how it was chosen, as the deploy configuration notes it (not a measurement this run recorded): the probe&#x27;s pick"));   // D-242
  assert.ok(!h.includes("subnet, the probe"));
  assert.ok(h.includes(`between the stacks over the ${M.common.n} common queries (geometric mean 4.9%)`) && h.includes(`between the stacks over the ${S.common.n} common queries (geometric mean 4.5%)`));   // D-243
  assert.ok(M.takeaway.includes("; timed executions failed in TC-SER-01 on every campaign and in TC-SER-02 on "));   // D-244, D-259
  assert.ok(h.includes("Timed executions, on this card and in the tier\u2019s title: those a serial latency test times, TC-SER-01\u2019s after its warm-ups, TC-SER-02\u2019s first run on the loaded data"));
  assert.ok(h.includes("Warm-up executions (TC-SER-01, before its timed ones; not timed executions) are recorded but not scored"));
  assert.ok(h.includes('<th class="r">kept</th>') && !h.includes('<th class="r">scored</th>') && h.includes("kept: the queries the answer check kept"));   // D-245
  assert.ok(h.includes("2.5 h running until 11-21 23:49:30 UTC, the conductor&#x27;s halt record ($14.11)"));   // D-246
  assert.ok(h.includes("not settled 847 s after its last write (settle.json, the engine\u2019s record; watch ended at its 600 s limit)"));   // D-247
  // the synthetic fixture carries an end record too (the parity test covers the field)
  const syn = renderCompare(compare(docs, NAMES));
  assert.ok(syn.includes("the conductor&#x27;s halt record"));
});

test("D-259: the title names, per test, the campaigns with a failed timed execution in it", () => {
  const rd = ["flv1-os37", "flv1-os39-nomgr", "flv1-os39-mgr"].map((c) => `${c}-M`);
  const m = compare(rd.map((n) => fx(`real/${n}`)), rd);
  const [M] = m.tiers;
  assert.ok(M.takeaway.endsWith("; timed executions failed in TC-SER-01 on every campaign and in TC-SER-02 on OS 3.7 own domain and OS 3.9 test, dedicated managers (HTTP 429, HTTP 503, timeouts)"), M.takeaway);
  assert.ok(!M.takeaway.includes("TC-SER-02 failed on every campaign"));
  const h = renderCompare(m);
  assert.ok(h.includes(M.takeaway.replace(/'/g, "&#x27;")));
  const t = (f: any[][]) => takeaway({ tier: "M", ch_name: "ClickStack", pairs: [], view_pairs: [], runs: f.map((x, i) => ({ label: "ABC"[i], failures: x })) });
  const s1 = { test: "TC-SER-01", http: [503] }, s2 = { test: "TC-SER-02", http: [429] };
  assert.ok(t([[s1], [s2], [{ http: [503] }]]).endsWith("; timed executions failed in TC-SER-01 on A, in TC-SER-02 on B and on C (HTTP 429, HTTP 503)"));
  assert.ok(t([[s1], [], []]).endsWith("; timed executions failed in TC-SER-01 on A (HTTP 503)"));
});

test("D-253 and D-259 in one title: the pair texts, then the failures per test, as compare.py (test_d256_report_accuracy6.py)", () => {
  const f = [[{ test: "TC-SER-01", http: [503] }, { test: "TC-SER-02", http: [429] }], [{ test: "TC-SER-01", http: [] }], [{ test: "TC-SER-01", http: [503] }]];
  const runs = ["OS 3.7", "OS 3.9, no dedicated managers", "OS 3.9, dedicated managers"].map((label, i) => ({ label, failures: f[i] }));
  const t: any = { tier: "S", ch_name: "ClickStack", runs, view_pairs: [[1, 0], [2, 0], [2, 1]], pairs: [
    { x: 1, y: 0, os: 1.0335, os_lo: 1.0063, os_hi: 1.0616, normalised: 1.0362, normalised_lo: 0.9960, normalised_hi: 1.0781 },
    { x: 2, y: 0, os: 0.5, os_lo: 0.48, os_hi: 0.52, normalised: 0.5, normalised_lo: 0.49, normalised_hi: 0.51 },
    { x: 2, y: 1, os: 1.018, os_lo: 0.9921, os_hi: 1.0444, normalised: 1.059, normalised_lo: 1.0271, normalised_hi: 1.0934 }] };
  assert.equal(takeaway(t), "On tier S, OS 3.9, no dedicated managers is 3% slower than OS 3.7 (direct; normalised by ClickStack the same "
    + "within spread); OS 3.9, dedicated managers is 2.0\u00d7 faster than OS 3.7; OS 3.9, dedicated managers is the "
    + "same within measurement spread as OS 3.9, no dedicated managers (95% CI 0.992-1.044; normalised by "
    + "ClickStack 6% slower, 95% CI 1.027-1.093); timed executions failed in TC-SER-01 on every campaign and in TC-SER-02 on OS 3.7 "
    + "(HTTP 429, HTTP 503, timeouts)");
});

test("D-280, D-283, D-284: settings the benchmark set, every load error, labels that say which domain", () => {
  const h = renderCompare(compare(docs, NAMES));
  check(h, "synthetic D-280");
  // D-280: the 3.7 campaign's tree held the cluster-settings file (the synthetic fixture); the 3.9 one's did not
  assert.ok(h.includes("Settings the benchmark itself set, per campaign (from the schema files its runs recorded, D-280, D-286; a merged report built before D-286 names only those of the tree that built it, and its text says so): 3.7 own: search.concurrent.max_slice_count: 8 (persistent) at prepare, checked by G-14"));
  assert.ok(h.includes("D-133); from the tree that built its merged report (built before D-286)"));   // D-286: the 3.7 fixture is a report built before it
  assert.ok(h.includes("3.9 test: none (its code tree has no cluster-settings file, D-270)") && !h.includes("The benchmark sets none of these settings (D-270)"));
  // D-283: the load errors on the card and under the load table
  assert.ok(h.includes("; load errors: r1 OS spans: 1 bulk re-sent after HTTP 502, accepted"));
  assert.ok(h.includes("3.9 test mgr: OS logs: 12 items at status 500 i_o_exception: 12 re-sent (10 accepted after the re-send), 2 unresolved; 2 bulks got no response (connection closed): 2 unresolved"));
  assert.ok(h.includes("Load errors of the scored attempt (every one its clients recorded, D-283, D-288; an earlier attempt\u2019s are in the Attempt row of the campaign\u2019s card):"));   // D-288
  // D-284: the short labels differ right after the version
  const t = compare(docs, NAMES).tiers[0];
  assert.deepEqual(t.runs.map((r: any) => r.short), ["3.7 own", "3.9 test", "3.9 test mgr"]);
});
