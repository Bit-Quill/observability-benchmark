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
  // D-299: only a campaign that records its logs layout
  const lay = sortStr([...new Set(Object.values(sysd.os_logs_layout || {}).map((r: any) => (r || {}).layout || "single"))]);
  if (lay.length) f.logs_layout = lay.join(", ");
  f.label = flavourLabel(f);
  return f;
}

export function flavourLabel(f: Doc): string {
  const lay = f.logs_layout ? `; logs: ${f.logs_layout === "daily" ? "one index per day" : f.logs_layout === "single" ? "single index" : f.logs_layout === "ch-exact" ? "one ch-exact index" : f.logs_layout === "ch-exact-svc" ? "one ch-exact index, service_name indexed" : f.logs_layout}` : "";
  return `OS ${f.os_version}, ${f.external ? "external domain" : "our domain"}, ${f.dedicated_managers ? "dedicated cluster managers" : "no dedicated cluster managers"}; ${f.region} ${f.az_ids.join("/") || "n/a"}${lay}`;
}

// ------------------------------------------------------------------ reasons (as compare.py)

type G20 = { k: number; n: number };

const ALSO = "; also ";   // D-208, as compare.py ALSO

function plains(reason: string): (string | G20)[] {
  const r = (reason || "").replace(/^answer gate: /, "");
  const i = r.indexOf(ALSO + "failed executions in a serial latency unit");
  return i >= 0 ? [plain(r.slice(0, i)), plain(r.slice(i + ALSO.length))] : [plain(r)];
}

function plain(reason: string): string | G20 {
  const r = (reason || "").replace(/^answer gate: /, "");
  let m = /G-20: empty answers in (\d+) of (\d+)/.exec(r);
  if (m) return { k: Number(m[1]), n: Number(m[2]) };
  // D-229: from the literal sets' own entries (as compare.py _plain)
  m = /not passed in \d+ of (\d+) literal sets: answers differ in (\d+) \(.*?\); (OpenSearch|ClickHouse) HTTP (\S+) in (\d+) of \d+/.exec(r);
  if (m) return `The two systems return different answers in ${m[2]} of ${m[1]} literal sets, and ${m[3]} answered HTTP ${m[4]} in ${m[5]} (TC-VAL-01).`;
  m = /error in \d+ of \d+ literal sets: (OpenSearch|ClickHouse) HTTP (\S+) in (\d+) of (\d+)(?: \((.*?)\))?(?:; |$)/.exec(r);
  if (m) return `${m[1]} answered HTTP ${m[2]} in ${m[3]} of ${m[4]} literal sets (TC-VAL-01)${m[5] ? ": " + m[5].replace(/\.+$/, "") : ""}.`;
  m = /mismatch in \d+ of (\d+) literal sets \((\d+) error, (\d+) mismatch\)/.exec(r);
  if (m) {
    const e = /execution failed: (os|ch) (?:error|rejected)/.exec(r);
    return `The two systems return different answers in ${m[3]} of ${m[1]} literal sets, and ${e ? NAME[e[1]] : "a system"} returns an error in ${m[2]} (TC-VAL-01).`;
  }
  m = /mismatch in (\d+) of (\d+) literal sets(?! \(\d+ error)(?: \(the other ([^)]*)\))?/.exec(r);
  if (m) return `The two systems return different answers in ${m[1]} of ${m[2]} literal sets${m[3] ? ", the other " + m[3] : ""} (TC-VAL-01).`;   // D-232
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
  pr.forEach((x, i) => { if (x) for (const p of plains(x)) hit.push([i + 1, p]); });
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
  if (new Set(hit.map(([r]) => r)).size < pr.length) {
    const rs = [...new Set(hit.map(([r]) => r))].sort((a, b) => a - b);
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
// D-211: the merge's queries and those timed on one system only (as compare.py _qrows)
const qrows = (doc: Doc): Doc => ({ ...((doc.merged || {}).one_system || {}), ...queriesOf(doc) });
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

// D-207: where each value of a run's setup comes from (as compare.py provenance)
const SRC_VERSION = "read from the domain (GET /)";
const SRC_DECLARED = "declared by the domain owner, not verified";
// D-242: as compare.py AZ_NOTE: the AZ choice is the deploy configuration's note, not a measurement
const AZ_NOTE = "how it was chosen, as the deploy configuration notes it (not a measurement this run recorded): ";
function ebsText(e: any): string | null {
  return isObj(e) && e.gb ? `${pyStr(e.gb)} GiB / ${pyStr(e.iops)} IOPS / ${pyStr(e.throughput)} MiB/s per node` : null;
}
function provenance(e: Doc, h: Doc): Doc {
  const o = isObj(h.os) ? h.os : {};
  const dec = isObj(o.declared) ? o.declared : {};
  const ext = !!e.external;
  const st = (ext ? dec.storage : ebsText(o.ebs)) || null;
  // D-219: the node counts the run's own cluster health reads confirmed (as compare.py provenance)
  const hc = isObj(e.health) ? e.health : {};
  const n: number[] = hc.nodes || [], dn: number[] = hc.data_nodes || [];
  const conf = n.length === 1 && dn.length === 1;
  let topo = e.topology_source || (ext ? SRC_DECLARED : "deployed by the stack");
  // D-227: the health reads give node and data-node counts only
  const counts = conf ? (n[0] === dn[0] ? `${n[0]} nodes, all data` : `${n[0]} nodes, ${dn[0]} data, ${n[0] - dn[0]} not data`) : null;
  const hs = conf ? `${counts}, confirmed by the run's cluster health (${hc.reads || 0} reads of ${hc.units || 0} units, all agree)` : null;
  if (conf) topo = ext ? `node counts confirmed: ${hs}; instance types, storage and the role of any non-data node ${SRC_DECLARED}` : `deployed by the stack; node counts confirmed: ${hs}`;
  return {
    version_source: e.os_version ? SRC_VERSION : null,
    topology_source: topo,
    data_source: conf && ext ? `${dn[0]} data nodes of ${hs}; instance type ${SRC_DECLARED}` : topo,
    managers_source: conf && ext ? (n[0] > dn[0] ? `${hs}; that the ${n[0] - dn[0]} non-data nodes are dedicated cluster managers, and their instance type, are the domain owner's declaration, not verified`
      : `no dedicated cluster managers: ${hs}; that the data nodes are cluster-manager eligible is the domain owner's declaration, not verified`) : topo,
    storage: st || (ext ? "not declared by the domain owner" : null),
    storage_source: ext && st ? SRC_DECLARED : st ? "deployed by the stack" : null,
    az_text: ext ? `our stack: ${pyStr(e.az_id)} (domain AZ not known)` : e.az_id ?? null,
    az_source: ext ? `the AZ ID of our stack's subnet${e.az_choice ? "; " + AZ_NOTE + e.az_choice : ""}; the domain owner declared ${dec.az || "no AZ"}`
      : "deployed by the stack (its subnet and the domain)",
    declared_az: dec.az ?? null,
  };
}

const IDENT_KEYS = ["system", "external", "endpoint", "region", "domain_name", "arn", "arn_source", "os_version",
  "os_engine_version", "data_nodes", "masters", "topology_source", "az_id", "az_choice", "ch_versions",
  "nodes_read", "health", "os_build", "os_build_date", "os_lucene_version",   // D-205, D-219, D-271
  "domain_config", "domain_config_source"];                                    // D-275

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
    Object.assign(e, provenance(e, hw[rid] || {}));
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
    sensitivity: sensitivity(doc), cost: cost(doc, flavour(doc).external), ingest: ingest(doc), cal: cal(doc), val01: val01(doc),
    attempts: attempts(doc), serial: serial(doc),
    failures: failures(doc), warmups: warmups(doc), stack_hw: stackHw(doc), setup: setupOf(doc), timed: Object.keys(pt(doc, "TC-SER-01")).sort(qkeyCmp), cluster_settings: clusterSettings(doc), shard_placement: shardPlacement(doc),
    cluster_settings_in_report: isObj(doc.systems) && isObj(doc.systems.os_cluster_settings),   // D-287
    benchmark_settings: benchmarkSettings(doc),   // D-280
    missing,
  };
}

