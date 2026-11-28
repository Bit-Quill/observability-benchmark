// SPDX-License-Identifier: Apache-2.0
// npm test: node --experimental-strip-types --test (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { buildState, campaignLabel, combinedCommand, controlsOff, orderCampaigns, roundLabel, stripCounts, stripKind, summariesOf, summaryHref, systemLabel, unitOnSide, unitSide } from "./campaigns.ts";

const rows = [
  { id: "d2-smoke-v1", campaign: "smoke-v1", deployment: "d2", status: "ended", started_at: "2026-10-30T00:00:00Z", ended_at: "2026-11-01T00:00:00Z" },
  { id: "d4-quick-v1", campaign: "quick-v1", deployment: "d4", status: "done", last_poll_at: "2026-11-14T00:00:00Z" },
  { id: "d1-smoke-v1", campaign: "smoke-v1", deployment: "d1", status: "running", running: 1, last_poll_at: "2026-11-15T00:00:00Z", started_at: "2026-11-15T00:00:00Z" },
  { id: "d3-full-s-v1", campaign: "full-s-v1", deployment: "d3", status: "ended", ended_at: "2026-11-10T00:00:00Z" },
  { id: "d5-x", campaign: "x", deployment: "d5", status: "running", stale: true, last_poll_at: "2026-11-15T01:00:00Z" },
];

test("current runs first (live running first), then past runs newest first", () => {
  const { current, past } = orderCampaigns(rows);
  assert.deepEqual(current.map((r) => r.id), ["d1-smoke-v1", "d5-x", "d4-quick-v1"]);
  assert.deepEqual(past.map((r) => r.id), ["d3-full-s-v1", "d2-smoke-v1"]);
});

test("each option names the campaign, deployment, status and dates", () => {
  assert.equal(campaignLabel(rows[2]), "smoke-v1 · d1 · running (1 job) · since 2026-11-15");
  assert.equal(campaignLabel(rows[0]), "smoke-v1 · d2 · ended · 2026-10-30 to 2026-11-01");
  assert.equal(campaignLabel(rows[4]), "x · d5 · running · no update");
  assert.equal(campaignLabel({ id: "c1", running: 2 }), "c1 · 2 running");     // a single controller's list
});

test("controls are off for ended runs and engines that do not read the hub", () => {
  assert.match(controlsOff(rows[0], false) || "", /ended/);
  assert.match(controlsOff({ status: "running", controls: false }, false) || "", /does not read/);
  assert.equal(controlsOff({ status: "running", controls: true }, false), null);
  assert.equal(controlsOff(rows[0], true), null);
  assert.equal(controlsOff(undefined, false), null);
});

test("a job whose units are rerun counts as in progress (recovering) in the strip", () => {
  const jobs = [
    { id: "a", phase: "running" },
    { id: "b", phase: "rerunning", recovery: { state: "recovering" } },
    { id: "c", phase: "halted", recovery: { state: "recovering" } },
    { id: "d", phase: "rerunning" },
    { id: "e", phase: "halted" },
    { id: "f", phase: "done" },
  ];
  assert.deepEqual(jobs.map(stripKind), ["running", "recovering", "recovering", "recovering", "halted", "done"]);
  const c = stripCounts(jobs);
  assert.equal(c.in_progress, 4);
  assert.equal(c.recovering, 3);
  assert.equal(c.halted, 1);
});

test("roundLabel: the round of a published round report link", () => {
  assert.equal(roundLabel("reports/c1/merged-p0-xs-v2--round-r1.html"), "r1");
  assert.equal(roundLabel("reports/c1/other.html"), "other.html");
});

test("a ClickStack unit is on the ClickHouse side; a joint unit on both", () => {
  assert.equal(unitSide("r1-TC-SER-01-cs"), "ch");
  assert.equal(unitSide("r1-TC-SER-01-os"), "os");
  assert.ok(unitOnSide("r1-TC-SER-01-cs", "ch") && !unitOnSide("r1-TC-SER-01-cs", "os"));
  assert.ok(unitOnSide("r1-TC-VAL-01-both", "ch") && unitOnSide("r1-TC-VAL-01-both", "os"));
  assert.ok(unitOnSide("r1-TC-SER-01-ch", "ch") && !unitOnSide("r1-TC-SER-01-ch", "os"));
  assert.equal(systemLabel("cs"), "ClickHouse (ClickStack)");
});

