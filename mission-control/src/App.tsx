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
import { defaultRep, ReportView, RepSel } from "./views/Report";
import { AuditView, CommandStates, ControlButtons, LeaseButton, useControls } from "./views/Controls";
import { QuickNotes } from "./views/QuickNotes";
import { CompareView } from "./views/Compare";
import { campaignLabel, controlsOff, orderCampaigns, roundLabel, stripCounts, summariesOf, summaryHref } from "./campaigns";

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

// The campaign picker (D-109): one dashboard for every run of the account. Current runs first, then past runs (their
// deployment was torn down, the data is frozen) newest first; the choice is kept in the URL hash.
function Picker({ index, cid }: { index: Doc | null; cid: string | null }) {
  const rows: Doc[] = index?.campaigns || [];
  const { current, past } = orderCampaigns(rows);
  const opt = (x: Doc) => <option key={x.id} value={x.id}>{campaignLabel(x, van)}</option>;
  return (
    <select className="csel" value={cid || ""} onChange={(e) => setCampaignInUrl(e.target.value)} title="campaign (kept in the URL)">
      {current.length > 0 && <optgroup label="Current">{current.map(opt)}</optgroup>}
      {past.length > 0 && <optgroup label="Past (ended, data frozen)">{past.map(opt)}</optgroup>}
    </select>
  );
}

// The campaign's merged report (all rounds), its concise view and its round reports, as one labelled group.
function Reports({ c }: { c: Doc }) {
  const m: Doc | null = c.merged_report || null;
  if (!m?.html) return <span className="k" title="built by the engine when every round of the campaign has finished">reports: merged report not built yet</span>;
  const title = (c.merged_reports || []).map((x: Doc) => `${x.dir}: built ${utc(x.built)}${x.superseded_by ? `, superseded by ${x.superseded_by}` : ""}${x.notes?.length ? `, notes ${x.notes.join(" ")}` : ""}`).join("\n");
  const ext = { target: "_blank", rel: "noreferrer" };
  return (
    <span className="reps" title={title}>
      <span className="k">reports</span>
      <a className="main" href={m.html} {...ext}>Full report</a>
      {summaryHref(c.summary) && <a href={summaryHref(c.summary)!} {...ext} title={`one-page summary of the campaign's merged reports, built ${utc(c.summary.built)}`}>Summary</a>}
      {m.concise && <a href={m.concise} {...ext}>Concise</a>}
      {((m.rounds || []) as string[]).map((r) => <a key={r} href={r} {...ext}>Round {roundLabel(r)}</a>)}
      <span className="k opt">{m.dir}</span>
    </span>
  );
}

// D-366: the summaries of several campaigns (built on the controller with `obench report --summary ... --publish`).
function Summaries({ index }: { index: Doc | null }) {
  const list = summariesOf(index?.campaigns || []);
  if (!list.length) return null;
  const ext = { target: "_blank", rel: "noreferrer" };
  return (
    <span className="reps" title="one-page summaries of several campaigns">
      <span className="k">Summaries</span>
      {list.map((s) => <a key={s.name} href={summaryHref(s)!} {...ext} title={`${s.title || s.name}: ${(s.campaigns || []).join(", ")}; built ${utc(s.built)}`}>{s.name}</a>)}
    </span>
  );
}