// ------------------------------------------------------------------ D-197: what the comparison view shows besides (as compare.py)

const pt = (doc: Doc, tid: string): Doc => { const v = ((doc.tests || {}).per_test || {})[tid]; return v && typeof v === "object" && !Array.isArray(v) ? v : {}; };
const isDigits = (k: string) => /^[0-9]+$/.test(k);
const rkeyCmp = (a: string, b: string) => (isDigits(a) && isDigits(b) ? Number(a) - Number(b) : isDigits(a) ? -1 : isDigits(b) ? 1 : a < b ? -1 : a > b ? 1 : 0);
const rkeys = (d: any): string[] => Object.keys(d || {}).sort(rkeyCmp);
const num = (x: any): number | null => (isNum(x) ? x : null);
const rk = (k: string): number | string => (isDigits(k) ? Number(k) : k);
const isObj = (x: any) => !!x && typeof x === "object" && !Array.isArray(x);
// Python's round(): half to even
const fx = (v: any, nd = 2) => (v === null || v === undefined ? "-" : `${Number(v).toFixed(nd)}\u00d7`);
export function pyRound(x: number): number {
  const r = Math.round(x);
  return Math.abs(x % 1) === 0.5 ? 2 * Math.round(x / 2) : r;
}

function sensitivity(doc: Doc): Doc[] {
  const out: Doc[] = [];
  for (const r of doc.runs || []) {
    const s = r.sensitivity || {};
    const o = s.overall || {};
    if (num(o.geomean) !== null) out.push({ round: (r.rounds || [null])[0] ?? null, geomean: o.geomean, n: o.n ?? null, added: [...(s.added || [])],
      // D-220: the value each failed execution was counted at, and the queries not added back
      values: Object.fromEntries(Object.entries(isObj(s.values) ? s.values : {}).filter(([, v]) => Array.isArray(v)).map(([q, v]) => [q, [...(v as any[])]])),
      other_gate: [...(s.other_gate || [])] });
  }
  return out;
}

// D-200: list-price estimates; our own cost leaves an external OpenSearch domain out (as compare.py cost())
function cost(doc: Doc, external = false): Doc[] {
  const c = (doc.tests || {}).cost || {};
  return rkeys(c).filter((k) => isObj(c[k])).map((k) => {
    const v = c[k];
    const h = num(v.hours), rate = num(v.usd_per_h);
    const osp = num((isObj(v.sut_usd_per_h) ? v.sut_usd_per_h : {}).os);
    const ext = "os_external" in v ? !!v.os_external : !!external;
    const ownH = "own_usd_per_h" in v ? num(v.own_usd_per_h) : (ext && rate !== null ? rate - (osp || 0) : rate);
    return {
      round: rk(k), hours: h, usd: num(v.usd), usd_per_h: rate, own_usd_per_h: ownH,
      own_usd: "own_usd" in v ? num(v.own_usd) : (h !== null && ownH !== null ? h * ownH : null),
      os_external: ext, external_os_usd_per_h: ext ? osp : null,
      external_os_usd: ext ? (h !== null && osp !== null ? h * osp : null) : null,
      scored_attempt_only: !!v.scored_attempt_only,   // D-213
      earlier_attempts: (v.earlier_attempts || []).filter(isObj).map((x: Doc) => Object.fromEntries(["attempt", "start", "end", "next_start", "running_h", "halted_h", "usd_per_h", "running_usd", "halted_usd", "halted_up", "restart_start", "restart_states", "restart_h", "restart_usd", "end_record"].map((q) => [q, x[q] ?? null]))),
    };
  });
}

// D-202: each round run's attempt history (campaign-report.json runs[].attempts), as compare.py attempts()
function attempts(doc: Doc): Doc[] {
  const out: Doc[] = [];
  for (const r of doc.runs || []) {
    const a = (r.attempts || []).filter(isObj);
    if (!a.length) continue;
    const cur = a.find((x: Doc) => x.current) || a[a.length - 1];
    out.push({
      run: r.run_id ?? null, round: (r.rounds || [null])[0] ?? null, attempt: cur.attempt ?? null, of: a.length, start: cur.start ?? null, first_event: cur.first_event ?? null,
      earlier: a.filter((x: Doc) => x !== cur).map((x: Doc) => ({ ...Object.fromEntries(["attempt", "start", "end", "outcome", "ended_by", "auto"].map((k) => [k, x[k] ?? null])), cause: (isObj(x.cause) ? x.cause.text : null) ?? null })),
    });
  }
  return out;
}

// D-283: as compare.py load_errors_text()
const nOf = (c: number, one: string, many: string) => `${c.toLocaleString("en-US")} ${c === 1 ? one : many}`;
const fint3 = (n: number) => n.toLocaleString("en-US");
export function loadErrorsText(le: any): string | null {
  const tg = isObj(le) && isObj(le.targets) ? le.targets : {};
  const parts: string[] = [];
  for (const t of sortStr(Object.keys(tg))) {
    const m = /^obench-([a-z]+)-/.exec(t);
    const gs: string[] = [];
    for (const g0 of (isObj(tg[t]) ? tg[t].groups : null) || []) {
      const g = isObj(g0) ? g0 : {};
      const c = Math.trunc(num(g.count) || 0);
      if (!c) continue;
      const st = pyStr(g.status), typ = pyStr(g.type ?? "-") || "-", kind = g.kind;
      const http = /^[0-9]+$/.test(st);
      const what = kind === "item" ? nOf(c, "item", "items") : kind === "insert" ? nOf(c, "insert", "inserts") : nOf(c, "bulk", "bulks");
      const head = kind === "item" ? `${what} at status ${st}${typ === "-" ? "" : " " + typ}` : `${what} ${http ? "answered HTTP " + st : st.startsWith("no ") ? "got " + st : st}`;
      const rs = Math.trunc(num(g.resent) || 0), acc = g.accepted_after_resend ?? null;
      const un = Math.trunc(num(g.unresolved) || 0), ns = Math.trunc(num(g.not_stored) || 0);
      if (kind !== "item" && rs === c && acc === c) { gs.push(`${what} re-sent after ${http ? "HTTP " + st : st}, ${c === 1 ? "accepted" : "all accepted"}`); continue; }
      const how: string[] = [];
      if (rs) how.push(`${fint3(rs)} re-sent${acc === null ? "" : ` (${fint3(Math.trunc(num(acc) || 0))} accepted after the re-send)`}`);
      if (un) how.push(`${fint3(un)} unresolved`);
      if (ns) how.push(`${fint3(ns)} not stored`);
      gs.push(head + (how.length ? `: ${how.join(", ")}` : ""));
    }
    if (gs.length) parts.push(`${m ? m[1] : t}: ${gs.join("; ")}`);
  }
  return parts.join("; ") || null;
}

