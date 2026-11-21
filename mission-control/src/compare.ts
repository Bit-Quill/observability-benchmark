// SPDX-License-Identifier: Apache-2.0
// D-189: the comparison of campaigns (OpenSearch versions and flavours) from their published campaign-report.json,
// computed exactly as harness/obench/report/compare.py computes compare.json (the parity test, compare.test.ts,
// checks both against src/fixtures/compare/expected.json), and rendered as the HTML the Compare view shows and its
// Download button saves. Plain functions, no React, no imports: tested with `npm test` (node's test runner).
export type Doc = Record<string, any>;

const Z95 = 1.959963984540054;
const NAME: Record<string, string> = { os: "OS-OPT", ch: "CH" };

// ------------------------------------------------------------------ helpers (as compare.py)

const isNum = (x: any): x is number => typeof x === "number" && Number.isFinite(x);
// Python's str() of a value, for texts that must equal compare.py's
const pyStr = (x: any): string => (x === null || x === undefined ? "None" : x === true ? "True" : x === false ? "False" : String(x));
const sortStr = (xs: string[]) => [...xs].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));

export function qkeyCmp(a: string, b: string): number {
  const ma = /^([A-Z]+)(\d+)$/.exec(a), mb = /^([A-Z]+)(\d+)$/.exec(b);
  const ka: [string, number] = ma ? [ma[1], Number(ma[2])] : [a, 0];
  const kb: [string, number] = mb ? [mb[1], Number(mb[2])] : [b, 0];
  if (ka[0] !== kb[0]) return ka[0] < kb[0] ? -1 : 1;
  return ka[1] - kb[1];
}

export function geo(vals: any[]): number | null {
  const v = vals.filter((x) => isNum(x) && x > 0) as number[];
  if (!v.length) return null;
  let s = 0;
  for (const x of v) s += Math.log(x);
  return Math.exp(s / v.length);
}

export function ratio(a: any, b: any): number | null {
  return a && b ? a / b : null;
}

export function spread(vals: any[]): number | null {
  const v = vals.filter((x) => isNum(x) && x > 0) as number[];
  return v.length > 1 ? Math.max(...v) / Math.min(...v) : null;
}

const nonEmpty = (o: any) => !!o && typeof o === "object" && Object.keys(o).length > 0;

export function campaignName(doc: Doc, fallback = ""): string {
  for (const r of doc.runs || []) {
    const n = (r.record || {}).name;
    if (n) return String(n);
  }
  return fallback || "campaign";
}

export function tierOf(doc: Doc): string {
  const ds = sortStr(Object.keys((doc.systems || {}).datasets || {}));
  return ds.length ? ds.join("+") : "unknown";
}

function mastersYes(text: any): boolean | null {
  if (text === null || text === undefined) return null;
  const t = String(text).trim().toLowerCase();
  return !(t.startsWith("none") || t.startsWith("no ") || t === "" || t === "no" || t === "0");
}

export function flavour(doc: Doc): Doc {
  const sysd = doc.systems || {};
  const ids = sysd.os_identity || {}, hw = sysd.hardware || {}, vers = sysd.versions || {};
  const osv: any[] = [], ext: boolean[] = [], mgr: boolean[] = [], reg: any[] = [], az: any[] = [], src: string[] = [];
  for (const r of doc.runs || []) {
    const rid = r.run_id;
    const i = ids[rid] || {}, h = hw[rid] || {}, v = vers[rid] || {};
    osv.push(i.os_version || v.os_version_number);
    let e = i.external;
    if (e === null || e === undefined) e = String(h.topology || "").endsWith("-extos") || !!(h.os || {}).external;
    ext.push(!!e);
    let m = nonEmpty(i) ? mastersYes(i.masters) : null;
    if (m === null) m = !!(((h.os || {}).masters || {}).count);
    mgr.push(m);
    reg.push(i.region || h.region);
    az.push(i.az_id || h.az_id);
    src.push(nonEmpty(i) ? "identity block" : "hardware record");
  }
  const one = (xs: any[]) => sortStr([...new Set(xs.filter((x) => x !== null && x !== undefined).map((x) => pyStr(x)))]);
  const f: Doc = {
    os_version: one(osv).join(", ") || "n/a", external: ext.some(Boolean), dedicated_managers: mgr.length ? mgr.every(Boolean) : null,
    mixed: new Set(ext).size > 1 || new Set(mgr).size > 1, region: one(reg).join(", ") || "n/a", az_ids: one(az),
    source: one(src).join(", ") || "n/a",
  };
  f.label = flavourLabel(f);
  return f;
}

