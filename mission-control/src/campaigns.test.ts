// SPDX-License-Identifier: Apache-2.0
// npm test: node --experimental-strip-types --test (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { combinedCommand, controlsOff, orderCampaigns, stripCounts, stripKind, summaryHref, systemLabel, unitOnSide, unitSide } from "./campaigns.ts";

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
