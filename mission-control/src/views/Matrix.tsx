// SPDX-License-Identifier: Apache-2.0
import { Doc, num, toDate, van } from "../data";
import { campaignTest, coverage, Sel, unitRan } from "./Panel";
import { cellRecords, supText } from "./Failures";
import { unitOnSide } from "../campaigns";

export type Cell = { status: string; notStarted?: boolean; steps: Doc[]; units: Doc[]; fill?: number; tip: string; rederived?: boolean };
// One matrix column pair (OS, CH): a job's conductor run. A tune job has one per trial slot.
export type Col = { key: string; job: Doc; cr: string; label: string; title: string; steps: Doc[]; run: Doc; part?: Doc; sub?: string };

const SKIP_REASON: Record<string, string> = {
  "TC-SER-03": "Expected not run: the cold-cache test needs node reboots (gate G-16), which the managed OpenSearch topology does not allow.",
};

export function partSteps(p: Doc): Doc[] {
  // one step per test, in the part's test order, holding the part's unit ids of that test
  const by: Record<string, string[]> = {};
  const order: string[] = [...(p.tests || [])];
  for (const [u, s] of Object.entries((p.unit_status || {}) as Doc)) {
    const t = s.test || u;
    (by[t] = by[t] || []).push(u);
    if (!order.includes(t)) order.push(t);
  }
  return order.filter((t) => by[t]).map((t) => ({ key: t, test: t, units: by[t] }));
}

// history: false = the current work; true = jobs under History / superseded (a held job whose run had halted)
export function columns(camp: Doc | null, results: Doc | null, runSel = 0, history = false): Col[] {
  const out: Col[] = [];
  for (const j of (camp?.jobs || []) as Doc[]) {
    if (!!j.history_label !== history) continue;
    const parts: Doc[] | null = runSel > 0 && j.previous_runs?.[runSel - 1] ? j.previous_runs[runSel - 1].parts : j.parts;
    if (parts && parts.length) {
      for (const p of parts) {
        out.push({ key: `${j.id}:${p.conductor_run}`, job: j, cr: p.conductor_run, part: p, sub: p.label, steps: partSteps(p),
          run: { unit_status: p.unit_status, tier: p.tier, conductor: p.conductor },
          label: `${j.id} ${p.label}`,
          title: `${j.id} part ${p.id} (${p.label}), conductor run ${p.conductor_run}: ${p.state || "-"}${p.exit ? ", " + p.exit : ""}; ${p.units_done}/${p.units_total} units` });
      }
      continue;
    }
    const runs: Doc = results?.stacks?.[j.stack]?.runs || {};
    const crs: string[] = (j.conductor_runs || []).filter((cr: string) => runs[cr]);
    if (!crs.length) {
      if (["round", "repro", "tuned_round"].includes(j.kind)) out.push({ key: j.id, job: j, cr: "", label: j.id, title: `${j.id}: ${j.phase}, no conductor run yet`, steps: [], run: {} });
      continue;
    }
    for (const cr of crs) {
      const r = runs[cr];
      const slot = r.slot !== undefined && r.slot !== null;
      const ids = r.ids ? `OS ${r.ids.os} / CH ${r.ids.ch}` : "";
      out.push({ key: `${j.id}:${cr}`, job: j, cr, run: r, steps: r.steps || [], sub: r.short || undefined,
        label: slot ? `${j.id} s${r.slot}` : j.id,
        title: `${j.id} ${slot ? "trial slot " + r.slot + " (" + ids + ")" : ""} conductor run ${cr}: ${r.conductor_state || j.phase}${r.failed ? ", failed: " + r.failed : ""}${r.skipped ? ", skipped: " + r.skipped : ""}` });
    }
  }
  return out;
}

export function testOrder(cols: Col[], explain: Doc | null): string[] {
  const seen: string[] = [];
  for (const c of cols) for (const st of c.steps) if (!seen.includes(st.test)) seen.push(st.test);
  for (const k of Object.keys(explain?.tests || {})) if (!seen.includes(k) && !explain!.tests[k].conditions?.every((x: Doc) => x.plan === "throughput post-plan")) seen.push(k);
  return seen;
}