test("D-366: the Summary link of a campaign takes only a published summary path", () => {
  assert.equal(summaryHref({ html: "reports/d1-p1-os39-imp1/summary.html" }), "reports/d1-p1-os39-imp1/summary.html");
  assert.equal(summaryHref({ html: "https://example.com/summary.html" }), null);
  assert.equal(summaryHref({ html: "reports/d1-x/../summary.html" }), null);
  assert.equal(summaryHref(null), null);
});

test("D-366: the Summaries list names each multi-campaign summary once, newest first", () => {
  const s1 = { name: "imp1-w2n", html: "reports/d1-a/summary-imp1-w2n.html", built: "2026-11-26T10:00:00Z", campaigns: ["a", "b"] };
  const s1b = { ...s1, html: "reports/d1-b/summary-imp1-w2n.html" };
  const s2 = { name: "all-m", html: "reports/d1-b/summary-all-m.html", built: "2026-11-27T10:00:00Z", campaigns: ["b"] };
  const bad = { name: "x", html: "javascript:alert(1)" };
  const got = summariesOf([{ id: "d1-a", summaries: [s1] }, { id: "d1-b", summaries: [s1b, s2, bad] }, { id: "d1-c" }]);
  assert.deepEqual(got.map((x) => [x.name, x.html]), [["all-m", s2.html], ["imp1-w2n", s1.html]]);
  assert.deepEqual(summariesOf([]), []);
});

test("D-407: build-combined goes to the controller's builder, also for finished campaigns", () => {
  const rs = [
    { id: "d1-a", campaign: "a", deployment: "d1", status: "done", active: false, builder: "d1--build" },
    { id: "d1-b", campaign: "b", deployment: "d1", status: "ended", builder: "d1--build" },
    { id: "d2-c", campaign: "c", deployment: "d2", status: "running", builder: "d2--build" },
  ];
  const ok = combinedCommand(rs, ["d1-a", "d1-b"], "ab-combined");
  assert.equal(ok.key, "d1--build");
  assert.deepEqual(ok.params, { campaigns: ["a", "b"], name: "ab-combined", live: false });
  assert.match(ok.cli, /obench report --combined a b .*--publish ab-combined/);
});

test("D-407: build-combined is refused with the reason and the CLI line", () => {
  const rs = [
    { id: "d1-a", campaign: "a", deployment: "d1", status: "done", builder: "d1--build" },
    { id: "d1-n", campaign: "n", deployment: "d1", status: "done" },
    { id: "d2-c", campaign: "c", deployment: "d2", status: "running", builder: "d2--build" },
  ];
  assert.match(combinedCommand(rs, [], "x").error || "", /tick/);
  assert.match(combinedCommand(rs, ["d1-a", "d1-n"], "x").error || "", /builder is not running/);
  assert.match(combinedCommand(rs, ["d1-a", "d1-n"], "x").cli, /--combined a n/);
  assert.match(combinedCommand(rs, ["d1-a", "d2-c"], "x").error || "", /different controllers/);
  assert.match(combinedCommand(rs, ["d1-a"], "Bad Name").error || "", /name/);
  assert.match(combinedCommand(rs, Array(9).fill("d1-a"), "x").error || "", /at most 8/);
  assert.match(combinedCommand([{ id: "a", builder: "x--build" }, { id: "b", builder: "y--build" }], ["a", "b"], "x").error || "", /different builders/);
});

test("D-407: the build state from the builder's document", () => {
  const doc = {
    entries: [{ nonce: "n1", result: "rejected", reason: "not registered on this controller: z" }, { nonce: "n2", result: "applied" }, { nonce: "n3", result: "applied" }],
    current: { nonce: "n3", state: "building", name: "c" },
    history: [{ nonce: "n2", state: "ready", name: "b", why: "built, checked and published" }],
  };
  assert.deepEqual(buildState(doc, null), { state: "" });
  assert.deepEqual(buildState(doc, "n0"), { state: "queued" });
  assert.equal(buildState(doc, "n1").state, "rejected");
  assert.match(buildState(doc, "n1").reason || "", /not registered/);
  assert.equal(buildState(doc, "n2").state, "ready");
  assert.equal(buildState(doc, "n3").state, "building");
  assert.equal(buildState({ entries: [{ nonce: "n4", result: "applied" }], history: [{ nonce: "n4", state: "failed", why: "timed out" }] }, "n4").state, "failed");
});