function ingest(doc: Doc): Doc[] {
  const p = pt(doc, "TC-ING-01");
  const out: Record<string, Doc> = {};
  for (const s of ["os", "ch"]) {
    const d = isObj(p[s]) ? p[s] : {};
    const tim = isObj(d.timings) ? d.timings : {};
    for (const k of rkeys(d.rounds)) {
      const v = isObj(d.rounds[k]) ? d.rounds[k] : {};
      if (!out[k]) out[k] = { round: rk(k), os: null, ch: null };
      const tg = isObj(tim[k]) ? tim[k] : {};
      out[k][s] = {
        rows: num(v.rows), seconds: num(v.seconds), rows_per_s: num(v.rows_per_s),
        load_errors: loadErrorsText((isObj(d.load_errors) ? d.load_errors : {})[k]),   // D-283
        targets: Object.fromEntries(sortStr(Object.keys(tg)).filter((t) => isObj(tg[t])).map((t) => [t, { queryable_s: num(tg[t].time_to_queryable_s), settled_s: num(tg[t].time_to_settled_s), note: tg[t].note || null, watch_max_s: num(tg[t].watch_max_s),
          watch_began_s: num(tg[t].watch_began_s), settled_measured: tg[t].settled_measured ?? null, queryable_polls: num(tg[t].queryable_polls) }])),   // D-226
      };
    }
  }
  return rkeys(out).map((k) => out[k]);
}

const CAL_KEYS = ["frontend", "engine", "pull_unique", "pull_same"];

function cal(doc: Doc): Doc[] {
  const c1 = pt(doc, "TC-CAL-01"), c2 = pt(doc, "TC-CAL-02");
  const ob = (x: any): Doc => (isObj(x) ? x : {});
  const keys = [...new Set(["os", "ch"].flatMap((s) => [c1, c2].flatMap((d) => Object.keys(ob(ob(d[s]).rounds)))))].sort(rkeyCmp);
  return keys.map((k) => {
    const e: Doc = { round: rk(k) };
    for (const s of ["os", "ch"]) {
      const a = ob(ob(ob(c1[s]).rounds)[k]);
      const b = ob(ob(ob(c2[s]).rounds)[k]);
      e[s] = { ping: num(a.p50), ...Object.fromEntries(CAL_KEYS.map((x) => [x, num(ob(b[x]).p50)])) };
    }
    return e;
  });
}

// D-209: as compare.py val01: mismatch too, the queries checked and the mismatched queries
function val01(doc: Doc): Doc[] {
  const p = pt(doc, "TC-VAL-01");
  return rkeys(p).filter((k) => isObj(p[k])).map((k) => {
    const c = isObj(p[k].counts) ? p[k].counts : {};
    const bo = isObj(p[k].by_outcome) ? p[k].by_outcome : {};
    const vals = Object.keys(c).map((y) => num(c[y])).filter((x) => x !== null) as number[];
    return {
      round: rk(k), ...Object.fromEntries(["match", "approx", "error", "mismatch"].map((x) => [x, Object.keys(c).length ? (num(c[x]) || 0) : null])), scored: num(p[k].scored),
      checked: num(p[k].checked) !== null ? num(p[k].checked) : (Object.keys(c).length ? vals.reduce((a, x) => a + x, 0) : null),
      mismatch_ids: [...(bo.mismatch || [])], error_ids: [...(bo.error || [])],
    };
  });
}

// D-210: the serial pass's limits
function serial(doc: Doc): Doc {
  const sp = isObj((doc.tests || {}).serial_params) ? doc.tests.serial_params : {};
  return Object.fromEntries(["warmup", "min_iter", "max_iter", "max_s", "timeout_s"].filter((k) => k in sp).map((k) => [k, num(sp[k])]));
}

// D-233: the failed warm-up executions (recorded, not scored); null for a report built before (as compare.py warmups)
function warmups(doc: Doc): Doc[] | null {
  if (!Array.isArray(doc.warmup_failures)) return null;
  return doc.warmup_failures.filter(isObj).map((s: Doc) => ({ qid: s.query ?? null, system: s.system ?? null, round: s.round ?? null,
    failed: s.failed ?? null, total: s.total ?? null, http: [...(s.http || [])], kinds: { ...(isObj(s.kinds) ? s.kinds : {}) } }));
}

function failures(doc: Doc): Doc[] {
  return (doc.serial_failures || []).map((s: Doc) => ({
    qid: s.query ?? null, system: s.system ?? null, test: s.test ?? null, round: s.round ?? null, failed: s.failed ?? null,
    total: s.total ?? null, http: [...(s.http || [])], reason: (s.reasons || [null])[0] ?? null,
  }));
}

// D-230: as compare.py setup(), endpoint_kind(), _flat()
function flat(d: any, p = ""): Doc {
  const out: Doc = {};
  for (const k of sortStr(Object.keys(isObj(d) ? d : {}))) {
    const v = d[k];
    if (isObj(v)) Object.assign(out, flat(v, p + k + "."));
    else out[p + k] = v;
  }
  return out;
}
export function endpointKind(url: any): string | null {
  const h = String(url ?? "").split("//").slice(-1)[0].split("/")[0].toLowerCase();
  const lb = h.split(".");
  if (lb.length < 5 || lb[lb.length - 2] !== "amazonaws" || lb[lb.length - 1] !== "com") return null;
  const svc = lb[lb.length - 3];
  if (svc === "es") return "the service's production endpoint";
  if (svc.startsWith("es-") && svc.length > 3) return `a ${svc.slice(3)} environment of the service, not its public production endpoint`;
  return null;
}
function setupOf(doc: Doc): Doc {
  const sysd = isObj(doc.systems) ? doc.systems : {};
  const rid = (doc.runs || [])[0]?.run_id;
  const h = isObj((sysd.hardware || {})[rid]) ? sysd.hardware[rid] : {};
  const o = isObj(h.os) ? h.os : {};
  const idn = isObj((sysd.os_identity || {})[rid]) ? sysd.os_identity[rid] : {};
  const ext = !!(o.external || idn.external);
  const ep = o.endpoint || idn.endpoint || null;
  const live = isObj((sysd.os_live || {})[rid]) ? sysd.os_live[rid] : {};
  const ix: Doc = {};
  for (const name of sortStr(Object.keys(isObj(live.indices) ? live.indices : {}))) {
    const m = /^obench-([a-z]+)-/.exec(name);
    ix[m ? m[1] : name] = flat((live.indices[name] || {}).settings);
  }
  const ds = isObj(sysd.datasets) ? sysd.datasets : {};
  const t = sortStr(Object.keys(ds))[0] ?? null;
  const rec = isObj((doc.runs || [])[0]?.record) ? doc.runs[0].record : {};
  return {
    endpoint: ep, endpoint_kind: endpointKind(ep), engine_mode: o.engine_mode ?? null,
    engine_mode_source: o.engine_mode ? "the stack's deploy config (env.json os.engine_mode)" : (ext ? "not recorded: the domain is in another account, whose describe-domain we cannot read" : "not recorded"),
    index_settings: ix,
    index_settings_source: Object.keys(ix).length ? `the live index settings the run read at TC-ING-01 (os-indices.json, ${pyStr(live.captured_at)})` : null,
    dataset: { tier: t, rows: t && isObj((ds[t] || {}).rows) ? { logs: num(ds[t].rows.logs), spans: num(ds[t].rows.spans) } : null, manifest: t ? (ds[t] || {}).manifest_sha256 ?? null : null, source: "the run's dataset-summary.json and versions.lock.json" },
    code_tree: rec.code_hash ? String(rec.code_hash).slice(0, 12) : null,
    code_tree_source: "the engine's job record (code_hash, as the engine recorded it; not hashed from the run's files)",
    hw_source: "the stack's deploy config (env.json)",
  };
}
function indexDiff(runs: Doc[]): Doc[] {
  const out: Doc[] = [];
  const kinds = sortStr([...new Set(runs.flatMap((r) => Object.keys(r.setup.index_settings)))]);
  for (const k of kinds) {
    const keys = sortStr([...new Set(runs.flatMap((r) => Object.keys(r.setup.index_settings[k] || {})))]);
    for (const key of keys) {
      const vals = runs.map((r) => ((r.setup.index_settings[k] || {})[key]) ?? null);
      if (new Set(vals.map((v) => JSON.stringify(v))).size > 1) out.push({ index: k, key, values: vals });
    }
  }
  return out;
}