export function flavourLabel(f: Doc): string {
  return `OS ${f.os_version}, ${f.external ? "external domain" : "our domain"}, ${f.dedicated_managers ? "dedicated cluster managers" : "no dedicated cluster managers"}; ${f.region} ${f.az_ids.join("/") || "n/a"}`;
}

// ------------------------------------------------------------------ reasons (as compare.py)

type G20 = { k: number; n: number };

function plain(reason: string): string | G20 {
  const r = (reason || "").replace(/^answer gate: /, "");
  let m = /G-20: empty answers in (\d+) of (\d+)/.exec(r);
  if (m) return { k: Number(m[1]), n: Number(m[2]) };
  if (r.includes("mismatch")) return "The two systems return different answers (TC-VAL-01).";
  if (r.includes("G-13")) return "The OS-OPT answer hits a PPL result-size or join limit (G-13).";
  m = /execution failed: (os|ch) error/.exec(r);
  if (m) return `${NAME[m[1]]} returns an error for this query as written (TC-VAL-01).`;
  if (r.startsWith("failed executions in a serial latency unit")) return "Failed executions in a serial latency unit (D-184).";
  return r;
}

export function reason(perRun: any[] | null | undefined): string {
  const pr = perRun || [];
  const hit: [number, string | G20][] = [];
  pr.forEach((x, i) => { if (x) hit.push([i + 1, plain(x)]); });
  if (!hit.length) return "Not kept by every round's answer gate.";
  const g20 = hit.map(([, p]) => p).filter((p): p is G20 => typeof p !== "string");
  const parts: string[] = [];
  if (g20.length) {
    const ks = [...new Set(g20.map((g) => g.k))].sort((a, b) => a - b);
    parts.push(`Too many empty answers: ${ks.length === 1 ? String(ks[0]) : `${ks[0]}-${ks[ks.length - 1]}`} of ${g20[0].n} literal sets returned no rows (G-20, limit 25%).`);
  }
  const seen: string[] = [];
  for (const [, p] of hit) if (typeof p === "string" && !seen.includes(p)) seen.push(p);
  let txt = [...parts, ...seen].join(" ");
  if (hit.length < pr.length) {
    const rs = hit.map(([r]) => r);
    txt += ` (${rs.length === 1 ? "round" : "rounds"} ${rs.join(", ")})`;
  }
  return txt;
}

export function serialFailureText(s: Doc): string {
  const kinds = sortStr(Object.keys(s.kinds || {})).map((k) => `${pyStr(s.kinds[k])} ${k}`).join(", ");
  return `${NAME[s.system] ?? pyStr(s.system)} ${pyStr(s.test)} round ${pyStr(s.round)}: ${pyStr(s.failed)} of ${pyStr(s.total)} executions failed`
    + (kinds ? ` (${kinds})` : "") + ((s.reasons || []).length ? "; " + s.reasons.join("; ") : "")
    + (s.probe ? `; over-limit probe ${s.probe}` : "");
}

// ------------------------------------------------------------------ one campaign

const queriesOf = (doc: Doc): Doc => (doc.merged || {}).queries || {};
export const ownSet = (doc: Doc): string[] => [...(((doc.merged || {}).common || {}).ids || [])];
export const roundsOf = (doc: Doc): number => (((doc.merged || {}).overall || {}).per_stack || []).length || 1;

