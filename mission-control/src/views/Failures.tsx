// SPDX-License-Identifier: Apache-2.0
// Failure records (failures.json, schema obench-mc-failures/1): what failed, how, where, when and whether it counts.
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import { Doc, num, utc, van } from "../data";
import { unitOnSide } from "../campaigns";

export function failureRecords(results: Doc | null): Doc[] {
  return (results?._failures?.records || []) as Doc[];
}

// the records of one matrix cell's test and side for a job (every run of the job), newest first
export function cellRecords(results: Doc | null, job: string, test: string, side: string): Doc[] {
  return failureRecords(results).filter((r) => r.job === job && r.test === test && (r.side === side || r.side === "both"));
}

export function supText(r: Doc): string {
  const s = r.superseded_by;
  if (!s) return "counts";
  if (s.decision === "history") return s.label;
  return `superseded by ${s.conductor_run || "-"}${s.decision ? " (" + s.decision + ")" : ""}${s.running ? ", which is running" : ""}`;
}

function gateLine(g: Doc): string {
  const v = g.measured !== undefined && g.measured !== null
    ? `: measured ${g.measured}${g.unit ? " " + g.unit : ""}${g.measured_at ? " at step " + g.measured_at : ""}${g.limit !== undefined && g.limit !== null ? `, limit ${g.limit}${g.unit ? " " + g.unit : ""}` : ""}`
    : "";
  return `${g.id} ${g.name || ""} ${g.status}${v}${g.message ? " | " + g.message : ""}${g.per_step ? " | per step " + Object.entries(g.per_step).map(([k, x]) => `${k} ${x}`).join(", ") : ""}`;
}

function sweepLines(s: Doc | undefined): string[] {
  if (!s) return [];
  const out: string[] = [];
  const l = s.last_step;
  if (l) out.push(`last step reached: ${l.label}${l.offered_rps != null ? `, offered ${num(l.offered_rps, 2)} req/s, achieved ${num(l.achieved_rps, 2)} req/s` : ""}${l.p99_ms != null ? `, p99 ${num(l.p99_ms, 0)} ms` : ""}${l.error_rate != null ? `, errors ${num(100 * l.error_rate, 2)}%` : ""}${l.inflight_cap_full != null ? `, in-flight cap ${l.inflight_cap_full ? "full" : "not full"}` : ""}${l.basis ? " (" + l.basis + ")" : ""}`);
  if (s.running_step) out.push(`running when it failed: step ${s.running_step}`);
  for (const x of s.reruns || []) out.push(`rerun (D-108): step ${x.step} ran again as ${x.rerun_step}, judged from the rerun; reason: ${x.reason || "-"}`);
  for (const x of s.not_measured || []) out.push(`not measured: driver stall at step ${x.step}${x.stall ? " (" + x.stall + ")" : ""}`);
  if (s.saturation) out.push(`saturation: ${s.saturation.label || "-"}${s.saturation.reason ? " (reason " + s.saturation.reason + ")" : ""}`);
  if (s.reading?.max_rate_at_slo != null) out.push(`reading: ${num(s.reading.max_rate_at_slo, 2)} req/s at the SLO${s.slo_p99_ms ? " (p99 " + s.slo_p99_ms + " ms)" : ""}, best step ${s.reading.best_step}`);
  if (s.verdict) out.push(`verdict: ${s.verdict}`);
  return out;
}

export function Record({ r, open }: { r: Doc; open?: boolean }) {
  return (
    <ExpandableSection variant="footer" defaultExpanded={open}
      headerText={`${r.unit} ${r.attempt} ${r.status} in ${r.conductor_run} (${r.run_label}), ${r.counts ? "counts" : supText(r)}`}>
      <div className="mono">{[
        `what: ${r.test} ${r.side ? r.side.toUpperCase() : ""}, unit ${r.unit}, attempt ${r.attempt}, status ${r.status}${r.error_class ? ", class " + r.error_class : ""}`,
        `where: job ${r.job}, stack ${r.stack || "-"} (${r.stack_run}), conductor run ${r.conductor_run} (${r.run_label}), step ${r.step || "-"}`,
        `when: started ${r.started ? van(r.started) + " (" + utc(r.started) + ")" : "-"}, ended ${r.ended ? van(r.ended) + " (" + utc(r.ended) + ")" : "-"}`,
        `counts: ${r.counts ? "yes (current attempt)" : "no, " + supText(r)}${r.superseded_by?.label && r.superseded_by.decision !== "history" ? " | " + r.superseded_by.label : ""}`,
        `how: ${r.cause}`,
      ].join("\n")}</div>
      {r.error && <><div className="sec">Error</div><div className="mono">{r.error}</div></>}
      {(r.d77 || []).length > 0 && <><div className="sec">Cause: D-77 not saturated</div><div className="mono">{r.d77.join("\n")}</div></>}
      {r.rederived && <><div className="sec">Re-derived (H-30)</div><div className="mono">{`${r.rederived.status}: ${r.rederived.label || "-"}\nstep above ${r.rederived.step_above || "-"}: p99 median ${num(r.rederived.step_above_p99_ms, 0)} ms of the samples ${(r.rederived.step_above_sample_p99_ms || []).map((x: number) => num(x, 0)).join(", ")} ms\nengine verdict: ${r.rederived.engine_status}, ${r.rederived.engine_label || "-"}\njudged again offline from the saved steps (overlay built ${r.rederived.built || "-"}); the engine's result files are unchanged`}</div></>}
      {(r.gates_failed || []).filter((g: Doc) => String(g.status).toLowerCase() !== "warn").length > 0 && <><div className="sec">Gates failed</div><div className="mono">{r.gates_failed.filter((g: Doc) => String(g.status).toLowerCase() !== "warn").map(gateLine).join("\n")}</div></>}
      {(r.gates_failed || []).filter((g: Doc) => String(g.status).toLowerCase() === "warn").length > 0 && <><div className="sec">Warnings (not the cause)</div><div className="mono warn">{r.gates_failed.filter((g: Doc) => String(g.status).toLowerCase() === "warn").map(gateLine).join("\n")}</div></>}
      {sweepLines(r.sweep).length > 0 && <><div className="sec">Sweep, hold or peak</div><div className="mono">{sweepLines(r.sweep).join("\n")}</div></>}
      {(r.log_tail || []).length > 0 && <><div className="sec">Log tail (WARNING/ERROR and tracebacks)</div><div className="mono">{r.log_tail.join("\n")}</div></>}
      <div className="k">evidence: {r.evidence}{r.files ? " (" + r.files.join(", ") + ")" : ""}</div>
    </ExpandableSection>
  );
}

