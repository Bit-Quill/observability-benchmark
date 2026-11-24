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
const vanShort = new Intl.DateTimeFormat("en-CA", { timeZone: VAN, hour: "2-digit", minute: "2-digit", hour12: false });

export function van(v: string | number | null | undefined): string {
  const d = toDate(v);
  return d ? vanFmt.format(d) : "-";
}
export function vanHM(d: Date | number): string {
  return vanShort.format(typeof d === "number" ? new Date(d) : d);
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

export function bytes(v: any): string {
  if (v === null || v === undefined) return "-";
  const u = ["B/s", "KB/s", "MB/s", "GB/s"];
  let x = Number(v);
  let i = 0;
  while (x >= 1000 && i < u.length - 1) {
    x /= 1000;
    i++;
  }
  return `${x.toFixed(x < 10 ? 1 : 0)} ${u[i]}`;
}

export type PhaseKind = "success" | "error" | "warning" | "in-progress" | "pending" | "stopped" | "info" | "loading";
export function phaseStatus(p: string | undefined): PhaseKind {
  switch (p) {
    case "done":
      return "success";
    case "halted":
    case "rejected":
    case "failed_deploy":
    case "teardown_unverified":
      return "error";
    case "queued":
    case "waiting_input":
    case "recovering":
    case "held":
    case "unknown":
      return "warning";
    case "stopped":
      return "stopped";
    case "running":
    case "archiving":
    case "tearing_down":
      return "in-progress";
    case "deploying":
    case "checking":
    case "preparing":
      return "loading";
    case "ready":
      return "info";
    default:
      return "pending";
  }
}

// Known, expected outcomes that are not failures. Shown next to the data they explain.
export const EXPECTED: Record<string, string> = {
  cold: "Cold-cache test not run: rebooting managed OpenSearch nodes is not possible on this topology, so the cold variant is skipped on both engines by design.",
  Q25: "Runs before D-292: query Q25 was unsupported on one engine (match_phrase inside eval, which the Optimized engine refuses) and was not timed on either side. Its text now uses LIKE on LOWER(body).",
  Q36: "Runs before D-292: query Q36 was unsupported on one engine (spath without a path adds no field) and was not timed on either side. Its text now names the path.",
  topn: "Top-N results are approximate on OpenSearch: the shard bucket oversampling factor is fixed at 1.5, so answers are compared with a stated tolerance.",
  joins: "Join queries are not scored at full size (tier M); they are run on the small tier only.",
  interim: "Interim, not final: these numbers come from units archived so far. They become final only when the round's gates pass and the job is done.",
};
