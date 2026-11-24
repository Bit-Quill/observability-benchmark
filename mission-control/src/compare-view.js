// SPDX-License-Identifier: Apache-2.0
// D-197: the comparison view (one page per comparison: per dataset tier a result, patterns, every query and context),
// rendered from the comparison model (compare.json, which harness/obench/report/compare.py writes and compare.ts
// computes the same way). One renderer for both places that show it: Mission Control's Compare view imports this
// module, and `obench report --compare` inlines this file into compare.html. Plain JavaScript with no imports, so
// both can use it as it is.
//   renderCompare(model) -> HTML string: no script, no inline style attribute, every value escaped (the dashboard's
//                           CSP); SVG presentation attributes only
//   attachCompare(root, model) -> detach(): linked hover, the Compact / All numbers switch, sorting, and the detail
//                           panel (click or Enter on a query), as event listeners on root
//   queryPanel(model, tier, qid) -> HTML string of the detail panel of one query
// Colours and shapes of the campaigns: --f0..--f5 (Okabe-Ito) and SHAPES, in the order compared (the first is the
// reference); ClickHouse or ClickStack, the control on every stack, is --ch.

const SH = ["circle", "tri", "sq", "dia", "trid", "plus"];
const DASH = "\u2013";
const TIMES = "\u00d7";