export function typicalDuration(cols: Col[], test: string): number | null {
  const d: number[] = [];
  for (const c of cols)
    for (const st of c.steps)
      if (st.test === test && st.status === "done" && st.started && st.ended) d.push(toDate(st.ended)!.getTime() - toDate(st.started)!.getTime());
  if (!d.length) return null;
  d.sort((a, b) => a - b);
  return d[Math.floor(d.length / 2)];
}

export function cellFor(col: Col, cols: Col[], test: string, side: "os" | "ch", now: number): Cell {
  const steps = col.steps.filter((s) => s.test === test);
  const units: Doc[] = [];
  const us: Doc = col.run?.unit_status || {};
  for (const s of steps) {
    for (const u of s.units || []) {
      if (!unitOnSide(u, side)) continue;               // a ClickStack unit (-cs) is on the CH side
      const r: Doc = us[u] || { status: "pending" };     // obench.campaign.status.unit_states, computed by the publisher
      // an offline re-derivation (H-30 overlay) of a D-77 verdict: shown instead of the engine's, which stays in `engine`
      const rd: Doc | null = r.rederived && r.status !== "superseded" ? r.rederived : null;
      units.push({ unit: u, step: s, status: rd ? rd.status : r.status, not_started: !!r.not_started, gates_failed: r.gates_failed, error: rd ? null : r.reason, since: r.since,
        started_at: r.started_at, ended_at: r.ended_at, was: r.was, superseded_by: r.superseded_by, rederived: rd, engine: r.status });
    }
  }
  const pt: string[] | undefined = col.job.plan_tests;
  if (!steps.length && pt && !pt.includes(test)) {
    const dropped = (col.job.plan_dropped || []).includes(test);
    return { status: "np", steps, units, tip: `${test}: ${dropped ? "dropped by" : "not in"} plan ${col.job.plan_name || ""}${dropped ? " (drop_tests)" : ""}${col.job.plan_decision ? " (" + col.job.plan_decision + ")" : ""}` };
  }
  if (!steps.length || !units.length) {
    const skipped = SKIP_REASON[test];
    return { status: steps.length ? "na" : (skipped && col.job.phase === "done" ? "skipped" : "none"), steps, units, tip: skipped || "not part of this run's plan or round" };
  }
  const st = units.map((u) => u.status);
  let status = "pending";
  // a unit a later post-plan reruns (D-71, D-79, D-80) is superseded: shown neutral, never as a current failure
  if (st.every((x) => x === "superseded")) status = "superseded";
  else if (st.some((x) => x === "failed" || x === "invalid")) status = "failed";
  else if (st.some((x) => x === "running")) status = "running";
  else if (st.some((x) => x === "unknown")) status = "unknown";
  else if (st.every((x) => x === "done")) status = "done";
  else if (st.every((x) => x === "skipped")) status = "skipped";
  else if (st.some((x) => x === "stopped")) status = "stopped";
  // stopped before it started: the run halted or ended before this step (not skipped, not interrupted)
  const notStarted = status === "stopped" && units.every((u) => u.status !== "stopped" || u.not_started) && units.some((u) => u.not_started);
  let fill: number | undefined;
  const ru = units.find((u) => u.status === "running");
  if (status === "running" && ru?.started_at) {
    const typ = typicalDuration(cols, test);
    if (typ) fill = Math.min(0.95, (now - toDate(ru.started_at)!.getTime()) / typ);
  }
  const s0 = units[units.length - 1];
  const t0 = units.map((u) => u.started_at).filter(Boolean).sort()[0];
  const t1 = units.every((u) => u.ended_at) ? units.map((u) => u.ended_at).sort().pop() : null;
  const dur = t0 && t1 ? (toDate(t1)!.getTime() - toDate(t0)!.getTime()) / 60000 : null;
  const sup = units.find((u) => u.superseded_by)?.superseded_by;
  const head = status === "superseded" && sup
    ? `superseded by the ${sup.decision || ""} post-plan ${sup.conductor_run}${sup.running ? " (running)" : ""}; this attempt ${units.map((u) => u.was).join(", ")} does not count`
    : notStarted ? "not started: the run halted or ended before this step" : status;
  const live = status === "running" && col.run?.current !== false && col.job.current_detail ? `\nnow: ${col.job.current_detail}` : "";
  const tip = `${col.label}${col.sub ? " " + col.sub : ""} ${test} ${side.toUpperCase()}: ${head}\n` + units.map((u) => `${u.unit}: ${u.status === "superseded" ? "superseded (was " + u.was + ")" : u.not_started ? "not started" : u.status}${u.gates_failed?.length ? " gates " + u.gates_failed.join(",") : ""}${u.error && u.error !== "None" ? " (" + String(u.error).slice(0, 220) + ")" : ""}${u.since && ["stopped", "unknown"].includes(u.status) ? " since " + van(u.since) : ""}`).join("\n") + live +
    (col.run?.steps_source && status !== "superseded" ? `\nsteps from the ${col.run.steps_source}` : "") +
    (sup?.earlier?.length ? `\nearlier post-plans: ${sup.earlier.join("; ")}` : "") +
    (t0 ? `\nstarted ${van(t0)}${t1 ? ", ended " + van(t1) : ""}${dur !== null ? `, ${dur.toFixed(1)} min` : ""}` : "") +
    (fill !== undefined ? `\nprogress ~${Math.round(fill * 100)}% (elapsed vs the median duration of this test elsewhere)` : "") + (SKIP_REASON[test] && status === "skipped" ? "\n" + SKIP_REASON[test] : "") +
    units.filter((u) => u.rederived).map((u) => u.rederived.g06
      ? `\n${u.unit}: ${u.rederived.label_tag || "re-derived"}: ${u.rederived.status} (G-06 ${u.rederived.g06.status}, client CPU p95 ${num(u.rederived.g06.client_cpu_p95, 1)}%); engine: ${u.engine} (G-06 ${u.rederived.engine_g06?.status || "-"}, ${u.rederived.engine_g06?.detail || "-"})`
      : `\n${u.unit}: ${u.rederived.label_tag || "re-derived (H-30)"}: ${u.rederived.status} (${u.rederived.label || "-"}; step above ${u.rederived.step_above || "-"}, p99 median ${num(u.rederived.step_above_p99_ms, 0)} ms of ${(u.rederived.step_above_sample_p99_ms || []).map((x: number) => num(x, 0)).join(", ")}); engine: ${u.engine} (${u.rederived.engine_label || "-"})`).join("");
  void s0;
  return { status, notStarted, steps, units, fill, tip, rederived: units.some((u) => u.rederived) };
}