function Strip({ c, now, index, cid, running }: { c: Doc | null; now: number; index: Doc | null; cid: string | null; running: string }) {
  const row: Doc | undefined = (index?.campaigns || []).find((x: Doc) => x.id === cid);
  const many = (index?.campaigns || []).length > 1;
  if (!c) return <div className="strip">{many && <Picker index={index} cid={cid} />}Loading{cid ? " " + cid : ""}</div>;
  const jobs: Doc[] = c.jobs || [];
  const w = jobs.map((j) => ({ id: j.id, w: Number(j.estimate_h) || 1, p: progressOf(j) }));
  const tw = w.reduce((a, x) => a + x.w, 0) || 1;
  const pct = (100 * w.reduce((a, x) => a + x.w * x.p, 0)) / tw;
  const etas = jobs.map((j) => ({ id: j.id, t: toDate(j.eta_utc)?.getTime() })).filter((x) => x.t) as { id: string; t: number }[];
  const cp: Doc = c.campaign_eta || {};
  const cpT = toDate(cp.eta_utc)?.getTime();
  const counts = stripCounts(jobs);
  const rate = (c.stacks || []).filter((s: Doc) => !s.down).reduce((a: number, s: Doc) => a + (s.usd_per_h || 0), 0);
  const gen = toDate(c.publisher?.generated)?.getTime();
  const eng = toDate(c.engine_checked)?.getTime();
  const age = gen ? now - gen : Infinity;
  const eage = eng ? now - eng : Infinity;
  const alerts: Doc[] = c.alerts || [];
  return (
    <div className="strip">
      {many ? <Picker index={index} cid={cid} /> : <span><b>{c.campaign}</b>{row?.deployment ? <span className="k"> {row.deployment}</span> : null}</span>}
      {row?.status === "ended" && <span className="warn" title="the deployment was torn down; the documents and reports are kept as they were at its end">ended {van(row.ended_at)}, data frozen</span>}
      {row?.stale && row.status !== "ended" && <span className="warn" title="its publisher has not written the campaign list for 15 minutes">no update since {van(row.generated)}</span>}
      {running && <span><span className="k">quick</span><b>{running}</b></span>}
      <Reports c={c} />
      <Summaries index={index} />
      {/* the report links come second so they never wrap out of sight; the strip wraps instead of clipping */}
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
      <span className="opt"><span className="k" title="running and recovering jobs (a recovering job reruns failed units on its loaded data)">in progress</span><b>{counts.in_progress || 0}</b>{counts.recovering ? <span className="k"> ({counts.recovering} recovering)</span> : null} <span className="k">halted</span><b className={counts.halted ? "bad" : ""}>{counts.halted || 0}</b> <span className="k">done</span><b>{counts.done || 0}</b> <span className="k">pending</span><b>{counts.pending || 0}</b> <span className="k">held</span><b>{counts.held || 0}</b>
        <span className="k" title="failed or invalid units of the current attempts; History / superseded is not counted"> failed units</span><b className={c.failed_current ? "bad" : ""}>{c.failed_current ?? 0}</b></span>
      <span className="opt" title={`${c.spend_basis || "deployed hours x on-demand list price (instances, domain nodes, controller)"}\n${(c.stacks || []).map((s: Doc) => `${s.run}: ${num(s.up_h, 1)} h counted from ${s.counted_from || "-"}, $${num(s.spend_usd, 0)}`).join("\n")}`}><span className="k">spend</span><b>${num(c.spend_usd, 0)}</b> <span className="k">now</span>${num(rate, 2)}/h</span>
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

// One line per job whose failed units are being rerun on its loaded data (engine phase `rerunning`, or a halted job
// with a recovery record): each rerun unit with attempt, state, start and estimated end, and the resume result.
function Recovering({ jobs, onPick }: { jobs: Doc[]; onPick: (s: Sel) => void }) {
  const rows = jobs.filter((j) => j.recovery && ["recovering", "unknown", "resumed", "failed"].includes(j.recovery.state) && (["halted", "rerunning"].includes(j.phase) || j.recovery.label === "recovered"));
  if (!rows.length) return null;
  return (
    <div className="runs">
      {rows.map((j) => {
        const r: Doc = j.recovery;
        return (
          <div key={"rec-" + j.id} className="run-line" onClick={() => onPick({ kind: "job", job: j.id, title: `Job ${j.id}` })} title={r.reason || ""}>
            <b>{j.id}</b> <span className={r.state === "failed" ? "bad" : "warn"}>{j.phase_label || r.label}</span>
            {(r.units || []).map((u: Doc) => (
              <span key={u.unit}><span className="k">{u.unit}</span>{u.attempt || "-"} {u.state}{u.started_at ? `, from ${utc(u.started_at).slice(11, 16)}` : ""}{u.eta ? `, ${u.eta_kind === "actual" ? "ended" : "ends ~"} ${utc(u.eta).slice(11, 16)} UTC` : ""}</span>
            ))}
            <span><span className="k">resume</span>{r.resume ? `${r.resume.result}${r.resume.at ? " " + utc(r.resume.at).slice(11, 16) + " UTC" : ""}` : "after the reruns"}</span>
            {r.reachable === false && <span className="warn">client unreachable, last seen {van(r.last_seen)}</span>}
            {j.eta_utc ? <span title={j.eta_basis || ""}><span className="k">round ends</span>{utc(j.eta_utc).slice(5, 16)} UTC ({van(j.eta_utc)}) <span className="warn">est.</span></span> : null}
          </div>
        );
      })}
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
    } else if (["running", "trials", "rerunning"].includes(j.phase)) {
      // While units are rerun, the progress is the rerun unit's own (its live.json, read by the engine)
      const rr = j.phase === "rerunning";
      rows.push({ j, key: j.id, label: rr ? `${j.id} (rerun)` : j.id, p: j.progress_live, unit: rr ? j.progress_live?.unit || j.current : j.current, as: j.progress_live?.written_at || j.observed_at });
    }
  }
  if (!rows.length) return null;
  return (
    <div className="runs">
      {rows.map(({ j, key, label, p, unit, as }) => {
        const c: Doc = p?.counters || {};
        const st = staleSince(as, pollS, now);
        const eta = toDate(p?.eta_unit_at)?.getTime();
        // stale progress: elapsed counts to the progress file's last write, not to now (a unit that ended since
        // then would otherwise show as running and over its budget)
        const asT = toDate(as)?.getTime();
        const el = p?.unit_started_at ? (((st && asT) ? asT : now) - toDate(p.unit_started_at)!.getTime()) / 1000 : null;
        return (
          <div key={key} className={"run-line" + (st ? " stale" : "")} onClick={() => onPick({ kind: "job", job: j.id, title: `Job ${j.id}` })}>
            <b>{label}</b> <span>{p?.unit || unit || "-"}</span>
            <span className="run-meta" title={j.eta_basis || ""}>{[j.plan_name, j.attempt ? `attempt ${j.attempt}` : null, j.run_started ? `started ${van(j.run_started)}` : null,
              j.code_hash ? `tree ${String(j.code_hash).slice(0, 8)}` : null, j.units ? `units ${j.units_done || 0}/${j.units}` : null].filter(Boolean).join(" · ")}</span>
            {j.step_end ? <span title={j.step_end.basis || ""}><span className="k">step ends</span>{utc(j.step_end.at).slice(5, 16)} UTC ({van(j.step_end.at)}) <span className="warn">est.</span>{j.step_end.progress ? <span className="k"> {j.step_end.progress}</span> : null}</span> : null}
            {j.eta_utc ? <span title={j.eta_basis || ""}><span className="k">round ends</span>{utc(j.eta_utc).slice(5, 16)} UTC ({van(j.eta_utc)}) <span className="warn">est.</span></span> : null}
            {j.latest_failure && <span className="bad" title={j.latest_failure.why}>latest failure {van(j.latest_failure.t)} (attempt {j.latest_failure.attempt ?? "-"}): {String(j.latest_failure.why).slice(0, 80)}</span>}
            {j.superseded_post_plans?.length ? <span className="k" title="earlier post-plan runs replaced by a newer one; their attempts are kept and are not current">{j.superseded_post_plans.map((x: Doc) => `${x.conductor_run}: ${x.label}`).join(", ")}</span> : null}
            {(p?.units_running?.length || 0) > 1 && <span className="k">{p!.units_running.length} units running</span>}
            {p?.phase_detail && <span className="k">{p.phase_detail}</span>}
            {eta ? <span title={p?.eta_basis || ""}><span className="k">unit ends</span>{van(eta)}, {rel(eta - now)}</span> : null}
            {el !== null && <span className={p?.budget_s && el > p.budget_s ? "warn" : ""} title={p?.budget_s && el > p.budget_s ? "over its budget; a unit is failed at 3x its budget" : ""}><span className="k">elapsed</span>{Math.round(el)} s{p?.budget_s ? ` / budget ${p.budget_s} s` : ""}{p?.budget_s && el > p.budget_s ? " (over budget)" : ""}</span>}
            {c.rows_total ? <span><span className="k">rows</span>{num(c.rows_done)}/{num(c.rows_total)} at {num(c.rows_per_s_60s)}/s</span> : null}
            {c.requests_planned ? <span><span className="k">requests</span>{num(c.requests_done)}/{num(c.requests_planned)}</span> : null}
            {c.p50_ms_60s !== undefined && c.p50_ms_60s !== null ? <span title="interim, last 60 s"><span className="k">p50/p95/p99 (interim)</span>{num(c.p50_ms_60s, 1)}/{num(c.p95_ms_60s, 1)}/{num(c.p99_ms_60s, 1)} ms</span> : null}
            {p && <span><span className="k">err/retry/ambig</span>{c.errors ?? "-"}/{c.retries ?? "-"}/{c.ambiguous ?? "-"}</span>}
            {p?.memory?.rss_mb ? <span className={p.memory.over ? "bad" : ""} title={"the conductor's resident memory on client A (D-110); the guard warns at " + Math.round(100 * (p.memory.limit_fraction || 0.8)) + "% of the host's memory"}><span className="k">conductor memory</span>{num(p.memory.rss_mb / 1024, 1)} of {num((p.memory.mem_total_mb || 0) / 1024, 1)} GB ({num(100 * (p.memory.rss_fraction || 0), 0)}%), {num((p.memory.mem_available_mb || 0) / 1024, 1)} GB free{p.memory.over ? " (over the guard)" : ""}</span> : null}
            {p && <span><span className="k">client CPU</span>{num(c.client_cpu_pct, 0)}% <span className="k">lag p99</span>{num(c.lag_p99_ms, 1)} ms</span>}
            {c.step ? <span title="the open-loop step running now (D-79): OK and error answers of this step so far, interim p99 over the last 60 s"><span className="k">step</span>{c.step} at {num(c.offered_rps, 1)} req/s offered{c.target_p99_ms ? ` (target p99 ${num(c.target_p99_ms, 0)} ms)` : ""}: {num(c.step_ok)} OK, {num(c.step_errors)} errors{c.p99_ms_60s !== undefined && c.p99_ms_60s !== null ? `, p99 ${num(c.p99_ms_60s, 0)} ms (interim)` : ""}</span> : null}
            {p && !c.step && c.last_step?.step ? <span className="k" title="the last open-loop step that ended">last step {c.last_step.step}: {num(c.last_step.achieved_rps, 1)} req/s OK, p99 {num(c.last_step.p99_ms, 0)} ms{c.last_step.driver_stall ? " (not measured: driver stall)" : ""}</span> : null}
            {!p && (j.current_detail ? <span title="the domain's searchable documents and the load's total, from CloudWatch and the dataset manifest">load: {j.current_detail}</span> : <span className="k">no progress file for this unit yet</span>)}
            <span className={st ? "warn" : "k"} title={utc(as)}>{st ? `stale since ${van(st)}` : `as of ${van(as)}`}</span>
          </div>
        );
      })}
    </div>
  );
}

// The report step of the newest run: waiting for groups, building, publishing, ready (then the link), or failed.
// A run counts as complete only when its report is published.
function ReportPhase({ c, now, onOpen }: { c: Doc | null; now: number; onOpen: (tier: string) => void }) {
  const r: Doc | null = c?.report_status || null;
  if (!r || r.state === "tests running") return null;
  const el = r.since ? Math.round((now - (toDate(r.since)?.getTime() || now)) / 1000) : null;
  return (
    <div className={"rphase rp-" + r.state.replace(/ /g, "-")}>
      <span className="k">report</span>
      {r.state === "waiting for groups" && <b>waiting for groups ({r.groups_done}/{r.groups} finished)</b>}
      {r.state === "building" && <b title={r.source || ""}>building{r.step ? `: ${r.step}` : ""}{el !== null ? `, ${el} s since the last group ended` : ""}</b>}
      {r.state === "publishing" && <b>publishing to the dashboard{el !== null ? ` (${el} s)` : ""}</b>}
      {r.state === "failed" && <b className="bad">report failed: {r.error}</b>}
      {r.state === "ready" && <>
        <b>ready</b>
        {Object.keys(r.tiers || {}).sort().map((t) => <a key={t} className="rp-link" href="#" onClick={(e) => { e.preventDefault(); onOpen(t); }}>View final report ({t})</a>)}
        <span className="k">run complete</span>
      </>}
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
function Runs({ c, runSel, setRunSel, onReport }: { c: Doc | null; runSel: number; setRunSel: (n: number) => void; onReport: (run: string | null) => void }) {
  const [pick, setPick] = useState("");
  const j: Doc | undefined = (c?.jobs || []).find((x: Doc) => x.parts?.length || x.previous_runs?.length);
  if (!j) return null;
  const prev: Doc[] = j.previous_runs || [];
  const reps = Object.entries((j.reports || {}) as Doc);
  const runId = (started: string | null | undefined) => (started ? "run-" + started.replace(/[-:]/g, "").slice(0, 15) : null);
  const selStarted = runSel > 0 ? prev[runSel - 1]?.started : j.run_started;
  const has = (c?.report_runs || []).some((r: Doc) => r.run === runId(selStarted));
  // every published run report of the campaign (every round and addendum job), not only this job's
  const all: Doc[] = c?.report_runs || [];
  const runLabel = (r: Doc) => `${r.job}${r.round != null ? `, round ${r.round}` : ""}${r.kind === "addendum" ? " (addendum)" : ""}${r.stack ? ` on ${r.stack}` : ""}, ${van(r.started)}${r.ended ? "" : " (running)"}`;
  return (
    <div className="runsel">
      <span className="k">run</span>
      <select value={runSel} onChange={(e) => setRunSel(Number(e.target.value))}>
        <option value={0}>{j.id}: current ({j.phase}{j.run_started ? ", started " + van(j.run_started) : ""})</option>
        {prev.map((r, i) => <option key={i} value={i + 1}>{j.id}: previous, ended {van(r.ended)}</option>)}
      </select>
      {all.length > 1 ? <>
        <span className="k">run report</span>
        <select value={pick || all[0].run} onChange={(e) => setPick(e.target.value)} title="the report of one job's run; the campaign's merged report is under reports at the top">
          {all.map((r) => <option key={r.run} value={r.run}>{runLabel(r)}</option>)}
        </select>
        <a href="#" onClick={(e) => { e.preventDefault(); onReport(pick || all[0].run); }}>Open</a>
      </> : has ? <a href="#" onClick={(e) => { e.preventDefault(); onReport(runId(selStarted)); }}>Report</a>
        : <span className="k" title="the full report is published when the run's groups have archived it">report not yet published</span>}
      {reps.length > 0 && <span className="k" title="test counts of the run's tiers">{reps.map(([tier, r]: [string, any]) => `${tier}: ${Object.entries(r.counts || {}).map(([k, v]) => `${v} ${k}`).join(", ")}`).join("; ")}</span>}
      <QuickNotes j={j} />
    </div>
  );
}

// Earlier attempts, held jobs whose run had halted (the rehearsal), historical jobs (D-150: kept for diagnosis, never
// scheduled) and their units and reports: dated and labelled, collapsed, never counted as current work or failures.
function History({ camp, cols, explain, results, sel, onPick }: { camp: Doc | null; cols: ReturnType<typeof columns>; explain: Doc | null; results: Doc | null; sel: Sel | null; onPick: (s: Sel) => void }) {
  const jobs: Doc[] = camp?.jobs || [];
  const past = jobs.filter((j) => j.history_label);
  const sup = jobs.flatMap((j) => ((j.superseded_attempts || []) as Doc[]).map((a) => ({ j, a })));
  const reps: Doc[] = camp?.historical_reports || [];
  if (!past.length && !sup.length && !reps.length) return null;
  const ext = { target: "_blank", rel: "noreferrer" };
  return (
    <details className="hist">
      <summary className="sec">History / superseded ({past.length} earlier job{past.length === 1 ? "" : "s"}, {sup.length} superseded attempt{sup.length === 1 ? "" : "s"}; not current, not counted)</summary>
      {past.map((j) => <div key={j.id}><b>{j.id}</b> <span className="k">{j.history_label.label || "halted"}</span>{van(j.history_label.at)}: {j.history_label.why}{j.hold_reason ? `; held since ${van(j.held_since)}: ${j.hold_reason}` : ""}{j.plan ? ` (plan ${j.plan_name || j.plan})` : ""}</div>)}
      {reps.filter((r) => r.html).map((r) => <div key={r.dir}><span className="k">historical report</span> <a href={r.html} {...ext}>{r.dir}</a> <span className="k">built {utc(r.built)}</span></div>)}
      {sup.map(({ j, a }) => <div key={j.id + a.conductor_run + a.attempt}><b>{j.id}</b> <span className="k">superseded</span>attempt {a.attempt} ({a.conductor_run || "-"}), ended {van(a.ended)}{a.state ? `, ${a.state}` : ""}: {a.why}</div>)}
      {cols.length > 0 && <Matrix cols={cols} explain={explain} results={results} sel={sel} onPick={onPick} />}
    </details>
  );
}

// Stack leases of the selected campaign's deployment (in a hub every deployment lists its own).
function Leases({ index, cid, ctl }: { index: Doc | null; cid: string | null; ctl: ReturnType<typeof useControls> }) {
  const rows: Doc[] = index?.campaigns || [];
  const dep = rows.find((x) => x.id === cid)?.deployment;
  const ls: Doc[] = (index?.leases || []).filter((l: Doc) => !l.deployment || l.deployment === dep);
  if (!ls.length) return null;
  return <div className="k leases">stack leases: {ls.map((l, i) => {
    const key = l.leased_to_key || l.leased_to;
    const off = controlsOff(rows.find((x) => x.id === key), ctl.tunnel);
    return <span key={i} title={utc(l.since)}>{l.stack} held by <b>{l.leased_to}</b> since {van(l.since)} {!off && <LeaseButton stack={l.stack} campaign={key} label={l.leased_to} leased ctl={ctl} />}</span>;
  })}</div>;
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
  const row: Doc | undefined = (index.data?.campaigns || []).find((x: Doc) => x.id === cid);
  // wait for the campaign list (or its failure) before fetching: every document lives under its campaign
  const ready = !!cid || !!index.error;
  const pre = cid ? `${cid}/` : "";
  const nm = (n: string) => (ready ? pre + n : null);
  const camp = useDoc(nm("campaign"));
  const resultsRaw = useDoc(nm("results"));
  const failures = useDoc(nm("failures"));
  // failure records ride on the results document for the views (results._failures)
  const results = useMemo(() => ({ data: resultsRaw.data ? { ...resultsRaw.data, _failures: failures.data } : null, error: resultsRaw.error }), [resultsRaw.data, resultsRaw.error, failures.data]);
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
  const [view, setView] = useState<"matrix" | "report" | "audit" | "compare">(/[#&]view=report/.test(window.location.hash) ? "report"
    : /[#&]view=compare/.test(window.location.hash) ? "compare" : "matrix");
  const audit = useDoc(nm("audit"));
  const ctl = useControls(cid);
  const [rep, setRep] = useState<RepSel | null>(null);
  const cols = useMemo(() => columns(camp.data, results.data, runSel), [camp.data, results.data, runSel]);
  const histCols = useMemo(() => columns(camp.data, results.data, 0, true), [camp.data, results.data]);
  const running = useMemo(() => {
    // every unit of both systems (OpenSearch, ClickHouse and joint units), over all parts of the run
    let n = 0, d = 0;
    const tiers = new Set<string>();
    for (const c of cols) for (const s of Object.values((c.run?.unit_status || {}) as Doc)) {
      n++;
      if (["done", "invalid", "failed", "skipped", "stopped"].includes(s.status)) d++;
      if (s.status === "running" && c.run?.tier) tiers.add(c.run.tier);
    }
    return n ? `units ${d}/${n} (OS + CH)${tiers.size ? ", running " + [...tiers].sort().join("+") : ""}` : "";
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
        <Panel sel={sel} cols={cols} camp={camp.data} results={results.data} explain={explain.data} loading={loading.data} now={now} onPick={pick} />
      </SplitPanel>}
      content={
        <div className="mc">
          <Strip c={camp.data} now={now} index={index.data} cid={cid} running={String(camp.data?.campaign || cid || "").startsWith("quick") ? running : ""} />
          <Health c={camp.data} />
          <ReportPhase c={camp.data} now={now} onOpen={(tier) => { const rs: Doc = camp.data?.report_status || {}; setRep({ run: rs.run, tier, group: null }); setView("report"); }} />
          <Running jobs={camp.data?.jobs || []} now={now} pollS={camp.data?.poll_s} onPick={pick} />
          <Recovering jobs={camp.data?.jobs || []} onPick={pick} />
          <Runs c={camp.data} runSel={runSel} setRunSel={setRunSel} onReport={(run) => { const d = defaultRep(camp.data); if (d) { setRep({ ...d, run: run || d.run }); setView("report"); } }} />
          <Leases index={index.data} cid={cid} ctl={ctl} />
          {cid && <div className="ctlbar">
            <span className="k">controls</span>
            {(camp.data?.jobs || []).map((j: Doc) => <span key={j.id} className="ctljob"><b>{j.id}</b> <ControlButtons j={j} cid={cid} name={camp.data?.campaign || row?.campaign || cid} off={controlsOff(row, ctl.tunnel)} ctl={ctl} plan={explain.data ? { tests: (j.parts || []).flatMap((p: Doc) => p.tests || []).filter((x: string, i: number, a: string[]) => a.indexOf(x) === i), tiers: [...new Set((j.parts || []).map((p: Doc) => p.tier))] } : null} /></span>)}
            <CommandStates ctl={ctl} audit={audit.data} />
          </div>}
          {camp.error && !camp.data && <div className="bad">campaign data not available: {camp.error}</div>}
          <div className="sec">Jobs (phases so far, dashed = remaining estimate, blue line = now; click a row)</div>
          <Gantt jobs={camp.data?.jobs || []} now={now} onPick={pick}
            onReport={(j, p) => { const run = "run-" + String(j.run_started || "").replace(/[-:]/g, "").slice(0, 15);
              setRep({ run, tier: p.tier, group: String(p.id).toLowerCase() }); setView("report"); }}
            reportable={(j, p) => { const run = "run-" + String(j.run_started || "").replace(/[-:]/g, "").slice(0, 15);
              return !!p.conductor?.ended && (camp.data?.report_runs || []).some((r: Doc) => r.run === run && r.tiers?.[p.tier]); }}
            reportStatus={camp.data?.report_status} />
          <div className="sec">
            {view === "report" ? "Run report (sandboxed: its scripts cannot reach the dashboard)" : view === "compare" ? "Compare campaigns (their published merged reports, per dataset tier)" : "Tests x jobs (click a cell for the unit, a test name for its explanation)"}
            <span className="vtoggle">
              <button className={view === "matrix" ? "on" : ""} onClick={() => setView("matrix")}>Matrix</button>
              <button className={view === "report" ? "on" : ""} onClick={() => { if (!rep) setRep(defaultRep(camp.data)); setView("report"); }}>Report</button>
              <button className={view === "audit" ? "on" : ""} onClick={() => setView("audit")}>Commands</button>
              <button className={view === "compare" ? "on" : ""} onClick={() => setView("compare")} title="compare the merged reports of several campaigns (D-189)">Compare</button>
            </span>
          </div>
          {view === "report" ? <ReportView c={camp.data} cid={cid} sel={rep || defaultRep(camp.data)} setSel={setRep} />
            : view === "audit" ? <AuditView audit={audit.data} />
            : view === "compare" ? <CompareView index={index.data} ctl={ctl} />
            : <Matrix cols={cols} explain={explain.data} results={results.data} sel={sel} onPick={pick} />}
          {view === "matrix" && <History camp={camp.data} cols={histCols} explain={explain.data} results={results.data} sel={sel} onPick={pick} />}
          <details>
            <summary className="sec">Events ({ev.length} newest)</summary>
            <div className="ev">{ev.map((e) => <div key={e.id} title={`${utc(e.t)} ${e.text}`}><span className={e.level === "alert" ? "warn" : "k"}>{van(e.t)}</span> {e.job || "-"} {e.kind}: {e.text}</div>)}</div>
          </details>
        </div>
      }
    />
  );
}