export function score(doc: Doc, idsIn: string[]): Doc {
  const q = queriesOf(doc);
  const ids = idsIn.filter((x) => (q[x] || {}).geomean);
  const out: Doc = {
    n: ids.length, geomean: geo(ids.map((x) => q[x].geomean)), os_ms: geo(ids.map((x) => q[x].os_ms)),
    ch_ms: geo(ids.map((x) => q[x].ch_ms)), lo: null, hi: null,
  };
  const R = roundsOf(doc);
  const sds = ids.map((x) => q[x].per_stack_log_sd);
  if (ids.length && out.geomean && sds.every((s) => Array.isArray(s) && s.length === R && s.every(isNum))) {
    let ss = 0;
    for (const s of sds) for (const v of s) ss += v * v;
    const se = Math.sqrt(ss) / (R * ids.length);
    out.lo = out.geomean * Math.exp(-Z95 * se);
    out.hi = out.geomean * Math.exp(Z95 * se);
  }
  return out;
}

function firstRun(doc: Doc, ids: string[]): Doc {
  const pt = (((doc.tests || {}).per_test || {})["TC-SER-02"]) || {};
  const r = ids.map((x) => ratio(((pt[x] || {}).os || {}).geomean_ms, ((pt[x] || {}).ch || {}).geomean_ms)).filter((x) => x);
  return { geomean: geo(r), n: r.length };
}

const CAL02 = ["engine_minus_frontend_p50_ms", "pull_unique_minus_engine_p50_ms", "pull_same_minus_engine_p50_ms"];

function floors(doc: Doc): Doc {
  const pt = ((doc.tests || {}).per_test || {});
  const c1 = pt["TC-CAL-01"] || {}, c2 = pt["TC-CAL-02"] || {};
  const out: Doc = { cal01: { os: (c1.os || {}).geomean_p50 ?? null, ch: (c1.ch || {}).geomean_p50 ?? null }, cal02: {} };
  for (const s of ["os", "ch"]) {
    let d = (c2[s] || {}).differences;
    if (d === null || d === undefined) {
      const rs = (c2[s] || {}).rounds || {};
      const k = sortStr(Object.keys(rs));
      d = k.length ? (rs[k[0]] || {}).differences : null;
    }
    out.cal02[s] = nonEmpty(d) ? Object.fromEntries(CAL02.map((k) => [k, d[k] ?? null])) : null;
  }
  return out;
}

const IDENT_KEYS = ["system", "external", "endpoint", "region", "domain_name", "arn", "arn_source", "os_version",
  "os_engine_version", "data_nodes", "masters", "topology_source", "az_id", "az_choice", "ch_versions"];

function identities(doc: Doc): Doc[] {
  const sysd = doc.systems || {};
  const ids = sysd.os_identity || {}, vers = sysd.versions || {}, hw = sysd.hardware || {};
  const out: Doc[] = [];
  for (const r of doc.runs || []) {
    const rid = r.run_id;
    const i = ids[rid];
    let e: Doc;
    if (nonEmpty(i)) {
      e = Object.fromEntries(IDENT_KEYS.map((k) => [k, i[k] ?? null]));
    } else {
      const v = vers[rid] || {}, h = hw[rid] || {};
      const ms = (h.os || {}).masters || {};
      e = Object.fromEntries(IDENT_KEYS.map((k) => [k, null]));
      Object.assign(e, {
        os_version: v.os_version_number ?? null, os_engine_version: v.os_engine_version ?? null, region: h.region ?? null,
        az_id: h.az_id ?? null, ch_versions: v.ch_versions ?? null,
        data_nodes: nonEmpty(h.os) ? `${pyStr(h.os.count)} x ${pyStr(h.os.instance_type)}` : null,
        masters: ms.count ? `${pyStr(ms.count)} x ${pyStr(ms.instance_type)}` : null,
        endpoint: "not recorded (report built before D-188)",
      });
    }
    e.run = rid ?? null;
    e.round = (r.rounds || [null])[0] ?? null;
    out.push(e);
  }
  return out;
}

