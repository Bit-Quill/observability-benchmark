// SPDX-License-Identifier: Apache-2.0
// Mission Control v2: one dense screen (header strip, Gantt, test x job matrix, event feed) with drill-down in a
// split panel. Read-only; data from the publisher's precomputed JSON documents.
import { useEffect, useMemo, useState } from "react";
import { applyDensity, Density } from "@cloudscape-design/global-styles";
import AppLayout from "@cloudscape-design/components/app-layout";
import SplitPanel from "@cloudscape-design/components/split-panel";
import Popover from "@cloudscape-design/components/popover";
import { ago, campaignFromUrl, Doc, num, setCampaignInUrl, staleSince, toDate, useDoc, utc, van } from "./data";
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

function Strip({ c, now, index, cid, running }: { c: Doc | null; now: number; index: Doc | null; cid: string | null; running: string }) {
  if (!c) return <div className="strip">Loading{cid ? " " + cid : ""}</div>;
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
      {(index?.campaigns || []).length > 1 ? (
        <select className="csel" value={cid || ""} onChange={(e) => setCampaignInUrl(e.target.value)} title="campaign (kept in the URL)">
          {(index!.campaigns as Doc[]).map((x) => <option key={x.id} value={x.id}>{x.id}{x.running ? ` (${x.running} running)` : ""}</option>)}
        </select>
      ) : <span><b>{c.campaign}</b></span>}
      {running && <span><span className="k">quick</span><b>{running}</b></span>}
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
      {c.truth ? (
        <span title={(c.truth.problems || []).join("; ") || `checked ${utc(c.truth.checked_at)}: the dashboard matches the engine files`}
          className={c.truth.ok ? "" : "bad"}>
          {c.truth.ok ? <><span className="k">verified</span>{ago(now - (toDate(c.truth.checked_at)?.getTime() || now))}</> : "MISMATCH"}
        </span>
      ) : <span className="k opt">truth check pending</span>}
      <Popover triggerType="text" size="large" header="Open alerts (last 20)" content={<div className="ev">{alerts.slice().reverse().map((a, i) => <div key={i} title={a.text}>{van(a.t)} {a.job || "-"}: {a.text}</div>)}{!alerts.length && "none"}</div>}>
        <span><span className="k">alerts</span><b className={alerts.length ? "warn" : ""}>{alerts.length}</b></span>
      </Popover>
    </div>
  );
}

// One line per running unit (contract progress.json via the engine status): projected end with its basis, elapsed
// against budget, phase detail, rows and requests, interim latencies, errors, client CPU and lag, as of a time.
function Running({ jobs, now, pollS, onPick }: { jobs: Doc[]; now: number; pollS?: number; onPick: (s: Sel) => void }) {
  // one line per running conductor: a job without parts, or each running part of a partitioned job
  const rows: { j: Doc; key: string; label: string; p: Doc | null; unit: string | null; as: string | null }[] = [];
  for (const j of jobs) {
    if (j.parts?.length) {
      for (const p of j.parts as Doc[]) if (!p.conductor?.ended && (p.started || p.running?.length))
        rows.push({ j, key: j.id + p.conductor_run, label: `${j.id} ${p.label}`, p: p.progress || null, unit: p.current, as: p.progress?.written_at || p.observed_at });
    } else if (["running", "trials"].includes(j.phase)) {
      rows.push({ j, key: j.id, label: j.id, p: j.progress_live, unit: j.current, as: j.progress_live?.written_at || j.observed_at });
    }
  }
  if (!rows.length) return null;
  return (
    <div className="runs">
      {rows.map(({ j, key, label, p, unit, as }) => {
        const c: Doc = p?.counters || {};
        const st = staleSince(as, pollS, now);
        const eta = toDate(p?.eta_unit_at)?.getTime();
        const el = p?.unit_started_at ? (now - toDate(p.unit_started_at)!.getTime()) / 1000 : null;
        return (
          <div key={key} className={"run-line" + (st ? " stale" : "")} onClick={() => onPick({ kind: "job", job: j.id, title: `Job ${j.id}` })}>
            <b>{label}</b> <span>{p?.unit || unit || "-"}</span>
            {(p?.units_running?.length || 0) > 1 && <span className="k">{p!.units_running.length} units running</span>}
            {p?.phase_detail && <span className="k">{p.phase_detail}</span>}
            {eta ? <span title={p?.eta_basis || ""}><span className="k">unit ends</span>{van(eta)}, {rel(eta - now)}</span> : null}
            {el !== null && <span className={p?.budget_s && el > p.budget_s ? "warn" : ""} title={p?.budget_s && el > p.budget_s ? "over its budget; a unit is failed at 3x its budget" : ""}><span className="k">elapsed</span>{Math.round(el)} s{p?.budget_s ? ` / budget ${p.budget_s} s` : ""}{p?.budget_s && el > p.budget_s ? " (over budget)" : ""}</span>}
            {c.rows_total ? <span><span className="k">rows</span>{num(c.rows_done)}/{num(c.rows_total)} at {num(c.rows_per_s_60s)}/s</span> : null}
            {c.requests_planned ? <span><span className="k">requests</span>{num(c.requests_done)}/{num(c.requests_planned)}</span> : null}
            {c.p50_ms_60s !== undefined && c.p50_ms_60s !== null ? <span title="interim, last 60 s"><span className="k">p50/p95/p99 (interim)</span>{num(c.p50_ms_60s, 1)}/{num(c.p95_ms_60s, 1)}/{num(c.p99_ms_60s, 1)} ms</span> : null}
            {p && <span><span className="k">err/retry/ambig</span>{c.errors ?? "-"}/{c.retries ?? "-"}/{c.ambiguous ?? "-"}</span>}
            {p && <span><span className="k">client CPU</span>{num(c.client_cpu_pct, 0)}% <span className="k">lag p99</span>{num(c.lag_p99_ms, 1)} ms</span>}
            {!p && <span className="k">no progress file yet (engine without progress.json)</span>}
            <span className={st ? "warn" : "k"} title={utc(as)}>{st ? `stale since ${van(st)}` : `as of ${van(as)}`}</span>
          </div>
        );
      })}
    </div>
  );
}

