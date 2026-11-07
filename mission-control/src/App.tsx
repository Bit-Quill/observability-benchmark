// SPDX-License-Identifier: Apache-2.0
// Mission Control v2: one dense screen (header strip, Gantt, test x job matrix, event feed) with drill-down in a
// split panel. Read-only; data from the publisher's precomputed JSON documents.
import { useEffect, useMemo, useState } from "react";
import { applyDensity, Density } from "@cloudscape-design/global-styles";
import AppLayout from "@cloudscape-design/components/app-layout";
import SplitPanel from "@cloudscape-design/components/split-panel";
import Popover from "@cloudscape-design/components/popover";
import { ago, Doc, num, toDate, useDoc, utc, van } from "./data";
import { Panel, Sel } from "./views/Panel";
import { Gantt } from "./views/Gantt";
import { columns, Matrix } from "./views/Matrix";

applyDensity(Density.Compact);

function rel(ms: number) {
  const h = ms / 3600_000;
  if (Math.abs(h) < 1) return `in ${Math.max(0, Math.round(ms / 60_000))} min`;
  return h < 48 ? `in ${h.toFixed(h < 10 ? 1 : 0)} h` : `in ${(h / 24).toFixed(1)} days`;
}

export function progressOf(j: Doc): number {
  if (j.phase === "done") return 1;
  if (j.units) return Math.min(1, (j.units_done || 0) / j.units);
  return 0;
}

function Strip({ c, now }: { c: Doc | null; now: number }) {
  if (!c) return <div className="strip">Loading</div>;
  const jobs: Doc[] = c.jobs || [];
  const w = jobs.map((j) => ({ id: j.id, w: Number(j.estimate_h) || 1, p: progressOf(j) }));
  const tw = w.reduce((a, x) => a + x.w, 0) || 1;
  const pct = (100 * w.reduce((a, x) => a + x.w * x.p, 0)) / tw;
  const etas = jobs.map((j) => ({ id: j.id, t: toDate(j.eta_utc)?.getTime() })).filter((x) => x.t) as { id: string; t: number }[];
  const cp: Doc = c.campaign_eta || {};
  const cpT = toDate(cp.eta_utc)?.getTime();
  const counts: Record<string, number> = {};
  for (const j of jobs) {
    const k = j.phase === "done" ? "done" : j.phase === "pending" ? "pending" : ["halted", "rejected", "failed_deploy", "teardown_unverified"].includes(j.phase) ? "halted" : "running";
    counts[k] = (counts[k] || 0) + 1;
  }
  const rate = (c.stacks || []).filter((s: Doc) => !s.down).reduce((a: number, s: Doc) => a + (s.usd_per_h || 0), 0);
  const gen = toDate(c.publisher?.generated)?.getTime();
  const eng = toDate(c.engine_checked)?.getTime();
  const age = gen ? now - gen : Infinity;
  const eage = eng ? now - eng : Infinity;
  const alerts: Doc[] = c.alerts || [];
  return (
    <div className="strip">
      <span><b>{c.campaign}</b></span>
      <Popover triggerType="text" size="large" header="Overall progress" content={<div className="mono">
        {"progress = sum(estimate_h x fraction done) / sum(estimate_h)\nfraction done = units done / units (running), 1 (done), 0 (not started)\n\n"}
        {w.map((x) => `${x.id.padEnd(10)} ${String(x.w).padStart(4)} h  ${(100 * x.p).toFixed(0).padStart(3)}%  share ${(100 * x.w / tw).toFixed(1)}%`).join("\n")}</div>}>
        <span><span className="k">progress</span><b>{pct.toFixed(1)}%</b></span>
      </Popover>
      <Popover triggerType="text" size="large" header="Campaign ETA (input for the final report complete)" content={<div className="mono">
        {`end of the critical path: ${(cp.path || []).join(" -> ") || "-"}\nbasis (${cp.job || "-"}): ${cp.basis || "-"}\n\n`}
        {etas.map((x) => `${x.id.padEnd(10)} ${van(x.t)}`).join("\n")}</div>}>
        <span title={cpT ? `${utc(cpT)}; ${cp.basis || ""}` : ""}><span className="k">campaign ETA</span><b>{cpT ? `${van(cpT)}, ${rel(cpT - now)}` : "-"}</b><span className="k opt"> Vancouver time</span></span>
      </Popover>
      <span className="opt"><span className="k">running</span><b>{counts.running || 0}</b> <span className="k">halted</span><b className={counts.halted ? "bad" : ""}>{counts.halted || 0}</b> <span className="k">done</span><b>{counts.done || 0}</b> <span className="k">pending</span><b>{counts.pending || 0}</b></span>
      <span className="opt" title="deployed hours x on-demand list price (instances, domain nodes, controller)"><span className="k">spend</span><b>${num(c.spend_usd, 0)}</b> <span className="k">now</span>${num(rate, 2)}/h</span>
      <span className={"opt " + (age > 600_000 || eage > 600_000 ? "warn" : "")} title={`publisher ${utc(gen)}; engine ${utc(eng)}`}>
        <span className="k">updated</span>{gen ? ago(age) : "never"}{eage > 600_000 ? " (engine status stale)" : ""}</span>
      <Popover triggerType="text" size="large" header="Open alerts (last 20)" content={<div className="ev">{alerts.slice().reverse().map((a, i) => <div key={i} title={a.text}>{van(a.t)} {a.job || "-"}: {a.text}</div>)}{!alerts.length && "none"}</div>}>
        <span><span className="k">alerts</span><b className={alerts.length ? "warn" : ""}>{alerts.length}</b></span>
      </Popover>
    </div>
  );
}