// D-274: as compare.py shard_placement(): the placement line stored in the first round's record
function shardPlacement(doc: Doc): string {
  const rid = ((doc.runs || [])[0] || {}).run_id;
  const all = isObj(doc.systems) && isObj(doc.systems.os_shard_placement) ? doc.systems.os_shard_placement : {};
  const rec = isObj(all[rid]) ? all[rid] : {};
  return typeof rec.line === "string" ? rec.line : "not recorded";
}

// D-271: as compare.py cluster_settings(), cluster_settings_diff() and obench.report.clustersettings cell()
const CS_ALWAYS = ["search.concurrent.max_slice_count", "analytics.query.distributed.qtf.min_saved_bytes", "analytics.query.distributed_engine"];
function pyJson(v: any): string {          // json.dumps(v, sort_keys=True)
  if (v === null || v === undefined) return "null";
  if (Array.isArray(v)) return "[" + v.map(pyJson).join(", ") + "]";
  if (isObj(v)) return "{" + sortStr(Object.keys(v)).map((k) => JSON.stringify(k) + ": " + pyJson(v[k])).join(", ") + "}";
  return JSON.stringify(v);
}
function clusterSettings(doc: Doc): Doc | null {
  const rid = (doc.runs || [])[0]?.run_id;
  const all = isObj(doc.systems) && isObj(doc.systems.os_cluster_settings) ? doc.systems.os_cluster_settings : {};
  const rec = isObj(all[rid]) ? all[rid] : {};
  return Object.keys(rec).length ? rec : null;
}
export function csCell(rec: any, key: string): string {
  if (!isObj(rec)) return "not recorded";
  const s = (isObj(rec.settings) ? rec.settings : {})[key];
  if (isObj(s) && s.absent) return "absent in this build";
  if (isObj(s)) return `${typeof s.value === "string" ? s.value : pyJson(s.value)} (${pyStr(s.source)})`;
  if (rec.recorded_by === "D-271") return "absent in this build";
  return "not recorded";
}
// D-280: as compare.py PIN_FILES, benchmark_settings(), cluster_settings_cell() and cluster_settings_diff()
const PIN_FILE = "opensearch/cluster-settings.json";
const PIN_FILES: Record<string, Doc> = { "9203d5d71691f3bbb7a5bdae3fa821cf4328c451f9718246edeabef2b6572896": { persistent: { "search.concurrent.max_slice_count": 8 } } };
const BY_BENCHMARK = "set by the benchmark, D-133";
const valueText = (v: any) => (typeof v === "string" ? v : pyJson(v));
const RUNS_SRC = "the schema files its runs recorded (versions.lock.json, D-286)";
const TREE_SRC = "the schema files of the tree that built its merged report (a report built before D-286)";
const FORM_SRC = "the form of its G-14 record (D-271 came with the code that removed the cluster-settings file)";
const NONE_TEXT = "none (its code tree has no cluster-settings file, D-270)";
const NOT_IN_REPORT = "not in this merged report (built before D-271)";
function pinSettings(h: any, source: string): Doc {
  if (!h) return { recorded: true, set: {}, source, text: NONE_TEXT };
  const body = PIN_FILES[String(h)];
  if (!body) return { recorded: true, set: null, source, text: `the settings of ${PIN_FILE} (sha256 ${String(h).slice(0, 16)}) at prepare, checked by G-14 (D-133); their values are not known to this code` };
  const st: Doc = {};
  for (const sec of sortStr(Object.keys(body))) {
    const kv = isObj(body[sec]) ? body[sec] : {};
    for (const k of sortStr(Object.keys(kv))) st[k] = { value: kv[k], source: sec };
  }
  return { recorded: true, set: st, source, text: `${Object.keys(st).map((k) => `${k}: ${valueText(st[k].value)} (${pyStr(st[k].source)})`).join(", ")} at prepare, checked by G-14 (${PIN_FILE}, sha256 ${String(h).slice(0, 16)}, D-133)` };
}
// D-286: from the schema files the runs recorded; a merged report built before D-286 names only its build tree's
function benchmarkSettings(doc: Doc): Doc {
  const sc = isObj(doc.systems) && isObj(doc.systems.schemas) ? doc.systems.schemas : {};
  if (isObj(sc.run_schema_files)) {
    const by = isObj(sc.run_schema_files.by_run) ? sc.run_schema_files.by_run : {};
    const hs: [string, any][] = Object.keys(by).map((rid) => [String(rid), isObj(by[rid]) ? (by[rid][PIN_FILE] ?? null) : false]);
    if (!hs.length || hs.every(([, v]) => v === false)) return { recorded: false, set: null, source: RUNS_SRC, text: "not recorded (its runs recorded no schema file)" };
    if (new Set(hs.map(([, v]) => (v === false ? "False" : v === null ? "None" : String(v)))).size > 1) {
      const each = [...hs].sort((x, y) => (x[0] < y[0] ? -1 : x[0] > y[0] ? 1 : 0)).map(([rid, v]) => `${rid}: ${v === false ? "no schema file recorded" : pinSettings(v, RUNS_SRC).text}`);
      return { recorded: true, set: null, source: RUNS_SRC, text: "differs between its rounds: " + each.join("; ") };
    }
    return pinSettings(hs[0][1], RUNS_SRC);
  }
  const sf = isObj(sc.schema_files) ? sc.schema_files : {};
  if (!Object.keys(sf).length) return { recorded: false, set: null, source: TREE_SRC, text: "not recorded (the report names no schema file)" };
  if (sf[PIN_FILE]) {
    const out = pinSettings(sf[PIN_FILE], TREE_SRC);
    return { ...out, text: out.text + "; from the tree that built its merged report (built before D-286)" };
  }
  const cs = clusterSettings(doc);
  if (cs && cs.recorded_by === "D-271") return { ...pinSettings(null, FORM_SRC), text: NONE_TEXT.slice(0, -1) + "; its G-14 record is of the D-271 form)" };
  return { recorded: false, set: null, source: TREE_SRC, text: "not recorded (its merged report, built before D-286, names only the schema files of the tree that built it, which has no cluster-settings file)" };
}
function csCellOf(r: Doc, key: string): [string, string | null] {
  const c = csCell(r.cluster_settings, key);
  const set = isObj(r.benchmark_settings) && isObj(r.benchmark_settings.set) ? r.benchmark_settings.set : {};
  const b = isObj(set[key]) && Object.keys(set[key]).length ? set[key] : null;
  const v = b ? `${valueText(b.value ?? null)} (${pyStr(b.source)})` : null;
  const by = b ? `${valueText(b.value ?? null)} (${pyStr(b.source)}, ${BY_BENCHMARK})` : null;
  if (c !== "not recorded") return c === v ? [by as string, c] : [c, c];
  if (b) return [by as string, v];
  if (r.cluster_settings_in_report === false) return [NOT_IN_REPORT, null];
  return [c, null];
}
function csKeys(runs: Doc[]): string[] {
  const st = (r: Doc) => (isObj(r.cluster_settings) && isObj(r.cluster_settings.settings) ? r.cluster_settings.settings : {});
  const bs = (r: Doc) => (isObj(r.benchmark_settings) && isObj(r.benchmark_settings.set) ? r.benchmark_settings.set : {});
  return [...CS_ALWAYS, ...sortStr([...new Set(runs.flatMap((r) => [...Object.keys(st(r)), ...Object.keys(bs(r))]))].filter((k) => !CS_ALWAYS.includes(k)))];
}
function clusterSettingsDiff(runs: Doc[]): Doc[] {
  const out: Doc[] = [];
  for (const k of csKeys(runs)) {
    const cs = runs.map((r) => csCellOf(r, k));
    const vals = cs.map((c) => c[0]), known = cs.map((c) => c[1]).filter((x) => x !== null);
    if (new Set(vals).size > 1 || CS_ALWAYS.includes(k)) out.push({ key: k, values: vals, known: known.length, differs: known.length > 1 && new Set(known).size > 1, same: known.length > 1 && new Set(known).size === 1, one_only: known.length === 1 && runs.length > 1 });
  }
  return out;
}
// D-286: as compare.py cluster_settings_same()
function clusterSettingsSame(runs: Doc[]): Doc[] {
  const out: Doc[] = [];
  for (const k of csKeys(runs)) {
    const cs = runs.map((r) => csCellOf(r, k));
    if (runs.length > 1 && !CS_ALWAYS.includes(k) && new Set(cs.map((c) => c[0])).size === 1 && cs.every((c) => c[1] !== null)) out.push({ key: k, value: cs[0][0] });
  }
  return out;
}