function campaignEntry(doc: Doc, name: string, common: string[]): Doc {
  const mg = doc.merged || {};
  const o = mg.overall || {};
  const own = ownSet(doc);
  const ing = mg.ingest || {};
  const recs = (doc.runs || []).map((r: Doc) => r.record || {});
  const plans = (doc.runs || []).map((r: Doc) => r.plan || {});
  const scOwn = score(doc, own);
  const q = queriesOf(doc);
  const ds = (doc.systems || {}).datasets || {};
  const missing: string[] = [];
  const checks: [string, boolean][] = [
    ["per-query bootstrap spread (per_stack_log_sd)", Object.values(q).every((v: any) => Array.isArray((v || {}).per_stack_log_sd))],
    ["catalog categories", nonEmpty((doc.catalog || {}).categories)],
    ["plan", plans.some(nonEmpty)],
    ["identity block (D-188)", nonEmpty((doc.systems || {}).os_identity)],
  ];
  for (const [k, ok] of checks) if (!ok) missing.push(k);
  return {
    name, tier: tierOf(doc), flavour: flavour(doc), rounds: roundsOf(doc),
    code_trees: sortStr([...new Set(recs.filter((r: Doc) => r.code_hash).map((r: Doc) => String(r.code_hash).slice(0, 12)))] as string[]),
    plans: sortStr([...new Set(plans.filter((p: Doc) => p.name).map((p: Doc) => `${pyStr(p.name)} ${String(p.hash || "").slice(0, 12)}`))] as string[]),
    tests_ran: [...((doc.tests || {}).tests_ran || [])],
    manifest: sortStr(Object.keys(ds)).map((t) => (ds[t] || {}).manifest_sha256 ?? null),
    common: score(doc, common),
    own: { ...scOwn, published: o.geomean ?? null, per_round: o.per_stack || [], per_round_ci: o.per_stack_ci || [] },
    first_run: { common: firstRun(doc, common), own: firstRun(doc, own) },
    load: { os: (ing.os || {}).mean ?? null, ch: (ing.ch || {}).mean ?? null },
    floors: floors(doc),
    excluded: (doc.exclusions || []).map((e: Doc) => ({ qid: e.qid, reason: reason(e.per_run) })),
    serial_failures: (doc.serial_failures || []).map((s: Doc) => ({ qid: s.query ?? null, text: serialFailureText(s) })),
    identity: identities(doc),
    missing,
  };
}

// ------------------------------------------------------------------ the comparison

function catDoc(docs: Doc[]): [Doc, string | null] {
  for (const d of docs) {
    const c = d.catalog || {};
    if (nonEmpty(c.categories)) return [c, "the reports"];
  }
  return [{ categories: {}, titles: {}, labels: {}, order: [] }, null];
}