export default function App() {
  const camp = useDoc("campaign");
  const results = useDoc("results");
  const explain = useDoc("explain");
  const loading = useDoc("loading");
  const events = useDoc("events");
  const [sel, setSel] = useState<Sel | null>(null);
  const [open, setOpen] = useState(false);
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 10_000);
    return () => clearInterval(t);
  }, []);
  const pick = (s: Sel) => { setSel(s); setOpen(true); };
  const cols = useMemo(() => columns(camp.data, results.data), [camp.data, results.data]);
  const ev: Doc[] = useMemo(() => [...(events.data?.events || [])].reverse().slice(0, 80), [events.data]);
  return (
    <AppLayout
      navigationHide
      toolsHide
      disableContentPaddings
      splitPanelOpen={open}
      onSplitPanelToggle={(e) => setOpen(e.detail.open)}
      splitPanelPreferences={{ position: "side" }}
      splitPanel={<SplitPanel header={sel ? sel.title : "Details"} hidePreferencesButton closeBehavior="collapse">
        <Panel sel={sel} cols={cols} camp={camp.data} results={results.data} explain={explain.data} loading={loading.data} now={now} />
      </SplitPanel>}
      content={
        <div className="mc">
          <Strip c={camp.data} now={now} />
          {camp.error && !camp.data && <div className="bad">campaign data not available: {camp.error}</div>}
          <div className="sec">Jobs (phases so far, dashed = remaining estimate, blue line = now; click a row)</div>
          <Gantt jobs={camp.data?.jobs || []} now={now} onPick={pick} />
          <div className="sec">Tests x jobs (click a cell for the unit, a test name for its explanation)</div>
          <Matrix cols={cols} explain={explain.data} sel={sel} onPick={pick} />
          <details>
            <summary className="sec">Events ({ev.length} newest)</summary>
            <div className="ev">{ev.map((e) => <div key={e.id} title={`${utc(e.t)} ${e.text}`}><span className={e.level === "alert" ? "warn" : "k"}>{van(e.t)}</span> {e.job || "-"} {e.kind}: {e.text}</div>)}</div>
          </details>
        </div>
      }
    />
  );
}
