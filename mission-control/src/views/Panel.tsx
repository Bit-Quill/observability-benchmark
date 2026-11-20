// SPDX-License-Identifier: Apache-2.0
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import { Doc, EXPECTED, num, toDate, utc, van } from "../data";
import { cellFor, Col, typicalDuration } from "./Matrix";
import { Fence, Md } from "./Md";
import { Attempts, cellRecords, JobFailures } from "./Failures";
import { systemLabel } from "../campaigns";

export type Sel = { kind: "unit" | "test" | "job"; job?: string; col?: string; test?: string; side?: "os" | "ch"; title: string };

function T({ v }: { v: any }) {
  return <span title={utc(v)}>{van(v)}</span>;
}

// A per-test time from the publisher's schedule: UTC with America/Vancouver beside it, marked actual or estimate.
export function When({ v, kind, basis }: { v: any; kind?: string; basis?: string }) {
  if (!v) return <span className="k">-</span>;
  const d = toDate(v);
  return (
    <span title={basis || ""} className="when">{d ? d.toISOString().slice(5, 16).replace("T", " ") + "Z" : "-"}
      <span className="k"> ({van(v)} Vancouver)</span> <span className={kind === "estimate" || !kind ? "warn" : "k"} title={kind === "derived" ? "the conductor has not archived this step's start yet: it started when the step before it ended" : ""}>{kind === "actual" ? "actual" : kind === "derived" ? "actual (end of the step before)" : "est."}</span></span>
  );
}

// The schedule rows of one test and system in a job (the main plan's or the post-plan's).
export function schedOf(j: Doc | undefined, test: string, side: string): Doc[] {
  return ((j?.schedule || []) as Doc[]).filter((r) => r.test === test && (r.system === side || r.system === "both"));
}

