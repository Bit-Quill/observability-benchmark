// SPDX-License-Identifier: Apache-2.0
// The campaign picker of the account's Mission Control hub (D-109): current runs first (running ones first, then by
// their last engine poll), then past runs newest first. A past run is a campaign whose deployment was torn down: its
// documents are kept in the hub, frozen, and it has no run controls. Plain functions, no React: tested with
// `npm test` (node's test runner).
export type Row = Record<string, any>;

export function orderCampaigns(rows: Row[]): { current: Row[]; past: Row[] } {
  const live = (r: Row) => (r.status === "running" && !r.stale ? 1 : 0);
  const current = rows.filter((r) => r.status !== "ended")
    .sort((a, b) => live(b) - live(a) || String(b.last_poll_at || "").localeCompare(String(a.last_poll_at || "")));
  const past = rows.filter((r) => r.status === "ended")
    .sort((a, b) => String(b.ended_at || "").localeCompare(String(a.ended_at || "")));
  return { current, past };
}

const day = (t: unknown) => (t ? String(t).slice(0, 10) : "-");

// One option of the picker: campaign, deployment, status and dates (fmt formats a time; the default is its date).
export function campaignLabel(r: Row, fmt: (t: any) => string = day): string {
  const status = r.status === "running" && r.running ? `running (${r.running} job${r.running === 1 ? "" : "s"})`
    : r.status || (r.running ? `${r.running} running` : "");
  const dates = r.status === "ended" || r.status === "done" ? `${fmt(r.started_at)} to ${fmt(r.ended_at)}`
    : r.started_at ? `since ${fmt(r.started_at)}` : "";
  return [r.campaign || r.id, r.deployment, status, dates, r.stale ? "no update" : ""].filter(Boolean).join(" · ");
}

// Why the run controls of a campaign are off (null when they are not): it ended, or its engine does not read the
// dashboard's commands. Tunnel mode writes to the controller's local inbox and is never off for this reason.
export function controlsOff(r: Row | undefined, tunnel: boolean): string | null {
  if (tunnel || !r) return null;
  if (r.status === "ended") return "the campaign ended: its data is frozen and it has no run controls";
  if (r.controls === false) return "this campaign's engine does not read commands from this dashboard";
  return null;
}

// The status strip's class of a job. A job whose units are being rerun on its loaded data (engine phase
// `rerunning`, or a recovery record that is recovering) is in progress, as a running job is, and counted apart as
// `recovering`; it was counted nowhere before.
const STOPPED = ["halted", "rejected", "failed_deploy", "teardown_unverified"];

export function stripKind(j: Row): string {
  if (j.history_label) return "history";
  if (j.phase === "done" || j.phase === "pending" || j.phase === "held") return j.phase;
  if (j.phase === "rerunning" || (j.recovery && ["recovering", "unknown"].includes(j.recovery.state))) return "recovering";
  return STOPPED.includes(j.phase) ? "halted" : "running";
}

// counts per class, plus `in_progress` = running + recovering
export function stripCounts(jobs: Row[]): Record<string, number> {
  const c: Record<string, number> = {};
  for (const j of jobs) c[stripKind(j)] = (c[stripKind(j)] || 0) + 1;
  c.in_progress = (c.running || 0) + (c.recovering || 0);
  return c;
}

// The label of a published round report link: merged-<dir>--round-<label>.html -> <label>.
export function roundLabel(href: string): string {
  const m = /--round-([A-Za-z0-9._-]+)\.html$/.exec(href);
  return m ? m[1] : href.split("/").pop() || href;
}

// The Mission Control side of a unit id (r1-TC-SER-01-os, -ch, -cs, -both): the grid has an OpenSearch side and a
// ClickHouse side, and a ClickStack unit (-cs, the ClickStack schema on the same ClickHouse cluster) is on the
// ClickHouse side. A joint unit (-both) is on both.
export function unitSide(unit: string): string {
  const s = unit.slice(unit.lastIndexOf("-") + 1);
  return s === "cs" ? "ch" : s;
}

export function unitOnSide(unit: string, side: string): boolean {
  const s = unitSide(unit);
  return s === side || s === "both";
}

