// SPDX-License-Identifier: Apache-2.0
import CopyToClipboard from "@cloudscape-design/components/copy-to-clipboard";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import { Doc, EXPECTED, num, toDate, utc, van } from "../data";
import { cellFor, typicalDuration } from "./Matrix";

export type Sel = { kind: "unit" | "test" | "job"; job?: string; test?: string; side?: "os" | "ch"; title: string };

function T({ v }: { v: any }) {
  return <span title={utc(v)}>{van(v)}</span>;
}

export function Spark({ pts, w = 160, h = 24 }: { pts: [number, number | null][]; w?: number; h?: number }) {
  const p = pts.filter((x) => x[1] !== null) as [number, number][];
  if (p.length < 2) return <span className="k">no samples</span>;
  const xs = p.map((x) => x[0]), ys = p.map((x) => x[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(0, ...ys), y1 = Math.max(...ys) || 1;
  const d = p.map(([x, y]) => `${(((x - x0) / (x1 - x0 || 1)) * w).toFixed(1)},${(h - ((y - y0) / (y1 - y0 || 1)) * h).toFixed(1)}`).join(" ");
  return <svg className="spark" width={w} height={h}><polyline points={d} fill="none" stroke="#0972d3" strokeWidth="1" /></svg>;
}

function KV({ rows }: { rows: [string, any][] }) {
  return <div className="kv">{rows.filter((r) => r[1] !== undefined && r[1] !== null && r[1] !== "").map(([k, v]) => [<span key={k + "k"}>{k}</span>, <span key={k + "v"}>{v}</span>])}</div>;
}

function Code({ label, text }: { label: string; text?: string }) {
  if (!text) return null;
  return (
    <div>
      <span className="k">{label}</span> <CopyToClipboard variant="inline" textToCopy={text} copySuccessText="copied" copyErrorText="copy failed" textToDisplay="copy" />
      <div className="mono">{text.trim()}</div>
    </div>
  );
}

function queryIds(spec: any, explain: Doc, qsets: Doc | undefined): string[] {
  if (!spec) return [];
  if (Array.isArray(spec)) return spec;
  if (spec === "all") return Object.keys(explain.queries || {}).filter((q) => !q.startsWith("LIM-") && !q.startsWith("FRS-"));
  if (typeof spec === "string" && spec.startsWith("set:")) return qsets?.[spec.slice(4)] || [];
  return [];
}

function TestPanel({ id, explain, camp }: { id: string; explain: Doc | null; camp: Doc | null }) {
  const t = explain?.tests?.[id];
  if (!t) return <div>No explanation published yet for {id}.</div>;
  const commit = (camp?.jobs || []).map((j: Doc) => j.code_commit).find(Boolean);
  const plans: [string, Doc][] = Object.entries(t.plans || {});
  const qs = plans.length ? queryIds(plans[0][1].queries, explain!, plans[0][1].query_sets) : [];
  return (
    <div>
      <KV rows={[["test", `${t.id} ${t.title || ""}`], ["type / phase", `${t.type} / ${t.phase || "-"}`],
        ["code", t.code ? `${t.code.path}:${t.code.line} (${t.code.function})${commit ? " at commit " + commit : ""}` : "-"],
        ["expected", id === "TC-SER-03" ? EXPECTED.cold : undefined]]} />
      {plans.map(([name, p]) => (
        <ExpandableSection key={name} headerText={`Conditions in ${name} (${p.file})`} defaultExpanded>
          <KV rows={[["tier", p.tier], ["systems", (p.systems || []).join(", ")], ["rounds", p.rounds ? p.rounds.join(", ") : "every round"],
            ["queries", typeof p.queries === "string" ? p.queries : (p.queries || []).join(", ")], ["halt rule", p.halt ? JSON.stringify(p.halt) : undefined]]} />
          <div className="k">parameters (test, then plan defaults for its type)</div>
          <div className="mono">{JSON.stringify(p.params || {}, null, 1)}{p.defaults ? "\n" + JSON.stringify(p.defaults, null, 1) : ""}</div>
        </ExpandableSection>
      ))}
      <ExpandableSection headerText={`Queries (${qs.length})`} defaultExpanded={qs.length <= 6}>
        {qs.map((q) => {
          const d = explain?.queries?.[q];
          if (!d) return <div key={q}>{q}: not in the catalog</div>;
          return (
            <ExpandableSection key={q} headerText={`${q} ${d.title || ""}`} variant="footer">
              <KV rows={[["intent", d.intent], ["window", d.window], ["selectivity", d.selectivity], ["equivalence", d.equivalence ? JSON.stringify(d.equivalence) : undefined],
                ["source", d.file], ["expected", q === "QA11" ? EXPECTED.QA11 : q === "QB11" ? EXPECTED.QB11 : undefined]]} />
              <Code label="OpenSearch PPL" text={d.ppl} />
              <Code label="OpenSearch SQL" text={d.opensearch_sql} />
              <Code label="ClickHouse SQL" text={d.clickhouse_sql} />
            </ExpandableSection>
          );
        })}
        {qs.length > 0 && <div className="k">Literals (${"{t0}"}, ${"{t1}"} and the other ${"{...}"}) are bound per round from queries/catalog/params.yaml relative to the dataset's fixed end time.</div>}
      </ExpandableSection>
      <ExpandableSection headerText="Example request and response">
        <div className="k">OpenSearch</div><div className="mono">{JSON.stringify(explain?.request?.os, null, 1)}</div>
        <div className="k">ClickHouse</div><div className="mono">{JSON.stringify(explain?.request?.ch, null, 1)}</div>
        <div className="k">response</div><div>{explain?.response_note}</div>
      </ExpandableSection>
      <ExpandableSection headerText="Index and table schemas">
        {Object.entries(explain?.schemas || {}).map(([k, v]) => <ExpandableSection key={k} headerText={k} variant="footer"><div className="mono">{String(v)}</div></ExpandableSection>)}
        <div className="k">{explain?.samples?.note}</div>
      </ExpandableSection>
    </div>
  );
}

function UnitPanel({ sel, camp, results, loading, now }: { sel: Sel; camp: Doc | null; results: Doc | null; loading: Doc | null; now: number }) {
  const j: Doc | undefined = (camp?.jobs || []).find((x: Doc) => x.id === sel.job);
  if (!j) return <div>Job not found.</div>;
  const c = cellFor(j, results, sel.test!, sel.side!, now);
  const st = results?.stacks?.[j.stack] || {};
  const res: Doc[] = (st.units || []).filter((u: Doc) => u.test === sel.test && (u.side === sel.side || u.side === "both"));
  const other: Doc[] = (st.units || []).filter((u: Doc) => u.test === sel.test && u.side === (sel.side === "os" ? "ch" : "os"));
  const s0 = c.steps[c.steps.length - 1];
  const typ = typicalDuration(results, sel.test!);
  const el = s0?.started ? ((s0.ended ? toDate(s0.ended)!.getTime() : now) - toDate(s0.started)!.getTime()) / 60000 : null;
  const latest = res[res.length - 1];
  const otherQ = other[other.length - 1]?.queries || {};
  const ld = loading?.stacks?.[j.stack];
  return (
    <div>
      <KV rows={[["status", c.status + (st.interim ? " (interim, not final)" : "")], ["job / stack", `${j.id} / ${j.stack}`],
        ["started", s0?.started ? <T v={s0.started} /> : "-"], ["ended", s0?.ended ? <T v={s0.ended} /> : (c.status === "running" ? "running" : "-")],
        ["duration", el !== null ? `${el.toFixed(1)} min${typ ? ` (typical ${(typ / 60000).toFixed(1)} min)` : ""}` : "-"],
        ["remaining (estimate)", c.status === "running" && typ && el !== null ? `${Math.max(0, typ / 60000 - el).toFixed(1)} min, basis: median of this test elsewhere` : undefined],
        ["attempts", res.map((u) => `${u.attempt} ${u.status}`).join(", ") || "-"]]} />
      <div className="k" style={{ marginTop: 4 }}>units and gates</div>
      {c.units.map((u) => (
        <div key={u.unit} className="mono">{u.unit}: {u.status}{u.gates_failed?.length ? ` | gates failed: ${u.gates_failed.join(", ")}` : " | gates ok"}{u.error ? ` | ${u.error}` : ""}
          {"\n"}evidence: runs/{j.stack}/conductor/{j.conductor_run || "-"}/{u.unit}/a1/gates.json</div>
      ))}
      {latest?.queries && (
        <table className="qt" style={{ marginTop: 4 }}>
          <thead><tr><th>query</th><th>{sel.side} p50</th><th>p95</th><th>p99</th><th>other p50</th><th>ratio OS/CH</th></tr></thead>
          <tbody>{Object.entries(latest.queries).sort((a, b) => a[0].localeCompare(b[0], "en", { numeric: true })).map(([q, v]: [string, any]) => {
            const o = otherQ[q];
            const os = sel.side === "os" ? v.p50 : o?.p50, ch = sel.side === "ch" ? v.p50 : o?.p50;
            return <tr key={q}><td>{q}</td><td>{num(v.p50, 1)}</td><td>{num(v.p95, 1)}</td><td>{num(v.p99, 1)}</td><td>{num(o?.p50, 1)}</td><td>{os && ch ? `${num(os / ch, 2)}x` : "-"}</td></tr>;
          })}</tbody>
        </table>
      )}
      {latest?.ingest && (
        <table className="qt" style={{ marginTop: 4 }}>
          <thead><tr><th>target</th><th>rows</th><th>rows/s</th><th>s</th><th>errors</th><th>in flight</th></tr></thead>
          <tbody>{Object.entries(latest.ingest.targets || {}).map(([t, v]: [string, any]) => <tr key={t}><td>{t}</td><td>{num(v.rows)}</td><td>{num(v.rows_per_s)}</td><td>{num(v.seconds, 0)}</td><td>{v.errors ?? 0}</td><td>{v.conc ?? "-"}</td></tr>)}</tbody>
        </table>
      )}
      {latest?.validation && <div className="mono">answer check: {JSON.stringify(latest.validation.counts)}{"\n"}excluded: {(latest.validation.excluded || []).join(", ")}</div>}
      {c.status === "running" && sel.test === "TC-ING-01" && ld && (
        <div style={{ marginTop: 4 }}>
          <div><span className="k">OpenSearch documents (domain)</span> <Spark pts={ld.os_docs || []} /> {num((ld.os_docs || []).slice(-1)[0]?.[1])}</div>
          <div><span className="k">indexing rate</span> <Spark pts={ld.os_indexing_rate || []} /> {num((ld.os_indexing_rate || []).slice(-1)[0]?.[1])} docs/s per node</div>
          {Object.entries(ld.client_cpu || {}).map(([h, v]: [string, any]) => <div key={h}><span className="k">{h} CPU %</span> <Spark pts={v} /> {num(v.slice(-1)[0]?.[1], 1)}</div>)}
          <div className="k">Per-index rows against total and per-unit request counts are written by the loader at unit end; until then the domain document count above is the live measure.</div>
        </div>
      )}
      {c.status === "running" && !latest && sel.test !== "TC-ING-01" && <div className="k">Interim latencies are not published while a unit runs: the conductor archives a unit's results when it ends.</div>}
    </div>
  );
}

function JobPanel({ id, camp, loading }: { id: string; camp: Doc | null; loading: Doc | null }) {
  const j: Doc | undefined = (camp?.jobs || []).find((x: Doc) => x.id === id);
  if (!j) return <div>Job not found.</div>;
  const g = j.guards || {};
  const ld = loading?.stacks?.[j.stack];
  return (
    <div>
      <KV rows={[["phase", `${j.phase} since ${van(j.since)}`], ["kind", `${j.kind}${j.scored === false ? " (not scored)" : ""}`], ["stack / account", `${j.stack} / ${j.account || "-"}`],
        ["current unit", j.current], ["units", j.units ? `${j.units_done} of ${j.units}` : undefined], ["failed units", (j.failed_units || []).join(", ") || "none"],
        ["ETA", j.eta_utc ? <T v={j.eta_utc} /> : undefined], ["ETA basis", j.units ? "measured units done, extrapolated" : `plan estimate ${j.estimate_h ?? "-"} h`],
        ["waits for", (j.needs || []).join(", ")], ["note", j.note], ["last error", j.last_error],
        ["guards", g.ok === undefined ? "-" : g.ok ? "ok" : (g.problems || []).join("; ")], ["service software", g.service_software?.CurrentVersion],
        ["AZ ID", j.az_id], ["ClickHouse tag", j.ch_tag], ["loader", j.loader_setting ? JSON.stringify(j.loader_setting) : undefined],
        ["code commit / tree", `${j.code_commit || "-"} / ${(j.code_hash || "-").slice(0, 16)}`], ["dataset manifest", (j.manifest_sha256 || "").slice(0, 16)]]} />
      {ld && <div style={{ marginTop: 4 }}><span className="k">OpenSearch documents</span> <Spark pts={ld.os_docs || []} /></div>}
      <div className="k" style={{ marginTop: 4 }}>phase history</div>
      <div className="mono">{(j.history || []).slice().reverse().map((h: Doc) => `${van(h.t)}  ${h.from} -> ${h.to}  ${h.note || ""}`).join("\n")}</div>
    </div>
  );
}

export function Panel({ sel, camp, results, explain, loading, now }: { sel: Sel | null; camp: Doc | null; results: Doc | null; explain: Doc | null; loading: Doc | null; now: number; onPick: (s: Sel) => void }) {
  if (!sel) return <div>Click a job row, a matrix cell or a test name.</div>;
  if (sel.kind === "test") return <TestPanel id={sel.test!} explain={explain} camp={camp} />;
  if (sel.kind === "job") return <JobPanel id={sel.job!} camp={camp} loading={loading} />;
  return (
    <div>
      <UnitPanel sel={sel} camp={camp} results={results} loading={loading} now={now} />
      <ExpandableSection headerText={`About ${sel.test}`} variant="footer"><TestPanel id={sel.test!} explain={explain} camp={camp} /></ExpandableSection>
    </div>
  );
}