// Data-health warnings: a job that is running or done with no unit data, and parts read from the engine state
// because the engine status does not carry them yet.
function Health({ c }: { c: Doc | null }) {
  if (!c) return null;
  const miss: string[] = c.no_unit_data || [];
  const pend = (c.jobs || []).filter((j: Doc) => (j.parts_source || "").includes("pending")).map((j: Doc) => j.id);
  if (!miss.length && !pend.length) return null;
  return (
    <div className="health">
      {miss.map((m) => <span key={m} className="bad">NO UNIT DATA for {m}</span>)}
      {pend.length > 0 && <span className="warn" title="the parts are read from the engine's state file, read-only, until the engine status carries them">engine fields pending ({pend.join(", ")})</span>}
    </div>
  );
}

// Merged per-tier reports and the run selector (current run, then previous runs newest first) of partitioned jobs.
function Runs({ c, runSel, setRunSel, cid }: { c: Doc | null; runSel: number; setRunSel: (n: number) => void; cid: string | null }) {
  const j: Doc | undefined = (c?.jobs || []).find((x: Doc) => x.parts?.length || x.previous_runs?.length);
  if (!j) return null;
  const prev: Doc[] = j.previous_runs || [];
  const reps = Object.entries((j.reports || {}) as Doc);
  return (
    <div className="runsel">
      <span className="k">run</span>
      <select value={runSel} onChange={(e) => setRunSel(Number(e.target.value))}>
        <option value={0}>current ({j.phase}{j.run_started ? ", started " + van(j.run_started) : ""})</option>
        {prev.map((r, i) => <option key={i} value={i + 1}>previous, ended {van(r.ended)}</option>)}
      </select>
      {reps.length > 0 && <span className="k">merged reports</span>}
      {reps.map(([tier, r]: [string, any]) => r.file
        ? <a key={tier} href={`reports/${cid}/${r.file}`} target="_blank" rel="noreferrer" title={`${JSON.stringify(r.counts || {})}, wall ${r.wall_s ?? "-"} s, ${r.runs} partition reports`}>{tier}</a>
        : <span key={tier} className="k" title="report not published">{tier}</span>)}
    </div>
  );
}

function Leases({ index }: { index: Doc | null }) {
  const ls: Doc[] = index?.leases || [];
  if (!ls.length) return null;
  return <div className="k leases">stack leases: {ls.map((l, i) => <span key={i} title={utc(l.since)}>{l.stack} held by <b>{l.leased_to}</b> since {van(l.since)}</span>)}</div>;
}

export default function App() {
  const index = useDoc("campaigns");
  const [urlC, setUrlC] = useState<string | null>(campaignFromUrl());
  useEffect(() => {
    const f = () => setUrlC(campaignFromUrl());
    window.addEventListener("hashchange", f);
    return () => window.removeEventListener("hashchange", f);
  }, []);
  const cid = urlC || index.data?.default || null;
  // wait for the campaign list (or its failure) before fetching: every document lives under its campaign
  const ready = !!cid || !!index.error;
  const pre = cid ? `${cid}/` : "";
  const nm = (n: string) => (ready ? pre + n : null);
  const camp = useDoc(nm("campaign"));
  const results = useDoc(nm("results"));
  const explain = useDoc(nm("explain"));
  const loading = useDoc(nm("loading"));
  const events = useDoc(nm("events"));
  const [sel, setSel] = useState<Sel | null>(null);
  const [open, setOpen] = useState(false);
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 10_000);
    return () => clearInterval(t);
  }, []);
  const pick = (s: Sel) => { setSel(s); setOpen(true); };
  const [runSel, setRunSel] = useState(0);
  const cols = useMemo(() => columns(camp.data, results.data, runSel), [camp.data, results.data, runSel]);
  const running = useMemo(() => {
    let n = 0, d = 0, tier = "";
    for (const c of cols) for (const [u, s] of Object.entries((c.run?.unit_status || {}) as Doc)) {
      if (u.endsWith("-ch") || u.endsWith("-both")) continue;
      n++;
      if (["done", "invalid", "failed", "skipped", "stopped"].includes(s.status)) d++;
      if (s.status === "running" && c.run?.tier) tier = c.run.tier;
    }
    return n ? `test ${d}/${n}${tier ? ", " + tier : ""}` : "";
  }, [cols]);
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
          <Strip c={camp.data} now={now} index={index.data} cid={cid} running={(cid || "").startsWith("quick") ? running : ""} />
          <Health c={camp.data} />
          <Running jobs={camp.data?.jobs || []} now={now} pollS={camp.data?.poll_s} onPick={pick} />
          <Runs c={camp.data} runSel={runSel} setRunSel={setRunSel} cid={cid} />
          <Leases index={index.data} />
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