// The name of a system of a test (os, ch, cs) as the panels show it.
export function systemLabel(s: string): string {
  return s === "os" ? "OpenSearch" : s === "cs" ? "ClickHouse (ClickStack)" : "ClickHouse";
}

// D-366: the one-page summaries. A campaign's own summary (campaign document `summary`, reports/<id>/summary.html)
// and the summaries of several campaigns (`summaries` on each campaign row of the list, reports/<id>/summary-<name>.html,
// the same page published under every campaign it covers). Only a path of that form is linked.
const SUMMARY_HREF = /^reports\/[a-z0-9][a-z0-9-]{0,39}\/summary(-[a-z0-9][a-z0-9-]{0,39})?\.html$/;

export function summaryHref(x: Row | null | undefined): string | null {
  const h = x?.html;
  return typeof h === "string" && SUMMARY_HREF.test(h) ? h : null;
}

// The Summaries list: every multi-campaign summary the campaign rows name, once per name (the copy of the first row
// that lists it), newest build first.
export function summariesOf(rows: Row[]): Row[] {
  const seen = new Map<string, Row>();
  for (const r of rows || []) {
    for (const s of r.summaries || []) {
      if (!s?.name || seen.has(s.name) || !summaryHref(s)) continue;
      seen.set(s.name, s);
    }
  }
  return [...seen.values()].sort((a, b) => String(b.built || "").localeCompare(String(a.built || "")));
}

// D-407: the "Build combined summary" command of the Compare view. It goes to the controller's combined-summary
// builder, an always-running service on the controller (not a campaign engine, which exits once its campaign is
// done): the publisher puts its key (`builder`, "<deployment>--build") on every campaign row while the builder runs.
// The ticked campaigns (1 to 8) must share one builder, i.e. run on one controller. Returns the command or why it
// cannot be sent, and the CLI line either way.
export const SUMMARY_NAME = /^[a-z0-9][a-z0-9-]{0,39}$/;
export const COMBINED_MAX = 8;

export function combinedCommand(rows: Row[], sel: string[], name: string):
  { key?: string; params?: Row; error?: string; cli: string } {
  const chosen = sel.map((id) => (rows || []).find((r) => r.id === id)).filter((r): r is Row => !!r);
  const own = chosen.map((r) => String(r.campaign || r.id));
  const cli = `obench report --combined ${own.join(" ") || "<campaign> ..."} --out <dir> --bindings <controller bindings> --publish ${SUMMARY_NAME.test(name) ? name : "<name>"}`;
  if (!chosen.length) return { error: "tick the campaigns to combine", cli };
  if (chosen.length > COMBINED_MAX) return { error: `at most ${COMBINED_MAX} campaigns`, cli };
  if (new Set(chosen.map((r) => r.deployment || "")).size > 1) return { error: "the campaigns run on different controllers; a combined summary covers one controller's campaigns", cli };
  const keys = new Set(chosen.map((r) => r.builder || ""));
  if (keys.has("")) return { error: "the controller's combined-summary builder is not running (it is not listed for every ticked campaign); build it on the controller with the command below", cli };
  if (keys.size > 1) return { error: "the ticked campaigns name different builders", cli };
  if (!SUMMARY_NAME.test(name)) return { error: "name: 1 to 40 of a-z 0-9 '-', starting with a letter or digit", cli };
  return { key: [...keys][0], params: { campaigns: own, name, live: false }, cli };
}

// The state of the last build-combined command sent from this tab, from the builder's document (builds.json):
// "queued" until the builder records it, then "rejected" (with the reason), "building", "ready" or "failed".
export function buildState(doc: Row | null | undefined, nonce: string | null | undefined): { state: string; reason?: string; name?: string } {
  if (!nonce) return { state: "" };
  const e = ((doc?.entries || []) as Row[]).find((x) => x.nonce === nonce);
  if (!e) return { state: "queued" };
  if (e.result !== "applied") return { state: e.result || "rejected", reason: e.reason };
  const all = [doc?.current, ...(((doc?.history || []) as Row[]).slice().reverse())];
  const b = all.find((x) => x && x.nonce === nonce);
  if (!b) return { state: "applied", reason: e.reason };
  return { state: b.state, reason: b.why, name: b.name };
}