export function Spark({ pts, w = 160, h = 24 }: { pts: [number, number | null][]; w?: number; h?: number }) {
  const p = pts.filter((x) => x[1] !== null) as [number, number][];
  if (p.length < 2) return <span className="k">no samples</span>;
  const xs = p.map((x) => x[0]), ys = p.map((x) => x[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(0, ...ys), y1 = Math.max(...ys) || 1;
  const d = p.map(([x, y]) => `${(((x - x0) / (x1 - x0 || 1)) * w).toFixed(1)},${(h - ((y - y0) / (y1 - y0 || 1)) * h).toFixed(1)}`).join(" ");
  return <svg className="spark" width={w} height={h}><polyline points={d} fill="none" stroke="#0972d3" strokeWidth="1" /></svg>;
}

// the largest per-step lag p99 that G-06 judged, for one line of text
function fmtLag(lag: Doc | undefined): string {
  const v = Object.values(lag || {}).filter((x) => typeof x === "number") as number[];
  return v.length ? num(Math.min(...v), 2) + " .. " + num(Math.max(...v), 2) : "-";
}

function KV({ rows }: { rows: [string, any][] }) {
  return <div className="kv">{rows.filter((r) => r[1] !== undefined && r[1] !== null && r[1] !== "").map(([k, v]) => [<span key={k + "k"}>{k}</span>, <span key={k + "v"}>{v}</span>])}</div>;
}

// The running part's progress file (contract 3.2): what the conductor is doing now, as of when it wrote it.
function PartProgress({ p, now }: { p: Doc; now: number }) {
  const g: Doc = p.progress || {};
  const c: Doc = g.counters || {};
  const as = g.written_at || p.observed_at;
  const stale = as && now - (toDate(as)?.getTime() || 0) > 120_000;
  // a stale progress file says nothing about the time since it was written: elapsed counts to its last write
  const asT = toDate(as)?.getTime();
  const el = g.unit_started_at ? Math.round(((stale && asT ? asT : now) - toDate(g.unit_started_at)!.getTime()) / 1000) : null;
  const tg: Doc[] = g.targets || [];
  return (
    <div className={"box" + (stale ? " stale" : "")}>
      <div className="sec">In progress on {p.label} <span className={stale ? "warn" : "k"} title={utc(as)}>{stale ? `stale since ${van(as)}` : `as of ${van(as)}`}</span></div>
      <KV rows={[["unit", g.unit || p.current], ["phase", g.phase_detail], ["units running", (g.units_running || []).join(", ") || undefined],
        ["part", `${p.units_done}/${p.units_total} units done`],
        ["unit ends", g.eta_unit_at ? <span title={g.eta_basis || ""}><T v={g.eta_unit_at} /> ({g.eta_basis || "basis not given"})</span> : "no estimate in the progress file"],
        ["elapsed", el !== null ? `${el} s${stale ? " at its last progress write" : ""}${g.budget_s ? ` of a ${g.budget_s} s budget${el > g.budget_s ? " (over budget; failed at 3x)" : ""}` : ""}` : undefined],
        ["part ends", p.eta_at ? <span title={p.eta_basis || ""}><T v={p.eta_at} /> ({p.eta_basis || "-"})</span> : undefined],
        ["rows", c.rows_total ? `${num(c.rows_done)} / ${num(c.rows_total)} at ${num(c.rows_per_s_60s)} rows/s` : undefined],
        ["requests", c.requests_planned ? `${num(c.requests_done)} / ${num(c.requests_planned)}` : (c.requests_done != null ? num(c.requests_done) : undefined)],
        ["p50 / p95 / p99 (interim, 60 s)", c.p50_ms_60s != null ? `${num(c.p50_ms_60s, 1)} / ${num(c.p95_ms_60s, 1)} / ${num(c.p99_ms_60s, 1)} ms` : undefined],
        ["errors / retries / ambiguous", [c.errors, c.retries, c.ambiguous].some((x) => x != null) ? `${c.errors ?? "-"} / ${c.retries ?? "-"} / ${c.ambiguous ?? "-"}` : undefined],
        ["client CPU / lag p99", c.client_cpu_pct != null || c.lag_p99_ms != null ? `${num(c.client_cpu_pct, 0)}% / ${num(c.lag_p99_ms, 1)} ms` : undefined]]} />
      {tg.map((t) => (
        <div key={t.name} className="tgt"><span className="k">{t.name}</span>
          <span className="bar"><i style={{ width: `${t.rows_total ? Math.min(100, (100 * t.rows_done) / t.rows_total) : 0}%` }} /></span>
          {num(t.rows_done)} / {num(t.rows_total)} at {num(t.rows_per_s_60s)}/s</div>
      ))}
      {!g.unit && !g.phase_detail && <div className="k">The progress file has no unit detail yet (fields are null, never guessed).</div>}
    </div>
  );
}

function rate(pts: [number, number | null][], win = 900): number | null {
  const p = pts.filter((x) => x[1] !== null) as [number, number][];
  if (p.length < 2) return null;
  const last = p[p.length - 1];
  const first = p.find((x) => x[0] >= last[0] - win) || p[0];
  return last[0] > first[0] ? (last[1] - first[1]) / (last[0] - first[0]) : null;
}

function conditionText(c: Doc): string {
  const parts: string[] = [];
  if (c.tier) parts.push(`tier ${c.tier}`);
  if (c.systems) parts.push(`on ${(c.systems as string[]).map(systemLabel).join(" and ")}`);
  if (c.rounds) parts.push(Array.isArray(c.rounds) ? `in round${c.rounds.length > 1 ? "s" : ""} ${c.rounds.join(", ")}` : String(c.rounds));
  if (c.pending) parts.push("plan file pending");
  if (c.plan === "T1 trial") parts.push("in every tune trial slot, at that slot's candidate settings");
  return parts.join(", ");
}

function Query({ q, open }: { q: Doc; open?: boolean }) {
  return (
    <ExpandableSection variant="footer" headerText={`${q.id} ${q.title}`} defaultExpanded={open}>
      <table className="qt md"><tbody>{(q.facts || []).map((f: string[], i: number) => <tr key={i}><td>{f[0]}</td><td><Md text={f[1]} /></td></tr>)}</tbody></table>
      {q.limits?.length > 0 && <ul className="md-ul">{q.limits.map((x: string, i: number) => <li key={i}><Md text={x} /></li>)}</ul>}
      <div className="sec">Templates (catalog {q.file})</div>
      <Fence label="OpenSearch PPL" text={q.template?.ppl || ""} />
      {q.template?.opensearch_sql && <Fence label="OpenSearch SQL" text={q.template.opensearch_sql} />}
      <Fence label="ClickHouse SQL" text={q.template?.clickhouse_sql || ""} />
      <div className="sec">Rendered for round {q.rendered?.round}, literal set {q.rendered?.literal_set}: {Object.entries(q.rendered?.literals || {}).map(([k, v]) => `${k}=${v}`).join(", ")}</div>
      <Fence label="PPL sent to OpenSearch" text={q.rendered?.ppl || ""} />
      {q.rendered?.opensearch_sql && <Fence label="OpenSearch SQL sent" text={q.rendered.opensearch_sql} />}
      <Fence label={`ClickHouse SQL sent (database ${q.rendered?.clickhouse_database || ""})`} text={q.rendered?.clickhouse_sql || ""} />
      <div className="sec">Response</div>
      <Md text={q.answer_markdown} />
    </ExpandableSection>
  );
}

// Parameters of a test in one tier: a value given per tier ({XS: 60, S: 420}) shows that tier's value.
function tierParams(p: Doc, tier: string): Doc {
  const o: Doc = {};
  for (const [k, v] of Object.entries(p || {})) o[k] = v && typeof v === "object" && !Array.isArray(v) && tier in (v as Doc) ? (v as Doc)[tier] : v;
  return o;
}

// The queries a test runs in the selected campaign: planned by its selector, minus those one engine cannot run as
// written; with a unit, what that unit's result actually has.
export function coverage(cpt: Doc | null, ran: string[] | null): { text: string; lines: string[] } {
  if (!cpt || !(cpt.queries_planned || []).length) return { text: ran?.length ? `${ran.length} queries in the result` : "no catalog query", lines: [] };
  const planned: string[] = cpt.queries_planned;
  const excl: Doc = cpt.excluded || {};
  const lines: string[] = Object.entries(excl).map(([q, r]) => `${q}: ${r}`);
  if (ran) {
    const set = new Set(ran);
    const missing = (cpt.queries_run as string[]).filter((q) => !set.has(q));
    for (const q of missing) lines.push(`${q}: planned but not in this unit's result`);
    return { text: `${planned.filter((q) => set.has(q)).length} of ${planned.length} run`, lines };
  }
  return { text: `${cpt.queries_run.length} of ${planned.length} run`, lines };
}

export function campaignTest(explain: Doc | null, id: string): { plan: Doc; test: Doc }[] {
  return ((explain?.campaign_plans || []) as Doc[]).filter((p) => p.tests?.[id]).map((p) => ({ plan: p, test: p.tests[id] }));
}

// The headline result of one archived unit (results.json units): the reading the test produces.
export function unitResult(u: Doc | undefined): string | null {
  if (!u) return null;
  if (u.headline) return u.headline;
  if (u.ingest) return `${num(u.ingest.rows)} rows at ${num(u.ingest.rows_per_s)} rows/s in ${num(u.ingest.seconds, 0)} s`;
  if (u.validation) return `answers: ${Object.entries(u.validation.counts || {}).map(([k, v]) => `${v} ${k}`).join(", ")}`;
  const q = Object.values((u.queries || {}) as Doc) as Doc[];
  if (q.length) {
    const p50 = q.map((x) => x.p50).filter((x) => x > 0);
    const gm = p50.length ? Math.exp(p50.reduce((a, x) => a + Math.log(x), 0) / p50.length) : null;
    const ns = [...new Set(q.map((x) => x.n).filter((x) => x != null))];
    const hasP90 = q.some((x) => x.p90 != null);
    const worst = (k: string) => Math.max(...q.map((x) => x[k]).filter((x) => x != null));
    return `${q.length} queries, n=${ns.join("/") || "-"} each: geomean p50 ${num(gm, 1)} ms${hasP90 ? `, slowest p90 ${num(worst("p90"), 1)} ms` : ""}${q.some((x) => x.p99 != null) ? `, slowest p99 ${num(worst("p99"), 1)} ms${ns.length && Math.min(...(ns as number[])) < 100 ? " (~max)" : ""}` : ""}`;
  }
  return u.status ? `result ${u.status}` : null;
}

// Progress and results of one test in every run of the campaign's current work, per round (job) and system.
function TestProgress({ id, cols, results, onPick, now }: { id: string; cols: Col[]; results: Doc | null; onPick?: (s: Sel) => void; now: number }) {
  const rows: JSX.Element[] = [];
  for (const col of cols) {
    for (const side of ["os", "ch"] as const) {
      const c = cellFor(col, cols, id, side, now);
      if ((c.status === "none" || c.status === "na") && !schedOf(col.job, id, side).length) continue;
      const st = results?.stacks?.[col.part?.stack_run || col.job.stack] || {};
      const us: Doc[] = (st.units || []).filter((u: Doc) => u.crun === col.cr && u.test === id && (u.side === side || u.side === "both"));
      const recs = cellRecords(results, col.job.id, id, side).filter((r) => r.conductor_run === col.cr);
      const res = c.status === "done" ? unitResult(us[us.length - 1]) : null;
      const why = recs[0]?.cause || (["failed", "superseded", "stopped", "unknown"].includes(c.status) ? c.units.map((u) => u.error).filter(Boolean)[0] : null);
      const live = c.status === "running" && col.run?.current !== false ? col.job.current_detail : null;
      const label = (c.status === "np" ? "not in plan" : (c.status === "none" || c.status === "na") ? "pending (round not started)" : c.status) + (c.rederived ? ` ${c.units.find((u) => u.rederived)?.rederived?.label_tag || "re-derived (H-30)"}; engine: ${c.units.map((u) => u.engine).join(", ")}` : "");
      const sr = schedOf(col.job, id, side);
      const s0r = sr[0];
      const s1r = sr[sr.length - 1];
      rows.push(
        <tr key={col.key + side} className="clk" onClick={() => c.status !== "np" && onPick?.({ kind: "unit", job: col.job.id, col: col.key, test: id, side, title: `${id} ${side.toUpperCase()} on ${col.label}` })}>
          <td>{col.label}{col.sub ? " " + col.sub : ""}</td><td>{side.toUpperCase()}</td>
          <td><span className={`c c-${c.status}`} /> {label}{st.interim && c.status === "done" ? " (interim)" : ""}</td>
          <td>{s0r ? <When v={s0r.start} kind={s0r.start_kind} basis={s0r.basis} /> : <span className="k">-</span>}</td>
          <td>{s1r ? <When v={s1r.end} kind={s1r.end_kind} basis={s1r.basis} /> : <span className="k">-</span>}</td>
          <td>{res || live || (why ? String(why).slice(0, 300) : "")}</td>
        </tr>);
    }
  }
  if (!rows.length) return <div className="k">No run of this campaign has this test yet.</div>;
  return (
    <table className="qt tp"><thead><tr><th>round / run</th><th>system</th><th>state</th><th title="actual from the engine, or estimated from the round's ETA (hover for the basis)">start (UTC)</th><th title="actual from the engine, or estimated: a running test from its measured progress, a pending one from the round's remaining time by typical durations">end (UTC)</th><th>result, live step or cause</th></tr></thead>
      <tbody>{rows}</tbody></table>
  );
}

function TestPanel({ id, explain, camp, ran, cols, results, onPick, now }: { id: string; explain: Doc | null; camp: Doc | null; ran?: string[] | null; cols?: Col[]; results?: Doc | null; onPick?: (s: Sel) => void; now?: number }) {
  const t = explain?.tests?.[id];
  const tp = explain?.test_plan?.[id];
  const pu: Doc | undefined = explain?.purpose?.[id];
  const code = explain?.code?.[t?.type] || null;
  const commit = (camp?.jobs || []).map((j: Doc) => j.code_commit).find(Boolean);
  const conds: Doc[] = t?.conditions || [];
  const mine = campaignTest(explain, id);
  const cpt = mine[0]?.test || null;
  const cov = coverage(cpt, ran ?? null);
  const qs: string[] = cpt ? (ran ? (cpt.queries_planned as string[]).filter((q) => ran.includes(q)) : cpt.queries_run) : (t?.queries || []);
  const missing = ((explain?.missing || []) as Doc[]).filter((m) => m.test === id);
  const jobsOf = (plan: Doc) => ((camp?.jobs || []) as Doc[]).filter((j) => (plan.jobs || []).includes(j.id));
  return (
    <div>
      <div className="sec">What it does</div>
      {pu?.what ? <div>{pu.what}</div> : <div className="warn">No plain description for {id} in docs/test-purpose.md (the truth check reports it).</div>}
      {tp?.procedure && <div className="k" style={{ marginTop: 2 }}>Procedure: <Md text={tp.procedure} /></div>}
      {!explain && <div className="k">Explanations are loading.</div>}
      <div className="sec">Why it's needed</div>
      {pu?.why ? <div>{pu.why}</div> : <div className="warn">No reason recorded for {id}.</div>}
      {pu?.pass && <div><b>Pass:</b> {pu.pass}{(pu.pass_gates || []).length ? <ul className="md-ul">{pu.pass_gates.map((g: Doc) => <li key={g.id}>{g.id}{g.title ? " " + g.title : ""}: {g.meaning || "-"}</li>)}</ul> : null}</div>}
      {missing.length > 0 && <div className="warn">Explanation incomplete: {missing.map((m) => `${m.plan} lacks ${m.lacks.join(", ")}`).join("; ")}</div>}
      <KV rows={[["test", `${id} ${t?.title || tp?.test || cpt?.title || ""}`],
        ["what it measures", tp ? <Md text={tp.metrics} /> : undefined],
        ["type / phase", t ? `${t.type} / ${t.phase}` : cpt ? `${cpt.type} / ${cpt.phase || "-"}` : undefined],
        ["code", code ? `${code.path}:${code.line} (${code.function})${commit ? " at commit " + commit : ""}` : undefined],
        ["expected", id === "TC-SER-03" ? EXPECTED.cold : undefined]]} />
      <div className="sec">How it runs in campaign {explain?.campaign || ""}</div>
      {mine.length ? <ul className="md-ul">{mine.map(({ plan, test }) => (
        <li key={plan.file}><b>{plan.name}</b> ({plan.file}){plan.role ? `, ${plan.role === "post-plan" ? "post-plan after the main plan" : "main plan"}` : ""}{plan.jobs?.length ? ` of ${plan.jobs.join(", ")}` : ""}{plan.decisions?.length ? `, decisions ${plan.decisions.join(", ")}` : ""}{plan.tuning ? `, tuning ${plan.tuning}` : ""}{plan.rounds ? `, ${plan.rounds} round${plan.rounds > 1 ? "s" : ""}` : ""}
          {jobsOf(plan).some((j) => j.scored === false) ? <span className="warn"> not scored ({jobsOf(plan).filter((j) => j.scored === false).map((j) => j.id).join(", ")})</span> : jobsOf(plan).length ? <span className="k"> scored</span> : null}
          {plan.header ? <div className="k">{plan.header}</div> : null}
          {test.quick_na ? <div className="warn">not applicable here: {test.quick_na}</div> : null}
          {(plan.tiers?.length ? plan.tiers : [plan.tier]).map((tier: string) => (
            <div key={tier}>tier <b>{tier}</b>: parameters <code className="ic">{JSON.stringify(tierParams(test.params, tier))}</code>
              {test.defaults ? <> plan defaults for {test.type} <code className="ic">{JSON.stringify(test.defaults)}</code></> : null}</div>))}
          {plan.budget_factor ? <div className="k">a unit that runs longer than {plan.budget_factor} x its budget_s fails and the run continues</div> : null}
        </li>))}</ul>
        : <div className="k">This test is not in the campaign's plans.</div>}
      {cols && <><div className="sec">Progress and results per round</div>
        <TestProgress id={id} cols={cols} results={results || null} onPick={onPick} now={now || Date.now()} /></>}
      <div className="sec">Queries: {cov.text}{ran ? " (this unit's result)" : ""}</div>
      {cov.lines.length > 0 && <ul className="md-ul">{cov.lines.map((l) => <li key={l}>{l}</li>)}</ul>}
      <ExpandableSection variant="footer" headerText={`In the full plan (T0, T1, trials, post-plan)`}>
        {tp ? <><div className="sec">Procedure in the full plan</div><Md text={tp.procedure} /></> : null}
        <ul className="md-ul">{conds.map((c, i) => (
          <li key={i}><b>{c.plan}</b> ({c.file}): {conditionText(c)}{c.params && Object.keys(c.params).length ? <>; parameters <code className="ic">{JSON.stringify(c.params)}</code></> : ""}</li>
        ))}</ul>
        <div className="sec">Requests, checks and pass rule</div>
        <Md text={t?.markdown} />
      </ExpandableSection>
      <ExpandableSection variant="footer" headerText="Checks around every unit (health, restart, row identity)">
        <Md text={explain?.common?.["C.0"]?.markdown} />
      </ExpandableSection>
      <ExpandableSection variant="footer" headerText={`Query texts (${qs.length})`} defaultExpanded={qs.length > 0 && qs.length <= 3}>
        {qs.map((q) => explain?.queries?.[q] ? <Query key={q} q={explain.queries[q]} open={qs.length === 1} /> : <div key={q}>{q}</div>)}
        {qs.length === 0 && <div className="k">This test sends no catalog query.</div>}
      </ExpandableSection>
      <ExpandableSection variant="footer" headerText="Request envelope and request record">
        <Md text={explain?.envelope} />
        <div className="k">Request record columns (requests.parquet, one row per request): {(explain?.request_record || []).join(", ")}</div>
      </ExpandableSection>
      <ExpandableSection variant="footer" headerText="Index and table schemas, sample rows">
        {Object.entries(explain?.schemas || {}).map(([k, v]) => <ExpandableSection key={k} headerText={k} variant="footer"><div className="mono">{String(v)}</div></ExpandableSection>)}
        <div className="k">Sample rows: {explain?.samples?.status || "pending data regeneration"}.</div>
      </ExpandableSection>
    </div>
  );
}

// The percentiles a unit's result actually has (a serial result: p50/p90/p99, no p95), in order.
export function percentileCols(queries: Doc): string[] {
  const has = new Set<string>();
  for (const v of Object.values(queries || {})) for (const k of ["p90", "p95", "p99"]) if ((v as Doc)?.[k] !== undefined && (v as Doc)[k] !== null) has.add(k);
  return ["p90", "p95", "p99"].filter((k) => has.has(k));
}

// p99 over fewer than 100 samples is about the largest sample: say so in the header.
export function pctLabel(k: string, n: number | null): string {
  return k === "p99" && n !== null && n < 100 ? `p99 (n=${n}, ~max)` : k;
}

export function QueryTable({ queries, other, side }: { queries: Doc; other: Doc; side: string }) {
  const cols = percentileCols(queries);
  const ns = [...new Set(Object.values(queries).map((v) => (v as Doc).n).filter((x) => x !== undefined && x !== null))] as number[];
  const n = ns.length === 1 ? ns[0] : ns.length ? Math.min(...ns) : null;
  return (
    <table className="qt" style={{ marginTop: 4 }}>
      <thead><tr><th>query</th><th>n</th><th>{side} p50</th>{cols.map((k) => <th key={k} title={k === "p99" && n !== null && n < 100 ? "fewer than 100 samples: p99 is about the largest sample" : ""}>{pctLabel(k, n)}</th>)}<th>other p50</th><th>ratio OS/CH</th></tr></thead>
      <tbody>{Object.entries(queries).sort((a, b) => a[0].localeCompare(b[0], "en", { numeric: true })).map(([q, v]: [string, any]) => {
        const o = other[q];
        const os = side === "os" ? v.p50 : o?.p50, ch = side === "ch" ? v.p50 : o?.p50;
        return <tr key={q}><td>{q}</td><td>{v.n ?? "-"}</td><td>{num(v.p50, 1)}</td>{cols.map((k) => <td key={k}>{num(v[k], 1)}</td>)}<td>{num(o?.p50, 1)}</td><td>{os && ch ? `${num(os / ch, 2)}x` : "-"}</td></tr>;
      })}</tbody>
    </table>
  );
}

function UnitPanel({ sel, cols, camp, results, loading, now }: { sel: Sel; cols: Col[]; camp: Doc | null; results: Doc | null; loading: Doc | null; now: number }) {
  const col = cols.find((c) => c.key === sel.col);
  if (!col) return <div>Run not found.</div>;
  const j = col.job;
  const c = cellFor(col, cols, sel.test!, sel.side!, now);
  const stackRun = col.part?.stack_run || j.stack;
  const st = results?.stacks?.[stackRun] || {};
  const mine = (st.units || []).filter((u: Doc) => u.crun === col.cr && u.test === sel.test);
  const res: Doc[] = mine.filter((u: Doc) => u.side === sel.side || u.side === "both");
  const other: Doc[] = mine.filter((u: Doc) => u.side === (sel.side === "os" ? "ch" : "os"));
  const s0 = c.steps[c.steps.length - 1];
  const typ = typicalDuration(cols, sel.test!);
  // a step that is still running has no start in the archived conductor state yet: it started when the step before it
  // ended (steps run in order)
  const idx = s0 ? col.steps.indexOf(s0) : -1;
  const prevEnd = idx > 0 ? col.steps.slice(0, idx).map((x) => x.ended).filter(Boolean).pop() : null;
  const uS = c.units.map((u) => u.started_at).filter(Boolean).sort()[0];
  const uE = c.units.length && c.units.every((u) => u.ended_at) ? c.units.map((u) => u.ended_at).sort().pop() : null;
  const startT = uS || s0?.started || (c.status === "running" ? prevEnd || j.run_started : null) || res[0]?.at;
  const startBasis = !uS && !s0?.started && c.status === "running" ? (prevEnd ? " or later (the latest archived end of an earlier step)" : " or later (the job's run start)") : "";
  const endT = uE || s0?.ended || (["done", "failed"].includes(c.status) ? res[res.length - 1]?.at : null);
  const el = startT ? ((endT ? toDate(endT)!.getTime() : now) - toDate(startT)!.getTime()) / 60000 : null;
  const latest = res[res.length - 1];
  const otherQ = other[other.length - 1]?.queries || {};
  const ld = loading?.stacks?.[stackRun];
  const docs: [number, number | null][] = ld?.os_docs || [];
  const r = rate(docs);
  const isLoad = sel.test === "TC-ING-01";
  const sup = c.units.find((u) => u.superseded_by)?.superseded_by;
  return (
    <div>
      <KV rows={[["status", c.status === "superseded" && sup
          ? `superseded: rerun by the ${sup.decision || ""} post-plan ${sup.conductor_run}${sup.running ? " (running)" : ""}; this attempt (${c.units.map((u) => u.was).join(", ")}) does not count`
          : c.status],
        ...(c.units.filter((u) => u.rederived).map((u) => [`${u.rederived.label_tag || "re-derived (H-30)"} ${u.unit}`,
          u.rederived.g06
            ? `${u.rederived.status}: G-06 ${u.rederived.g06.status} (lag p99 judged ${fmtLag(u.rederived.g06.lag_p99_ms)} ms; client CPU p95 ${num(u.rederived.g06.client_cpu_p95, 1)}%${u.rederived.g06.host_cpu_p95 ? `, host CPU p95 ${Object.entries(u.rederived.g06.host_cpu_p95).map(([k, v]) => `${k} ${num(v as number, 1)}%`).join(", ")}, ingest senders ${Object.entries(u.rederived.g06.loader_cpu_pct || {}).map(([k, v]) => `L${k} ${num(v as number, 1)}%`).join(", ")}` : ""}${u.rederived.g06.burst_spread_p99_ms ? `, spread inside bursts p99 up to ${num(Math.max(...(Object.values(u.rederived.g06.burst_spread_p99_ms) as number[]).filter((x) => x < 100)), 1)} ms` : ""}). Engine: ${u.engine}, G-06 ${u.rederived.engine_g06?.status || "-"} (${u.rederived.engine_g06?.detail || "-"}). Judged again offline from the saved records; the engine's result files are unchanged.`
            : `${u.rederived.status}: ${u.rederived.label || "-"} (step above ${u.rederived.step_above || "-"}: p99 median ${num(u.rederived.step_above_p99_ms, 0)} ms of the samples ${(u.rederived.step_above_sample_p99_ms || []).map((x: number) => num(x, 0)).join(", ")} ms). Engine verdict: ${u.engine}, ${u.rederived.engine_label || "-"}. Judged again offline from the saved steps; the engine's result files are unchanged.`]) as [string, any][]),
        ["results", st.interim ? "interim, not final (the rounds are not all done)" : "final"],
        ["run", `${col.label}${col.sub ? " (" + col.sub + ")" : ""} on ${j.stack}, conductor run ${col.cr}${col.run?.steps_source ? "; steps from the " + col.run.steps_source : ""}`],
        ["started", startT ? <><T v={startT} />{startBasis}</> : "not started"], ["ended", endT ? <T v={endT} /> : (c.status === "running" ? "running" : "-")],
        ...(() => { const sr = schedOf(j, sel.test!, sel.side!); return sr.length ? [["start", <When v={sr[0].start} kind={sr[0].start_kind} basis={sr[0].basis} />], ["end", <><When v={sr[sr.length - 1].end} kind={sr[sr.length - 1].end_kind} basis={sr[sr.length - 1].basis} /><div className="k">{sr[sr.length - 1].basis}</div></>]] as [string, any][] : []; })(),
        ["duration", el !== null ? `${el.toFixed(1)} min${typ ? ` (median of this test elsewhere ${(typ / 60000).toFixed(1)} min)` : ""}` : "-"],
        ["remaining", c.status === "running" && !isLoad && typ && el !== null ? `${Math.max(0, typ / 60000 - el).toFixed(1)} min, basis: median duration of this test on the other runs` : undefined],
        ["attempts", res.map((u) => `${u.attempt} ${u.status}`).join(", ") || "none archived yet"]]} />
      {col.part && c.status === "running" && <PartProgress p={col.part} now={now} />}
      {!col.part && c.status === "running" && col.run?.current !== false && j.current_detail && <div className="box"><div className="sec">Now (engine progress, interim)</div><div className="mono">{j.current_detail}</div></div>}
      {isLoad && c.status === "running" && !col.part && (
        <div className="box">
          <div className="sec">Load in progress (OpenSearch loads first, then ClickHouse)</div>
          <KV rows={[["OpenSearch documents", `${num(docs.slice(-1)[0]?.[1])} (domain, CloudWatch)`],
            ["measured rate", r !== null ? `${num(r)} docs/s over the last 15 min` : "not measured yet"],
            ["this load ends", (() => { const sr = schedOf(j, "TC-ING-01", "ch"); const x = sr[sr.length - 1]; return x ? <When v={x.end} kind={x.end_kind} basis={x.basis} /> : "-"; })()],
            ["round ends (ETA)", j.eta_utc ? <T v={j.eta_utc} /> : "-"], ["round ETA basis", j.eta_basis]]} />
          <div><span className="k">documents</span> <Spark pts={docs} /></div>
          <div><span className="k">indexing rate (per node)</span> <Spark pts={ld?.os_indexing_rate || []} /></div>
          {Object.entries(ld?.client_cpu || {}).map(([h, v]: [string, any]) => <div key={h}><span className="k">{h} CPU %</span> <Spark pts={v} /> {num(v.slice(-1)[0]?.[1], 1)}</div>)}
          <div className="k">ClickHouse rows are counted at unit end: the loader writes per-file results then.</div>
        </div>
      )}
      <Attempts results={results} job={j.id} test={sel.test!} side={sel.side!} current={{ cr: col.cr, status: c.status, label: col.sub || col.label }} />
      {(() => {
        const rep = c.units.flatMap((u) => ((results?.stacks?.[stackRun]?.runs?.[col.cr]?.replaced || {})[u.unit] || []).map((a: Doc) => ({ ...a, unit: u.unit })));
        return rep.length ? <>
          <div className="sec">Replaced attempts</div>
          {rep.map((a: Doc) => <div key={a.unit + a.attempt} className="mono">{a.unit} {a.attempt}: replaced ({a.status}){a.at ? ` ${van(a.at)}` : ""}: {a.reason || "no reason recorded"}</div>)}
        </> : null;
      })()}
      <div className="sec">Units and gates</div>
      {c.units.map((u) => (
        <div key={u.unit} className="mono">{u.unit}: {u.status === "superseded" ? `superseded (was ${u.was})` : u.status}{u.since && ["stopped", "unknown"].includes(u.status) ? ` since ${van(u.since)}` : ""}{u.gates_failed?.length ? ` | gates failed: ${u.gates_failed.join(", ")}` : u.status === "done" || u.was === "done" ? " | gates ok" : ""}{u.error ? ` | ${u.error}` : ""}
          {"\n"}evidence: runs/{j.stack}/conductor/{col.cr}/{u.unit}/a1/gates.json</div>
      ))}
      {latest?.queries && <QueryTable queries={latest.queries} other={otherQ} side={sel.side!} />}
      {latest?.ingest && (
        <table className="qt" style={{ marginTop: 4 }}>
          <thead><tr><th>target</th><th>rows</th><th>rows/s</th><th>s</th><th>errors</th><th>in flight</th></tr></thead>
          <tbody>{Object.entries(latest.ingest.targets || {}).map(([t, v]: [string, any]) => <tr key={t}><td>{t}</td><td>{num(v.rows)}</td><td>{num(v.rows_per_s)}</td><td>{num(v.seconds, 0)}</td><td>{v.errors ?? 0}</td><td>{v.conc ?? "-"}</td></tr>)}</tbody>
        </table>
      )}
      {latest?.validation && <div className="mono">answer check: {JSON.stringify(latest.validation.counts)}{"\n"}excluded: {(latest.validation.excluded || []).join(", ")}</div>}
      {c.status === "running" && !isLoad && <div className="k">Interim latencies are published when the unit ends: the conductor archives a unit's results then.</div>}
    </div>
  );
}

function JobPanel({ id, camp, loading, results }: { id: string; camp: Doc | null; loading: Doc | null; results: Doc | null }) {
  const j: Doc | undefined = (camp?.jobs || []).find((x: Doc) => x.id === id);
  if (!j) return <div>Job not found.</div>;
  const g = j.guards || {};
  const ld = loading?.stacks?.[j.stack];
  return (
    <div>
      <KV rows={[["phase", `${j.phase_label || j.phase} since ${van(j.since)}`],
        ["plan", j.plan_name ? `${j.plan_name}${j.plan_decision ? " (" + j.plan_decision + ")" : ""}` : j.plan],
        ["attempt", j.attempt ? `${j.attempt}${j.run_started ? ", started " + van(j.run_started) : ""}` : undefined],
        ["code tree", j.code_hash ? String(j.code_hash).slice(0, 12) : undefined],
        ["latest failure", j.latest_failure ? `${van(j.latest_failure.t)} (attempt ${j.latest_failure.attempt ?? "-"}): ${j.latest_failure.why}` : "none in this attempt"],
        ["superseded", (j.failures_superseded || j.superseded_attempts?.length) ? `${(j.superseded_attempts || []).length} earlier attempt(s), ${j.failures_superseded || 0} failure(s) of earlier attempts (History / superseded)` : undefined],
        ["history", j.history_label ? `${j.history_label.label} ${van(j.history_label.at)}: ${j.history_label.why}` : undefined], ["kind", `${j.kind}${j.scored === false ? " (not scored)" : ""}`], ["stack / account", `${j.stack} / ${j.account || "-"}`],
        ["current unit", j.current], ["units", j.units ? `${j.units_done} of ${j.units}` : undefined], ["failed units", (j.failed_units || []).join(", ") || "none"],
        ["failures by run", (j.run_failures || []).map((x: Doc) => `${x.conductor_run} (${x.role}): ${x.unit} ${x.status}${(x.gates_failed || []).length ? " " + x.gates_failed.join(",") : ""}`).join("; ") || undefined],
        ["automatic resumes", (j.auto_resumes || []).map((x: Doc) => `${van(x.at)} ${x.conductor_run}: ${x.reason}`).join("; ") || undefined],
        ["out-of-memory kills", (j.ooms || []).map((x: Doc) => `${van(x.at)} ${x.conductor_run} during ${(x.units || []).join(", ") || x.step || "-"} (last reading ${x.rss_mb ?? "-"} MB of ${x.mem_total_mb ?? "-"} MB)`).join("; ") || undefined],
        ["run started", j.run_started ? <T v={j.run_started} /> : undefined],
        ["round ends (ETA)", j.eta_utc ? <T v={j.eta_utc} /> : "none"], ["round ETA basis", j.eta_basis],
        ["current step ends", j.step_end ? <><When v={j.step_end.at} kind={j.step_end.kind} basis={j.step_end.basis} /> <span className="k">{(j.step_end.units || []).join(", ")}</span></> : undefined],
        ["waits for", (j.needs || []).join(", ")], ["held", j.hold_reason ? `${j.hold_reason}${j.held_since ? " (since " + van(j.held_since) + ")" : ""}` : undefined],
        ["partitions", (j.partitions || []).map((p: Doc) => `${p.label} (${p.state || "-"})`).join("; ") || undefined],
        ["reports", j.reports ? Object.entries(j.reports).map(([t, u]) => `${t}: ${u}`).join("; ") : undefined],
        ["conductor", j.conductor_live ? `${j.conductor_live.alive ? "alive" : j.conductor_live.ended ? "ended" : "unknown"} (${j.conductor_live.basis}, ${van(j.conductor_live.heartbeat_at)})` : undefined],
        ["observed", j.observed_at ? <T v={j.observed_at} /> : undefined],
        ["trials", (j.trials || []).map((t: Doc) => `slot ${t.slot}: OS ${t.ids?.os} / CH ${t.ids?.ch}${t.state ? " (" + t.state + ")" : ""}`).join("; ")],
        ["note", j.note], ["last error", j.last_error],
        ["guards", g.ok === undefined ? "-" : g.ok ? "ok" : (g.problems || []).join("; ")], ["service software", g.service_software?.CurrentVersion],
        ["AZ ID", j.az_id], ["ClickHouse tag", j.ch_tag], ["loader", j.loader_setting ? JSON.stringify(j.loader_setting) : undefined],
        ["code commit / tree", `${j.code_commit || "-"} / ${(j.code_hash || "-").slice(0, 16)}`], ["dataset manifest", (j.manifest_sha256 || "").slice(0, 16)]]} />
      {ld && <div style={{ marginTop: 4 }}><span className="k">OpenSearch documents</span> <Spark pts={ld.os_docs || []} /></div>}
      <JobFailures results={results} job={id} />
      {j.recovery && <>
        <div className="sec">Recovery: {j.recovery.label} ({j.recovery.source})</div>
        <div className="k">{j.recovery.reason || ""}{j.recovery.reachable === false ? ` | client unreachable, last seen ${van(j.recovery.last_seen)}` : ""}{j.recovery.end ? ` | reruns end ${utc(j.recovery.end)}` : ""}</div>
        <table className="qt"><thead><tr><th>unit</th><th>attempt</th><th>state</th><th>start (UTC)</th><th>end (UTC)</th></tr></thead>
          <tbody>{(j.recovery.units || []).map((u: Doc) => <tr key={u.unit}><td>{u.unit}</td><td>{u.attempt || "-"}</td><td>{u.state}</td><td>{utc(u.started_at) || "-"}</td><td>{u.eta ? `${utc(u.eta)}${u.eta_kind === "estimate" ? " (est.)" : ""}` : "-"}</td></tr>)}</tbody>
        </table>
        <div className="k">resume: {j.recovery.resume ? `${j.recovery.resume.result}${j.recovery.resume.at ? " at " + utc(j.recovery.resume.at) : ""}${j.recovery.resume.note ? " (" + j.recovery.resume.note + ")" : ""}` : "after every rerun unit ends done"}</div>
      </>}
      {(j.schedule || []).length > 0 && <>
        <div className="sec">Steps: start and end per test and system</div>
        <div className="k">Actual times come from the engine; estimates are recomputed every publish cycle and end at the round ETA{j.schedule_check ? ` (last end ${utc(j.schedule_check.last_end)}, round ETA ${utc(j.schedule_check.eta)}${j.schedule_check.adds_up ? ", equal" : ", DIFFERENT"})` : ""}. Round start {j.schedule_check ? `${utc(j.schedule_check.round_start)} (${j.schedule_check.round_start_kind})` : "-"}; steps from {Object.entries(j.schedule_source || {}).map(([k, v]) => `${k}: ${v}`).join("; ")}.</div>
        <table className="qt sched"><thead><tr><th>part</th><th>test</th><th>system</th><th>state</th><th>start (UTC)</th><th>end (UTC)</th><th>basis</th></tr></thead>
          <tbody>{(j.schedule as Doc[]).map((r) => (
            <tr key={r.unit + r.role} className={r.start_kind !== "estimate" && r.end_kind === "estimate" ? "now" : ""}>
              <td>{r.role === "post" ? "post-plan" : "main"}</td><td>{r.test}</td><td>{String(r.system).toUpperCase()}</td><td>{r.status}</td>
              <td><When v={r.start} kind={r.start_kind} /></td><td><When v={r.end} kind={r.end_kind} /></td>
              <td className="k" title={r.basis}>{r.progress ? r.progress + "; " : ""}{String(r.basis || "").slice(0, 90)}</td></tr>))}</tbody></table>
      </>}
      <div className="sec">Phase history</div>
      <div className="mono">{(j.history || []).slice().reverse().map((h: Doc) => `${van(h.t)}  ${h.from} -> ${h.to}  ${h.note || ""}`).join("\n")}</div>
    </div>
  );
}

export function unitRan(results: Doc | null, col: Col | undefined, test: string, side: string): string[] | null {
  if (!col) return null;
  const st = results?.stacks?.[col.part?.stack_run || col.job.stack] || {};
  const u = ((st.units || []) as Doc[]).filter((x) => x.crun === col.cr && x.test === test && (x.side === side || x.side === "both") && x.query_ids);
  return u.length ? (u[u.length - 1].query_ids as string[]) : null;
}

export function Panel({ sel, cols, camp, results, explain, loading, now, onPick }: { sel: Sel | null; cols: Col[]; camp: Doc | null; results: Doc | null; explain: Doc | null; loading: Doc | null; now: number; onPick?: (s: Sel) => void }) {
  if (!sel) return <div>Click a job row, a matrix cell or a test name.</div>;
  if (sel.kind === "test") return <TestPanel id={sel.test!} explain={explain} camp={camp} cols={cols} results={results} onPick={onPick} now={now} />;
  if (sel.kind === "job") return <JobPanel id={sel.job!} camp={camp} loading={loading} results={results} />;
  const ran = unitRan(results, cols.find((c) => c.key === sel.col), sel.test!, sel.side!);
  const cov = coverage(campaignTest(explain, sel.test!)[0]?.test || null, ran);
  return (
    <div>
      <UnitPanel sel={sel} cols={cols} camp={camp} results={results} loading={loading} now={now} />
      <div className="k">queries: {cov.text}{ran ? " (from this unit's result)" : " (planned; the unit's result is not archived yet)"}{cov.lines.length ? "; " + cov.lines.join("; ") : ""}</div>
      <ExpandableSection headerText={`About ${sel.test}`} variant="footer"><TestPanel id={sel.test!} explain={explain} camp={camp} ran={ran} /></ExpandableSection>
    </div>
  );
}
