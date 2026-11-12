// SPDX-License-Identifier: Apache-2.0
// Data access and formatting shared by the views. The dashboard only reads the precomputed JSON documents under
// api/ (written by the controller's publisher); it has no write path of any kind.
import { useEffect, useState } from "react";

export const POLL_MS = 30_000;

// The campaign the dashboard shows: `#c=<id>` in the URL, else the publisher's default (most recently active).
export function campaignFromUrl(): string | null {
  const m = window.location.hash.match(/[#&]c=([a-z0-9-]{1,40})/);
  return m ? m[1] : null;
}
export function setCampaignInUrl(id: string) {
  window.location.hash = `c=${id}`;
}

// Stale when older than 2 poll intervals of the engine (default 60 s).
export function staleSince(at: string | null | undefined, pollS: number | undefined, now: number): string | null {
  const t = toDate(at)?.getTime();
  if (!t) return "never";
  return now - t > 2 * 1000 * (pollS || 60) ? at! : null;
}
const VAN = "America/Vancouver";

export type Doc = Record<string, any>;

// A campaign.json of an older publisher has no `vocab`, `jobs[].actions` or `run_id`: the dashboard then uses the
// client-side rules it had before those were published. The published values decide whenever they are present.
export const LEGACY_STOPPED = ["halted", "rejected", "failed_deploy", "teardown_unverified"];
export const LEGACY_FINAL = ["done", "invalid", "failed", "skipped", "stopped"];
export function stoppedPhases(c: Doc | null | undefined): string[] {
  return (c?.vocab?.stopped as string[] | undefined) || LEGACY_STOPPED;
}
export function finalStatuses(c: Doc | null | undefined): string[] {
  return (c?.vocab?.final as string[] | undefined) || LEGACY_FINAL;
}
// a run's id from its start time, the rule of the publisher (vocab.run_id)
export function runIdFrom(started: string | null | undefined): string | null {
  return started ? "run-" + String(started).replace(/[-:]/g, "").slice(0, 15) : null;
}
export function jobRunId(j: Doc): string | null {
  return j.run_id ?? runIdFrom(j.run_started);
}
// the commands a job accepted under the client-side rules (teardown is no longer a command)
export function legacyActions(j: Doc): string[] {
  const a: string[] = [];
  if (j.kind === "quick") {
    if (["done", "pending"].includes(j.phase) || j.held) a.push("start-campaign");
    a.push("run-test");
    if (j.phase === "running") a.push("stop");
  } else if (["round", "tuned_round", "repro", "tune"].includes(j.kind)) {
    if (j.phase === "running") a.push("stop");
    if (["running", "halted"].includes(j.phase)) a.push("restart");
  }
  a.push(j.held || j.phase === "held" ? "release" : "hold");
  return a;
}

export function useDoc(name: string | null): { data: Doc | null; error: string | null; fetchedAt: number | null } {
  const [data, setData] = useState<Doc | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [fetchedAt, setFetchedAt] = useState<number | null>(null);
  useEffect(() => {
    let live = true;
    setData(null);
    if (!name) return () => { live = false; };
    const load = () =>
      fetch(`api/${name}`, { cache: "no-store", credentials: "same-origin" })
        .then((r) => {
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          return r.json();
        })
        .then((d) => {
          if (!live) return;
          setData(d);
          setError(null);
          setFetchedAt(Date.now());
        })
        .catch((e) => live && setError(String(e.message || e)));
    load();
    const t = setInterval(load, POLL_MS);
    return () => {
      live = false;
      clearInterval(t);
    };
  }, [name]);
  return { data, error, fetchedAt };
}

export function toDate(v: string | number | null | undefined): Date | null {
  if (v === null || v === undefined || v === "") return null;
  if (typeof v === "number") return new Date(v < 1e12 ? v * 1000 : v);
  const d = new Date(v.endsWith("Z") || v.includes("+") ? v : v + "Z");
  return isNaN(d.getTime()) ? null : d;
}

const vanFmt = new Intl.DateTimeFormat("en-CA", {
  timeZone: VAN, weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
});

export function van(v: string | number | null | undefined): string {
  const d = toDate(v);
  return d ? vanFmt.format(d) : "-";
}
export function utc(v: string | number | null | undefined): string {
  const d = toDate(v);
  return d ? d.toISOString().replace(".000", "").replace("T", " ").replace("Z", " UTC") : "";
}

export function ago(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 90) return `${s} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  return `${(s / 3600).toFixed(1)} h ago`;
}

export function num(v: any, digits = 0): string {
  if (v === null || v === undefined || Number.isNaN(v)) return "-";
  return Number(v).toLocaleString("en-US", { maximumFractionDigits: digits, minimumFractionDigits: 0 });
}

// Known, expected outcomes that are not failures. Shown next to the data they explain.
export const EXPECTED: Record<string, string> = {
  cold: "Cold-cache test not run: rebooting managed OpenSearch nodes is not possible on this topology, so the cold variant is skipped on both engines by design.",
  QA11: "Query A11 is unsupported on one engine (a PPL command the Optimized engine does not offer); it is excluded from scoring on both sides.",
  QB11: "Query B11 is unsupported on one engine; it is excluded from scoring on both sides.",
  topn: "Top-N results are approximate on OpenSearch: the shard bucket oversampling factor is fixed at 1.5, so answers are compared with a stated tolerance.",
  joins: "Join queries are not scored at full size (tier M); they are run on the small tier only.",
  interim: "Interim, not final: these numbers come from units archived so far. They become final only when the round's gates pass and the job is done.",
};