function tierCompare(docs: Doc[], names: string[]): Doc {
  let common: string[] | null = null;
  for (const d of docs) {
    const s = new Set<string>(ownSet(d));
    common = common === null ? [...s] : (common as string[]).filter((x: string) => s.has(x));
  }
  const cm = [...new Set<string>(common || [])].sort(qkeyCmp);
  const runs = docs.map((d, i) => campaignEntry(d, names[i], cm));
  const [cat, catSrc] = catDoc(docs);
  const warnings: string[] = [];
  const man = new Set<string>(runs.flatMap((r) => r.manifest.filter((m: any) => m)));
  if (man.size > 1) warnings.push(`The dataset manifests differ in this tier (${sortStr([...man].map((x) => x.slice(0, 12))).join(", ")}): the campaigns did not load the same data.`);
  const trees = new Set<string>(runs.flatMap((r) => r.code_trees));
  if (trees.size > 1) warnings.push(`The campaigns ran different code trees (${runs.map((r) => `${r.name}: ${r.code_trees.join("/") || "n/a"}`).join(", ")}): differences in the harness, plans or query texts between them can move the numbers.`);
  const plans = new Set<string>(runs.flatMap((r) => r.plans));
  if (plans.size > 1) warnings.push(`The campaigns ran different plans: ${runs.map((r) => `${r.name}: ${r.plans.join(", ") || "n/a"}`).join("; ")}.`);
  if (new Set(runs.map((r) => JSON.stringify(sortStr(r.tests_ran)))).size > 1) {
    const ref = new Set<string>(runs[0].tests_ran);
    const same = (r: Doc) => new Set(r.tests_ran).size === ref.size && r.tests_ran.every((t: string) => ref.has(t));
    warnings.push(`The campaigns ran different tests than the reference ${runs[0].name}: ${runs.slice(1).filter((r) => !same(r)).map((r) =>
      `${r.name} ${[...r.tests_ran.filter((t: string) => !ref.has(t)).map((t: string) => "+" + t), ...runs[0].tests_ran.filter((t: string) => !r.tests_ran.includes(t)).map((t: string) => "-" + t)].join(", ")}`).join("; ")}.`);
  }
  for (const r of runs) {
    if (r.flavour.mixed) warnings.push(`${r.name}: its rounds ran on different OpenSearch flavours.`);
    if (r.missing.length) warnings.push(`${r.name}: its campaign-report.json lacks ${r.missing.join(", ")} (built before D-189 or D-188); rebuild its merged report for the full comparison.`);
  }
  if (!catSrc) warnings.push("No report carries the query categories: the level and use-case tables are left out.");
  const pair = (i: number, j: number, ids: string[]) => {
    const a = score(docs[i], ids), b = score(docs[j], ids);
    return { os: ratio(a.os_ms, b.os_ms), ch: ratio(a.ch_ms, b.ch_ms), normalised: ratio(a.geomean, b.geomean), n: ids.length };
  };
  const pairs: Doc[] = [];
  for (let i = 0; i < docs.length; i++) for (let j = 0; j < i; j++) pairs.push({ ...pair(i, j, cm), x: i, y: j });
  const labels: Doc = cat.labels || {};
  const cats: Doc[] = [];
  const order = ((cat.order || []) as string[]).filter((k) => k in labels);
  for (const k of order.length ? order : Object.keys(labels)) {   // the catalog's report order
    const ids = cm.filter((x) => ((cat.categories || {})[x] || []).includes(k));
    if (!ids.length) continue;
    cats.push({
      key: k, label: labels[k], n: ids.length,
      per_run: docs.map((d) => { const s = score(d, ids); return { geomean: s.geomean, os_ms: s.os_ms, ch_ms: s.ch_ms }; }),
      vs_ref: docs.slice(1).map((_, i) => pair(i + 1, 0, ids)),
    });
  }
  const allq = [...new Set(docs.flatMap((d) => Object.entries(queriesOf(d)).filter(([, v]: [string, any]) => (v || {}).os_ms || (v || {}).ch_ms).map(([x]) => x)))].sort(qkeyCmp);
  const cset = new Set(cm);
  const queries = allq.map((x) => {
    const per = docs.map((d) => { const v = queriesOf(d)[x] || {}; return { os_ms: v.os_ms ?? null, ch_ms: v.ch_ms ?? null, ratio: v.geomean ?? null }; });
    return {
      id: x, title: (cat.titles || {})[x] || "", common: cset.has(x),
      level: ((cat.categories || {})[x] || []).find((k: string) => k.startsWith("lvl")) ?? null,
      per_run: per, ch_spread: spread(per.map((p) => p.ch_ms)), os_spread: spread(per.map((p) => p.os_ms)),
      vs_ref: per.slice(1).map((p) => ({ os: ratio(p.os_ms, per[0].os_ms), ch: ratio(p.ch_ms, per[0].ch_ms), normalised: ratio(p.ratio, per[0].ratio) })),
    };
  });
  const chs = queries.filter((q) => q.common && q.ch_spread).map((q) => q.ch_spread as number);
  return {
    tier: tierOf(docs[0]), common: { ids: cm, n: cm.length }, runs, pairs, categories: cats, queries, warnings,
    ch_spread_geomean: geo(chs), ch_spread_max: chs.length ? Math.max(...chs) : null,
  };
}

export const METHOD = "Common set: the queries every compared campaign of the tier scored. OS/CH: the geometric mean over the "
  + "set of each query's OpenSearch hot median over ClickHouse's (a campaign with several rounds: the geometric "
  + "mean over its rounds). 95% CI: normal approximation from each round's spread of the log bootstrap ratios "
  + "(per_stack_log_sd); it covers the sampling within each round only, not the stack-to-stack spread, which the "
  + "per-round figures show. OpenSearch X / OpenSearch Y: the geometric mean of X's OpenSearch hot medians over "
  + "Y's, the direct comparison of the two OpenSearch flavours on their own stacks. Normalised by ClickHouse: "
  + "X's OS/CH ratio over Y's, which takes out the difference between the two stacks that ClickHouse, the same "
  + "on both, measures.";