export function Matrix({ cols, explain, results, sel, onPick }: { cols: Col[]; explain: Doc | null; results: Doc | null; sel: Sel | null; onPick: (s: Sel) => void }) {
  const tests = testOrder(cols, explain);
  const now = Date.now();
  const title = (id: string) => explain?.tests?.[id]?.title || "";
  const groups: { job: string; n: number }[] = [];
  for (const c of cols) {
    const g = groups[groups.length - 1];
    if (g && g.job === c.job.id) g.n++; else groups.push({ job: c.job.id, n: 1 });
  }
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="mx">
        <thead>
          <tr><th className="t" rowSpan={3}>test</th>{groups.map((g) => <th key={g.job} colSpan={2 * g.n} className="gh">{g.job}</th>)}</tr>
          <tr>{cols.map((c) => <th key={c.key} colSpan={2} title={c.title} className="sub">{c.sub ? c.sub : c.run?.slot !== undefined && c.run?.slot !== null ? `s${c.run.slot}` : ""}</th>)}</tr>
          <tr>{cols.map((c) => [<th key={c.key + "o"}>OS</th>, <th key={c.key + "c"}>CH</th>])}</tr>
        </thead>
        <tbody>
          {tests.map((t) => (
            <tr key={t}>
              <td className="t"><span title={title(t)} onClick={() => onPick({ kind: "test", test: t, title: `${t} ${title(t)}` })}>{t}</span> <span className="k" style={{ cursor: "default", color: "#5f6b7a" }}>{title(t).slice(0, 26)}</span></td>
              {cols.map((col) => (["os", "ch"] as const).map((side) => {
                const c = cellFor(col, cols, t, side, now);
                const cpt = campaignTest(explain, t)[0]?.test || null;
                if (cpt && (cpt.queries_planned || []).length && c.status !== "none" && c.status !== "na") {
                  const ran = unitRan(results, col, t, side);
                  const cv = coverage(cpt, ran);
                  c.tip += `\nqueries: ${cv.text}${ran ? "" : " (planned)"}${cv.lines.length ? "\n  " + cv.lines.join("\n  ") : ""}`;
                }
                // failure records (failures.json): this cell's own cause, and an earlier attempt that failed
                const recs = cellRecords(results, col.job.id, t, side);
                const own = recs.find((r) => r.conductor_run === col.cr);
                if (own) c.tip = c.tip.replace("\n", `\n${own.cause} (${own.counts ? "counts" : supText(own)})\n`);
                const earlier = !own && c.status !== "superseded" && col.run?.current !== false ? recs.find((r) => !r.counts && r.superseded_by?.decision !== "history") : null;
                if (earlier) c.tip += `\nearlier attempt failed: ${earlier.cause} in ${earlier.conductor_run} (${supText(earlier)})`;
                if (c.status === "np") return <td key={col.key + side}><span className="c c-np" title={c.tip}>np</span></td>;
                if (c.status === "none" || c.status === "na") return <td key={col.key + side}><span className="c c-na" title={c.tip} /></td>;
                const isSel = sel?.kind === "unit" && sel.col === col.key && sel.test === t && sel.side === side;
                return (
                  <td key={col.key + side}>
                    <span className={`c c-${c.status}${c.notStarted ? " c-ns" : ""}${isSel ? " c-sel" : ""}${earlier ? " c-earlier" : ""}${c.rederived ? " c-rd" : ""}`} title={c.tip}
                      onClick={() => onPick({ kind: "unit", job: col.job.id, col: col.key, test: t, side, title: `${t} ${side.toUpperCase()} on ${col.label}` })}>
                      {c.status === "running" && <i style={{ height: `${Math.round(100 * (c.fill ?? 0.5))}%` }} />}
                      {c.rederived ? "r" : c.status === "failed" ? "x" : c.status === "superseded" ? "~" : c.status === "skipped" ? "-" : c.status === "stopped" ? (c.notStarted ? "n" : "s") : c.status === "unknown" ? "?" : ""}
                    </span>
                  </td>
                );
              }))}
            </tr>
          ))}
        </tbody>
      </table>
      <div className="legend">
        <span><span className="c c-done" /> done</span><span><span className="c c-running"><i style={{ height: "40%" }} /></span> running (fill = elapsed vs typical)</span>
        <span><span className="c c-pending" /> pending</span><span><span className="c c-failed">x</span> failed or invalid (gate on hover)</span>
        <span><span className="c c-skipped">-</span> skipped or expected not run (reason on hover)</span><span><span className="c c-stopped">s</span> stopped while running: the run ended or halted</span><span><span className="c c-stopped c-ns">n</span> not started: the run halted or ended before this step (reason on hover)</span>
        <span><span className="c c-unknown">?</span> unknown: no current heartbeat</span><span><span className="c c-na" style={{ border: "1px dotted #b6bec9" }} /> not in this run</span>
        <span><span className="c c-np">np</span> not in the job's plan or dropped by it (drop_tests; the decision on hover, e.g. D-78)</span>
        <span><span className="c c-superseded">~</span> superseded: rerun by a later post-plan (decision on hover; does not count)</span>
        <span>main / D-80 = a round's main plan run and its post-plan run</span>
        <span><span className="c c-done c-earlier" /> corner dot: an earlier attempt failed (superseded; cause on hover)</span>
        <span><span className="c c-done c-rd">r</span> re-derived offline (H-30 saturation verdict; D-85/D-87/D-89 G-06): judged again from the saved records; the engine's verdict on hover</span>
        <span>s0..s3 = tune trial slots (candidate pair on hover)</span>
      </div>
    </div>
  );
}