function stackHw(doc: Doc): Doc {
  const hw = isObj((doc.systems || {}).hardware) ? doc.systems.hardware : {};
  const nx = (d: Doc) => (d.count && d.instance_type ? `${pyStr(d.count)} x ${pyStr(d.instance_type)}` : null);
  for (const r of doc.runs || []) {
    const h = isObj(hw[r.run_id]) ? hw[r.run_id] : {};
    if (nonEmpty(h)) return { ch: nx(isObj(h.ch) ? h.ch : {}), clients: nx(isObj(h.client_spec) ? h.client_spec : {}) };
  }
  return { ch: null, clients: null };
}

// D-224: a few words for each reason a left-out text gives, in the order of the text (as compare.py short_reasons)
export function shortReasons(t: string | null): string[] {
  if (!t) return [];
  const hit: [number, string][] = [];
  const m = /different answers in (\d+) of (\d+) literal sets, and (\w+) answered HTTP (\S+) in (\d+)/.exec(t);
  if (m) hit.push([m.index, `answers differ in ${m[1]} of ${m[2]} sets; ${m[3]} HTTP ${m[4]} in ${m[5]} of ${m[2]} (TC-VAL-01)`]);
  const m2 = /different answers in (\d+) of (\d+) literal sets(, the other [^(]*)? \(TC-VAL-01\)/.exec(t);   // D-232
  if (m2) hit.push([m2.index, `answers differ in ${m2[1]} of ${m2[2]} sets${m2[3] || ""}`]);
  for (const x of t.matchAll(/(\w+) answered HTTP (\S+) in (\d+) of (\d+) literal sets \(TC-VAL-01\)(?:: ([^.]*(?:\.\w[^.]*)*))?\./g)) {
    hit.push([x.index as number, `${x[1]} HTTP ${x[2]} in ${x[3]} of ${x[4]} (TC-VAL-01)${x[5] ? ": " + x[5] : ""}`]);
  }
  const keys: [string, string][] = [["different answers", "answers differ"], ["G-13", "result limit"], ["error for this query", "error as written"],
    ["empty answers", "empty answers"], ["Failed executions", "failed executions"]];
  for (const [k, v] of keys) if (t.includes(k) && !(k === "different answers" && hit.some(([, h]) => h.startsWith("answers differ in")))) hit.push([t.indexOf(k), v]);
  hit.sort((a, b) => a[0] - b[0] || (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
  return hit.length ? hit.map(([, v]) => v) : [t.slice(0, 40)];
}

export function shortReason(t: string | null): string | null {
  if (!t) return null;
  for (const [k, v] of [["different answers", "answers differ"], ["G-13", "result limit"], ["error for this query", "error as written"],
    ["empty answers", "empty answers"], ["Failed executions", "failed executions"]]) if (t.includes(k)) return v;
  return t.slice(0, 40);
}

export function failShort(f: Doc): string {
  return `${String(f.test || "").replace(/TC-/g, "")} ${(f.http || []).map((h: any) => pyStr(h)).join(",") || "timeout"} ${pyStr(f.failed)}/${pyStr(f.total)}`;
}

export const SHAPES = ["circle", "tri", "sq", "dia", "trid", "plus"];

// D-284: as compare.py where(), build_of() and run_labels()
const SHORT_ENV: Record<string, string> = { staging: "stg" };
export function where(r: Doc): [string, string] {
  const m = /^a (\S+) environment of the service/.exec(String((isObj(r.setup) ? r.setup.endpoint_kind : null) || ""));
  const env = m ? m[1] : null;
  if (r.flavour.external) return env ? [env, SHORT_ENV[env] ?? env] : ["external domain", "ext"];
  return env ? [`own domain, ${env}`, `own ${SHORT_ENV[env] ?? env}`] : ["own domain", "own"];
}
function buildOf(r: Doc): string | null {
  const d = (isObj((r.identity || [])[0]) ? r.identity[0] : {}).os_build_date;
  return d ? String(d).slice(0, 10) : null;
}
export function runLabels(runs: Doc[]): [string, string][] {
  const fl = runs.map((r) => r.flavour);
  const att: ((f: Doc) => [string, string])[] = [
    (f) => [({ daily: "logs one index per day", single: "logs single index", "ch-exact": "logs one ch-exact index", "ch-exact-svc": "logs one ch-exact index, service_name indexed" } as Record<string, string>)[f.logs_layout]
      ?? `logs ${f.logs_layout || "single index"}`, ({ daily: "daily", single: "single", "ch-exact": "ch-exact", "ch-exact-svc": "ch-exact-svc" } as Record<string, string>)[f.logs_layout] ?? "single"],   // D-299, D-367
    (f) => [f.dedicated_managers ? "dedicated managers" : "no dedicated managers", f.dedicated_managers ? "mgr" : ""],
    (f) => [f.region, f.region],
    (f) => [f.az_ids.join("/") || "n/a", f.az_ids.join("/") || "n/a"],
  ];
  const ver = fl.map((f) => String(f.os_version).replace(/^(\d+\.\d+)\.0$/, "$1"));
  const wh = runs.map(where);
  const lng = ver.map((v, i) => `OS ${v} ${wh[i][0]}`);
  const sht = ver.map((v, i) => `${v} ${wh[i][1]}`);
  for (const a of [...att, null]) {
    const groups = new Map<string, number[]>();
    sht.forEach((s, i) => { if (!groups.has(s)) groups.set(s, []); groups.get(s)!.push(i); });
    const clash = [...groups.values()].filter((g) => g.length > 1);
    if (!clash.length) break;
    for (const g of clash) {
      const vals = g.map((i) => (a ? a(fl[i]) : [runs[i].name, runs[i].name] as [string, string]));
      if (a && new Set(vals.map((v) => v[1])).size === 1) continue;
      g.forEach((i, j) => { lng[i] += ", " + vals[j][0]; sht[i] += vals[j][1] ? " " + vals[j][1] : ""; });
    }
  }
  const seen: Record<string, number> = {};
  sht.forEach((s, i) => {
    seen[s] = (seen[s] || 0) + 1;
    if (seen[s] > 1) { sht[i] += ` (${seen[s]})`; lng[i] += ` (${seen[s]})`; }
  });
  const bd = runs.map(buildOf);
  ver.forEach((v, i) => {
    const same = new Set(bd.filter((_, j) => ver[j] === v));
    if (bd[i] && same.size > 1) lng[i] += `, build ${bd[i]}`;
  });
  return lng.map((l, i) => [l, sht[i]]);
}

export function viewPairs(n: number): number[][] {
  const out: number[][] = [];
  for (let i = 1; i < n; i++) {
    out.push([i, 0]);
    if (i >= 2) out.push([i, i - 1]);
  }
  return out;
}

function rel(p: any): string | null {
  if (!p) return null;
  const f = p < 1 ? 1 / p : p;
  if (f >= 1.25) return `${(pyRound(f * 10) / 10).toFixed(1)}\u00d7 ${p < 1 ? "faster" : "slower"} than`;
  const pct = pyRound((f - 1) * 100);
  return pct < 1 ? "about as fast as" : `${pct}% ${p < 1 ? "faster" : "slower"} than`;
}

// D-199: a difference only when the pair's interval excludes 1 (as compare.py _pair_text)
function pairText(p: Doc, chName = "ClickStack"): [string, string] | null {
  const r = rel((p || {}).os);
  if (!r) return null;
  const lo = p.os_lo, hi = p.os_hi;
  if (lo === null || lo === undefined || hi === null || hi === undefined) return [r, " (no interval: a report built before D-199)"];
  const nlo = p.normalised_lo, nhi = p.normalised_hi;
  const nb = nlo !== null && nlo !== undefined && nhi !== null && nhi !== undefined;
  if (lo <= 1 && 1 <= hi) {
    let tail = ` (95% CI ${lo.toFixed(3)}-${hi.toFixed(3)}`;   // D-215
    // D-253: a direct interval that includes 1 while the normalised one excludes it says both
    const nr = nb && !(nlo <= 1 && 1 <= nhi) ? rel(p.normalised) : null;
    if (nr) tail += `; normalised by ${chName} ${nr.slice(0, nr.lastIndexOf(" "))}, 95% CI ${nlo.toFixed(3)}-${nhi.toFixed(3)}`;
    return ["the same within measurement spread as", tail + ")"];
  }
  // D-240: a direct difference whose normalised interval includes 1 says so
  if (nb && nlo <= 1 && 1 <= nhi) return [r, ` (direct; normalised by ${chName} the same within spread)`];
  return [r, ""];
}

export function takeaway(t: Doc): string {
  const runs: Doc[] = t.runs;
  if (runs.length === 1) {
    const r = runs[0];
    return `${r.label} on tier ${t.tier}: OpenSearch takes ${fx(r.common.geomean)} ${t.ch_name}'s time over ${r.common.n} queries`;
  }
  const parts: string[] = [];
  for (const [x, y] of t.view_pairs) {
    const p = t.pairs.find((q: Doc) => q.x === x && q.y === y);
    const r = pairText(p || {}, t.ch_name);
    if (r) parts.push(`${runs[x].label} is ${r[0]} ${runs[y].label}${r[1]}`);
  }
  let s = `On tier ${t.tier}, ${parts.join("; ") || "the campaigns have no common query"}`;
  const fl = runs.filter((r) => r.failures.length);
  if (fl.length) {
    const kinds = sortStr([...new Set(fl.flatMap((r) => r.failures.flatMap((f: Doc) => (f.http || []).map((h: any) => pyStr(h)))))] as string[])
      .concat(fl.some((r) => r.failures.some((f: Doc) => !(f.http || []).length)) ? ["timeouts"] : []);
    const and = (xs: string[]) => (xs.length === 1 ? xs[0] : xs.slice(0, -1).join(", ") + " and " + xs[xs.length - 1]);
    const who = (rs: Doc[]) => (rs.length === runs.length ? "every campaign" : and(rs.map((r) => r.label)));
    // D-244: "timed executions" as the failed-executions card defines it; D-259: per test, the campaigns that had a
    // failed one in it (the serial_failures rows), so a test is never said to fail where it did not
    const tests = sortStr([...new Set(fl.flatMap((r) => r.failures.filter((f: Doc) => f.test).map((f: Doc) => pyStr(f.test))))] as string[]);
    const parts = tests.map((t) => `in ${t} on ${who(fl.filter((r) => r.failures.some((f: Doc) => pyStr(f.test) === t)))}`);
    const rest = fl.filter((r) => r.failures.some((f: Doc) => !f.test));
    if (rest.length) parts.push(`on ${who(rest)}`);
    s += `; timed executions failed ${and(parts)} (${kinds.map((k) => (/^[0-9]+$/.test(k) ? "HTTP " + k : k)).join(", ")})`;
  }
  return s;
}

function queryView(docs: Doc[], x: string, runs: Doc[]): Doc[] {
  return docs.map((d, i) => {
    const r = runs[i];
    const ob = (v: any): Doc => (isObj(v) ? v : {});
    const s1 = ob(pt(d, "TC-SER-01")[x]), s2 = ob(pt(d, "TC-SER-02")[x]);
    const e: Doc = {};
    for (const s of ["os", "ch"]) {
      const rs = ob(ob(s1[s]).rounds);
      const vals = rkeys(rs).map((k) => ob(rs[k]));
      e[s + "_p90"] = geo(vals.map((v) => v.p90));
      e[s + "_p99"] = geo(vals.map((v) => v.p99));
      e[s + "_max"] = geo(vals.map((v) => v.max));   // D-201
      e[s + "_n"] = vals.length ? vals.reduce((a, v) => a + Math.trunc(Number(v.n || 0)), 0) : null;
      e[s + "_errors"] = vals.length ? vals.reduce((a, v) => a + Math.trunc(Number(v.errors || 0)), 0) : null;
      e[s + "_exec"] = vals.length && vals.every((v) => Array.isArray(v.ms)) ? vals.map((v) => v.ms) : null;
      e[s + "_first"] = num(ob(s2[s]).geomean_ms);
    }
    const ex = (r.excluded.find((z: Doc) => z.qid === x) || {}).reason ?? null;
    const fs = r.failures.filter((f: Doc) => f.qid === x);
    e.timed = x in pt(d, "TC-SER-01");   // D-228
    e.left_out = ex;
    e.why = [...shortReasons(ex).filter((x) => !(fs.length && x === "failed executions")), ...fs.map(failShort)].join("; ") || null;
    return e;
  });
}

// ------------------------------------------------------------------ the comparison

function catDoc(docs: Doc[]): [Doc, string | null] {
  for (const d of docs) {
    const c = d.catalog || {};
    if (nonEmpty(c.categories)) return [c, "the reports"];
  }
  return [{ categories: {}, titles: {}, labels: {}, order: [] }, null];
}

// D-293, D-346: the queries whose ClickHouse text changed while both texts were timed (the decision of each), and the
// label of each form (obench.report.compare.CH_TEXT_DECISION, CH_FORM_LABEL)
const CH_TEXT_DECISION: Record<string, string> = {
  Q30: "D-293", Q32: "D-293", Q2: "D-346", Q4: "D-346", Q6: "D-346", Q27: "D-346", Q28: "D-346",
};
export const CH_TEXT_QUERIES = Object.keys(CH_TEXT_DECISION);
const CH_FORM_LABEL: Record<string, Record<string, string>> = {
  "D-293": { "D-293": "the text before D-293 (lower(Body) LIKE)", current: "the D-293 text (Body ILIKE)" },
  "D-346": { "D-346": "the text before D-346 (ORDER BY Timestamp)", current: "the D-346 text (the sort key's order)" },
};

// {qid: forms} of the ClickHouse texts of CH_TEXT_QUERIES a campaign's runs sent (campaign-report.json
// ch_text_forms); a report built before a revision (not in its ch_text_decisions; a report without that field covers
// D-293 only, one without ch_text_forms none) is read as runs that sent the revision's earlier form
export function chTextForms(doc: Doc): Record<string, string[]> {
  const f = doc.ch_text_forms;
  const isMap = !!f && typeof f === "object" && !Array.isArray(f);
  const out: Record<string, string[]> = isMap
    ? Object.fromEntries(Object.entries(f).map(([q, v]) => [q, [...((v as string[]) || [])]]))
    : {};
  const covered = new Set<string>((doc.ch_text_decisions as string[] | undefined) || (isMap ? ["D-293"] : []));
  for (const [q, dec] of Object.entries(CH_TEXT_DECISION)) if (!covered.has(dec)) out[q] = [dec];
  return out;
}

// {qid: reason} of the queries whose campaigns sent different ClickHouse texts (or one campaign both): out of the
// common set, row marked (obench.report.compare.ch_text_differs)
export function chTextDiffers(docs: Doc[], names: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const q of CH_TEXT_QUERIES) {
    const dec = CH_TEXT_DECISION[q];
    const fs = docs.map((d) => chTextForms(d)[q] || []);
    const known = new Set(fs.filter((f) => f.length).map((f) => JSON.stringify(f)));
    if (known.size > 1 || fs.some((f) => f.length > 1)) {
      out[q] = `ClickHouse text differs (${dec}): ` + names.map((n, i) => [n, fs[i]] as [string, string[]]).filter(([, f]) => f.length)
        .map(([n, f]) => `${n} sent ${f.map((x) => CH_FORM_LABEL[dec][x] || x).join(" and ")}`).join("; ");
    }
  }
  return out;
}

function tierCompare(docs: Doc[], names: string[]): Doc {
  let common: string[] | null = null;
  for (const d of docs) {
    const s = new Set<string>(ownSet(d));
    common = common === null ? [...s] : (common as string[]).filter((x: string) => s.has(x));
  }
  const differs = chTextDiffers(docs, names);     // D-293, D-346: not compared like for like, out of the common set
  const cm = [...new Set<string>(common || [])].filter((x) => !(x in differs)).sort(qkeyCmp);
  const runs = docs.map((d, i) => campaignEntry(d, names[i], cm));
  runLabels(runs).forEach(([lg, sh], i) => Object.assign(runs[i], { label: lg, short: sh, colour: i % SHAPES.length, shape: SHAPES[i % SHAPES.length] }));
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
  for (const [x, why] of Object.entries(differs)) warnings.push(`${x} left out of the common set: ${why}.`);
  if (!catSrc) warnings.push("No report carries the query categories: the level and use-case tables are left out.");
  if (runs.length > SHAPES.length) warnings.push(`More than ${SHAPES.length} campaigns in this tier: colours and markers repeat.`);
  const chs_ = sortStr([...new Set(docs.map((d) => String(d.ch_system || "ch")))]);
  const chName = chs_.join() === "cs" ? "ClickStack" : chs_.join() === "ch" ? "ClickHouse" : "ClickHouse or ClickStack";
  const vp = viewPairs(docs.length);
  const pair = (i: number, j: number, ids: string[]) => {
    const a = score(docs[i], ids), b = score(docs[j], ids);
    const p: Doc = { os: ratio(a.os_ms, b.os_ms), ch: ratio(a.ch_ms, b.ch_ms), normalised: ratio(a.geomean, b.geomean), n: ids.length };
    return { ...p, ...pairCi(docs[i], docs[j], ids, p) };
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
      view: vp.map(([x, y]) => pair(x, y, ids)),
    });
  }
  const allq = [...new Set([...docs.flatMap((d) => Object.entries(qrows(d)).filter(([, v]: [string, any]) => (v || {}).os_ms || (v || {}).ch_ms).map(([x]) => x)),
    ...runs.flatMap((r) => r.excluded.map((e: Doc) => e.qid))])].sort(qkeyCmp);   // D-228: untimed ones too
  const cset = new Set(cm);
  const queries = allq.map((x) => {
    const per = docs.map((d) => { const v = qrows(d)[x] || {}; return { os_ms: v.os_ms ?? null, ch_ms: v.ch_ms ?? null, ratio: v.geomean ?? null }; });
    return {
      id: x, title: (cat.titles || {})[x] || "", common: cset.has(x), unscored: (cat.unscored || {})[x] ?? null,   // D-218
      level: ((cat.categories || {})[x] || []).find((k: string) => k.startsWith("lvl")) ?? null,
      per_run: per, ch_spread: spread(per.map((p) => p.ch_ms)), os_spread: spread(per.map((p) => p.os_ms)),
      vs_ref: per.slice(1).map((p) => ({ os: ratio(p.os_ms, per[0].os_ms), ch: ratio(p.ch_ms, per[0].ch_ms), normalised: ratio(p.ratio, per[0].ratio) })),
      view: vp.map(([a, b]) => ratio(per[a].os_ms, per[b].os_ms)),
      detail: queryView(docs, x, runs),
      ...(x in differs ? { ch_text_differs: differs[x] } : {}),                    // D-293
    };
  });
  const chs = queries.filter((q) => q.common && q.ch_spread).map((q) => q.ch_spread as number);
  const cq = queries.filter((q) => q.common);
  const tails = docs.map((_, i) => {
    const ns = cq.map((q) => q.detail[i].os_n).filter((v: any) => v);
    return {
      ...Object.fromEntries(["p50", "p90", "p99"].map((k) => [k, geo(cq.map((q) => (k === "p50" ? q.per_run[i].os_ms : q.detail[i]["os_" + k])))])),
      max: geo(cq.map((q) => q.detail[i].os_max)), n_min: (ns.length ? Math.min(...ns) : 0) || null, n_max: (ns.length ? Math.max(...ns) : 0) || null,
    };
  });
  const uns: Doc = Object.fromEntries(queries.filter((q) => q.unscored).map((q) => [q.id, q.unscored]));
  runs.forEach((r, i) => {          // D-218: own set + left out + not scored by design = the queries timed
    r.unscored = queries.filter((q) => q.unscored && (q.per_run[i].os_ms || q.per_run[i].ch_ms)).map((q) => q.id);
    r.accounted = r.own.n + r.excluded.length + r.unscored.length;
    // D-225: as compare.py: checked by TC-VAL-01, timed by TC-SER-01, the left-out ones never timed
    r.checked = (r.val01.find((v: Doc) => v.checked !== null && v.checked !== undefined) || {}).checked ?? null;
    r.timed_n = r.timed.length;
    r.untimed = r.excluded.map((e: Doc) => e.qid).filter((q: string) => !r.timed.includes(q));
  });
  const out: Doc = {
    tier: tierOf(docs[0]), common: { ids: cm, n: cm.length }, runs, pairs, categories: cats, queries, warnings, unscored: uns, index_settings_diff: indexDiff(runs), cluster_settings_diff: clusterSettingsDiff(runs), cluster_settings_same: clusterSettingsSame(runs),
    ch_spread_geomean: geo(chs), ch_spread_max: chs.length ? Math.max(...chs) : null,
    ch_name: chName, ch_short: chName === "ClickStack" ? "CS" : "CH", view_pairs: vp, tails,
  };
  out.takeaway = takeaway(out);
  const one = runs.filter((r) => r.rounds === 1).map((r) => r.name);
  out.spread_note = one.length && runs.length > 1
    ? (one.length === runs.length ? "Run-to-run spread is not measured (one round each): " : `Run-to-run spread is not measured for ${one.join(", ")} (one round): `)
      + "every interval covers the sampling within a round only."
    : null;
  return out;
}