export function compare(docs: Doc[], names?: string[]): Doc {
  const nm = names || docs.map((d) => campaignName(d));
  const tiers = new Map<string, [Doc[], string[]]>();
  docs.forEach((d, i) => {
    const t = tierOf(d);
    if (!tiers.has(t)) tiers.set(t, [[], []]);
    tiers.get(t)![0].push(d);
    tiers.get(t)![1].push(nm[i]);
  });
  return { version: 1, campaigns: nm, tiers: [...tiers.values()].map(([d, n]) => tierCompare(d, n)), method: METHOD };
}

// Unique names, as compare.py's write(): a second campaign of the same name gets " (k)".
export function uniqueNames(ns: string[]): string[] {
  const out: string[] = [];
  for (const n of ns) out.push(out.includes(n) ? `${n} (${out.length + 1})` : n);
  return out;
}

// ------------------------------------------------------------------ HTML (no inline styles or scripts: the dashboard's CSP)

const esc = (s: any) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#x27;");
const commas = (s: string) => s.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
export const fx = (v: any, nd = 2) => (v === null || v === undefined ? "-" : `${Number(v).toFixed(nd)}\u00d7`);
export const fms = (x: any) => (x === null || x === undefined ? "-" : x >= 100 ? commas(Number(x).toFixed(0)) : x >= 1 ? Number(x).toFixed(1) : Number(x).toFixed(2));
const fn = (x: any) => (x === null || x === undefined ? "-" : commas(Number(x).toFixed(0)));
const fci = (s: Doc) => (!s || s.geomean === null || s.geomean === undefined ? "-" : `${fx(s.geomean)} [${s.lo ? s.lo.toFixed(2) : "n/a"}, ${s.hi ? s.hi.toFixed(2) : "n/a"}]`);
const th = (t: string, n = false) => `<th${n ? ' class="n"' : ""}>${t}</th>`;
const td = (t: string, n = false) => `<td${n ? ' class="n"' : ""}>${t}</td>`;
const tbl = (head: string[], rows: string[], cls = "cmp") => `<table class="${cls}"><tr>${head.join("")}</tr>${rows.join("")}</table>`;
const signed = (v: any) => (isNum(v) ? (v >= 0 ? "+" : "") + v.toFixed(2) : "-");

