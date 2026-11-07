// SPDX-License-Identifier: Apache-2.0
import { Doc, toDate, van } from "../data";
import { Sel } from "./Panel";

export type Cell = { status: string; steps: Doc[]; units: Doc[]; fill?: number; tip: string };
// One matrix column pair (OS, CH): a job's conductor run. A tune job has one per trial slot.
export type Col = { key: string; job: Doc; cr: string; label: string; title: string; steps: Doc[]; run: Doc };

const SKIP_REASON: Record<string, string> = {
  "TC-SER-03": "Expected not run: the cold-cache test needs node reboots (gate G-16), which the managed OpenSearch topology does not allow.",
};

export function columns(camp: Doc | null, results: Doc | null): Col[] {
  const out: Col[] = [];
  for (const j of (camp?.jobs || []) as Doc[]) {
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
      out.push({ key: `${j.id}:${cr}`, job: j, cr, run: r, steps: r.steps || [],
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
  const current = col.job.current;
  for (const s of steps) {
    const ur: Doc[] = s.units_result || [];
    for (const u of s.units || []) {
      if (!(u.endsWith("-" + side) || u.endsWith("-both"))) continue;
      const r = ur.find((x) => x.unit === u);
      const st = r?.status || (s.status === "running" || current === s.key ? "running" : s.status || "pending");
      units.push({ unit: u, step: s, status: st, gates_failed: r?.gates_failed, error: r?.error, result_status: r?.result_status });
    }
  }
  if (!steps.length || !units.length) {
    const skipped = SKIP_REASON[test];
    return { status: steps.length ? "na" : (skipped && col.job.phase === "done" ? "skipped" : "none"), steps, units, tip: skipped || "not part of this run's plan or round" };
  }
  const st = units.map((u) => u.status);
  let status = "pending";
  if (st.some((x) => x === "failed" || x === "invalid")) status = "failed";
  else if (st.some((x) => x === "running")) status = "running";
  else if (st.every((x) => x === "done")) status = "done";
  else if (st.every((x) => x === "skipped")) status = "skipped";
  let fill: number | undefined;
  const run = steps.find((s) => s.status === "running" || current === s.key);
  if (status === "running" && run?.started) {
    const typ = typicalDuration(cols, test);
    if (typ) fill = Math.min(0.95, (now - toDate(run.started)!.getTime()) / typ);
  }
  const s0 = steps[steps.length - 1];
  const dur = s0.started && s0.ended ? (toDate(s0.ended)!.getTime() - toDate(s0.started)!.getTime()) / 60000 : null;
  const tip = `${col.label} ${test} ${side.toUpperCase()}: ${status}\n` + units.map((u) => `${u.unit}: ${u.status}${u.gates_failed?.length ? " gates " + u.gates_failed.join(",") : ""}${u.error ? " " + String(u.error).slice(0, 120) : ""}`).join("\n") +
    `\nstarted ${van(s0.started)}${s0.ended ? ", ended " + van(s0.ended) : ""}${dur !== null ? `, ${dur.toFixed(1)} min` : ""}` +
    (fill !== undefined ? `\nprogress ~${Math.round(fill * 100)}% (elapsed vs the median duration of this test elsewhere)` : "") + (SKIP_REASON[test] && status === "skipped" ? "\n" + SKIP_REASON[test] : "");
  return { status, steps, units, fill, tip };
}

export function Matrix({ cols, explain, sel, onPick }: { cols: Col[]; explain: Doc | null; sel: Sel | null; onPick: (s: Sel) => void }) {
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
          <tr>{cols.map((c) => <th key={c.key} colSpan={2} title={c.title} className="sub">{c.run?.slot !== undefined && c.run?.slot !== null ? `s${c.run.slot}` : ""}</th>)}</tr>
          <tr>{cols.map((c) => [<th key={c.key + "o"}>OS</th>, <th key={c.key + "c"}>CH</th>])}</tr>
        </thead>
        <tbody>
          {tests.map((t) => (
            <tr key={t}>
              <td className="t"><span title={title(t)} onClick={() => onPick({ kind: "test", test: t, title: `${t} ${title(t)}` })}>{t}</span> <span className="k" style={{ cursor: "default", color: "#5f6b7a" }}>{title(t).slice(0, 26)}</span></td>
              {cols.map((col) => (["os", "ch"] as const).map((side) => {
                const c = cellFor(col, cols, t, side, now);
                if (c.status === "none" || c.status === "na") return <td key={col.key + side}><span className="c c-na" title={c.tip} /></td>;
                const isSel = sel?.kind === "unit" && sel.col === col.key && sel.test === t && sel.side === side;
                return (
                  <td key={col.key + side}>
                    <span className={`c c-${c.status}${isSel ? " c-sel" : ""}`} title={c.tip}
                      onClick={() => onPick({ kind: "unit", job: col.job.id, col: col.key, test: t, side, title: `${t} ${side.toUpperCase()} on ${col.label}` })}>
                      {c.status === "running" && <i style={{ height: `${Math.round(100 * (c.fill ?? 0.5))}%` }} />}
                      {c.status === "failed" ? "x" : c.status === "skipped" ? "-" : ""}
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
        <span><span className="c c-skipped">-</span> skipped or expected not run (reason on hover)</span><span><span className="c c-na" style={{ border: "1px dotted #b6bec9" }} /> not in this run</span>
        <span>s0..s3 = tune trial slots (candidate pair on hover)</span>
      </div>
    </div>
  );
}
