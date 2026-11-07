// SPDX-License-Identifier: Apache-2.0
import { Doc, toDate, van } from "../data";
import { Sel } from "./Panel";

export type Cell = { status: string; steps: Doc[]; units: Doc[]; fill?: number; tip: string };

const SKIP_REASON: Record<string, string> = {
  "TC-SER-03": "Expected not run: the cold-cache test needs node reboots (gate G-16), which the managed OpenSearch topology does not allow.",
};

export function stepsFor(results: Doc | null, run: string | undefined): Doc[] {
  return (run && results?.stacks?.[run]?.steps) || [];
}

export function testOrder(results: Doc | null, explain: Doc | null): string[] {
  const seen: string[] = [];
  for (const s of Object.values(results?.stacks || {}) as Doc[]) for (const st of s.steps || []) if (!seen.includes(st.test)) seen.push(st.test);
  for (const k of Object.keys(explain?.tests || {})) if (!seen.includes(k)) seen.push(k);
  return seen;
}

export function typicalDuration(results: Doc | null, test: string): number | null {
  const d: number[] = [];
  for (const s of Object.values(results?.stacks || {}) as Doc[])
    for (const st of s.steps || [])
      if (st.test === test && st.status === "done" && st.started && st.ended) d.push(toDate(st.ended)!.getTime() - toDate(st.started)!.getTime());
  if (!d.length) return null;
  d.sort((a, b) => a - b);
  return d[Math.floor(d.length / 2)];
}

export function cellFor(job: Doc, results: Doc | null, test: string, side: "os" | "ch", now: number): Cell {
  const steps = stepsFor(results, job.stack).filter((s) => s.test === test);
  const units: Doc[] = [];
  for (const s of steps) {
    const ur: Doc[] = s.units_result || [];
    for (const u of s.units || []) {
      if (!(u.endsWith("-" + side) || u.endsWith("-both"))) continue;
      const r = ur.find((x) => x.unit === u);
      units.push({ unit: u, step: s, status: r?.status || (job.current === s.key ? "running" : s.status || "pending"), gates_failed: r?.gates_failed, error: r?.error, result_status: r?.result_status });
    }
  }
  if (!steps.length || !units.length) {
    const skipped = SKIP_REASON[test];
    return { status: steps.length ? "na" : (skipped && job.phase === "done" ? "skipped" : "none"), steps, units, tip: skipped || "not part of this job's plan or round" };
  }
  const st = units.map((u) => u.status);
  let status = "pending";
  if (st.some((x) => x === "failed" || x === "invalid")) status = "failed";
  else if (st.some((x) => x === "running")) status = "running";
  else if (st.every((x) => x === "done")) status = "done";
  else if (st.every((x) => x === "skipped")) status = "skipped";
  let fill: number | undefined;
  const run = steps.find((s) => job.current === s.key);
  if (status === "running" && run?.started) {
    const typ = typicalDuration(results, test);
    if (typ) fill = Math.min(0.95, (now - toDate(run.started)!.getTime()) / typ);
  }
  const s0 = steps[steps.length - 1];
  const dur = s0.started && s0.ended ? (toDate(s0.ended)!.getTime() - toDate(s0.started)!.getTime()) / 60000 : null;
  const tip = `${job.id} ${test} ${side.toUpperCase()}: ${status}\n` + units.map((u) => `${u.unit}: ${u.status}${u.gates_failed?.length ? " gates " + u.gates_failed.join(",") : ""}${u.error ? " " + String(u.error).slice(0, 120) : ""}`).join("\n") +
    `\nstarted ${van(s0.started)}${s0.ended ? ", ended " + van(s0.ended) : ""}${dur !== null ? `, ${dur.toFixed(1)} min` : ""}` +
    (fill !== undefined ? `\nprogress ~${Math.round(fill * 100)}% (elapsed vs the median duration of this test elsewhere)` : "") + (SKIP_REASON[test] && status === "skipped" ? "\n" + SKIP_REASON[test] : "");
  return { status, steps, units, fill, tip };
}

export function Matrix({ camp, results, explain, sel, onPick }: { camp: Doc | null; results: Doc | null; explain: Doc | null; sel: Sel | null; onPick: (s: Sel) => void }) {
  const jobs: Doc[] = (camp?.jobs || []).filter((j: Doc) => results?.stacks?.[j.stack]?.steps?.length || ["round", "repro", "tuned_round", "adopt"].includes(j.kind));
  const tests = testOrder(results, explain);
  const now = Date.now();
  const title = (id: string) => explain?.tests?.[id]?.title || "";
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="mx">
        <thead>
          <tr><th className="t" rowSpan={2}>test</th>{jobs.map((j) => <th key={j.id} colSpan={2} title={`${j.kind} on ${j.stack}: ${j.phase}`}>{j.id}</th>)}</tr>
          <tr>{jobs.map((j) => [<th key={j.id + "o"}>OS</th>, <th key={j.id + "c"}>CH</th>])}</tr>
        </thead>
        <tbody>
          {tests.map((t) => (
            <tr key={t}>
              <td className="t"><span title={title(t)} onClick={() => onPick({ kind: "test", test: t, title: `${t} ${title(t)}` })}>{t}</span> <span className="k" style={{ cursor: "default", color: "#5f6b7a" }}>{title(t).slice(0, 26)}</span></td>
              {jobs.map((j) => (["os", "ch"] as const).map((side) => {
                const c = cellFor(j, results, t, side, now);
                if (c.status === "none" || c.status === "na") return <td key={j.id + side}><span className="c c-na" title={c.tip} /></td>;
                const isSel = sel?.kind === "unit" && sel.job === j.id && sel.test === t && sel.side === side;
                return (
                  <td key={j.id + side}>
                    <span className={`c c-${c.status}${isSel ? " c-sel" : ""}`} title={c.tip}
                      onClick={() => onPick({ kind: "unit", job: j.id, test: t, side, title: `${t} ${side.toUpperCase()} on ${j.id}` })}>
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
        <span><span className="c c-skipped">-</span> skipped or expected not run (reason on hover)</span><span><span className="c c-na" style={{ border: "1px dotted #b6bec9" }} /> not in this job</span>
      </div>
    </div>
  );
}