export function tierHtml(t: Doc): string {
  const runs: Doc[] = t.runs;
  const nm = runs.map((r) => esc(r.name));
  const out: string[] = [`<h2 id="tier-${esc(t.tier)}">Tier ${esc(t.tier)}: ${runs.length} campaign${runs.length === 1 ? "" : "s"}</h2>`];
  for (const w of t.warnings) out.push(`<div class="warn">${esc(w)}</div>`);
  out.push(`<p class="sm">Common set: <b>${t.common.n} queries</b> every campaign of this tier scored: ${esc(t.common.ids.join(", "))}. Reference: <b>${nm[0]}</b> (the first).</p>`);
  out.push("<h3>Campaigns</h3>" + tbl([th("campaign"), th("flavour"), th("rounds", true), th("code tree, plan"), th("OS/CH, common set, 95% CI", true),
    th("OS/CH, own set", true), th("OS ms (geo, common)", true), th("CH ms (geo, common)", true)], runs.map((r, i) => "<tr>" + [
    td(`<b>${nm[i]}</b>`), td(esc(r.flavour.label)), td(String(r.rounds), true),
    td(esc(r.code_trees.join(", ") || "n/a") + `<br><span class="mut sm">${esc(r.plans.join(", ") || "plan not recorded")}</span>`),
    td(`${fci(r.common)}<br><span class="mut sm">${r.common.n} queries</span>`, true),
    td(`${fci(r.own)}<br><span class="mut sm">${r.own.n} queries; per round ${r.own.per_round.filter((x: any) => x).map((x: number) => x.toFixed(2)).join(" / ")}</span>`, true),
    td(fms(r.common.os_ms), true), td(fms(r.common.ch_ms), true)].join("") + "</tr>")));
  if (t.pairs.length) {
    out.push(`<h3>Flavour ratios over the common set (${t.common.n} queries)</h3><p class="mut sm">OpenSearch X / OpenSearch Y: X's OpenSearch hot medians over Y's (geometric mean); below 1 means X is faster. Normalised by ClickHouse: X's OS/CH ratio over Y's, which takes out what differs between the two stacks as ClickHouse measures it. ClickHouse X / Y: the stacks' own difference (the control).</p>`
      + tbl([th("X / Y"), th("OpenSearch X / OpenSearch Y", true), th("normalised by ClickHouse", true), th("ClickHouse X / Y", true)],
        t.pairs.map((p: Doc) => "<tr>" + [td(`${nm[p.x]} / ${nm[p.y]}`), td(fx(p.os, 3), true), td(fx(p.normalised, 3), true), td(fx(p.ch, 3), true)].join("") + "</tr>")));
  }
  const vsHead = nm.slice(1).flatMap((n) => [th(`OS ${n} / ${nm[0]}`, true), th("normalised", true)]);
  if (t.categories.length && runs.length > 1) {
    out.push(`<h3>Per level and use case (common set)</h3><p class="mut sm">Levels partition the queries; use cases overlap.</p>`
      + tbl([th("category"), th("n", true), ...nm.map((n) => th(`${n} OS/CH`, true)), ...vsHead], t.categories.map((c: Doc) => "<tr>" + [
        td(esc(c.label)), td(String(c.n), true), ...c.per_run.map((p: Doc) => td(fx(p.geomean), true)),
        ...c.vs_ref.flatMap((v: Doc) => [td(fx(v.os, 3), true), td(fx(v.normalised, 3), true)])].join("") + "</tr>")));
  }
  out.push(`<h3>Per query</h3><p class="mut sm">Hot median latency (ms) of each campaign (the geometric mean over its rounds). ClickHouse is each stack's control: its spread across the campaigns (slowest / fastest) is the stack and region noise; over the common set its geometric mean is ${fx(t.ch_spread_geomean)}, its largest ${fx(t.ch_spread_max)}. Greyed: not in the common set.</p>`
    + tbl([th("query"), th("title"), ...nm.map((n) => th(`${n} OS ms`, true)), ...nm.map((n) => th(`${n} CH ms`, true)), th("CH spread", true),
      ...nm.map((n) => th(`${n} OS/CH`, true)), ...vsHead], t.queries.map((q: Doc) => `<tr${q.common ? "" : ' class="dim"'}>` + [
      td(`<code>${esc(q.id)}</code>`), td(esc(q.title) + (q.common ? "" : ' <span class="sm">(not in the common set)</span>')),
      ...q.per_run.map((p: Doc) => td(fms(p.os_ms), true)), ...q.per_run.map((p: Doc) => td(fms(p.ch_ms), true)), td(fx(q.ch_spread), true),
      ...q.per_run.map((p: Doc) => td(fx(p.ratio), true)), ...q.vs_ref.flatMap((v: Doc) => [td(fx(v.os, 3), true), td(fx(v.normalised, 3), true)])].join("") + "</tr>")));
  out.push("<h3>First run, load and floors</h3>" + tbl([th("campaign"), th("first-run OS/CH: common (n) / own (n)", true), th("load rows/s: OS-OPT / CH", true),
    th("TC-CAL-01 p50 ms: OS-OPT / CH", true), th("TC-CAL-02 p50 ms: engine entry / 100 rows")], runs.map((r, i) => {
    const f = r.first_run, fl = r.floors;
    const c2 = ["os", "ch"].filter((s) => fl.cal02[s]).map((s) => `${NAME[s]} ${signed(fl.cal02[s].engine_minus_frontend_p50_ms)} / ${signed(fl.cal02[s].pull_unique_minus_engine_p50_ms)}`).join("; ");
    return "<tr>" + [td(`<b>${nm[i]}</b>`), td(`${fx(f.common.geomean)} (${f.common.n}) / ${fx(f.own.geomean)} (${f.own.n})`, true),
      td(`${fn(r.load.os)} / ${fn(r.load.ch)}`, true), td([fl.cal01.os, fl.cal01.ch].map((v: any) => (v ? v.toFixed(2) : "-")).join(" / "), true),
      td(esc(c2) || "-")].join("") + "</tr>";
  })));
  const ex: string[] = [];
  runs.forEach((r, i) => {
    for (const e of r.excluded) ex.push("<tr>" + [td(nm[i]), td(`<code>${esc(e.qid)}</code>`), td(esc(e.reason))].join("") + "</tr>");
    for (const e of r.serial_failures) ex.push("<tr>" + [td(nm[i]), td(`<code>${esc(e.qid)}</code>`), td(esc(e.text))].join("") + "</tr>");
  });
  out.push("<h3>Queries left out</h3>" + (ex.length ? tbl([th("campaign"), th("query"), th("reason")], ex) : '<p class="mut sm">None.</p>'));
  out.push("<h3>Identity of the measured systems</h3>");
  runs.forEach((r, ri) => {
    for (const i of r.identity) {
      const kv: [string, string][] = [
        ["OpenSearch", esc(String(i.system || "OpenSearch")) + (i.external ? " (external)" : "")],
        ["endpoint", `<code>${esc(i.endpoint || "n/a")}</code>`],
        ["domain ARN", `<code>${esc(i.arn || "n/a")}</code> <span class="mut">(${esc(i.arn_source || "n/a")})</span>`],
        ["version", esc(`${i.os_version || "n/a"} (${i.os_engine_version || "n/a"})`)],
        ["topology", esc(`${i.data_nodes || "n/a"}; cluster managers: ${i.masters || "n/a"}; ${i.topology_source || "n/a"}`)],
        ["region, AZ ID", esc(`${i.region || "n/a"}, ${i.az_id || "n/a"}${i.az_choice ? ` (${i.az_choice})` : ""}`)],
        ["ClickHouse", esc((i.ch_versions || []).join(", ") || "n/a")],
      ];
      out.push(`<p class="sm"><b>${nm[ri]}</b>, round ${esc(pyStr(i.round))} <span class="mut">(${esc(pyStr(i.run))})</span></p><table class="kv">${kv.map(([a, b]) => `<tr><th>${a}</th><td>${b}</td></tr>`).join("")}</table>`);
    }
  });
  return out.join("");
}