// ------------------------------------------------------------------ helpers
export function esc(s) {
  return String(s === null || s === undefined ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#x27;");
}
const isNum = (x) => typeof x === "number" && Number.isFinite(x);
const pos = (x) => isNum(x) && x > 0;
const commas = (s) => s.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
export function fmtMs(v) {
  if (!pos(v)) return DASH;
  return v >= 100 ? v.toFixed(0) : v >= 10 ? v.toFixed(1) : v.toFixed(2);
}
const fx = (v, p = 2) => (isNum(v) ? v.toFixed(p) + TIMES : DASH);
const f2 = (v, p = 2) => (isNum(v) ? v.toFixed(p) : DASH);
const fint = (v) => (isNum(v) ? commas(v.toFixed(0)) : DASH);
const fmin = (s) => (isNum(s) ? (s / 60).toFixed(0) + " min" : DASH);
const fsec = (s) => (isNum(s) ? s.toFixed(0) + " s" : DASH);
function gm(xs) {
  const v = xs.filter(pos);
  if (!v.length) return null;
  let s = 0;
  for (const x of v) s += Math.log(x);
  return Math.exp(s / v.length);
}
function qkey(a, b) {
  const ma = /^([A-Z]+)(\d+)$/.exec(a), mb = /^([A-Z]+)(\d+)$/.exec(b);
  const ka = ma ? [ma[1], Number(ma[2])] : [a, 0], kb = mb ? [mb[1], Number(mb[2])] : [b, 0];
  return ka[0] !== kb[0] ? (ka[0] < kb[0] ? -1 : 1) : ka[1] - kb[1];
}
function logx(v, lo, hi, x0, x1) {
  const c = Math.min(Math.max(v, lo), hi);
  return x0 + (Math.log(c) - Math.log(lo)) / (Math.log(hi) - Math.log(lo)) * (x1 - x0);
}
const n1 = (v) => (Math.round(v * 10) / 10).toFixed(1);
// nice log ranges: the largest candidate at or below the smallest value, the smallest at or above the largest
const LO_R = [0.05, 0.1, 0.2, 0.25, 0.4, 0.5, 0.6, 0.67, 0.8];
const HI_R = [1.25, 1.5, 1.6, 2, 2.5, 4, 5, 8, 10, 20];
function ratioRange(vals, minLo = 0.8, minHi = 1.25) {
  const v = vals.filter(pos);
  const mn = Math.min(minLo, ...v.map((x) => x * 0.95)), mx = Math.max(minHi, ...v.map((x) => x * 1.05));
  const lo = [...LO_R].reverse().find((c) => c <= mn) ?? LO_R[0] / 2;
  const hi = HI_R.find((c) => c >= mx) ?? HI_R[HI_R.length - 1] * 2;
  return [lo, hi];
}
function ratioTicks(lo, hi) {
  const all = hi / lo > 3 ? [0.1, 0.25, 0.5, 1, 2, 4, 8, 16] : [0.5, 0.67, 0.8, 1, 1.25, 1.5, 2];
  return all.filter((x) => x >= lo && x <= hi);
}
function msRange(vals) {
  const v = vals.filter(pos);
  if (!v.length) return [1, 10];
  const mn = Math.min(...v), mx = Math.max(...v);
  const lo = Math.pow(10, Math.floor(Math.log10(mn)));
  const steps = [1, 2, 4, 5, 10];
  const e = Math.pow(10, Math.floor(Math.log10(mx)));
  const hi = e * (steps.find((s) => s * e >= mx * 1.02) || 10);
  return [lo, Math.max(hi, lo * 10)];
}
function pow10Ticks(lo, hi) {
  const out = [];
  for (let t = lo; t <= hi * 1.0001; t *= 10) out.push(t);
  return out;
}
const msLab = (t) => (t >= 1000 ? `${+(t / 1000).toFixed(3)} s` : `${+t.toFixed(3)}`);

function glyph(run, x, y, s = 4.2, hollow = false) {
  const col = `var(--f${run.colour})`;
  const st = `fill="${hollow ? "none" : col}" stroke="${col}" stroke-width="1.3"`;
  const sh = run.shape || SH[run.colour % SH.length];
  if (sh === "circle") return `<circle cx="${n1(x)}" cy="${n1(y)}" r="${n1(s)}" ${st}/>`;
  if (sh === "tri") return `<path d="M${n1(x)} ${n1(y - s * 1.15)}L${n1(x + s * 1.1)} ${n1(y + s * 0.8)}L${n1(x - s * 1.1)} ${n1(y + s * 0.8)}Z" ${st}/>`;
  if (sh === "trid") return `<path d="M${n1(x)} ${n1(y + s * 1.15)}L${n1(x + s * 1.1)} ${n1(y - s * 0.8)}L${n1(x - s * 1.1)} ${n1(y - s * 0.8)}Z" ${st}/>`;
  if (sh === "dia") return `<path d="M${n1(x)} ${n1(y - s * 1.25)}L${n1(x + s * 1.1)} ${n1(y)}L${n1(x)} ${n1(y + s * 1.25)}L${n1(x - s * 1.1)} ${n1(y)}Z" ${st}/>`;
  if (sh === "plus") {
    const w = s * 0.45;
    return `<path d="M${n1(x - w)} ${n1(y - s)}H${n1(x + w)}V${n1(y - w)}H${n1(x + s)}V${n1(y + w)}H${n1(x + w)}V${n1(y + s)}H${n1(x - w)}V${n1(y + w)}H${n1(x - s)}V${n1(y - w)}H${n1(x - w)}Z" ${st}/>`;
  }
  return `<rect x="${n1(x - s * 0.9)}" y="${n1(y - s * 0.9)}" width="${n1(s * 1.8)}" height="${n1(s * 1.8)}" ${st}/>`;
}
const key = (run, w = 11) => `<svg class="key" width="${w}" height="11" aria-hidden="true">${glyph(run, w / 2, 5.5, 3.8)}</svg>`;
const chKey = () => '<svg class="key" width="11" height="11" aria-hidden="true"><circle cx="5.5" cy="5.5" r="3.6" fill="var(--ch)"/></svg>';

function axisTicks(lo, hi, x0, x1, ticks, y0, y1, label, ref) {
  const s = [];
  for (const t of ticks) {
    const x = logx(t, lo, hi, x0, x1);
    s.push(`<line x1="${n1(x)}" x2="${n1(x)}" y1="${y0}" y2="${y1}" stroke="var(--grid)"/>`);
    s.push(`<text x="${n1(x)}" y="${y0 - 2}" font-size="9" fill="var(--muted)" text-anchor="middle">${esc(label ? label(t) : String(t))}</text>`);
  }
  if (ref) {
    const x = logx(ref, lo, hi, x0, x1);
    s.push(`<line x1="${n1(x)}" x2="${n1(x)}" y1="${y0}" y2="${y1}" stroke="var(--fg)" stroke-width="1"/>`);
  }
  return s.join("");
}
const xLab = (t) => `${+t.toFixed(2)}${TIMES}`;
// D-220: how the sensitivity figure was made: the queries added back and what each failed execution counted as
function sensText(x) {
  const v = Object.entries(x.values || {}).map(([q, l]) => `${esc(q)}: ${esc((l || []).join("; ").replace(/^OS [^:]*round (\d+): /, "round $1: "))}`);
  return `How: ${(x.added || []).length ? `${esc(x.added.join(", "))} added back, each failed TC-SER-01 execution counted at the value named (the over-limit probe\u2019s median, TC-SER-06, for a query that timed out every time; the 60 s limit for one that failed some executions)${v.length ? ": " + v.join("; ") : ""}.` : ""}`
    + `${(x.other_gate || []).length ? ` Not added: ${esc(x.other_gate.join(", "))} (the answer check left it out too).` : ""}`;
}
// "11-21 23:49:30" from an ISO UTC time
const hm = (s) => String(s || "?").slice(5, 19).replace("T", " ");
// D-246: where an earlier attempt's running hours end: the record that boundary comes from (the conductor's halt)
const endRec = (e) => (e.end_record ? ` until ${esc(hm(e.end))} UTC, ${esc(e.end_record)}` : "");
// D-201: the tail a query's timed executions support: the p99 from 100, the p90 from 10, else the largest of the n
export function tailOf(f, s) {
  const n = f[s + "_n"];
  if (isNum(n) && n >= 100 && pos(f[s + "_p99"])) return { k: "p99", v: f[s + "_p99"], n };
  if (isNum(n) && n >= 10 && pos(f[s + "_p90"])) return { k: "p90", v: f[s + "_p90"], n };
  if (pos(f[s + "_max"])) return { k: isNum(n) ? `max of ${n}` : "max", v: f[s + "_max"], n };
  return { k: "", v: null, n };
}
const tailTxt = (t) => (pos(t.v) ? `${t.k} ${fmtMs(t.v)}${isNum(t.n) && t.k.startsWith("p") ? ` (n=${t.n})` : ""}` : DASH);
// D-199: a ratio with its 95% interval, "0.41 [0.39-0.43]"
const withCi = (v, lo, hi, p = 3) => (isNum(v) ? `${v.toFixed(p)}${TIMES}${isNum(lo) && isNum(hi) ? ` [${lo.toFixed(p)}${DASH}${hi.toFixed(p)}]` : ""}` : DASH);
// a phone variant: the same chart drawn at phone width with its text scaled up
const bigger = (svg, k = 1.2) => svg.replace(/font-size="([0-9.]+)"/g, (_, v) => `font-size="${(Number(v) * k).toFixed(1)}"`);
const both = (desktop, phone) => `<div class="dsk">${desktop}</div><div class="mob">${phone}</div>`;
const chartCard = (title, how, svg, cls = "") => `<div class="card ${cls}"><h3>${esc(title)}</h3><p class="xs mut how">${how}</p>${svg}</div>`;

// ------------------------------------------------------------------ the rows the view draws
function prep(t) {
  const runs = t.runs;
  const cats = t.categories || [];
  const levels = cats.filter((c) => c.key.startsWith("lvl"));
  const uses = cats.filter((c) => !c.key.startsWith("lvl"));
  const lvOrder = levels.map((c) => c.key);
  const labels = Object.fromEntries(cats.map((c) => [c.key, c.label]));
  const rows = (t.queries || []).map((q) => ({
    id: q.id, title: q.title || "", level: q.level, common: q.common, view: q.view || [], unscored: q.unscored || null,
    textDiffers: q.ch_text_differs || null,      // D-293: the campaigns sent different ClickHouse texts
    untimed: (q.detail || []).length > 0 && (q.detail || []).every((d) => d.timed === false),
    f: runs.map((_, i) => {
      const p = q.per_run[i] || {}, d = (q.detail || [])[i] || {};
      return { os: p.os_ms, ch: p.ch_ms, ratio: p.ratio, ...d };
    }),
  }));
  rows.sort((a, b) => {
    const la = lvOrder.indexOf(a.level), lb = lvOrder.indexOf(b.level);
    const ka = la < 0 ? 99 : la, kb = lb < 0 ? 99 : lb;
    return ka !== kb ? ka - kb : qkey(a.id, b.id);
  });
  const pairs = (t.view_pairs || []).map(([x, y], k) => {
    const p = (t.pairs || []).find((z) => z.x === x && z.y === y) || {};
    return { x, y, k, os: p.os, normalised: p.normalised, ch: p.ch, os_lo: p.os_lo, os_hi: p.os_hi,
      normalised_lo: p.normalised_lo, normalised_hi: p.normalised_hi, n: p.n, head: `${runs[x].short} vs ${runs[y].short}`,
      slash: `${runs[x].short} / ${runs[y].short}` };
  });
  const mi = runs.map((r) => (r.serial || {}).max_iter).filter(isNum);
  return { runs, rows, levels, uses, labels, pairs, cs: t.ch_short || "CH", csName: t.ch_name || "ClickHouse",
    maxIter: mi.length ? Math.max(...mi) : null, maxS: Math.max(0, ...runs.map((r) => (r.serial || {}).max_s).filter(isNum)) || null,
    minIter: Math.min(...runs.map((r) => (r.serial || {}).min_iter).filter(isNum), 1e9) };
}

// ------------------------------------------------------------------ 1 Result
// D-283: every load error of the campaign's loads, per round and system, as its merged report recorded them
function loadErr(r, P) {
  const one = (r.ingest || []).length > 1;
  return (r.ingest || []).flatMap((g) => [["os", "OS"], ["ch", P.cs]].filter(([s]) => (g[s] || {}).load_errors)
    .map(([s, lab]) => `${one ? `r${g.round} ` : ""}${lab} ${g[s].load_errors}`)).join("; ");
}

function cards(t, P) {
  const lo0 = Math.min(1, ...P.runs.map((r) => r.common.lo || r.common.geomean).filter(pos));
  const hi0 = Math.max(8, ...P.runs.map((r) => r.common.hi || r.common.geomean).filter(pos));
  const lo = Math.pow(2, Math.floor(Math.log2(lo0))), hi = Math.pow(2, Math.ceil(Math.log2(hi0)));
  const ticks = [];
  for (let v = lo; v <= hi; v *= 2) ticks.push(v);
  return P.runs.map((r) => {
    const c = r.common, idn = (r.identity || [])[0] || {};
    const bar = `<svg class="cibar" viewBox="0 0 220 28" width="100%" aria-hidden="true">${axisTicks(lo, hi, 6, 214, ticks, 9, 24, xLab)}`
      + (pos(c.lo) && pos(c.hi) ? `<line x1="${n1(logx(c.lo, lo, hi, 6, 214))}" x2="${n1(logx(c.hi, lo, hi, 6, 214))}" y1="16" y2="16" stroke="var(--f${r.colour})" stroke-width="2.5"/>` : "")
      + (pos(c.geomean) ? glyph(r, logx(c.geomean, lo, hi, 6, 214), 16, 4.6) : "") + "</svg>";
    const ing = (r.ingest || [])[0] || {};
    const sens = r.sensitivity || [];
    const cost = r.cost || [];
    const own = (x) => (isNum(x.own_usd) ? x.own_usd : x.usd || 0);
    const usd = cost.reduce((a, x) => a + own(x), 0), hrs = cost.reduce((a, x) => a + (x.hours || 0), 0);
    const ext = cost.filter((x) => x.os_external && isNum(x.external_os_usd));
    const extUsd = ext.reduce((a, x) => a + x.external_os_usd, 0);
    const att = (r.attempts || []).filter((a) => a.of > 1);
    const ci = pos(c.lo) ? `95% CI ${c.lo.toFixed(2)}${DASH}${c.hi.toFixed(2)}, ` : "no CI (report built before D-189), ";
    const mgr = r.flavour.dedicated_managers ? "dedicated managers" : "no dedicated managers";
    const ex = r.excluded || [];
    return `<div class="card fcard fc${r.colour}"><div class="b ttl">${key(r)} ${esc(r.label)}</div>`
      + `<div class="mut sm">${esc(idn.os_version || r.flavour.os_version)}${idn.version_source ? ` (${esc(idn.version_source)})` : ""} \u00b7 ${esc(r.flavour.region)}, ${esc(r.flavour.external ? (idn.az_text || "our stack: " + r.flavour.az_ids.join("/") + " (domain AZ not known)") : r.flavour.az_ids.join("/"))}`
      + ` \u00b7 ${esc(idn.data_nodes || "data nodes n/a")}, ${mgr}${r.flavour.external ? `, external domain (${esc(idn.topology_source || "topology declared by the domain owner, not verified")})` : ""}</div>`
      + `<div class="hrow"><span class="big">${fx(c.geomean)}</span><span class="sm mut">OpenSearch time / ${esc(P.csName)} time<br>${ci}${c.n} common queries</span></div>${bar}`
      + `<table class="sm kvt"><tr><td>Own scored set</td><td class="r b">${fx(r.own.geomean)}</td><td class="mut">${r.own.n} queries</td></tr>`
      + `<tr><td>First run (common set)</td><td class="r b">${fx(r.first_run.common.geomean)}</td><td class="mut">TC-SER-02</td></tr>`
      + `<tr><td>OS load rate</td><td class="r b">${fint(r.load.os)}</td><td class="mut">rows/s (${esc(P.cs)} ${fint(r.load.ch)})${loadErr(r, P) ? `; load errors: ${esc(loadErr(r, P))}` : ""}</td></tr>`
      + `<tr><td>With failed queries added back</td><td class="r b">${sens.length ? sens.map((x) => fx(x.geomean)).join(" / ") : DASH}</td>`
      + `<td class="mut">${sens.length ? `${sens.map((x) => x.n).join(" / ")} queries (sensitivity)` : Array.isArray(r.warmups) && !(r.failures || []).length ? "none failed, nothing to add back" : "not in this report"}</td></tr>`
      + sens.filter((x) => (x.added || []).length || (x.other_gate || []).length).map((x) => `<tr class="sens"><td colspan="3" class="xs mut">${sensText(x)}</td></tr>`).join("")
      + `<tr><td>Queries left out</td><td class="r b">${ex.length}</td><td class="mut">${esc(ex.map((x) => x.qid).join(", ")) || "none"}</td></tr>`
      + ((r.unscored || []).length ? `<tr><td>Not scored by design</td><td class="r b">${r.unscored.length}</td><td class="mut">${r.unscored.map((q) => `${esc(q)}: ${esc((t.unscored || {})[q] || "")}`).join("; ")} (D-180)</td></tr>` : "")
      + (isNum(r.accounted) ? `<tr><td colspan="3" class="xs mut">${isNum(r.checked) ? `${r.checked} queries checked (TC-VAL-01) = ` : ""}${r.own.n} scored + ${ex.length} left out${(r.unscored || []).length ? ` + ${r.unscored.length} not scored by design` : ""}${isNum(r.checked) ? "" : ` = ${r.accounted} queries`}${isNum(r.timed_n) ? `; ${r.timed_n} of them timed (TC-SER-01)${(r.untimed || []).length ? `, ${esc(r.untimed.join(", "))} run in the answer check only` : ""}` : ""}</td></tr>` : "")
      + `<tr><td>Round cost</td><td class="r b">${cost.length ? "$" + usd.toFixed(0) : DASH}</td><td class="mut">${cost.length ? `list-price estimate${cost.some((x) => x.scored_attempt_only) ? ", the scored attempt only" : ""}, ${hrs.toFixed(1)} h \u00b7 ${cost.map((x) => "$" + f2(isNum(x.own_usd_per_h) ? x.own_usd_per_h : x.usd_per_h) + "/h").join(", ")}${ext.length ? ` (${esc(P.csName)} nodes and clients)` : ""}; instance hours only (no storage, no stack time outside the units; prices: infra/deploy/topologies.yaml)` : "not in this report"}</td></tr>`
      + (ext.length ? `<tr><td>External OpenSearch, not ours</td><td class="r">$${extUsd.toFixed(0)}</td><td class="mut">the domain owner\u2019s, at list price (${ext.map((x) => "$" + f2(x.external_os_usd_per_h) + "/h").join(", ")}) over our round\u2019s ${ext.map((x) => f2(x.hours, 1) + " h").join(", ")}, for the topology the owner declared</td></tr>` : "")
      + cost.flatMap((x) => x.earlier_attempts || []).map((e) => `<tr><td>Attempt ${esc(e.attempt)}, not in the round cost</td><td class="r">$${f2((e.running_usd || 0) + (e.halted_usd || 0), 0)}</td><td class="mut">list-price estimate: ${isNum(e.restart_h) ? `${f2(e.running_h, 1)} h running${endRec(e)} ($${f2(e.running_usd)}), ${f2(e.halted_h - e.restart_h, 1)} h halted ($${f2(e.halted_usd - e.restart_usd)}) and ${f2(e.restart_h, 1)} h restarting until the next attempt ($${f2(e.restart_usd)}; ${esc((e.restart_states || []).join(", "))} from ${esc(hm(e.restart_start))} UTC, the engine\u2019s record)` : `${f2(e.running_h, 1)} h running${endRec(e)} ($${f2(e.running_usd, 0)}) and ${f2(e.halted_h, 1)} h halted until the next attempt ($${f2(e.halted_usd, 0)})`} at $${f2(e.usd_per_h)}/h; ${e.halted_up ? `while halted${isNum(e.restart_h) ? " and restarting" : ""} ${esc(e.halted_up)}` : "that the stack was up while halted is assumed (no host telemetry)"}</td></tr>`).join("")
      + att.map((a) => `<tr class="att"><td>Attempt</td><td class="r b">${esc(a.attempt)} of ${esc(a.of)}</td><td class="mut">${a.earlier.map((e) => `attempt ${esc(e.attempt)} (${esc(hm(e.start))}${DASH}${esc(hm(e.end))} UTC): ${esc(e.cause || e.outcome || "n/a")}; ${esc(e.ended_by || "")}`).join("; ")}${a.first_event ? `; attempt ${esc(a.attempt)} started ${esc(hm(a.first_event))} UTC (its run\u2019s first event)` : a.start ? `; attempt ${esc(a.attempt)} started ${esc(hm(a.start))} UTC (the engine\u2019s record)` : ""}</td></tr>`).join("")
      + (ing.os ? "" : "") + "</table></div>";
  }).join("");
}

// ------------------------------------------------------------------ 2 Patterns
function forestRows(P, t) {
  const ci = (xs, f) => xs.map((p) => [(p || {})[f + "_lo"], (p || {})[f + "_hi"]]);
  const rows = [{ lab: `All ${t.common.n} common queries`, d: P.pairs.map((p) => p.os), n: P.pairs.map((p) => p.normalised), bold: true,
    dci: ci(P.pairs, "os"), nci: ci(P.pairs, "normalised") }];
  for (const c of [...P.levels, ...P.uses]) {
    rows.push({ lab: `${c.label} (${c.n})`, d: (c.view || []).map((v) => v.os), n: (c.view || []).map((v) => v.normalised), bold: false,
      dci: ci(c.view || [], "os"), nci: ci(c.view || [], "normalised") });
  }
  return rows;
}
function forestRanges(P, rows) {
  return P.pairs.map((_, k) => {
    const [lo, hi] = ratioRange(rows.flatMap((r) => [r.d[k], r.n[k], ...((r.dci || [])[k] || []), ...((r.nci || [])[k] || [])]));
    return [lo, hi, ratioTicks(lo, hi)];
  });
}
// D-199: a pair's 95% interval as a whisker in the campaign's colour (direct solid, normalised dashed below it)
function ciLine(c, lo, hi, x0, x1, y, run, dashed) {
  if (!c || !pos(c[0]) || !pos(c[1])) return "";
  const a = logx(c[0], lo, hi, x0, x1), b = logx(c[1], lo, hi, x0, x1);
  return `<g><title>${dashed ? "normalised" : "direct"} 95% CI ${c[0].toFixed(3)}${DASH}${c[1].toFixed(3)}</title><line x1="${n1(a)}" x2="${n1(b)}" y1="${n1(y)}" y2="${n1(y)}" stroke="var(--f${run.colour})" stroke-width="${dashed ? 1 : 1.6}"${dashed ? ' stroke-dasharray="2 2"' : ""}/>`
    + `<line x1="${n1(a)}" x2="${n1(a)}" y1="${n1(y - 2.5)}" y2="${n1(y + 2.5)}" stroke="var(--f${run.colour})"/><line x1="${n1(b)}" x2="${n1(b)}" y1="${n1(y - 2.5)}" y2="${n1(y + 2.5)}" stroke="var(--f${run.colour})"/></g>`;
}
// D-199: the pairs with their intervals, direct and normalised
function pairTable(t, P) {
  if (!P.pairs.length) return "";
  const rows = P.pairs.map((p) => {
    const same = isNum(p.os_lo) && isNum(p.os_hi) ? (p.os_lo <= 1 && 1 <= p.os_hi ? "same within measurement spread" : p.os < 1 ? "faster" : "slower") : "no interval (report built before D-199)";
    return `<tr><td class="nw b">${key(P.runs[p.x])} ${esc(p.slash)}</td><td class="r b">${withCi(p.os, p.os_lo, p.os_hi)}</td><td class="r">${withCi(p.normalised, p.normalised_lo, p.normalised_hi)}</td><td class="r">${isNum(p.n) ? p.n : DASH}</td><td>${esc(same)}</td></tr>`;
  }).join("");
  return `<div class="card span3 ptable"><h3>Campaign vs campaign, with 95% intervals</h3><div class="hs"><table class="sm"><tr><th></th><th class="r">OpenSearch, direct</th><th class="r">normalised by ${esc(P.csName)}</th><th class="r">queries</th><th>direct</th></tr>${rows}</table></div>`
    + `<p class="xs mut">Ratio of the geometric means of the OpenSearch hot medians over the common set (below 1: the first-named campaign is faster), with its 95% interval from each query\u2019s bootstrap spread of its median (direct) or of its OS/${esc(P.cs)} ratio (normalised). Within-round sampling only, as the headline CI; not run-to-run spread.${t.spread_note ? " " + esc(t.spread_note) : ""}</p></div>`;
}
// a forest value label clear of its row's marks, inside [x0, x1] and never across the 1x line: right of everything
// the row draws (markers, both whiskers, the grey line from 1x), else left of it; when neither fits, right (else left)
// of the markers and whiskers only, over the grey line with a halo in the card colour so the line passes behind it
const textW = (s, fs) => s.length * fs * 0.6;
function valueLabel(x, y, txt, fs, marks, x0, x1, xref) {
  const w = textW(txt, fs);
  const ok = (a) => a >= x0 && a + w <= x1 && !(a - 2 < xref && xref < a + w + 2);
  const all = [...marks, xref], lo = Math.min(...all), hi = Math.max(...all);
  const mlo = Math.min(...marks), mhi = Math.max(...marks);
  const cand = [hi + 5, lo - 5 - w, mhi + 5, mlo - 5 - w].filter(ok);
  const a = cand.length ? cand[0] : Math.max(x0, Math.min(x1 - w, mhi + 5));
  return `<text x="${n1(a)}" y="${n1(y)}" font-size="${fs}" fill="var(--muted)" stroke="var(--panel)" stroke-width="3" paint-order="stroke" text-anchor="start" dominant-baseline="middle">${txt}</text>`;
}
// the x positions a forest row draws in one column: the markers (with their half width) and both whisker ends
function rowMarks(v, nv, dci, nci, lo, hi, x0, x1, s) {
  const X = (q) => logx(q, lo, hi, x0, x1);
  const m = [X(v) - s * 1.2, X(v) + s * 1.2];
  if (pos(nv)) m.push(X(nv) - s, X(nv) + s);
  for (const c of [dci, nci]) if (c && pos(c[0]) && pos(c[1])) m.push(X(c[0]), X(c[1]));
  return m;
}
function forestSvg(P, t, width = 820) {
  const rows = forestRows(P, t);
  const K = P.pairs.length;
  const labW = 285, hRow = 18, top = 30, gap = 26;
  const cw = Math.max(110, (width - labW - 20) / Math.max(K, 1) - gap);
  const W = Math.max(width, labW + 14 + K * (cw + gap));
  const cols = P.pairs.map((_, i) => [labW + 14 + i * (cw + gap), labW + 14 + i * (cw + gap) + cw]);
  const rng = forestRanges(P, rows);
  const H = top + hRow * rows.length + 8;
  const s = [`<svg viewBox="0 0 ${n1(W)} ${H}" width="100%" role="img" aria-label="Flavour ratios">`];
  cols.forEach(([x0, x1], ci) => {
    const [lo, hi, tk] = rng[ci];
    s.push(`<text x="${n1((x0 + x1) / 2)}" y="10" font-size="10.5" font-weight="600" fill="var(--fg)" text-anchor="middle">${esc(P.pairs[ci].head)}</text>`);
    s.push(axisTicks(lo, hi, x0, x1, tk, top - 6, H - 6, xLab, 1));
  });
  rows.forEach((r, ri) => {
    const y = top + 6 + ri * hRow;
    if (ri === 1 || (P.levels.length && ri === 1 + P.levels.length && P.uses.length)) {
      s.push(`<line x1="0" x2="${n1(W)}" y1="${n1(y - hRow / 2 - 1)}" y2="${n1(y - hRow / 2 - 1)}" stroke="var(--border)"/>`);
    }
    const short = r.lab.length <= 47 ? r.lab : r.lab.slice(0, 45).trimEnd() + "\u2026";
    s.push(`<text x="0" y="${n1(y)}" font-size="11" fill="var(--fg)"${r.bold ? ' font-weight="700"' : ""} dominant-baseline="middle"><title>${esc(r.lab)}</title>${esc(short)}</text>`);
    cols.forEach(([x0, x1], ci) => {
      const [lo, hi] = rng[ci];
      const v = r.d[ci], nv = r.n[ci], run = P.runs[P.pairs[ci].x];
      if (!pos(v)) return;
      const xr = logx(1, lo, hi, x0, x1), xv = logx(v, lo, hi, x0, x1);
      s.push(`<line x1="${n1(xr)}" x2="${n1(xv)}" y1="${n1(y)}" y2="${n1(y)}" stroke="var(--muted)" stroke-width="2" opacity=".35"/>`);
      s.push(ciLine(r.nci[ci], lo, hi, x0, x1, y + 3, run, true) + ciLine(r.dci[ci], lo, hi, x0, x1, y, run, false));
      s.push(glyph(run, xv, y, r.bold ? 4.4 : 3.6));
      if (pos(nv)) s.push(glyph(run, logx(nv, lo, hi, x0, x1), y, 2.4, true));
      s.push(valueLabel(xv, y, v.toFixed(2), 9.5, rowMarks(v, nv, r.dci[ci], r.nci[ci], lo, hi, x0, x1, r.bold ? 4.4 : 3.6), x0, x1, xr));
    });
  });
  s.push("</svg>");
  return s.join("");
}
// the forest plot for a phone: each row's label on its own line, its ratios on one line below, three pairs per block
function forestMobileSvg(P, t, w = 340) {
  const rows = forestRows(P, t);
  const rngAll = forestRanges(P, rows);
  const out = [];
  for (let b = 0; b < P.pairs.length; b += 3) {
    const ks = P.pairs.slice(b, b + 3).map((p) => p.k);
    const gap = 8, top = 40, rh = 40;
    const cw = (w - 2 * gap) / 3;
    const cols = ks.map((_, i) => [i * (cw + gap) + 3, i * (cw + gap) + cw - 3]);
    const H = top + rh * rows.length + 6;
    const s = [`<svg viewBox="0 0 ${w} ${H}" width="100%" role="img" aria-label="Flavour ratios">`];
    cols.forEach(([x0, x1], ci) => {
      const [lo, hi, tk] = rngAll[ks[ci]];
      s.push(`<text x="${n1((x0 + x1) / 2)}" y="12" font-size="12" font-weight="600" fill="var(--fg)" text-anchor="middle">${esc(P.pairs[ks[ci]].head)}</text>`);
      s.push(axisTicks(lo, hi, x0, x1, tk, top - 10, H - 4, xLab, 1).replace(/font-size="9"/g, 'font-size="10"'));
    });
    rows.forEach((r, ri) => {
      const y = top + ri * rh;
      if (ri === 1 || (P.levels.length && ri === 1 + P.levels.length && P.uses.length)) {
        s.push(`<line x1="0" x2="${w}" y1="${n1(y - 3)}" y2="${n1(y - 3)}" stroke="var(--border)"/>`);
      }
      const short = r.lab.length <= 46 ? r.lab : r.lab.slice(0, 44).trimEnd() + "\u2026";
      s.push(`<text x="0" y="${n1(y + 10)}" font-size="12" fill="var(--fg)"${r.bold ? ' font-weight="700"' : ""}>${esc(short)}</text>`);
      cols.forEach(([x0, x1], ci) => {
        const k = ks[ci];
        const [lo, hi] = rngAll[k];
        const v = r.d[k], nv = r.n[k], run = P.runs[P.pairs[k].x];
        if (!pos(v)) return;
        const yy = y + 28, xr = logx(1, lo, hi, x0, x1), xv = logx(v, lo, hi, x0, x1);
        s.push(`<line x1="${n1(xr)}" x2="${n1(xv)}" y1="${n1(yy)}" y2="${n1(yy)}" stroke="var(--muted)" stroke-width="2" opacity=".35"/>`);
        s.push(ciLine(r.nci[k], lo, hi, x0, x1, yy + 4, run, true) + ciLine(r.dci[k], lo, hi, x0, x1, yy, run, false));
        if (pos(nv)) s.push(glyph(run, logx(nv, lo, hi, x0, x1), yy, 2.6, true));
        s.push(glyph(run, xv, yy, 4.2));
        s.push(valueLabel(xv, yy, v.toFixed(2), 10.5, rowMarks(v, nv, r.dci[k], r.nci[k], lo, hi, x0, x1, 4.2), x0, x1, xr));
      });
    });
    s.push("</svg>");
    out.push(s.join(""));
  }
  return out.join("");
}

function tailsSvg(P, t, w = 420, h = 250) {
  const tl = t.tails || [];
  const [lo, hi] = msRange(tl.flatMap((x) => [x.p50, x.max]));
  const x0 = 34, x1 = w - 14;
  const tk = [];
  for (const e of pow10Ticks(lo, hi)) for (const m of [1, 2, 4]) if (e * m >= lo && e * m <= hi) tk.push(e * m);
  const step = Math.max(1, (h - 50) / Math.max(P.runs.length, 1));
  const H = Math.max(h, 50 + step * P.runs.length);
  const s = [`<svg viewBox="0 0 ${w} ${n1(H)}" width="100%" role="img" aria-label="Latency tails">`, axisTicks(lo, hi, x0, x1, tk, 16, H - 8, (v) => `${+v.toFixed(3)} ms`)];
  P.runs.forEach((r, i) => {
    const x = tl[i] || {};
    const y = 38 + i * step;
    s.push(`<text x="0" y="${n1(y)}" font-size="10" font-weight="600" fill="var(--fg)" dominant-baseline="middle">${esc(r.short)}</text>`);
    // D-201: p50, p90 (from 10 executions per query) and the largest execution, with the executions per query
    const p90ok = isNum(x.n_min) && x.n_min >= 10;
    if (pos(x.p50) && pos(x.max)) {
      s.push(`<line x1="${n1(logx(x.p50, lo, hi, x0, x1))}" x2="${n1(logx(x.max, lo, hi, x0, x1))}" y1="${n1(y)}" y2="${n1(y)}" stroke="var(--f${r.colour})" stroke-width="3" opacity=".5"/>`);
    }
    for (const k of ["p50", ...(p90ok ? ["p90"] : []), "max"]) if (pos(x[k])) s.push(glyph(r, logx(x[k], lo, hi, x0, x1), y, k === "p50" ? 4 : 3, k !== "p50"));
    const nn = isNum(x.n_min) ? (x.n_min === x.n_max ? `n ${x.n_min}` : `n ${x.n_min}${DASH}${x.n_max}`) : "n n/a";
    s.push(`<text x="${x0}" y="${n1(y + 16)}" font-size="9.5" fill="var(--muted)">p50 ${fmtMs(x.p50)} \u00b7 ${p90ok ? `p90 ${fmtMs(x.p90)} \u00b7 ` : ""}max ${fmtMs(x.max)} ms \u00b7 ${nn} per query</text>`);
  });
  s.push("</svg>");
  return s.join("");
}

function scatterSvg(P, w = 420, h = 420) {
  const ref = P.runs[0];
  const [lo, hi] = msRange(P.rows.filter((r) => pos(r.f[0].os)).flatMap((r) => r.f.map((f) => f.os)));
  const x0 = 40, x1 = w - 10, y0 = h - 30, y1 = 12;
  const s = [`<svg viewBox="0 0 ${w} ${h}" width="100%" role="img" aria-label="Every campaign against the reference, per query">`];
  for (const t of pow10Ticks(lo, hi)) {
    const x = logx(t, lo, hi, x0, x1), y = y0 - logx(t, lo, hi, 0, 1) * (y0 - y1);
    s.push(`<line x1="${n1(x)}" x2="${n1(x)}" y1="${y1}" y2="${y0}" stroke="var(--grid)"/><text x="${n1(x)}" y="${y0 + 11}" font-size="9" fill="var(--muted)" text-anchor="middle">${msLab(t)}</text>`);
    s.push(`<line x1="${x0}" x2="${x1}" y1="${n1(y)}" y2="${n1(y)}" stroke="var(--grid)"/><text x="${x0 - 3}" y="${n1(y)}" font-size="9" fill="var(--muted)" text-anchor="end" dominant-baseline="middle">${msLab(t)}</text>`);
  }
  const Pt = (a, b) => [logx(a, lo, hi, x0, x1), y0 - logx(b, lo, hi, 0, 1) * (y0 - y1)];
  for (const [k, lab] of [[1, "same"], [0.5, `2${TIMES}`], [0.25, `4${TIMES}`]]) {
    const [ax, ay] = Pt(lo, lo * k), [bx, by] = Pt(hi, hi * k);
    s.push(`<line x1="${n1(ax)}" y1="${n1(ay)}" x2="${n1(bx)}" y2="${n1(by)}" stroke="var(--${k === 1 ? "fg" : "border"})"${k === 1 ? "" : ' stroke-dasharray="3 3"'}/>`);
    if (k !== 1) {
      const t = lo * Math.pow(hi / lo, 0.22);
      const [lx, ly] = Pt(t, t * k);
      s.push(`<text x="${n1(lx + 4)}" y="${n1(ly + 11)}" font-size="9" fill="var(--muted)">${lab} faster</text>`);
    }
  }
  for (const r of P.rows) {
    const a = r.f[0].os;
    for (let i = 1; i < P.runs.length; i++) {
      const b = r.f[i].os;
      if (pos(a) && pos(b)) {
        const [x, y] = Pt(a, b);
        s.push(`<g data-q="${esc(r.id)}" class="pt"><title>${esc(r.id)} ${esc(r.title)}: ${esc(ref.short)} ${fmtMs(a)} ms, ${esc(P.runs[i].short)} ${fmtMs(b)} ms</title>${glyph(P.runs[i], x, y, 3.2, i >= 2)}</g>`);
      }
    }
  }
  if (P.runs.length > 1) {
    const placed = [];
    const big = P.rows.filter((r) => pos(r.f[0].os) && pos(r.f[1].os))
      .sort((a, b) => Math.abs(Math.log(b.f[1].os / b.f[0].os)) - Math.abs(Math.log(a.f[1].os / a.f[0].os))).slice(0, 5);
    for (const r of big) {
      const [x, y] = Pt(r.f[0].os, r.f[1].os);
      if (placed.some(([px, py]) => Math.abs(y - py) < 11 && Math.abs(x - px) < 40)) continue;
      placed.push([x, y]);
      const right = x < x1 - 34;
      s.push(`<text x="${n1(right ? x + 6 : x - 6)}" y="${n1(y + 3)}" font-size="9.5" fill="var(--fg)" text-anchor="${right ? "start" : "end"}">${esc(r.id)}</text>`);
    }
  }
  s.push(`<text x="${x1}" y="${h - 2}" font-size="10" fill="var(--muted)" text-anchor="end">${esc(ref.label)} hot p50, ms \u2192</text>`);
  s.push(`<text x="${x0}" y="10" font-size="10" fill="var(--muted)">\u2191 the other campaigns, ms</text></svg>`);
  return s.join("");
}

function rankedSvg(P, k, w = 420, h = 470) {
  const rs = P.rows.filter((r) => pos(r.view[k])).sort((a, b) => a.view[k] - b.view[k]);
  const [lo, hi] = ratioRange(rs.map((r) => r.view[k]), 0.67, 1.5);
  const x0 = 40, x1 = w - 30, top = 16;
  const dy = (h - top - 10) / Math.max(rs.length, 1);
  const run = P.runs[P.pairs[k].x];
  const s = [`<svg viewBox="0 0 ${w} ${h}" width="100%" role="img" aria-label="${esc(P.pairs[k].slash)} per query, ranked">`,
    axisTicks(lo, hi, x0, x1, ratioTicks(lo, hi), top - 4, h - 4, xLab, 1)];
  rs.forEach((r, j) => {
    const y = top + 4 + j * dy;
    const x = logx(r.view[k], lo, hi, x0, x1), xr = logx(1, lo, hi, x0, x1);
    s.push(`<g data-q="${esc(r.id)}" class="pt"><title>${esc(r.id)} ${esc(r.title)}: ${esc(P.pairs[k].slash)} = ${r.view[k].toFixed(2)}</title><line x1="${n1(xr)}" x2="${n1(x)}" y1="${n1(y)}" y2="${n1(y)}" stroke="var(--border)"/>${glyph(run, x, y, 2.6)}<text x="2" y="${n1(y)}" font-size="9.5" fill="var(--muted)" dominant-baseline="middle">${esc(r.id)}</text></g>`);
  });
  s.push("</svg>");
  return s.join("");
}

function slopeSvg(P, w = 420, h = 300) {
  const n = P.runs.length;
  const vals = P.levels.flatMap((c) => c.per_run.map((p) => p.os_ms));
  const [lo, hi] = msRange(vals);
  const xs = P.runs.map((_, i) => (n === 1 ? (w - 150) / 2 + 52 : 52 + i * ((w - 150) / (n - 1))));
  const y0 = h - 70, y1 = 18;
  const s = [`<svg viewBox="0 0 ${w} ${h}" width="100%" role="img" aria-label="OpenSearch hot p50 by query level">`];
  xs.forEach((x, i) => s.push(`<line x1="${n1(x)}" x2="${n1(x)}" y1="${y1}" y2="${y0}" stroke="var(--grid)"/><text x="${n1(x)}" y="10" font-size="10" font-weight="600" fill="var(--fg)" text-anchor="middle">${esc(P.runs[i].short)}</text>`));
  const Y = (v) => y0 - logx(v, lo, hi, 0, 1) * (y0 - y1);
  const apart = (m, gap = 11) => {
    const out = {};
    let last = -1e9;
    for (const [k, v] of Object.entries(m).sort((a, b) => a[1] - b[1])) { const vv = Math.max(v, last + gap); out[k] = vv; last = vv; }
    return out;
  };
  const L = apart(Object.fromEntries(P.levels.map((c) => [c.key, Y(c.per_run[0].os_ms || lo)])));
  const R = apart(Object.fromEntries(P.levels.map((c) => [c.key, Y(c.per_run[n - 1].os_ms || lo)])));
  for (const c of P.levels) {
    const ys = c.per_run.map((p) => (pos(p.os_ms) ? Y(p.os_ms) : null));
    const pts = xs.map((x, i) => (ys[i] === null ? null : `${n1(x)},${n1(ys[i])}`)).filter(Boolean);
    if (pts.length > 1) s.push(`<polyline points="${pts.join(" ")}" fill="none" stroke="var(--muted)" stroke-width="1.2"/>`);
    xs.forEach((x, i) => { if (ys[i] !== null) s.push(glyph(P.runs[i], x, ys[i], 3)); });
    s.push(`<text x="${n1(xs[n - 1] + 7)}" y="${n1(R[c.key])}" font-size="9" fill="var(--fg)" dominant-baseline="middle">${esc(c.label.split(":")[0])} ${fmtMs(c.per_run[n - 1].os_ms)} ms</text>`);
    if (n > 1) s.push(`<text x="${n1(xs[0] - 7)}" y="${n1(L[c.key])}" font-size="9" fill="var(--muted)" text-anchor="end" dominant-baseline="middle">${fmtMs(c.per_run[0].os_ms)}</text>`);
  }
  s.push("</svg>");
  return s.join("");
}

// ------------------------------------------------------------------ 3 Every query
function ladderRange(P) {
  const v = P.rows.flatMap((r) => r.f.flatMap((f) => { const tl = tailOf(f, "os"); return [f.ratio, pos(tl.v) && pos(f.ch) ? tl.v / f.ch : null]; }));
  const vv = v.filter(pos);
  const lo = Math.min(0.5, Math.pow(2, Math.floor(Math.log2(Math.min(...vv, 1)))));
  const hi = Math.max(64, Math.pow(2, Math.ceil(Math.log2(Math.max(...vv, 1)))));
  return [lo, hi];
}
function ladderSvg(P, r, LR, w = 300, h = 20) {
  const [lo, hi] = LR;
  const s = [`<svg class="lad" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" aria-hidden="true">`];
  for (let t = 1; t <= hi / 2 + 1e-9; t *= 2) {
    const x = logx(t, lo, hi, 4, w - 4);
    s.push(`<line x1="${n1(x)}" x2="${n1(x)}" y1="0" y2="${h}" stroke="var(${t === 1 ? "--fg" : "--grid"})"${t === 1 ? ' stroke-width="1.2"' : ""}/>`);
  }
  const vals = r.f.map((f) => f.ratio).filter(pos);
  if (vals.length) {
    const xs = vals.map((v) => logx(v, lo, hi, 4, w - 4));
    s.push(`<line x1="${n1(Math.min(...xs))}" x2="${n1(Math.max(...xs))}" y1="${h / 2}" y2="${h / 2}" stroke="var(--muted)" stroke-width="1.5" opacity=".5"/>`);
  }
  let miss = 0;
  P.runs.forEach((run, i) => {
    const f = r.f[i];
    if (pos(f.ratio)) {
      const tl = tailOf(f, "os");
      if (pos(tl.v) && pos(f.ch)) {
        const x99 = logx(tl.v / f.ch, lo, hi, 4, w - 4);
        s.push(`<line x1="${n1(x99)}" x2="${n1(x99)}" y1="${h / 2 - 4}" y2="${h / 2 + 4}" stroke="var(--f${run.colour})" stroke-width="1.2"/>`);
      }
      s.push(glyph(run, logx(f.ratio, lo, hi, 4, w - 4), h / 2, 3.8, !!f.why));
    } else if (f.why) {
      s.push(`<text x="${w - 46 - miss * 0}" y="${h / 2}" font-size="9" fill="var(--bad)" dominant-baseline="middle">${esc(run.short)} \u2715</text>`);
      miss++;
    }
  });
  s.push("</svg>");
  return s.join("");
}
function ladderAxis(LR, w = 300) {
  const [lo, hi] = LR;
  const s = [`<svg viewBox="0 0 ${w} 16" width="100%" aria-hidden="true">`];
  for (let t = 1; t <= hi + 1e-9; t *= 2) {
    const x = logx(t, lo, hi, 4, w - 4);
    s.push(`<text x="${n1(x)}" y="11" font-size="9" fill="var(${t === 1 ? "--fg" : "--muted"})" text-anchor="${t >= hi ? "end" : "middle"}">${t}${TIMES}${t === 1 ? " CS" : ""}</text>`);
  }
  s.push("</svg>");
  return s.join("");
}
function ratioCell(v, lab) {
  if (!pos(v)) return `<td class="r mut" data-label="${esc(lab)}">${DASH}</td>`;
  const d = Math.log(v);
  const w = Math.min(Math.abs(d) / Math.log(3) * 26, 26);
  const col = v < 1 ? "var(--fast)" : "var(--slow)";
  const bar = `<svg class="rbar" width="56" height="10" aria-hidden="true"><line x1="28" x2="28" y1="0" y2="10" stroke="var(--border)"/><rect x="${n1(v < 1 ? 28 - w : 28)}" y="2" width="${n1(w)}" height="6" fill="${col}" opacity=".75"/></svg>`;
  return `<td class="r nw${Math.abs(d) > Math.log(1.1) ? " b" : ""}" data-label="${esc(lab)}">${bar} ${v.toFixed(2)}</td>`;
}
function tailsSpark(P, r) {
  const s = [`<svg class="spark" width="${4 + 13 * P.runs.length}" height="16" aria-hidden="true">`];
  P.runs.forEach((run, i) => {
    const f = r.f[i];
    const tl = tailOf(f, "os");
    if (pos(f.os) && pos(tl.v)) {
      const t = Math.min(tl.v / f.os, 3);
      const hh = (t - 1) / 2 * 14 + 1;
      s.push(`<rect x="${2 + i * 13}" y="${n1(15 - hh)}" width="10" height="${n1(hh)}" fill="var(--f${run.colour})"/>`);
    }
  });
  s.push("</svg>");
  return s.join("");
}
// a reason every campaign shares is named once ("every campaign: ...")
const whyOf = (P, r) => {
  const w = P.runs.map((run, i) => r.f[i].why || "");
  if (P.runs.length > 1 && w.every((x) => x && x === w[0])) return `every campaign: ${w[0]}`;
  return P.runs.map((run, i) => (w[i] ? `${run.short}: ${w[i]}` : "")).filter(Boolean).join("; ");
};

// D-210: the number of timed executions beside a median taken from fewer than the plan's maximum
function nNote(P, n) {
  return isNum(n) && n > 0 && isNum(P.maxIter) && n < P.maxIter ? `<span class="xs mut" title="${n} of up to ${P.maxIter} timed executions"> n${n}</span>` : "";
}
function ladderRows(P, LR) {
  const out = [];
  let cur;
  const ncol = 3 + P.pairs.length + P.runs.length + 2;
  for (const r of P.rows) {
    if (r.level !== cur) {
      cur = r.level;
      out.push(`<tr class="lv"><td colspan="${ncol}">${esc(P.labels[cur] || cur || "Other")}</td></tr>`);
    }
    const why = whyOf(P, r);
    out.push(`<tr class="q${r.common ? "" : " nc"}" tabindex="0" data-q="${esc(r.id)}"><td class="nw b c-id">${esc(r.id)}</td><td class="c-t">${esc(r.title)}`
      + (why ? ` <span class="badge" title="${esc(why)}">left out</span>` : "") + (r.unscored ? ` <span class="badge mutb" title="${esc(r.unscored)} (D-180)">not scored by design</span>` : r.untimed ? ' <span class="badge mutb" title="run in the answer check only (TC-VAL-01); no campaign timed it">not timed</span>' : r.textDiffers ? ` <span class="badge" title="${esc(r.textDiffers)}">ClickHouse text differs (D-293)</span>` : r.common ? "" : ' <span class="badge mutb" title="not scored by every campaign">not common</span>')
      + `</td><td class="c-lad">${ladderSvg(P, r, LR)}</td>`
      + P.pairs.map((p) => ratioCell(r.view[p.k], p.slash)).join("")
      + P.runs.map((run, i) => `<td class="r" data-label="${esc(run.short)} ms">${fmtMs(r.f[i].os)}${nNote(P, r.f[i].os_n)}</td>`).join("")
      + `<td class="r mut" data-label="${esc(P.cs)} ms, geo mean of the stacks">${fmtMs(gm(r.f.map((f) => f.ch)))}</td><td data-label="Tail/p50" title="${esc(P.runs.map((run, i) => `${run.short}: ${tailTxt(tailOf(r.f[i], "os"))}`).join("; "))}">${tailsSpark(P, r)}</td></tr>`);
  }
  return out.join("");
}

function heatCls(v, kind) {
  if (!pos(v)) return "";
  if (kind === "t") {
    const t = (Math.log(v) - Math.log(10)) / (Math.log(5000) - Math.log(10));
    return " hg" + Math.round(Math.max(0, Math.min(1, t)) * 9);
  }
  const tt = Math.max(-1, Math.min(1, Math.log(v) / Math.log(3)));
  const a = Math.round(Math.abs(tt) * 9);
  return a === 0 ? "" : (tt < 0 ? " hb" : " ho") + a;
}
function matrixParts(t, P) {
  const R = P.runs.map((_, i) => i);
  const groups = [
    ["Hot p50, ms (TC-SER-01)", [...R.map((i) => ["os", i]), ["ch", null]]],
    ["Tail, ms (p99 at n\u2265100, p90 at n\u226510, else max; n)", R.map((i) => ["tail", i])],
    ["First run, ms (TC-SER-02)", [...R.map((i) => ["os_first", i]), ["ch_first", null]]],
    [`OpenSearch / ${P.csName}`, R.map((i) => ["ratio", i])],
  ];
  if (P.pairs.length) groups.push(["Campaign vs campaign (OS hot p50)", P.pairs.map((p) => ["pair", p.k])]);
  const hdr1 = `<tr><th rowspan="2" class="c-id">Query</th><th rowspan="2" class="c-t">What it asks</th>${groups.map(([n, c]) => `<th colspan="${c.length}" class="c gs">${esc(n)}</th>`).join("")}<th rowspan="2">Left out</th></tr>`;
  const h2 = [];
  let ci = 0;
  for (const [, cols] of groups) {
    cols.forEach(([k, i], j) => {
      const lab = k === "pair" ? esc(P.pairs[i].slash) : i !== null ? `${key(P.runs[i])} ${esc(P.runs[i].short)}` : `${esc(P.cs)}, geo mean of the stacks`;
      h2.push(`<th class="r nw srt${j === 0 ? " gs" : ""}" data-c="${ci}" title="Sort" tabindex="0">${lab}</th>`);
      ci++;
    });
  }
  const val = (r, k, i) => (k === "pair" ? r.view[i] : k === "tail" ? tailOf(r.f[i], "os").v : i !== null ? r.f[i][k] : gm(r.f.map((f) => f[k === "ch" ? "ch" : "ch_first"])));
  const trs = P.rows.map((r) => {
    const tds = [];
    for (const [, cols] of groups) {
      cols.forEach(([k, i], j) => {
        const v = val(r, k, i);
        const div = k === "ratio" || k === "pair";
        const cls = div ? heatCls(k === "ratio" && pos(v) ? v / 4 : v, "d") : heatCls(v, "t");
        const tl = k === "tail" ? tailOf(r.f[i], "os") : null;
        tds.push(`<td class="r${cls}${j === 0 ? " gs" : ""}" data-v="${pos(v) ? v : ""}"${tl ? ` title="${esc(tailTxt(tl))}"` : ""}>${div ? (pos(v) ? v.toFixed(2) : DASH) : fmtMs(v)}${k === "os" && i !== null ? nNote(P, r.f[i].os_n) : ""}${tl && pos(tl.v) ? `<span class="xs mut"> ${esc(tl.k.startsWith("max") ? "max" : tl.k)} n${esc(tl.n)}</span>` : ""}</td>`);
      });
    }
    const why = [r.textDiffers, whyOf(P, r)].filter((x) => x).join("; ");     // D-293 first
    return `<tr class="q${r.common ? "" : " nc"}" tabindex="0" data-q="${esc(r.id)}"><td class="b nw c-id">${esc(r.id)}</td><td class="c-t ell" title="${esc(r.title)}">${esc(r.title)}</td>${tds.join("")}<td class="sm bad w170" title="${esc(why || (r.unscored ? "not scored by design: " + r.unscored : ""))}">${esc(why || (r.unscored ? "not scored by design (D-180)" : ""))}</td></tr>`;
  }).join("");
  const sm = `<tr class="lv"><td class="c-id">Geo mean (${t.common.n})</td><td class="c-t"></td>`
    + P.runs.map((r) => `<td class="r b">${fmtMs(r.common.os_ms)}</td>`).join("") + `<td class="r">${fmtMs(gm(P.runs.map((r) => r.common.ch_ms)))}</td>`
    + `<td colspan="${P.runs.length}"></td><td colspan="${P.runs.length + 1}"></td>`
    + P.runs.map((r) => `<td class="r b">${f2(r.common.geomean)}</td>`).join("")
    + P.pairs.map((p) => `<td class="r b" title="${esc(withCi(p.os, p.os_lo, p.os_hi, 3))}">${f2(p.os, 3)}${isNum(p.os_lo) ? `<span class="xs mut"> [${f2(p.os_lo, 3)}${DASH}${f2(p.os_hi, 3)}]</span>` : ""}</td>`).join("") + "<td></td></tr>";
  const legend = '<div class="sm mlegend"><span>Time cells: darker grey = slower (log scale, 10 ms\u20135 s).</span>'
    + '<span>Ratio cells: <span class="swb">blue</span> = the first-named campaign is faster, <span class="swo">orange</span> = slower, '
    + `white = equal; full colour at 3${TIMES} (OS/${esc(P.cs)} cells are centred on 4${TIMES}).</span><span>Click a column to sort, a row for every number.</span></div>`;
  return { hdr1, h2: h2.join(""), sm, trs, legend };
}

// ------------------------------------------------------------------ 4 Context
// D-230: the live index settings of one campaign that differ between the campaigns of the tier, "key=value (logs, spans)"
function diffKeys(t, i) {
  const by = {};
  for (const x of t.index_settings_diff || []) {
    const v = (x.values || [])[i];
    const k = `${x.key}=${v === null || v === undefined ? "not set" : Array.isArray(v) ? v.join(",") : v}`;
    (by[k] = by[k] || []).push(x.index);
  }
  const parts = Object.entries(by).map(([k, ix]) => `${k} (${ix.join(", ")})`);
  return parts.length ? parts.join("; ") : null;
}
const j0 = (d, r) => d === (r.identity || [])[0];
function contextBlock(t, P) {
  const rows0 = ((P.runs[0].ingest || [])[0] || {}).os || {};
  const mx = Math.max(1, ...P.runs.map((r) => r.load.os || 0));
  const lb = P.runs.map((r) => {
    const g = (r.ingest || [])[0] || {};
    const o = g.os || {}, c = g.ch || {};
    const tq = (s, k) => ["logs", "spans"].map((x) => ((s.targets || {})[x] || {})[k]);
    const q = tq(o, "queryable_s"), st = tq(o, "settled_s"), nt = tq(o, "note"), wm = tq(o, "watch_max_s");
    const wb = tq(o, "watch_began_s"), sm = tq(o, "settled_measured"), qp = tq(o, "queryable_polls");
    // D-226: a time only where the record holds a reading; else what the record does say
    // D-265: when the watch began is the unit's end minus the last write, both recorded; named as such
    const qv = (i) => (isNum(q[i]) && qp[i] === 1 ? `by the first poll, ${fsec(q[i])} after the last write (upper bound)` : fsec(q[i]));
    // D-221: "not settled after N s" counts from the target's last acknowledged write; the watch has a limit of its own
    // D-247: N is the engine's own note (settle.json), named as its record
    const sv = (i) => (isNum(st[i]) && sm[i] === false ? `before the watch began (it began at the load unit\u2019s end, ${fsec(wb[i])} after the last write)` : isNum(st[i]) ? (st[i] / 60).toFixed(0) + " min" : nt[i] ? String(nt[i]).replace(/^not settled after (\d+) s$/, (m0, n) => `not settled ${n} s after its last write (settle.json, the engine\u2019s record${isNum(wm[i]) ? `; watch ended at its ${wm[i].toFixed(0)} s limit` : ""})`) : DASH);
    return `<tr><td class="nw">${key(r)} ${esc(r.short)}</td><td><svg width="166" height="10" aria-hidden="true"><rect width="${n1((r.load.os || 0) / mx * 160)}" height="8" y="1" fill="var(--f${r.colour})"/></svg></td>`
      + `<td class="r b">${fint(r.load.os)}</td><td class="r">${fint(r.load.ch)}</td><td class="r">${fmin(o.seconds)}</td><td class="r">${fmin(c.seconds)}</td>`
      + `<td class="r">${esc(qv(0))} / ${esc(qv(1))}</td><td class="r">${esc(sv(0))} / ${esc(sv(1))}</td></tr>`;
  }).join("");
  // D-233: the warm-up executions before the timed ones are recorded, not scored; the failed ones per campaign
  const wuKind = (w) => ((w.http || []).length ? `HTTP ${(w.http || []).join(", ")}` : (w.kinds || {}).timeout ? "timeouts" : "kind not recorded");
  const wu = P.runs.filter((r) => Array.isArray(r.warmups) && r.warmups.length).map((r) => `${esc(r.short)}: ${r.warmups.map((w) => `${esc(w.qid)}${w.system === "ch" ? ` (${esc(P.cs)})` : ""} ${esc(w.failed)} of ${esc(w.total)} (${esc(wuKind(w))})`).join(", ")}`);
  const wuNote = P.runs.some((r) => Array.isArray(r.warmups)) ? `<p class="xs mut">Warm-up executions (TC-SER-01, before its timed ones; not timed executions) are recorded but not scored; failed warm-ups: ${wu.length ? wu.join("; ") : "none"}.</p>` : "";
  // D-244: one meaning of "timed executions" on the failed-executions card, the warm-up note and the tier's title
  const fl = P.runs.flatMap((r) => (r.failures || []).map((f) => `<tr><td class="nw">${key(r)} ${esc(r.short)}</td><td class="b">${esc(f.qid)}</td><td>${esc(f.test)}</td><td class="r">${esc(f.failed)} / ${esc(f.total)}</td><td>${esc((f.http || []).join(",") || "timeout")}</td><td class="sm mut">${esc(String(f.reason || "").slice(0, 110))}</td></tr>`)).join("");
  // D-245: the answer check's own count is "kept"; "scored" is the cards' count after the other exclusions
  const vrows = P.runs.flatMap((r) => (r.val01 || []).map((v) => `<tr><td class="nw">${key(r)} ${esc(r.short)}${(r.val01 || []).length > 1 ? ` r${esc(v.round)}` : ""}</td><td class="r b">${isNum(v.checked) ? v.checked : DASH}</td>`
    + ["match", "approx", "error"].map((x) => `<td class="r">${isNum(v[x]) ? v[x] : DASH}</td>`).join("")
    + `<td class="r">${isNum(v.mismatch) ? v.mismatch : DASH}</td><td class="r">${isNum(v.scored) ? v.scored : DASH}</td></tr>`)).join("");
  const vmis = P.runs.flatMap((r) => (r.val01 || []).filter((v) => (v.mismatch_ids || []).length).map((v) => `${esc(r.short)}${(r.val01 || []).length > 1 ? ` r${esc(v.round)}` : ""}: ${esc(v.mismatch_ids.join(", "))}`));
  const cal = P.runs.map((r) => {
    const c = (r.cal || [])[0] || {}, o = c.os || {}, h = c.ch || {};
    return `<tr><td class="nw">${key(r)} ${esc(r.short)}</td><td class="r">${f2(o.ping)}</td><td class="r">${f2(h.ping)}</td><td class="r">${f2(o.frontend)}</td><td class="r">${f2(o.engine)}</td>`
      + `<td class="r">${f2(h.frontend)}</td><td class="r">${f2(h.engine)}</td><td class="r">${f2(o.pull_unique, 1)}</td><td class="r">${f2(h.pull_unique, 1)}</td></tr>`;
  }).join("");
  const idt = P.runs.flatMap((r, ri) => (r.identity || []).flatMap((d) => {
    const su = r.setup || {};
    const who = `${key(r)} ${esc(r.short)}${(r.identity || []).length > 1 ? ` r${esc(d.round)}` : ""}`;
    const items = [
      ["OpenSearch version", d.os_version, d.version_source || "not recorded"],
      ["Data nodes", d.data_nodes, d.data_source || d.topology_source],
      ["Cluster managers", d.masters || "none", d.managers_source || d.topology_source],
      ["Storage", d.storage, d.storage_source],
      ...(d.nodes_read ? [["Nodes the domain reported", d.nodes_read.text, `read from the domain at ${d.nodes_read.read_at} (GET _cat/nodes)`]] : []),
      ["Region / AZ ID", `${d.region || "n/a"}; ${d.az_text || d.az_id || "n/a"}`, d.az_source],
      ["Domain ARN", d.arn || "not known", d.arn_source || "not recorded"],
      ["Domain configuration", d.domain_config || "not recorded", d.domain_config_source || "a run before D-275"],   // D-275
      ...(su.endpoint ? [["Endpoint", `${su.endpoint}${su.endpoint_kind ? ` \u2014 ${su.endpoint_kind}` : ""}`, `the run\u2019s env.json (the endpoint every request went to)${su.endpoint_kind ? "; the environment inferred from the endpoint\u2019s host name (env.json URL)" : ""}`]] : []),
      ["Engine mode", su.engine_mode || "not recorded", su.engine_mode_source],
      ...(diffKeys(t, ri) ? [["Index settings that differ between the campaigns", diffKeys(t, ri), su.index_settings_source]] : []),
      ["ClickHouse version", (d.ch_versions || []).join(", ") || "n/a", "read from every node (G-01)"],
      ...(j0(d, r) ? [["ClickHouse nodes / clients", `${(r.stack_hw || {}).ch || "n/a"} / ${(r.stack_hw || {}).clients || "n/a"}`, su.hw_source],
        ["Dataset", `tier ${su.dataset && su.dataset.tier}, ${su.dataset && su.dataset.rows ? `${fint(su.dataset.rows.logs)} log rows + ${fint(su.dataset.rows.spans)} span rows` : "rows n/a"}, manifest ${String((su.dataset && su.dataset.manifest) || "n/a").slice(0, 12)}`, su.dataset && su.dataset.source],
        ["Code tree", su.code_tree || "n/a", su.code_tree_source],
        // D-274: shards per data node of the first round's OS-OPT indexes
        ["Shard placement", r.shard_placement || "not recorded", "the first round's shard-placement.json and setup readings (D-274)"]] : []),
    ].filter(([, v]) => v !== null && v !== undefined);
    // the source in its own column; on a phone under the value (the column is hidden there)
    return items.map(([k, v, s], j) => `<tr${j === 0 ? ' class="grp"' : ""}><td class="nw">${j === 0 ? who : ""}</td><td class="it">${esc(k)}</td><td class="brk${k === "Domain ARN" ? " sm" : ""}">${esc(v)}<div class="xs mut mob">${esc(s || "")}</div></td><td class="sm mut dsk">${esc(s || "")}</td></tr>`);
  })).join("");
  const chv = [...new Set(P.runs.flatMap((r) => (r.identity || []).flatMap((d) => d.ch_versions || [])))];
  const hs = (x) => `<div class="hs">${x}</div>`;
  const hwCh = [...new Set(P.runs.map((r) => (r.stack_hw || {}).ch).filter(Boolean))];
  const hwCl = [...new Set(P.runs.map((r) => (r.stack_hw || {}).clients).filter(Boolean))];
  // D-271: the build each campaign's domain answered (GET /), and the domain's own cluster settings that differ
  const NR = "not recorded";
  const brows = P.runs.flatMap((r) => (r.identity || []).map((d) => `<tr><td class="nw">${key(r)} ${esc(r.short)}${(r.identity || []).length > 1 ? ` r${esc(d.round)}` : ""}</td><td class="nw">${esc(d.os_version || "n/a")}</td><td class="nw">${esc(d.os_build_date || NR)}</td><td class="nw">${esc(d.os_build || NR)}</td><td class="nw">${esc(d.os_lucene_version || NR)}</td></tr>`)).join("");
  const csd = t.cluster_settings_diff || [];
  // D-280: "differs" only where at least two campaigns have a value; a value known for one campaign only is counted apart
  // D-286: and so are the settings at least two campaigns have with the same value
  const nd = csd.filter((x) => x.differs).length, n1only = csd.filter((x) => x.one_only).length;
  const css = t.cluster_settings_same || [], nsome = csd.filter((x) => x.same).length;
  const sameTxt = css.length ? `; ${css.length} the same on every campaign, not listed: ${css.slice(0, 12).map((x) => `${x.key} ${x.value}`).join(", ")}${css.length > 12 ? ` and ${css.length - 12} more` : ""}` : "";
  const cbadge = (x) => (x.differs ? ' <span class="badge">differs</span>' : x.one_only ? ' <span class="xs mut">one campaign only</span>' : "");
  const crow = csd.map((x) => `<tr${x.differs ? ' class="csd"' : ""}><td class="brk ck"><code>${esc(x.key)}</code>${cbadge(x)}</td>${(x.values || []).map((v) => `<td>${esc(v)}</td>`).join("")}</tr>`).join("");
  const bset = P.runs.map((r) => `${esc(r.short)}: ${esc((r.benchmark_settings || {}).text || "not recorded")}`).join("; ");
  const csCard = `<div class="card span2 csets"><h3>OpenSearch build and cluster settings</h3>${hs(`<table class="sm"><tr><th></th><th>Version</th><th>Build date</th><th>Build hash</th><th>Lucene</th></tr>${brows}</table>`)}`
    + (csd.length ? hs(`<table class="sm"><tr><th>Setting</th>${P.runs.map((r) => `<th>${key(r)} ${esc(r.short)}</th>`).join("")}</tr>${crow}</table>`) : "")
    + `<p class="xs mut">Settings the benchmark itself set, per campaign (from the schema files its runs recorded, D-280, D-286; a merged report built before D-286 names only those of the tree that built it, and its text says so): ${bset}. Every value is the domain\u2019s own as G-14 read it before every OpenSearch unit of the campaign\u2019s first round (a run before D-271 read four settings), with its source: default (the build\u2019s own default), persistent or transient (set on the domain); a reading equal to a value the benchmark set is named as set by the benchmark, and a campaign whose merged report holds no G-14 reading shows the value the benchmark set, named as such. Shown always: search.concurrent.max_slice_count, analytics.query.distributed.qtf.min_saved_bytes and analytics.query.distributed_engine; and every other tracked setting whose value, source or presence is not the same on every campaign (${nd ? `${nd} marked \u201cdiffers\u201d: at least two campaigns have a value and the values differ` : "none differs between campaigns that have a value"}${nsome ? `; ${nsome} the same on every campaign that has a value` : ""}${n1only ? `; ${n1only} known for one campaign only, nothing to compare them with` : ""}${sameTxt}). \u201cabsent in this build\u201d: the domain\u2019s answer has no such key; \u201cnot recorded\u201d: the run has no such record (a run before D-271 read four settings only); \u201cnot in this merged report (built before D-271)\u201d: the merged report was built by code that did not keep G-14\u2019s reading, so the reading its runs hold is not shown. Build date and Lucene version: as GET / answered them, recorded from D-271 on.</p></div>`;
  return '<div class="g2">'
    + `<div class="card"><h3>Load (TC-ING-01): ${fint(rows0.rows)} rows per system</h3>${hs(`<table class="sm"><tr><th></th><th>OS rows/s</th><th class="r">OS</th><th class="r">${esc(P.cs)}</th><th class="r">OS time</th><th class="r">${esc(P.cs)} time</th><th class="r">OS queryable logs / spans</th><th class="r">OS settled logs / spans</th></tr>${lb}</table>`)}<p class="xs mut">Load errors of the scored attempt (every one its clients recorded, D-283, D-288; an earlier attempt\u2019s are in the Attempt row of the campaign\u2019s card): ${P.runs.map((r) => `${esc(r.short)}: ${esc(loadErr(r, P) || "none")}`).join("; ")}.</p><p class="xs mut">Queryable: polled every second once the unit\u2019s whole load had ended, so a target already complete at the first poll has an upper bound. Settled: a watch that starts when the load unit ends and polls every 5 s; a target already settled then shows when the watch began, not a time to settle (D-226).</p></div>`
    + `<div class="card"><h3>Request path (TC-CAL-01/02, p50 ms)</h3>${hs(`<table class="sm"><tr><th></th><th class="r">ping OS</th><th class="r">ping ${esc(P.cs)}</th><th class="r">OS front</th><th class="r">OS engine</th><th class="r">${esc(P.cs)} front</th><th class="r">${esc(P.cs)} engine</th><th class="r">OS pull</th><th class="r">${esc(P.cs)} pull</th></tr>${cal}</table>`)}`
    + `<p class="xs mut">ping: the lightest request (TC-CAL-01). front / engine: a trivial query answered at the front end and by the query engine; their gap is the engine\u2019s fixed entry cost. pull: fetching 100 rows by id (TC-CAL-02).</p></div>`
    + `<div class="card vcard"><h3>Answer check (TC-VAL-01)</h3>${hs(`<table class="sm"><tr><th></th><th class="r">checked</th><th class="r">match</th><th class="r">approx</th><th class="r">error</th><th class="r">mismatch</th><th class="r">kept</th></tr>${vrows}</table>`)}${vmis.length ? `<p class="sm">Mismatched: ${vmis.join("; ")}.</p>` : ""}`
    + `<p class="xs mut">Each checked query is run on both systems with each of its literal sets and the answers compared; one outcome per query, and the four outcomes add up to the queries checked. match: every set answered exactly the same. approx: every set the same or within the query\u2019s tolerance, at least one only within it. error: at least one set returned an error on a system, and no set answered differently. mismatch: at least one set answered differently (with or without errors). kept: the queries the answer check kept (match or approx, within the result limits); the scored count on the result cards is this less the queries left out for failed executions and those not scored by design.</p></div>`
    + `<div class="card"><h3>Failed timed executions (left out of the score)</h3><p class="xs mut">Timed executions, on this card and in the tier\u2019s title: those a serial latency test times, TC-SER-01\u2019s after its warm-ups, TC-SER-02\u2019s first run on the loaded data and TC-SER-04\u2019s (${esc(P.csName)} without its query condition cache); a failed one leaves its query out of the score (D-184).</p>${fl ? hs(`<table class="sm"><tr><th></th><th>Query</th><th>Test</th><th class="r">Failed</th><th>HTTP</th><th>First error</th></tr>${fl}</table>`) : '<p class="sm mut">No failed timed executions.</p>'}${wuNote}</div>`
    + csCard
    + `<div class="card span2 setup"><h3>Setup and where each value comes from</h3>${hs(`<table class="sm"><tr><th></th><th>Item</th><th>Value</th><th class="dsk">Where it comes from</th></tr>${idt}</table>`)}`
    + `<p class="xs mut">An external domain belongs to its owner: its instance types, storage and the role of any non-data node are as the owner declared them, not verified by the benchmark; its node and data-node counts are confirmed where the run\u2019s own cluster-health reads give them; its version is what the domain answered; the AZ shown is our stack\u2019s, not the domain\u2019s.</p>`
    // D-243: the ClickStack spread is over the common set only (chs: common queries), so it names the set
    + `<p class="xs mut">${esc(P.csName)}: ClickHouse ${esc(chv.join(", ") || "n/a")}${hwCh.length ? `, ${esc(hwCh.join(" / "))} per stack` : ""} on each campaign\u2019s own stack.${hwCl.length ? ` Clients: ${esc(hwCl.join(" / "))}.` : ""} ${esc(P.csName)} medians differ by at most ${isNum(t.ch_spread_max) ? ((t.ch_spread_max - 1) * 100).toFixed(0) : DASH}% between the stacks over the ${t.common.n} common queries (geometric mean ${isNum(t.ch_spread_geomean) ? ((t.ch_spread_geomean - 1) * 100).toFixed(1) : DASH}%).</p></div>`
    + "</div>";
}

function methodBlock(t, P) {
  const nexec = Math.max(0, ...P.rows.flatMap((r) => r.f.map((f) => (f.os_n && r.f.length ? f.os_n : 0))));
  const rounds = [...new Set(P.runs.map((r) => r.rounds))];
  const diffs = [];
  const uniq = (f) => new Set(P.runs.map(f)).size > 1;
  if (uniq((r) => r.flavour.os_version)) diffs.push("OpenSearch version");
  if (uniq((r) => r.flavour.dedicated_managers)) diffs.push("dedicated cluster managers");
  if (uniq((r) => r.flavour.external)) diffs.push("our domain or external");
  if (uniq((r) => r.flavour.region)) diffs.push("region");
  if (uniq((r) => r.flavour.az_ids.join("/"))) diffs.push("the AZ of our stacks");
  const lim = [`${rounds.length === 1 ? (rounds[0] === 1 ? "One round per campaign" : `${rounds[0]} rounds per campaign`) : "Rounds per campaign: " + P.runs.map((r) => `${r.short} ${r.rounds}`).join(", ")}.`];
  if (diffs.length > 1) lim.push(`The campaigns differ in ${diffs.slice(0, -1).join(", ")} and ${diffs[diffs.length - 1]}, so a gap between two of them cannot be put down to one of these alone.`);
  else if (diffs.length === 1) lim.push(`The campaigns differ in ${diffs[0]}.`);
  // D-230: setup differences the campaign names do not show
  const eps = P.runs.map((r) => `${r.short}: ${(r.setup || {}).endpoint_kind || "endpoint not recorded"}`);
  if (new Set(P.runs.map((r) => (r.setup || {}).endpoint_kind)).size > 1) lim.push(`The domains are on different environments of the service: ${eps.join("; ")}.`);
  const em = P.runs.map((r) => `${r.short}: ${(r.setup || {}).engine_mode || "engine mode not recorded"}`);
  if (new Set(P.runs.map((r) => (r.setup || {}).engine_mode || null)).size > 1) lim.push(`Engine mode: ${em.join("; ")}.`);
  const ik = [...new Set((t.index_settings_diff || []).map((x) => x.key))];
  if (ik.length) lim.push(`The live index settings differ in ${ik.join(", ")} (see the setup table).`);
  // D-280: the cluster settings that differ between campaigns that have a value, each value with the campaigns that have it
  for (const x of (t.cluster_settings_diff || []).filter((y) => y.differs)) {
    const by = new Map();
    (x.values || []).forEach((v0, i) => {
      if (v0 === "not recorded") return;
      const bs = P.runs[i].benchmark_settings || {};
      const v = v0 + (bs.recorded && bs.set && !Object.keys(bs.set).length ? ", not set by the benchmark" : "");
      if (!by.has(v)) by.set(v, []);
      by.get(v).push(P.runs[i].short);
    });
    lim.push(`The cluster setting ${x.key} differs: ${[...by].map(([v, rs]) => `${rs.join(", ")} ${v}`).join("; ")} (see the cluster settings table).`);
  }
  return `<details class="meth"><summary>How the numbers are made, and what they cannot tell</summary><div class="note sm">`
    + `<p><b>Hot median:</b> the median of ${P.maxIter ? `up to ${P.maxIter} timed executions${P.maxS ? ` within the ${P.maxS} s budget per query and system` : ""}${P.minIter < 1e9 ? ` (at least ${P.minIter})` : ""}` : nexec ? `up to ${nexec} timed executions` : "the timed executions"} of each query after warm-up (TC-SER-01), different literals per execution; a median from fewer executions shows its n beside it. `
    + `<b>${esc(P.cs)} ms:</b> the geometric mean of the stacks\u2019 ${esc(P.csName)} medians (each campaign runs its own); a query OpenSearch never answered keeps its ${esc(P.csName)} medians and stays out of every score. `
    + `<b>OS/${esc(P.cs)}:</b> the geometric mean, over the queries every campaign scored (${t.common.n}), of OpenSearch\u2019s hot median divided by ${esc(P.csName)}\u2019s on the same stack. `
    + `<b>95% CI:</b> from the spread of bootstrap ratios within the round; it does not cover stack-to-stack variation. Campaign vs campaign has an interval of the same kind (D-199), and the title states a difference only when it excludes 1. <b>Campaign vs campaign:</b> the geometric mean of one campaign\u2019s OpenSearch medians over the other\u2019s; normalised = the same after dividing each by its own ${esc(P.csName)}.</p>`
    + `<p><b>Limits:</b> ${esc(lim.join(" "))}</p><p class="mut">${esc(t.method || "")}</p></div></details>`;
}

function subline(t, P) {
  const r0 = ((P.runs[0].ingest || [])[0] || {}).os || {};
  const man = [...new Set(P.runs.flatMap((r) => r.manifest || []).filter(Boolean))];
  const trees = [...new Set(P.runs.flatMap((r) => r.code_trees || []))];
  const rounds = [...new Set(P.runs.map((r) => r.rounds))];
  const chv = [...new Set(P.runs.flatMap((r) => (r.identity || []).flatMap((d) => d.ch_versions || [])))];
  const reg = {};
  for (const r of P.runs) (reg[r.flavour.region] = reg[r.flavour.region] || []).push(r.short);
  const parts = [`${t.common.n} queries every campaign scored`
    + (isNum(r0.rows) ? ` on ${(r0.rows / 1e9 >= 1 ? (r0.rows / 1e9).toFixed(1) + " billion" : (r0.rows / 1e6).toFixed(0) + " million")} log and span rows` : "")
    + (man.length === 1 ? ` (dataset ${man[0].slice(0, 8)})` : man.length > 1 ? ` (datasets ${man.map((m) => m.slice(0, 8)).join(", ")})` : ""),
  rounds.length === 1 ? (rounds[0] === 1 ? "one round per campaign" : `${rounds[0]} rounds per campaign`) : "rounds per campaign differ",
  trees.length === 1 ? `one code tree (${trees[0]})` : `code trees ${trees.join(", ") || "n/a"}`];
  const ctl = P.runs.length > 1 ? `Each campaign ran on its own stack with ${P.csName}${chv.length ? ` (ClickHouse ${chv.join(", ")})` : ""} beside it as the control.`
    : `${P.csName}${chv.length ? ` (ClickHouse ${chv.join(", ")})` : ""} ran beside it on the same stack as the control.`;
  const where = Object.entries(reg).map(([g, ns]) => `${ns.join(", ")} in ${g}`).join("; ");
  return `${parts.join(", ")}. ${ctl} Regions: ${where}.`;
}

// ------------------------------------------------------------------ one tier
function tierView(t, ti) {
  const P = prep(t);
  const one = P.runs.length === 1;
  const LR = ladderRange(P);
  const legend = P.runs.map((r) => `<span class="nw">${key(r)} ${esc(r.label)}</span>`).join(" ") + ` <span class="nw">${chKey()} ${esc(P.csName)}</span>`;
  const last = P.pairs.length ? P.pairs[P.pairs.length - 1] : null;
  const charts = (P.pairs.length ? chartCard("Where the campaigns differ, by level and use case",
    `Ratio of OpenSearch hot medians, geometric mean over the queries in each row. Left of the black line: the first-named campaign is faster. Filled = direct; hollow = after dividing each side by its own ${esc(P.csName)} (removes the stack and region difference). Log scale.`,
    both(forestSvg(P, t), forestMobileSvg(P, t)), "span2") : "")
    + chartCard("Latency tails", `Geometric mean over the ${t.common.n} common queries of OpenSearch p50, p90 and the largest timed execution (max); n = timed executions per query, too few for a p99 (D-201). Filled = p50.`,
      both(tailsSvg(P, t, 420, 250), bigger(tailsSvg(P, t, 330, 210))))
    + (one ? "" : chartCard(`Per query, every campaign against ${P.runs[0].short}`,
      `Below the black line, the campaign is faster than ${esc(P.runs[0].label)}; dashed lines mark 2${TIMES} and 4${TIMES}. ${P.runs.slice(1).map((r, i) => `${key(r)} ${esc(r.short)} ${i === 0 ? "filled" : "hollow"}`).join(", ")}. Log axes.`,
      both(scatterSvg(P, 420, 420), bigger(scatterSvg(P, 330, 330)))))
    + (last ? chartCard(`${last.slash}, every query ranked`, `Right of the line: ${esc(P.runs[last.x].label)} is slower than ${esc(P.runs[last.y].label)}. Geometric mean ${f2(last.os, 3)}${TIMES}.`,
      both(rankedSvg(P, last.k, 420, 470), bigger(rankedSvg(P, last.k, 330, 600), 1.1))) : "")
    + (P.levels.length ? chartCard("By query level", `Geometric mean of OpenSearch hot p50 per level, ms, log axis, ${P.runs.map((r) => esc(r.short)).join(" \u2192 ")}.`,
      both(slopeSvg(P), bigger(slopeSvg(P, 330, 320), 1.15))) : "");
  const m = matrixParts(t, P);
  const heads = P.pairs.map((p) => `<th class="r">${esc(p.slash)}</th>`).join("") + P.runs.map((r) => `<th class="r">${esc(r.short)} ms</th>`).join("");
  const compact = `<div class="vcmp"><p class="sub sm">Ladder: each campaign\u2019s hot p50 divided by its own ${esc(P.csName)} p50 (black line = ${esc(P.csName)}, log ${+LR[0].toFixed(2)}\u2013${LR[1]}${TIMES}); the short tick of the same colour is its tail (p99 at n\u2265100, p90 at n\u226510, else the largest execution); hollow = left out of that campaign\u2019s score. Ratio columns: blue bar left = faster, orange bar right = slower, bold over 10%. Tail: tail/p50 per campaign (hover for the values and n).</p>`
    + `<div class="mob lax"><div class="xs mut">Ladder scale: OpenSearch time / ${esc(P.csName)} time</div>${ladderAxis(LR)}</div>`
    + `<table class="ctab"><thead><tr><th>Query</th><th>What it asks</th><th>Ladder (OS/${esc(P.cs)}, log)</th>${heads}<th class="r" title="the geometric mean of the stacks\u2019 ${esc(P.csName)} medians">${esc(P.cs)} ms, geo mean of the stacks</th><th>Tail</th></tr></thead><tbody>${ladderRows(P, LR)}</tbody></table></div>`;
  const allnum = `<div class="vall">${m.legend}<div class="hs mwrap"><table class="sm mtx"><thead>${m.hdr1}<tr>${m.h2}</tr></thead><tbody>${m.sm}${m.trs}</tbody></table></div></div>`;
  const warn = (t.warnings || []).map((w) => `<div class="warn">${esc(w)}</div>`).join("");
  return `<section class="cmpd-tier" data-tier="${ti}"><div class="tag">Tier ${esc(t.tier)} \u00b7 ${P.runs.length} campaign${one ? "" : "s"} \u00b7 reference ${esc(P.runs[0].label)} (${esc(P.runs[0].name)})</div>`
    + `<h1>${esc(t.takeaway || "")}</h1>${t.spread_note ? `<p class="sub b spn">${esc(t.spread_note)}</p>` : ""}<p class="sub">${esc(subline(t, P))}</p>${warn}`
    + `<h2><span class="step">1</span>Result</h2><div class="g3">${cards(t, P)}${pairTable(t, P)}</div>`
    + `<h2><span class="step">2</span>Patterns</h2><div class="hov sm b" data-idle="Hover any point or row to light the same query everywhere; click for every number.">Hover any point or row to light the same query everywhere; click for every number.</div>`
    + `<div class="g3">${charts}</div>`
    + `<h2><span class="step">3</span>Every query<span class="seg" role="group" aria-label="Table view"><button type="button" data-view="compact" aria-pressed="true">Compact</button><button type="button" data-view="all" aria-pressed="false">All numbers</button></span></h2>`
    + `<p class="sub sm">${legend}. The same ${P.rows.length} queries in both views, grouped by level; rows and chart points are linked. Tap or click a query for every number.</p>`
    + `<div class="tbl" data-v="compact">${compact}${allnum}</div>`
    + `<h2><span class="step">4</span>Context</h2>${contextBlock(t, P)}${methodBlock(t, P)}</section>`;
}

export function renderCompare(model) {
  return `<div class="cmpd-in">${(model.tiers || []).map(tierView).join("")}</div><aside class="cmpd-panel" aria-label="Query details" tabindex="-1"></aside>`;
}

// ------------------------------------------------------------------ the detail panel
function stripSvg(P, r, w = 380) {
  const all = r.f.flatMap((f) => [f.os, f.ch, tailOf(f, "os").v, tailOf(f, "ch").v, ...((f.os_exec || []).flat()), ...((f.ch_exec || []).flat())]);
  const [lo, hi] = msRange(all);
  const x0 = 70, x1 = w - 8, rh = 18;
  const lines = [];
  P.runs.forEach((run, i) => {
    const f = r.f[i];
    lines.push({ run, sys: "os", lab: `${run.short} OS`, p: [f.os, tailOf(f, "os").v], ex: f.os_exec });
    lines.push({ run, sys: "ch", lab: `${run.short} ${P.cs}`, p: [f.ch, tailOf(f, "ch").v], ex: f.ch_exec });
  });
  const H = 18 + rh * lines.length;
  const tk = [];
  for (const e of pow10Ticks(lo, hi)) for (const m of [1, 2, 5]) if (e * m >= lo && e * m <= hi) tk.push(e * m);
  const s = [`<svg viewBox="0 0 ${w} ${H}" width="100%" role="img" aria-label="Timed executions">`, axisTicks(lo, hi, x0, x1, tk, 12, H - 2, (v) => `${+v.toFixed(3)}`)];
  lines.forEach((l, j) => {
    const y = 20 + j * rh;
    const col = l.sys === "os" ? `var(--f${l.run.colour})` : "var(--ch)";
    s.push(`<text x="0" y="${n1(y)}" font-size="9.5" fill="var(--fg)" dominant-baseline="middle">${esc(l.lab)}</text>`);
    for (const ms of (l.ex || []).flat()) if (pos(ms)) s.push(`<circle cx="${n1(logx(ms, lo, hi, x0, x1))}" cy="${n1(y)}" r="2" fill="${col}" opacity=".55"/>`);
    l.p.forEach((v, k) => {
      if (!pos(v)) return;
      const x = logx(v, lo, hi, x0, x1);
      s.push(`<line x1="${n1(x)}" x2="${n1(x)}" y1="${n1(y - (k === 0 ? 7 : 5))}" y2="${n1(y + (k === 0 ? 7 : 5))}" stroke="${col}" stroke-width="${k === 0 ? 2.2 : 1.2}"/>`);
    });
  });
  s.push("</svg>");
  return s.join("");
}

export function queryPanel(model, ti, qid) {
  const t = (model.tiers || [])[ti];
  if (!t) return "";
  const P = prep(t);
  const r = P.rows.find((x) => x.id === qid);
  if (!r) return "";
  let h = '<button type="button" class="x" data-close="1" aria-label="Close">\u00d7</button>'
    + `<div class="tag">${esc(P.labels[r.level] || r.level || "")}</div><h2>${esc(r.id)} \u00b7 ${esc(r.title)}</h2>`
    + `<div class="hs"><table class="ptab"><tr class="hdr"><th></th><th class="r">OS p50</th><th class="r">OS tail</th><th class="r">n</th><th class="r">err</th><th class="r">${esc(P.cs)} p50</th><th class="r">${esc(P.cs)} tail</th><th class="r">${esc(P.cs)} n</th><th class="r">OS/${esc(P.cs)}</th><th class="r">1st run OS</th><th class="r">1st ${esc(P.cs)}</th></tr>`;
  const outs = [];
  P.runs.forEach((run, i) => {
    const x = r.f[i];
    const to = tailOf(x, "os"), tc = tailOf(x, "ch");
    h += `<tr><td class="nw b fl">${key(run)} ${esc(run.short)}</td><td class="r b" data-label="OS p50">${fmtMs(x.os)}</td><td class="r nw tl" data-label="OS tail">${esc(pos(to.v) ? `${to.k} ${fmtMs(to.v)}` : DASH)}</td>`
      + `<td class="r" data-label="n">${isNum(x.os_n) ? x.os_n : DASH}</td><td class="r" data-label="errors">${isNum(x.os_errors) ? x.os_errors : DASH}</td>`
      + `<td class="r" data-label="${esc(P.cs)} p50">${fmtMs(x.ch)}</td><td class="r nw tl" data-label="${esc(P.cs)} tail">${esc(pos(tc.v) ? `${tc.k} ${fmtMs(tc.v)}` : DASH)}</td><td class="r" data-label="${esc(P.cs)} n">${isNum(x.ch_n) ? x.ch_n : DASH}</td><td class="r" data-label="OS/${esc(P.cs)}">${fx(x.ratio)}</td>`
      + `<td class="r" data-label="1st run OS">${fmtMs(x.os_first)}</td><td class="r" data-label="1st run ${esc(P.cs)}">${fmtMs(x.ch_first)}</td></tr>`;
    if (x.left_out || x.why) outs.push(`<li><b>${key(run)} ${esc(run.short)}:</b> ${esc(x.left_out || x.why)}</li>`);
  });
  const missing = P.runs.filter((_, i) => !r.f[i].os_exec && !r.f[i].ch_exec);
  if (r.unscored) outs.push(`<li><b>every campaign:</b> not scored by design: ${esc(r.unscored)} (D-180)</li>`);
  if (r.untimed) outs.push("<li><b>every campaign:</b> not timed: only the answer check (TC-VAL-01) ran it; no timed test (TC-SER-01, TC-SER-02, TC-SER-04) did</li>");
  h += `</table></div>${outs.length ? `<p class="sm b">Left out of the score</p><ul class="sm bad outs">${outs.join("")}</ul>` : ""}<p class="sm mut">All times in ms. OS p50 and tail: TC-SER-01, the timed executions after warm-up; the tail is the p99 from 100 executions, the p90 from 10, else the largest of the n (D-201). 1st run: TC-SER-02, the first execution on the loaded data. ${esc(P.cs)} = ${esc(P.csName)} on the same stack (the control).</p>`
    + `<h3>Every timed execution</h3><p class="xs mut">One point per timed execution (TC-SER-01), long tick p50, short tick the tail, log axis in ms.${missing.length ? ` ${esc(missing.map((x) => x.short).join(", "))}: the report holds the percentiles only (built before D-197, which added the executions to campaign-report.json).` : ""}</p>${stripSvg(P, r)}`;
  if (P.pairs.length) h += `<h3>Between campaigns (OS hot p50)</h3><p class="xs mut">Per query, without an interval; the intervals of the common set are in Result.</p><p>${P.pairs.map((p) => `${esc(p.slash)}: <b>${pos(r.view[p.k]) ? r.view[p.k].toFixed(3) + TIMES : DASH}</b>`).join(" \u00b7 ")}</p>`;
  return h;
}

// ------------------------------------------------------------------ behaviour
export function attachCompare(root, model) {
  const panel = root.querySelector(".cmpd-panel");
  let last = null;
  const tierOf = (el) => {
    const s = el && el.closest ? el.closest(".cmpd-tier") : null;
    return s ? Number(s.getAttribute("data-tier")) : -1;
  };
  const show = (ti, q, from) => {
    if (!panel) return;
    const h = queryPanel(model, ti, q);
    if (!h) return;
    panel.innerHTML = h;
    panel.classList.add("on");
    last = from || null;
    const x = panel.querySelector(".x");
    if (x) x.focus();
  };
  const hide = () => {
    if (!panel || !panel.classList.contains("on")) return;
    panel.classList.remove("on");
    if (last && last.focus) last.focus();
  };
  const hovText = (sec, q) => {
    const lab = sec.querySelector(".hov");
    if (!lab) return;
    if (!q) { lab.textContent = lab.getAttribute("data-idle") || ""; return; }
    const t = model.tiers[Number(sec.getAttribute("data-tier"))];
    const qq = (t.queries || []).find((x) => x.id === q);
    if (!qq) return;
    lab.textContent = `${qq.id} \u00b7 ${qq.title || ""} \u2014 OS hot p50: ${t.runs.map((r, i) => `${r.short} ${fmtMs(qq.per_run[i].os_ms)} ms`).join(", ")}; ${t.ch_short || "CH"} ${t.runs.map((_, i) => fmtMs(qq.per_run[i].ch_ms)).join(" / ")} ms. Click for every number.`;
  };
  let hovSec = null, hovQ = null;
  const over = (e) => {
    const tgt = e.target.closest ? e.target.closest("[data-q]") : null;
    const sec = e.target.closest ? e.target.closest(".cmpd-tier") : null;
    const q = tgt ? tgt.getAttribute("data-q") : null;
    if (sec === hovSec && q === hovQ) return;
    for (const s of hovSec && hovSec !== sec ? [hovSec] : []) {
      s.querySelectorAll(".pt.dim").forEach((p) => p.classList.remove("dim"));
      s.querySelectorAll("tr.hl").forEach((p) => p.classList.remove("hl"));
      hovText(s, null);
    }
    hovSec = sec; hovQ = q;
    if (!sec) return;
    sec.querySelectorAll(".pt").forEach((p) => p.classList.toggle("dim", !!q && p.getAttribute("data-q") !== q));
    sec.querySelectorAll("tr.hl").forEach((p) => p.classList.remove("hl"));
    if (q) sec.querySelectorAll("tr[data-q]").forEach((p) => { if (p.getAttribute("data-q") === q) p.classList.add("hl"); });
    hovText(sec, q);
  };
  const sortBy = (th) => {
    const tb = th.closest("table").querySelector("tbody");
    const c = Number(th.getAttribute("data-c"));
    const rs = [...tb.querySelectorAll("tr.q")];
    const asc = th.getAttribute("data-s") !== "1";
    th.closest("tr").querySelectorAll("th[data-c]").forEach((x) => x.removeAttribute("data-s"));
    th.setAttribute("data-s", asc ? "1" : "0");
    const v = (r) => { const x = parseFloat(r.querySelectorAll("td[data-v]")[c].getAttribute("data-v")); return Number.isFinite(x) ? x : (asc ? 1e18 : -1e18); };
    rs.sort((a, b) => (asc ? v(a) - v(b) : v(b) - v(a)));
    for (const r of rs) tb.appendChild(r);
  };
  const click = (e) => {
    if (!e.target.closest) return;
    if (e.target.closest("[data-close]")) { hide(); return; }
    const vb = e.target.closest("[data-view]");
    if (vb) {
      const sec = vb.closest(".cmpd-tier");
      const tbl = sec && sec.querySelector(".tbl");
      if (tbl) tbl.setAttribute("data-v", vb.getAttribute("data-view"));
      sec.querySelectorAll("[data-view]").forEach((x) => x.setAttribute("aria-pressed", String(x === vb)));
      return;
    }
    const th = e.target.closest("th[data-c]");
    if (th) { sortBy(th); return; }
    if (e.target.closest(".cmpd-panel")) return;
    const q = e.target.closest("[data-q]");
    if (q) show(tierOf(q), q.getAttribute("data-q"), q.matches("tr") ? q : null);
  };
  const keyd = (e) => {
    if (e.key === "Escape") { hide(); return; }
    if (e.key !== "Enter" && e.key !== " ") return;
    const t = e.target;
    if (t && t.matches && t.matches("tr.q[data-q]")) { e.preventDefault(); show(tierOf(t), t.getAttribute("data-q"), t); }
    else if (t && t.matches && t.matches("th[data-c]")) { e.preventDefault(); sortBy(t); }
  };
  root.addEventListener("mouseover", over);
  root.addEventListener("click", click);
  root.addEventListener("keydown", keyd);
  return () => {
    root.removeEventListener("mouseover", over);
    root.removeEventListener("click", click);
    root.removeEventListener("keydown", keyd);
  };
}
