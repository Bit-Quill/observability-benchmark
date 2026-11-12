// SPDX-License-Identifier: Apache-2.0
import { Doc, toDate, utc, van } from "../data";
import { Sel } from "./Panel";

const fmtAxis = new Intl.DateTimeFormat("en-CA", { timeZone: "America/Vancouver", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false });

function frac(j: Doc) {
  if (j.units) return Math.min(1, (j.units_done || 0) / j.units);
  return null;
}

export function Gantt({ jobs, now, onPick, onReport, reportable, reportStatus }: {
  jobs: Doc[]; now: number; onPick: (s: Sel) => void; onReport?: (j: Doc, p: Doc) => void;
  reportable?: (j: Doc, p: Doc) => boolean; reportStatus?: Doc | null }) {
  const t = (v: any) => toDate(v)?.getTime();
  const starts = jobs.flatMap((j) => [...(j.history || []).map((h: Doc) => t(h.t)!), ...((j.parts || []) as Doc[]).map((p) => t(p.started))]).filter(Boolean) as number[];
  const etas = jobs.flatMap((j) => [t(j.eta_utc), ...((j.parts || []) as Doc[]).map((p) => t(p.eta_at))]).filter(Boolean) as number[];
  const t0 = Math.min(now - 3600_000, ...starts);
  const t1 = Math.max(now + 3600_000, ...etas);
  const x = (v: number) => `${(100 * (v - t0)) / (t1 - t0)}%`;
  const w = (a: number, b: number) => `${Math.max(0.15, (100 * (b - a)) / (t1 - t0))}%`;
  const latest = jobs.reduce((m: Doc | null, j) => (t(j.eta_utc) && (!m || t(j.eta_utc)! > t(m.eta_utc)!) ? j : m), null);
  const crit = new Set<string>();
  const byId = Object.fromEntries(jobs.map((j) => [j.id, j]));
  const walk = (id: string) => {
    if (crit.has(id) || !byId[id]) return;
    crit.add(id);
    let best: Doc | null = null;
    for (const d of byId[id].needs || []) if (byId[d] && (!best || (t(byId[d].eta_utc) || 0) > (t(best.eta_utc) || 0))) best = byId[d];
    if (best) walk(best.id);
  };
  if (latest) walk(latest.id);
  return (
    <div className="gantt">
      {jobs.flatMap((j): Doc[] => [j, ...((j.parts || []) as Doc[]).map((p): Doc => ({ ...j, _part: p }))]).map((j: Doc) => {
        if (j._part) {
          const p: Doc = j._part;
          const a = t(p.started);
          const ended = !!p.conductor?.ended;
          const b = t(p.ended) || (ended ? null : now);
          const eta = t(p.eta_at);
          const cls = ended ? (p.halted || (p.exit && p.exit !== "EXIT=0") ? "ph-halted" : "ph-done") : "ph-running";
          const frac = p.units_total ? p.units_done / p.units_total : 0;
          return (
            <div key={j.id + p.conductor_run} className="g-row" title={`${j.id} part ${p.label}: ${p.state || "-"}${p.exit ? " " + p.exit : ""}, ${p.units_done}/${p.units_total} units${p.current ? ", running " + p.current : ""}\n${eta ? "ETA " + van(eta) + " Vancouver time; basis: " + (p.eta_basis || "-") : "basis: " + (p.eta_basis || "-")}\nconductor run ${p.conductor_run}`}
              onClick={() => onPick({ kind: "job", job: j.id, title: `Job ${j.id}` })}>
              <div className="g-lab">&nbsp;&nbsp;{p.label} {Math.round(100 * frac)}%
                {reportable && onReport && reportable(j, p) && <a href="#" onClick={(e) => { e.preventDefault(); e.stopPropagation(); onReport(j, p); }}> Report</a>}</div>
              <div className="g-trk">
                {a && b && <div className={`g-seg ${cls}`} style={{ left: x(a), width: w(a, b), opacity: ended ? 1 : 0.45 }} />}
                {a && !ended && <div className="g-fill ph-running" style={{ left: x(a), width: w(a, a + frac * (now - a)) }} />}
                {eta && !ended && eta > now && <><div className="g-est" style={{ left: x(now), width: w(now, eta) }} /><div className="g-eta" style={{ left: x(eta) }}>{van(eta)}</div></>}
                <div className="g-now" style={{ left: x(now) }} />
              </div>
            </div>
          );
        }
        const h: Doc[] = j.history || [];
        const segs = h.map((e, i) => ({ a: t(e.t)!, b: i + 1 < h.length ? t(h[i + 1].t)! : null, p: e.to }));
        const cur = segs.length ? segs[segs.length - 1] : null;
        const eta = t(j.eta_utc);
        const f = frac(j);
        const halted = ["halted", "rejected", "failed_deploy", "teardown_unverified"].includes(j.phase);
        const basis = j.eta_basis || (j.units ? `measured: ${j.units_done || 0} of ${j.units} units done` : `plan estimate ${j.estimate_h ?? "-"} h`);
        const tip = `${j.id} (${j.kind}${j.scored === false ? ", not scored" : ""}) on ${j.stack || "-"} / account ${j.account || "-"}\nphase ${j.phase_label || j.phase}${j.current ? ", unit " + j.current : ""}\n` +
          (eta ? `ETA ${van(eta)} Vancouver time (${utc(eta)})\nbasis: ${basis}\n` : `no ETA: ${basis}\n`) + (j.needs?.length ? `waits for: ${j.needs.join(", ")}\n` : "") +
          (halted ? `halted: ${j.note || j.last_error || ""}` : j.note || "");
        return (
          <div key={j.id} className={`g-row${crit.has(j.id) ? " g-crit" : ""}`} title={tip}
            onClick={() => onPick({ kind: "job", job: j.id, title: `Job ${j.id}` })}>
            <div className="g-lab">{j.id} {j.units ? `${Math.round(100 * (f || 0))}%` : ""}{j.phase === "held" ? <span className="warn"> held</span> : ""}{j.recovery && j.phase_label && j.phase_label !== j.phase ? <span className="warn"> {j.phase_label}</span> : ""}
              {reportStatus && reportStatus.job === j.id && reportStatus.state !== "tests running" &&
                <span className={reportStatus.state === "failed" ? "bad" : reportStatus.state === "ready" ? "" : "warn"} title={reportStatus.error || reportStatus.source || ""}> report {reportStatus.state}</span>}</div>
            <div className="g-trk">
              {segs.slice(0, -1).map((s, i) => <div key={i} className={`g-seg ph-${s.p}`} style={{ left: x(s.a), width: w(s.a, s.b!) }} />)}
              {cur && j.phase !== "done" && j.phase !== "pending" && (
                <>
                  <div className={`g-cur ph-${cur.p}`} style={{ left: x(cur.a), width: w(cur.a, now) }} />
                  {f !== null && <div className={`g-fill ph-${cur.p}`} style={{ left: x(cur.a), width: w(cur.a, cur.a + f * (now - cur.a)) }} />}
                </>
              )}
              {cur && j.phase === "done" && <div className="g-seg ph-done" style={{ left: x(cur.a), width: w(cur.a, cur.a + 120_000) }} />}
              {eta && !halted && j.phase !== "done" && (
                <>
                  <div className="g-est" style={{ left: x(Math.max(now, (eta - (Number(j.estimate_h) || 0) * 3600_000))), width: w(Math.max(now, eta - (Number(j.estimate_h) || 0) * 3600_000), eta) }} />
                  <div className="g-eta" style={{ left: x(eta) }}>{van(eta)}</div>
                </>
              )}
              {halted && cur && <div className="g-halt" style={{ left: x(cur.a) }} />}
              <div className="g-now" style={{ left: x(now) }} />
            </div>
          </div>
        );
      })}
      <div className="g-axis">{[0, 0.2, 0.4, 0.6, 0.8, 1].map((k) => <span key={k}>{fmtAxis.format(new Date(t0 + k * (t1 - t0)))}</span>)}</div>
      <div className="legend">
        <span><span className="c c-done" /> done</span><span><span className="c c-running"><i style={{ height: "60%" }} /></span> current phase (darker = measured progress)</span>
        <span>dashed = remaining estimate, label = ETA (Vancouver time)</span><span>red tick = halted</span><span><b>bold</b> = critical path</span>
      </div>
    </div>
  );
}
