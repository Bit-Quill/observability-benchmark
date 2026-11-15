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