// D-199: the sampling variance of log(one query's figure), as compare.py _q_var
function qVar(doc: Doc, x: string, kind: string): number | null {
  const R = roundsOf(doc);
  let sds: any[] | null;
  if (kind === "ratio") {
    const sd = (queriesOf(doc)[x] || {}).per_stack_log_sd;
    sds = Array.isArray(sd) && sd.length === R ? sd : null;
  } else {
    const ob = (v: any): Doc => (isObj(v) ? v : {});
    const rs = ob(ob(ob(pt(doc, "TC-SER-01")[x]).os).rounds);
    sds = rkeys(rs).map((k) => ob(rs[k]).p50_log_sd);
    if (sds.length !== R) sds = null;
  }
  if (!sds || !sds.length || !sds.every((v) => num(v) !== null)) return null;
  return sds.reduce((a, v) => a + v * v, 0) / (R * R);
}

// D-199: 95% intervals of a pair's direct and normalised ratios, as compare.py pair_ci
function pairCi(dx: Doc, dy: Doc, idsIn: string[], p: Doc): Doc {
  const qx = queriesOf(dx), qy = queriesOf(dy);
  const ids = idsIn.filter((x) => (qx[x] || {}).geomean && (qy[x] || {}).geomean);
  const out: Doc = {};
  for (const [f, kind] of [["os", "os"], ["normalised", "ratio"]]) {
    const vs = ids.map((x) => [qVar(dx, x, kind), qVar(dy, x, kind)]);
    let lo: number | null = null, hi: number | null = null;
    if (ids.length && p[f] && vs.every(([a, b]) => a !== null && b !== null)) {
      let s = 0;
      for (const [a, b] of vs) s += (a as number) + (b as number);
      const se = Math.sqrt(s) / ids.length;
      lo = p[f] * Math.exp(-Z95 * se);
      hi = p[f] * Math.exp(Z95 * se);
    }
    out[f + "_lo"] = lo;
    out[f + "_hi"] = hi;
  }
  return out;
}