// Attempts of one unit cell: every run of the job that holds this test and side, newest first
export function Attempts({ results, job, test, side, current }: { results: Doc | null; job: string; test: string; side: string; current: { cr: string; status: string; label: string } }) {
  const recs = cellRecords(results, job, test, side);
  const runs: Doc[] = ((results?._failures?.runs || []) as Doc[]).filter((x) => x.job === job);
  const rows: { cr: string; label: string; status: string; when: string; counts: string; rec?: Doc }[] = [];
  rows.push({ cr: current.cr, label: current.label, status: current.status, when: "", counts: current.status === "superseded" ? "superseded" : "counts",
    rec: recs.find((r) => r.conductor_run === current.cr) });
  for (const x of runs.slice().reverse()) {
    if (x.conductor_run === current.cr || x.kind === "current") continue;
    const us = Object.entries((x.units || {}) as Doc).filter(([u]) => u.slice(0, u.lastIndexOf("-")).endsWith(`-${test}`) && unitOnSide(u, side));
    for (const [u, v] of us) {
      if (!(v as Doc).started) continue;
      const rec = recs.find((r) => r.conductor_run === x.conductor_run && r.unit === u);
      rows.push({ cr: x.conductor_run, label: x.label, status: (v as Doc).status, when: (v as Doc).ended || (v as Doc).started || "",
        counts: rec ? (rec.counts ? "counts" : supText(rec)) : x.superseded_by ? `superseded by ${x.superseded_by.conductor_run} (${x.superseded_by.decision})` : "-", rec });
    }
  }
  if (rows.length <= 1 && !recs.length) return null;
  const cur = rows.filter((r) => r.counts === "counts" || r.cr === current.cr);
  const old = rows.filter((r) => !cur.includes(r));
  const tbl = (rs: typeof rows) => (
    <table className="qt"><thead><tr><th>run</th><th>status</th><th>ended</th><th>counts</th></tr></thead>
      <tbody>{rs.map((r) => <tr key={r.cr + r.status}><td title={r.cr}>{r.label} ({r.cr})</td><td>{r.status}</td><td>{r.when ? van(r.when) : ""}</td><td>{r.counts}</td></tr>)}</tbody></table>);
  return (
    <div>
      <div className="sec">Attempts (newest first)</div>
      {tbl(cur)}
      {cur.map((r) => r.rec ? <Record key={"c" + r.cr} r={r.rec} open /> : null)}
      {old.length > 0 && <ExpandableSection variant="footer" headerText={`Superseded attempts (${old.length})`}>
        {tbl(old)}
        {old.map((r) => r.rec ? <Record key={"o" + r.cr + r.rec.unit} r={r.rec} /> : null)}
      </ExpandableSection>}
    </div>
  );
}

export function JobFailures({ results, job }: { results: Doc | null; job: string }) {
  const recs = failureRecords(results).filter((r) => r.job === job);
  if (!recs.length) return <div className="k">No failed, invalid, errored or stopped attempt in any run of this job.</div>;
  const cur = recs.filter((r) => r.counts), old = recs.filter((r) => !r.counts);
  return (
    <div>
      <div className="sec">Failures that count ({cur.length})</div>
      {cur.length ? cur.map((r) => <Record key={r.conductor_run + r.unit} r={r} />) : <div className="k">none: every failure of this job belongs to a superseded attempt</div>}
      {old.length > 0 && <ExpandableSection variant="footer" headerText={`Superseded or history (${old.length})`}>
        {old.map((r) => <Record key={r.conductor_run + r.unit} r={r} />)}
      </ExpandableSection>}
    </div>
  );
}
