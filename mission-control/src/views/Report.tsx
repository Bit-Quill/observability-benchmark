// SPDX-License-Identifier: Apache-2.0
// The full run report (charts and drill-in explanations) in a sandboxed frame: scripts may run inside it, but it has
// an opaque origin (no allow-same-origin), so it cannot read the dashboard, its cookies or its API.
import { Doc, utc, van } from "../data";
import { QuickNotes } from "./QuickNotes";

export type RepSel = { run: string; tier: string; group: string | null };

export function defaultRep(c: Doc | null): RepSel | null {
  const r: Doc | undefined = (c?.report_runs || [])[0];
  if (!r) return null;
  const tiers = Object.keys(r.tiers || {});
  return { run: r.run, tier: tiers.includes("S") ? "S" : tiers[0], group: null };
}

export function ReportView({ c, cid, sel, setSel }: { c: Doc | null; cid: string | null; sel: RepSel | null; setSel: (s: RepSel) => void }) {
  const runs: Doc[] = c?.report_runs || [];
  if (!runs.length || !sel) return <div className="k">No finished run report has been published for this campaign yet.</div>;
  const r = runs.find((x) => x.run === sel.run) || runs[0];
  const tiers = Object.keys(r.tiers || {});
  const tier = tiers.includes(sel.tier) ? sel.tier : tiers[0];
  const t: Doc = r.tiers[tier] || {};
  const path = sel.group ? (t.groups || []).find((g: Doc) => g.id === sel.group)?.path || t.index : t.index;
  const src = `reports/${cid}/${String(path).replace(/^reports\//, "")}`;
  return (
    <div className="repview">
      <div className="rep-bar">
        <span className="k">run</span>
        <select value={r.run} onChange={(e) => setSel({ run: e.target.value, tier, group: null })}>
          {runs.map((x) => <option key={x.run} value={x.run}>{x.n ? `run ${x.n}, ` : ""}{van(x.started)}{x.current ? " (latest)" : ""}{x.ended ? "" : " (running)"}</option>)}
        </select>
        <span className="k">tier</span>
        <select value={tier} onChange={(e) => setSel({ run: r.run, tier: e.target.value, group: null })}>
          {tiers.map((x) => <option key={x} value={x}>{x}</option>)}
        </select>
        <span className="k">report</span>
        <a href="#" className={!sel.group ? "on" : ""} onClick={(e) => { e.preventDefault(); setSel({ run: r.run, tier, group: null }); }}>
          {t.merged ? "merged" : "groups"}</a>
        {(t.groups || []).map((g: Doc) => (
          <a key={g.id} href="#" className={sel.group === g.id ? "on" : ""} title={`stack ${g.stack}, ${g.exit || "-"}`}
            onClick={(e) => { e.preventDefault(); setSel({ run: r.run, tier, group: g.id }); }}>{g.id}@{g.stack}</a>
        ))}
        <span className="grow" />
        <a href={src} target="_blank" rel="noreferrer">open in a new tab</a>
        <a href={`${src}?download=1`} download>download</a>
        <span className="k" title={utc(r.ended || r.started)}>{r.ended ? `ended ${van(r.ended)}` : "running"}</span>
      </div>
      <QuickNotes j={(c?.jobs || []).find((x: Doc) => x.quick_notes?.length)} />
      <iframe className="rep-frame" title="run report" sandbox="allow-scripts allow-popups allow-downloads" src={src} />
    </div>
  );
}