export const METHOD = "Common set: the queries every compared campaign of the tier scored. OS/CH: the geometric mean over the "
  + "set of each query's OpenSearch hot median over ClickHouse's (a campaign with several rounds: the geometric "
  + "mean over its rounds). 95% CI: normal approximation from each round's spread of the log bootstrap ratios "
  + "(per_stack_log_sd); it covers the sampling within each round only, not the stack-to-stack spread, which the "
  + "per-round figures show. OpenSearch X / OpenSearch Y: the geometric mean of X's OpenSearch hot medians over "
  + "Y's, the direct comparison of the two OpenSearch flavours on their own stacks. Normalised by ClickHouse: "
  + "X's OS/CH ratio over Y's, which takes out the difference between the two stacks that ClickHouse, the same "
  + "on both, measures. Campaign vs campaign, 95% CI (D-199): normal approximation over the queries both scored, "
  + "from each query's bootstrap spread of its OpenSearch median (p50_log_sd, the direct ratio) or of its OS/CH "
  + "ratio (per_stack_log_sd, the normalised one); within-round sampling only, not run-to-run spread. A "
  + "difference is stated only when its interval excludes 1 (bounds to three decimals, D-215). Not scored by "
  + "design (D-180, D-218): the catalog's request-path reference Q0 and any other `scored: false` query, beside "
  + "the scored queries and in no score. ClickStack "
  + "across campaigns (D-211): the geometric mean of the stacks' ClickStack medians, each campaign's own stack; "
  + "a query OpenSearch never answered keeps its ClickStack medians and stays out of every score. Tails (D-201): the p99 from 100 timed "
  + "executions, the p90 from 10, else the largest of the n. Cost (D-200, D-222): list-price estimates of "
  + "instance hours, from the first unit start to the last unit end of the round, at the on-demand list prices "
  + "of the run's env.json (the repository's constants in infra/deploy/topologies.yaml); storage (gp3), data "
  + "transfer, S3 and the stack's time outside the units are not in it; an external OpenSearch domain is not "
  + "ours and is shown apart. Load times (D-226): time to queryable is polled every second once the unit's whole "
  + "load has ended, so a target already complete at the first poll has an upper bound; time to settled is read "
  + "by a watch that starts when the load unit ends and polls every 5 s, so a target already settled then shows "
  + "only when the watch began.";