export function bodyHtml(model: Doc, title: string): string {
  return `<h1>${esc(title)}</h1><p class="sub">OS-OPT (Amazon OpenSearch Service) vs CH (open-source ClickHouse) on each campaign's own stack, campaigns compared per dataset tier (D-189).</p><p class="mut sm">${esc(model.method)}</p>`
    + model.tiers.map(tierHtml).join("");
}

export function titleOf(model: Doc): string {
  return "Comparison: " + model.campaigns.join(", ");
}

// The self-contained page the Download button saves: the same body, the stylesheet inline, no script.
export function pageHtml(model: Doc, css: string): string {
  const title = titleOf(model);
  return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${esc(title)}</title><style>${css}</style></head><body><main class="cmpv">${bodyHtml(model, title)}</main></body></html>`;
}

// The selection in the URL hash: `cmp=<id>,<id>` beside the dashboard's own `c=` and `view=` (D-189).
export function compareFromHash(hash: string): string[] {
  const m = /[#&]cmp=([a-z0-9,-]{1,800})/.exec(hash);
  return m ? m[1].split(",").filter((x) => /^[a-z0-9][a-z0-9-]{0,39}$/.test(x)) : [];
}

export function hashWithCompare(hash: string, ids: string[]): string {
  const parts = hash.replace(/^#/, "").split("&").filter((p) => p && !p.startsWith("cmp=") && !p.startsWith("view="));
  return "#" + [...parts, "view=compare", ...(ids.length ? [`cmp=${ids.join(",")}`] : [])].join("&");
}