// D-309: the workloads of the campaigns (campaign-report.json `workload.id`; W1 when absent), sorted
export function workloadsOf(docs: Doc[]): string[] {
  return [...new Set(docs.map((d) => String(d?.workload?.id || "w1")))].sort();
}

export function compare(docs: Doc[], names?: string[]): Doc {
  const wl = workloadsOf(docs);
  if (wl.length > 1) throw new Error(`campaigns of workloads ${wl.join(", ")} cannot be compared on one page`);
  const nm = names || docs.map((d) => campaignName(d));
  const tiers = new Map<string, [Doc[], string[]]>();
  docs.forEach((d, i) => {
    const t = tierOf(d);
    if (!tiers.has(t)) tiers.set(t, [[], []]);
    tiers.get(t)![0].push(d);
    tiers.get(t)![1].push(nm[i]);
  });
  return { version: 2, campaigns: nm, tiers: [...tiers.values()].map(([d, n]) => tierCompare(d, n)), method: METHOD };
}

// Unique names, as compare.py unique_names() (D-206): a campaign is named by its name within its tier; only the same
// campaign and tier given twice gets " (2)", " (3)" by its place among that tier's runs.
export function uniqueNames(ns: string[], tiers?: string[]): string[] {
  const seen: Record<string, number> = {};
  return ns.map((n, i) => {
    const k = JSON.stringify([n, tiers ? tiers[i] : ""]);
    seen[k] = (seen[k] || 0) + 1;
    return seen[k] === 1 ? n : `${n} (${seen[k]})`;
  });
}

// ------------------------------------------------------------------ the page (D-197)

export function titleOf(model: Doc): string {
  return "Comparison: " + [...new Set(model.campaigns)].join(", ");
}

// JSON inside <script type="application/json">: no "<" at all, so nothing in it can close or open a tag
export const scriptJson = (v: any) => JSON.stringify(v).replace(/</g, "\\u003c");

// The self-contained page the Download button saves, the same page `obench report --compare` writes (compare.py
// page()): the stylesheet, the rendered view, the model as JSON and the renderer (compare-view.js) inline, so the
// linked hover, the table switch and the detail panel work in the saved file too. It is a file the reader opens
// locally; the dashboard itself never renders it (its CSP has no inline script).
export function pageHtml(model: Doc, css: string, viewJs: string, body = ""): string {
  const title = titleOf(model);
  return `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${escHtml(title)}</title><style>${css}</style></head>`
    + `<body class="cmpd-page"><main class="cmpd" id="cmpd">${body}</main><script type="application/json" id="cmpd-model">${scriptJson(model)}</script>`
    + `<script type="module">${viewJs}\n${BOOT}</script></body></html>`;
}

export const BOOT = 'const root = document.getElementById("cmpd"); const model = JSON.parse(document.getElementById("cmpd-model").textContent); '
  + 'if (!root.querySelector(".cmpd-in")) root.innerHTML = renderCompare(model); attachCompare(root, model);';

const escHtml = (s: any) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#x27;");

// The selection in the URL hash: `cmp=<id>,<id>` beside the dashboard's own `c=` and `view=` (D-189).
export function compareFromHash(hash: string): string[] {
  const m = /[#&]cmp=([a-z0-9,-]{1,800})/.exec(hash);
  return m ? m[1].split(",").filter((x) => /^[a-z0-9][a-z0-9-]{0,39}$/.test(x)) : [];
}

export function hashWithCompare(hash: string, ids: string[]): string {
  const parts = hash.replace(/^#/, "").split("&").filter((p) => p && !p.startsWith("cmp=") && !p.startsWith("view="));
  return "#" + [...parts, "view=compare", ...(ids.length ? [`cmp=${ids.join(",")}`] : [])].join("&");
}
