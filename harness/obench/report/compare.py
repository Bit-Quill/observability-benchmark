# SPDX-License-Identifier: Apache-2.0
"""D-189: one concise comparison of several campaigns (OpenSearch versions and flavours), from their
campaign-report.json files.

    obench report --compare <campaign-report.json or report dir>... --out <dir>

writes <dir>/compare.html (self-contained, the concise view's style) and <dir>/compare.json (every number of the
page). Mission Control's Compare view (mission-control/src/compare.ts) computes the same numbers from the same
published files; tests/fixtures/compare/ holds the shared fixtures and the expected compare.json that both sides are
tested against.

Runs are grouped by dataset tier. Per tier, with the campaigns in the order given (the first is the reference):

- the common set: the queries every compared campaign of the tier scored (each campaign's own common set, D-114,
  intersected);
- per campaign: its flavour (OS version, ours or external, dedicated cluster managers or not, region and AZ IDs, from
  the identity block D-188, else the hardware record), code tree and plan, the headline OS/CH geometric mean over the
  common set with a 95% CI and over its own set (its published headline);
- flavour ratios over the common set, overall, per level and per use case: the geometric mean of OpenSearch's hot
  medians of campaign X over that of campaign Y ("OpenSearch X / OpenSearch Y"), and the same normalised by each
  campaign's own ClickHouse, the ratio of their OS/CH ratios;
- per query: each campaign's OpenSearch and ClickHouse hot medians and OS/CH ratio, ClickHouse's spread across the
  campaigns (ClickHouse is each stack's control, so its spread is the stack and region noise), and the ratios;
- first-run headline (TC-SER-02), load rate per system (TC-ING-01), the driver floors (TC-CAL-01, TC-CAL-02), the
  queries each campaign left out with the reason, and each round's identity block;
- warnings: dataset manifests that differ within a tier, campaigns on different code trees or plans, and campaigns
  whose reports lack a field the comparison needs.

CI of a headline over a query set: the per-query bootstrap replicates are not in campaign-report.json, so the CI uses
each round's standard deviation of the log of every query's bootstrap ratios (`per_stack_log_sd`, D-189) and the
normal approximation: the log headline is the mean over the rounds of the mean over the queries of the log ratios,
whose variance is the sum of the per-query variances over (rounds x queries) squared (the queries and rounds are
bootstrapped independently). A report built before D-189 has no such field: its CI is shown as not available.

Every number comes from the files; no host name, instance id or address is read into the page except the identity
block's endpoint and domain ARN, as the concise view shows them (D-188).
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from html import escape

Z95 = 1.959963984540054
FILE_HTML, FILE_JSON = "compare.html", "compare.json"
VERSION = 1


# ------------------------------------------------------------------ helpers (mirrored in mission-control/src/compare.ts)

def qkey(q: str):
    m = re.match(r"^([A-Z]+)(\d+)$", q)
    return (m.group(1), int(m.group(2))) if m else (q, 0)


def geo(vals):
    v = [x for x in vals if isinstance(x, (int, float)) and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def ratio(a, b):
    return a / b if a and b else None


def spread(vals):
    v = [x for x in vals if isinstance(x, (int, float)) and x > 0]
    return max(v) / min(v) if len(v) > 1 else None


def load(path: str) -> dict:
    """A campaign-report.json, given as the file or the report directory that holds it."""
    p = os.path.join(path, "campaign-report.json") if os.path.isdir(path) else path
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def campaign_name(doc: dict, fallback: str = "") -> str:
    for r in doc.get("runs") or []:
        n = (r.get("record") or {}).get("name")
        if n:
            return str(n)
    return fallback or "campaign"


def tier_of(doc: dict) -> str:
    ds = sorted(((doc.get("systems") or {}).get("datasets") or {}))
    return "+".join(ds) if ds else "unknown"


def _masters_yes(text) -> bool | None:
    if text is None:
        return None
    t = str(text).strip().lower()
    return not (t.startswith("none") or t.startswith("no ") or t in ("", "no", "0"))


def flavour(doc: dict) -> dict:
    """The flavour of a campaign's OpenSearch: version, ours or external, dedicated cluster managers, region and AZ
    IDs, from the identity blocks of its rounds (D-188), else from its hardware and versions records."""
    sysd = doc.get("systems") or {}
    ids, hw, vers = sysd.get("os_identity") or {}, sysd.get("hardware") or {}, sysd.get("versions") or {}
    runs = [r.get("run_id") for r in doc.get("runs") or []]
    osv, ext, mgr, reg, az, src = [], [], [], [], [], []
    for rid in runs:
        i, h, v = ids.get(rid) or {}, hw.get(rid) or {}, vers.get(rid) or {}
        osv.append(i.get("os_version") or v.get("os_version_number"))
        e = i.get("external")
        if e is None:
            e = str(h.get("topology") or "").endswith("-extos") or bool((h.get("os") or {}).get("external"))
        ext.append(bool(e))
        m = _masters_yes(i.get("masters")) if i else None
        if m is None:
            m = bool(((h.get("os") or {}).get("masters") or {}).get("count"))
        mgr.append(m)
        reg.append(i.get("region") or h.get("region"))
        az.append(i.get("az_id") or h.get("az_id"))
        src.append("identity block" if i else "hardware record")
    one = lambda xs: sorted({str(x) for x in xs if x is not None})
    f = {"os_version": ", ".join(one(osv)) or "n/a", "external": any(ext), "dedicated_managers": all(mgr) if mgr else None,
         "mixed": len(set(ext)) > 1 or len(set(mgr)) > 1, "region": ", ".join(one(reg)) or "n/a",
         "az_ids": one(az), "source": ", ".join(one(src)) or "n/a"}
    f["label"] = flavour_label(f)
    return f


def flavour_label(f: dict) -> str:
    return "OS %s, %s, %s; %s %s" % (
        f["os_version"], "external domain" if f["external"] else "our domain",
        "dedicated cluster managers" if f["dedicated_managers"] else "no dedicated cluster managers",
        f["region"], "/".join(f["az_ids"]) or "n/a")


# ------------------------------------------------------------------ reasons (mirrored in compare.ts)

NAME = {"os": "OS-OPT", "ch": "CH"}


def _plain(reason: str):
    r = re.sub(r"^answer gate: ", "", reason or "")
    m = re.search(r"G-20: empty answers in (\d+) of (\d+)", r)
    if m:
        return int(m.group(1)), int(m.group(2))
    if "mismatch" in r:
        return "The two systems return different answers (TC-VAL-01)."
    if "G-13" in r:
        return "The OS-OPT answer hits a PPL result-size or join limit (G-13)."
    m = re.search(r"execution failed: (os|ch) error", r)
    if m:
        return "%s returns an error for this query as written (TC-VAL-01)." % NAME[m.group(1)]
    if r.startswith("failed executions in a serial latency unit"):
        return "Failed executions in a serial latency unit (D-184)."
    return r


def reason(per_run: list) -> str:
    """Why a campaign left a query out (its exclusion row: one reason per round), as the concise view words it."""
    hit = [(i + 1, _plain(x)) for i, x in enumerate(per_run or []) if x]
    if not hit:
        return "Not kept by every round's answer gate."
    g20 = [p for _, p in hit if isinstance(p, tuple)]
    parts = []
    if g20:
        ks = sorted({k for k, _ in g20})
        parts.append("Too many empty answers: %s of %d literal sets returned no rows (G-20, limit 25%%)." % (
            str(ks[0]) if len(ks) == 1 else "%d-%d" % (ks[0], ks[-1]), g20[0][1]))
    seen = []
    for _, p in hit:
        if isinstance(p, str) and p not in seen:
            seen.append(p)
    txt = " ".join(parts + seen)
    if len(hit) < len(per_run):
        rs = [r for r, _ in hit]
        txt += " (%s %s)" % ("round" if len(rs) == 1 else "rounds", ", ".join(str(r) for r in rs))
    return txt


def serial_failure_text(s: dict) -> str:
    kinds = ", ".join("%s %s" % (v, k) for k, v in sorted((s.get("kinds") or {}).items()))
    return "%s %s round %s: %s of %s executions failed%s%s%s" % (
        NAME.get(s.get("system"), s.get("system")), s.get("test"), s.get("round"), s.get("failed"), s.get("total"),
        (" (%s)" % kinds) if kinds else "", ("; " + "; ".join(s.get("reasons") or [])) if s.get("reasons") else "",
        ("; over-limit probe %s" % s["probe"]) if s.get("probe") else "")


# ------------------------------------------------------------------ one campaign

def _queries(doc):
    return (doc.get("merged") or {}).get("queries") or {}


def own_set(doc) -> list:
    return list(((doc.get("merged") or {}).get("common") or {}).get("ids") or [])


def rounds_of(doc) -> int:
    return len(((doc.get("merged") or {}).get("overall") or {}).get("per_stack") or []) or 1


def score(doc, ids) -> dict:
    """The campaign's OS/CH geometric mean over the queries ids, with OpenSearch's and ClickHouse's geometric mean
    hot medians, and a 95% CI by the normal approximation over the per-round log bootstrap SDs (None when a report
    lacks them)."""
    q = _queries(doc)
    ids = [x for x in ids if (q.get(x) or {}).get("geomean")]
    out = {"n": len(ids), "geomean": geo([q[x]["geomean"] for x in ids]), "os_ms": geo([q[x].get("os_ms") for x in ids]),
           "ch_ms": geo([q[x].get("ch_ms") for x in ids]), "lo": None, "hi": None}
    R = rounds_of(doc)
    sds = [q[x].get("per_stack_log_sd") for x in ids]
    if ids and out["geomean"] and all(isinstance(s, list) and len(s) == R and all(
            isinstance(v, (int, float)) for v in s) for s in sds):
        se = math.sqrt(sum(v * v for s in sds for v in s)) / (R * len(ids))
        out["lo"], out["hi"] = out["geomean"] * math.exp(-Z95 * se), out["geomean"] * math.exp(Z95 * se)
    return out


def first_run(doc, ids) -> dict:
    pt = (((doc.get("tests") or {}).get("per_test") or {}).get("TC-SER-02")) or {}
    r = [ratio(((pt.get(x) or {}).get("os") or {}).get("geomean_ms"), ((pt.get(x) or {}).get("ch") or {}).get("geomean_ms"))
         for x in ids]
    r = [x for x in r if x]
    return {"geomean": geo(r), "n": len(r)}


def floors(doc) -> dict:
    pt = ((doc.get("tests") or {}).get("per_test") or {})
    c1, c2 = pt.get("TC-CAL-01") or {}, pt.get("TC-CAL-02") or {}
    out = {"cal01": {s: (c1.get(s) or {}).get("geomean_p50") for s in ("os", "ch")}, "cal02": {}}
    for s in ("os", "ch"):
        d = (c2.get(s) or {}).get("differences")
        if d is None:
            rs = (c2.get(s) or {}).get("rounds") or {}
            d = (rs.get(sorted(rs)[0]) or {}).get("differences") if rs else None
        out["cal02"][s] = {k: d.get(k) for k in ("engine_minus_frontend_p50_ms", "pull_unique_minus_engine_p50_ms",
                                                 "pull_same_minus_engine_p50_ms")} if d else None
    return out


IDENT_KEYS = ("system", "external", "endpoint", "region", "domain_name", "arn", "arn_source", "os_version",
              "os_engine_version", "data_nodes", "masters", "topology_source", "az_id", "az_choice", "ch_versions")


def identities(doc) -> list:
    sysd = doc.get("systems") or {}
    ids, vers, hw = sysd.get("os_identity") or {}, sysd.get("versions") or {}, sysd.get("hardware") or {}
    out = []
    for r in doc.get("runs") or []:
        rid = r.get("run_id")
        i = ids.get(rid)
        if i:
            e = {k: i.get(k) for k in IDENT_KEYS}
        else:              # a report built before D-188: what the versions and hardware records say
            v, h = vers.get(rid) or {}, hw.get(rid) or {}
            ms = (h.get("os") or {}).get("masters") or {}
            e = {k: None for k in IDENT_KEYS}
            e.update({"os_version": v.get("os_version_number"), "os_engine_version": v.get("os_engine_version"),
                      "region": h.get("region"), "az_id": h.get("az_id"), "ch_versions": v.get("ch_versions"),
                      "data_nodes": "%s x %s" % ((h.get("os") or {}).get("count"), (h.get("os") or {}).get(
                          "instance_type")) if h.get("os") else None,
                      "masters": ("%s x %s" % (ms.get("count"), ms.get("instance_type"))) if ms.get("count") else None,
                      "endpoint": "not recorded (report built before D-188)"})
        e["run"] = rid
        e["round"] = (r.get("rounds") or [None])[0]
        out.append(e)
    return out


def campaign_entry(doc: dict, name: str, common: list) -> dict:
    mg = doc.get("merged") or {}
    o = mg.get("overall") or {}
    own = own_set(doc)
    ing = mg.get("ingest") or {}
    recs = [r.get("record") or {} for r in doc.get("runs") or []]
    plans = [r.get("plan") or {} for r in doc.get("runs") or []]
    sc_own = score(doc, own)
    q = _queries(doc)
    return {
        "name": name, "tier": tier_of(doc), "flavour": flavour(doc), "rounds": rounds_of(doc),
        "code_trees": sorted({str(r.get("code_hash"))[:12] for r in recs if r.get("code_hash")}),
        "plans": sorted({"%s %s" % (p.get("name"), str(p.get("hash") or "")[:12]) for p in plans if p.get("name")}),
        "tests_ran": list((doc.get("tests") or {}).get("tests_ran") or []),
        "manifest": [((doc.get("systems") or {}).get("datasets") or {}).get(t, {}).get("manifest_sha256")
                     for t in sorted(((doc.get("systems") or {}).get("datasets") or {}))],
        "common": score(doc, common), "own": dict(sc_own, published=o.get("geomean"), per_round=o.get("per_stack") or [],
                                                  per_round_ci=o.get("per_stack_ci") or []),
        "first_run": {"common": first_run(doc, common), "own": first_run(doc, own)},
        "load": {s: (ing.get(s) or {}).get("mean") for s in ("os", "ch")},
        "floors": floors(doc),
        "excluded": [{"qid": e["qid"], "reason": reason(e.get("per_run"))} for e in doc.get("exclusions") or []],
        "serial_failures": [{"qid": s.get("query"), "text": serial_failure_text(s)} for s in doc.get("serial_failures") or []],
        "identity": identities(doc),
        "missing": [k for k, ok in (("per-query bootstrap spread (per_stack_log_sd)",
                                     all(isinstance((v or {}).get("per_stack_log_sd"), list) for v in q.values())),
                                    ("catalog categories", bool((doc.get("catalog") or {}).get("categories"))),
                                    ("plan", any(plans)), ("identity block (D-188)",
                                                           bool((doc.get("systems") or {}).get("os_identity"))))
                    if not ok],
    }


# ------------------------------------------------------------------ the comparison

def _cat_doc(docs):
    """The categories, titles and labels of the queries: from the first report that carries them (D-189)."""
    for d in docs:
        c = d.get("catalog") or {}
        if c.get("categories"):
            return c, "the reports"
    return {"categories": {}, "titles": {}, "labels": {}, "order": []}, None


def tier_compare(docs: list, names: list) -> dict:
    common = None
    for d in docs:
        s = set(own_set(d))
        common = s if common is None else common & s
    common = sorted(common or (), key=qkey)
    runs = [campaign_entry(d, n, common) for d, n in zip(docs, names)]
    cat, cat_src = _cat_doc(docs)
    warnings = []
    man = {m for r in runs for m in r["manifest"] if m}
    if len(man) > 1:
        warnings.append("The dataset manifests differ in this tier (%s): the campaigns did not load the same data."
                        % ", ".join(sorted(x[:12] for x in man)))
    trees = {t for r in runs for t in r["code_trees"]}
    if len(trees) > 1:
        warnings.append("The campaigns ran different code trees (%s): differences in the harness, plans or query "
                        "texts between them can move the numbers." % ", ".join(
                            "%s: %s" % (r["name"], "/".join(r["code_trees"]) or "n/a") for r in runs))
    plans = {p for r in runs for p in r["plans"]}
    if len(plans) > 1:
        warnings.append("The campaigns ran different plans: %s." % "; ".join(
            "%s: %s" % (r["name"], ", ".join(r["plans"]) or "n/a") for r in runs))
    if len({tuple(sorted(r["tests_ran"])) for r in runs}) > 1:
        ref = set(runs[0]["tests_ran"])
        warnings.append("The campaigns ran different tests than the reference %s: %s." % (runs[0]["name"], "; ".join(
            "%s %s" % (r["name"], ", ".join(["+" + t for t in r["tests_ran"] if t not in ref] +
                                           ["-" + t for t in runs[0]["tests_ran"] if t not in r["tests_ran"]]))
            for r in runs[1:] if set(r["tests_ran"]) != ref)))
    for r in runs:
        if r["flavour"]["mixed"]:
            warnings.append("%s: its rounds ran on different OpenSearch flavours." % r["name"])
        if r["missing"]:
            warnings.append("%s: its campaign-report.json lacks %s (built before D-189 or D-188); rebuild its merged "
                            "report for the full comparison." % (r["name"], ", ".join(r["missing"])))
    if not cat_src:
        warnings.append("No report carries the query categories: the level and use-case tables are left out.")

    def pair(i, j, ids):
        a, b = score(docs[i], ids), score(docs[j], ids)
        return {"os": ratio(a["os_ms"], b["os_ms"]), "ch": ratio(a["ch_ms"], b["ch_ms"]),
                "normalised": ratio(a["geomean"], b["geomean"]), "n": len(ids)}

    pairs = [dict(pair(i, j, common), x=i, y=j) for i in range(len(docs)) for j in range(i)]
    labels = cat.get("labels") or {}
    cats = []
    for k in [k for k in cat.get("order") or [] if k in labels] or list(labels):   # the catalog's report order
        ids = [x for x in common if k in ((cat.get("categories") or {}).get(x) or [])]
        if not ids:
            continue
        cats.append({"key": k, "label": labels[k], "n": len(ids),
                     "per_run": [{f: score(d, ids)[f] for f in ("geomean", "os_ms", "ch_ms")} for d in docs],
                     "vs_ref": [pair(i, 0, ids) for i in range(1, len(docs))]})
    allq = sorted({x for d in docs for x, v in _queries(d).items() if (v or {}).get("os_ms") or (v or {}).get("ch_ms")},
                  key=qkey)
    cset = set(common)
    queries = []
    for x in allq:
        per = [{f: (_queries(d).get(x) or {}).get(g) for f, g in (("os_ms", "os_ms"), ("ch_ms", "ch_ms"),
                                                                    ("ratio", "geomean"))} for d in docs]
        queries.append({"id": x, "title": (cat.get("titles") or {}).get(x) or "", "common": x in cset,
                        "level": next((k for k in ((cat.get("categories") or {}).get(x) or []) if k.startswith("lvl")),
                                      None),
                        "per_run": per, "ch_spread": spread([p["ch_ms"] for p in per]),
                        "os_spread": spread([p["os_ms"] for p in per]),
                        "vs_ref": [{"os": ratio(per[i]["os_ms"], per[0]["os_ms"]),
                                    "ch": ratio(per[i]["ch_ms"], per[0]["ch_ms"]),
                                    "normalised": ratio(per[i]["ratio"], per[0]["ratio"])} for i in range(1, len(docs))]})
    chs = [q["ch_spread"] for q in queries if q["common"] and q["ch_spread"]]
    return {"tier": tier_of(docs[0]), "common": {"ids": common, "n": len(common)}, "runs": runs, "pairs": pairs,
            "categories": cats, "queries": queries, "warnings": warnings,
            "ch_spread_geomean": geo(chs), "ch_spread_max": max(chs) if chs else None}


def compare(docs: list, names: list | None = None) -> dict:
    names = list(names or [campaign_name(d) for d in docs])
    tiers, order = {}, []
    for d, n in zip(docs, names):
        t = tier_of(d)
        if t not in tiers:
            tiers[t] = ([], [])
            order.append(t)
        tiers[t][0].append(d)
        tiers[t][1].append(n)
    return {"version": VERSION, "campaigns": names, "tiers": [tier_compare(*tiers[t]) for t in order],
            "method": METHOD}


METHOD = ("Common set: the queries every compared campaign of the tier scored. OS/CH: the geometric mean over the "
          "set of each query's OpenSearch hot median over ClickHouse's (a campaign with several rounds: the geometric "
          "mean over its rounds). 95% CI: normal approximation from each round's spread of the log bootstrap ratios "
          "(per_stack_log_sd); it covers the sampling within each round only, not the stack-to-stack spread, which the "
          "per-round figures show. OpenSearch X / OpenSearch Y: the geometric mean of X's OpenSearch hot medians over "
          "Y's, the direct comparison of the two OpenSearch flavours on their own stacks. Normalised by ClickHouse: "
          "X's OS/CH ratio over Y's, which takes out the difference between the two stacks that ClickHouse, the same "
          "on both, measures.")


# ------------------------------------------------------------------ HTML

CSS = r"""
main.cv{max-width:1240px;margin:0 auto;padding:4px 32px 72px}.cv h2{font-size:19px}.cv h3{font-size:14px;margin:16px 0 4px}
.mut{color:var(--muted)}.sm{font-size:12px}.bad{color:var(--bad)}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;
white-space:nowrap}table.cmp td,table.cmp th{padding:2px 7px;vertical-align:top}table.cmp th{font-weight:600}
tr.grp td{background:var(--code);font-weight:600;font-size:12px}tr.dim td{color:var(--muted)}.warn{background:var(--warn-bg);
border-left:3px solid var(--warn-bd);padding:4px 10px;margin:6px 0}.kp{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}
.kp .k{flex:1 1 220px;border:1px solid var(--border);border-radius:6px;padding:6px 10px;background:var(--panel)}
.kp .v{font-size:20px;font-weight:700;font-variant-numeric:tabular-nums}.kp .l{font-size:12px;color:var(--muted)}
table.kv th{width:150px;font-weight:500;text-align:left}table.kv td,table.kv th{padding:2px 6px;vertical-align:top}
"""


def _x(v, nd=2):
    return "-" if v is None else "%.*f\u00d7" % (nd, v)


def _ms(x):
    if x is None:
        return "-"
    return "{:,.0f}".format(x) if x >= 100 else ("%.1f" % x if x >= 1 else "%.2f" % x)


def _n(x):
    return "-" if x is None else "{:,.0f}".format(x)


def _ci(s):
    if not s or s.get("geomean") is None:
        return "-"
    return "%s [%s, %s]" % (_x(s["geomean"]), "%.2f" % s["lo"] if s.get("lo") else "n/a",
                            "%.2f" % s["hi"] if s.get("hi") else "n/a")


def _tbl(head, rows, cls="cmp"):
    return '<table class="%s"><tr>%s</tr>%s</table>' % (cls, "".join(head), "".join(rows))


def _th(t, n=False):
    return '<th%s>%s</th>' % (' class="n"' if n else "", t)


def _td(t, n=False):
    return '<td%s>%s</td>' % (' class="n"' if n else "", t)


def tier_html(t: dict) -> str:
    runs = t["runs"]
    nm = [escape(r["name"]) for r in runs]
    out = ['<h2 id="tier-%s">Tier %s: %d campaign%s</h2>' % (escape(t["tier"]), escape(t["tier"]), len(runs),
                                                            "" if len(runs) == 1 else "s")]
    out += ['<div class="warn">%s</div>' % escape(w) for w in t["warnings"]]
    out.append('<p class="sm">Common set: <b>%d queries</b> every campaign of this tier scored: %s. Reference: '
               '<b>%s</b> (the first).</p>' % (t["common"]["n"], escape(", ".join(t["common"]["ids"])), nm[0]))
    rows = []
    for r, n in zip(runs, nm):
        rows.append("<tr>%s</tr>" % "".join([
            _td("<b>%s</b>" % n), _td(escape(r["flavour"]["label"])), _td("%d" % r["rounds"], True),
            _td(escape(", ".join(r["code_trees"]) or "n/a") + "<br><span class=\"mut sm\">%s</span>" % escape(
                ", ".join(r["plans"]) or "plan not recorded")),
            _td("%s<br><span class=\"mut sm\">%d queries</span>" % (_ci(r["common"]), r["common"]["n"]), True),
            _td("%s<br><span class=\"mut sm\">%d queries; per round %s</span>" % (
                _ci(r["own"]), r["own"]["n"], " / ".join("%.2f" % x for x in r["own"]["per_round"] if x)), True),
            _td(_ms(r["common"]["os_ms"]), True), _td(_ms(r["common"]["ch_ms"]), True)]))
    out.append("<h3>Campaigns</h3>" + _tbl([_th("campaign"), _th("flavour"), _th("rounds", True), _th("code tree, plan"),
                                            _th("OS/CH, common set, 95% CI", True), _th("OS/CH, own set", True),
                                            _th("OS ms (geo, common)", True), _th("CH ms (geo, common)", True)], rows))
    if t["pairs"]:
        rows = ["<tr>%s</tr>" % "".join([_td("%s / %s" % (nm[p["x"]], nm[p["y"]])), _td(_x(p["os"], 3), True),
                                         _td(_x(p["normalised"], 3), True), _td(_x(p["ch"], 3), True)])
                for p in t["pairs"]]
        out.append("<h3>Flavour ratios over the common set (%d queries)</h3><p class=\"mut sm\">OpenSearch X / "
                   "OpenSearch Y: X's OpenSearch hot medians over Y's (geometric mean); below 1 means X is faster. "
                   "Normalised by ClickHouse: X's OS/CH ratio over Y's, which takes out what differs between the two "
                   "stacks as ClickHouse measures it. ClickHouse X / Y: the stacks' own difference (the control)."
                   "</p>" % t["common"]["n"] + _tbl([_th("X / Y"), _th("OpenSearch X / OpenSearch Y", True),
                                                      _th("normalised by ClickHouse", True),
                                                      _th("ClickHouse X / Y", True)], rows))
    if t["categories"] and len(runs) > 1:
        head = [_th("category"), _th("n", True)] + [_th("%s OS/CH" % n, True) for n in nm] + sum(
            ([_th("OS %s / %s" % (n, nm[0]), True), _th("normalised", True)] for n in nm[1:]), [])
        rows = ["<tr>%s</tr>" % "".join([_td(escape(c["label"])), _td("%d" % c["n"], True)] +
                                        [_td(_x(p["geomean"]), True) for p in c["per_run"]] +
                                        sum(([_td(_x(v["os"], 3), True), _td(_x(v["normalised"], 3), True)]
                                             for v in c["vs_ref"]), [])) for c in t["categories"]]
        out.append("<h3>Per level and use case (common set)</h3><p class=\"mut sm\">Levels partition the queries; use "
                   "cases overlap.</p>" + _tbl(head, rows))
    head = [_th("query"), _th("title")] + [_th("%s OS ms" % n, True) for n in nm] + [_th("%s CH ms" % n, True)
                                                                                    for n in nm] + \
        [_th("CH spread", True)] + [_th("%s OS/CH" % n, True) for n in nm] + sum(
            ([_th("OS %s / %s" % (n, nm[0]), True), _th("normalised", True)] for n in nm[1:]), [])
    rows = []
    for q in t["queries"]:
        rows.append('<tr%s>%s</tr>' % ("" if q["common"] else ' class="dim"', "".join(
            [_td("<code>%s</code>" % escape(q["id"])), _td(escape(q["title"]) + ("" if q["common"] else
                                                                               ' <span class="sm">(not in the common set)</span>'))]
            + [_td(_ms(p["os_ms"]), True) for p in q["per_run"]] + [_td(_ms(p["ch_ms"]), True) for p in q["per_run"]]
            + [_td(_x(q["ch_spread"]), True)] + [_td(_x(p["ratio"]), True) for p in q["per_run"]]
            + sum(([_td(_x(v["os"], 3), True), _td(_x(v["normalised"], 3), True)] for v in q["vs_ref"]), []))))
    out.append("<h3>Per query</h3><p class=\"mut sm\">Hot median latency (ms) of each campaign (the geometric mean "
               "over its rounds). ClickHouse is each stack's control: its spread across the campaigns (slowest / "
               "fastest) is the stack and region noise; over the common set its geometric mean is %s, its largest %s."
               " Greyed: not in the common set.</p>" % (_x(t["ch_spread_geomean"]), _x(t["ch_spread_max"]))
               + _tbl(head, rows))
    rows = []
    for r, n in zip(runs, nm):
        f, fl = r["first_run"], r["floors"]
        c2 = "; ".join("%s %s" % (NAME[s], " / ".join("%+.2f" % v if isinstance(v, (int, float)) else "-" for v in (
            (fl["cal02"][s] or {}).get("engine_minus_frontend_p50_ms"),
            (fl["cal02"][s] or {}).get("pull_unique_minus_engine_p50_ms")))) for s in ("os", "ch") if fl["cal02"][s])
        rows.append("<tr>%s</tr>" % "".join([
            _td("<b>%s</b>" % n), _td("%s (%d) / %s (%d)" % (_x(f["common"]["geomean"]), f["common"]["n"],
                                                            _x(f["own"]["geomean"]), f["own"]["n"]), True),
            _td("%s / %s" % (_n(r["load"]["os"]), _n(r["load"]["ch"])), True),
            _td(" / ".join("%.2f" % v if v else "-" for v in (fl["cal01"]["os"], fl["cal01"]["ch"])), True),
            _td(escape(c2) or "-")]))
    out.append("<h3>First run, load and floors</h3>" + _tbl(
        [_th("campaign"), _th("first-run OS/CH: common (n) / own (n)", True), _th("load rows/s: OS-OPT / CH", True),
         _th("TC-CAL-01 p50 ms: OS-OPT / CH", True), _th("TC-CAL-02 p50 ms: engine entry / 100 rows")], rows))
    rows = []
    for r, n in zip(runs, nm):
        for e in r["excluded"]:
            rows.append("<tr>%s</tr>" % "".join([_td(n), _td("<code>%s</code>" % escape(e["qid"])), _td(escape(e["reason"]))]))
        for e in r["serial_failures"]:
            rows.append("<tr>%s</tr>" % "".join([_td(n), _td("<code>%s</code>" % escape(e["qid"])), _td(escape(e["text"]))]))
    out.append("<h3>Queries left out</h3>" + (_tbl([_th("campaign"), _th("query"), _th("reason")], rows) if rows else
                                              '<p class="mut sm">None.</p>'))
    out.append("<h3>Identity of the measured systems</h3>")
    for r, n in zip(runs, nm):
        for i in r["identity"]:
            kv = [("OpenSearch", "%s%s" % (escape(str(i.get("system") or "OpenSearch")), " (external)" if i.get("external")
                                           else "")),
                  ("endpoint", "<code>%s</code>" % escape(str(i.get("endpoint") or "n/a"))),
                  ("domain ARN", "<code>%s</code> <span class=\"mut\">(%s)</span>" % (
                      escape(str(i.get("arn") or "n/a")), escape(str(i.get("arn_source") or "n/a")))),
                  ("version", escape("%s (%s)" % (i.get("os_version") or "n/a", i.get("os_engine_version") or "n/a"))),
                  ("topology", escape("%s; cluster managers: %s; %s" % (i.get("data_nodes") or "n/a",
                                                                        i.get("masters") or "n/a",
                                                                        i.get("topology_source") or "n/a"))),
                  ("region, AZ ID", escape("%s, %s%s" % (i.get("region") or "n/a", i.get("az_id") or "n/a",
                                                         (" (%s)" % i["az_choice"]) if i.get("az_choice") else ""))),
                  ("ClickHouse", escape(", ".join(i.get("ch_versions") or []) or "n/a"))]
            out.append('<p class="sm"><b>%s</b>, round %s <span class="mut">(%s)</span></p><table class="kv">%s</table>' % (
                n, escape(str(i.get("round"))), escape(str(i.get("run"))),
                "".join("<tr><th>%s</th><td>%s</td></tr>" % kv1 for kv1 in kv)))
    return "".join(out)


def render(model: dict, title: str = "") -> str:
    from .html import CSS as BASE_CSS
    title = title or "Comparison: " + ", ".join(model["campaigns"])
    body = "".join(tier_html(t) for t in model["tiers"])
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>%s</title><style>%s</style></head><body><main class="cv">'
            '<h1 style="font-size:22px;margin:14px 0 2px">%s</h1><p class="sub">OS-OPT (Amazon OpenSearch Service) vs '
            'CH (open-source ClickHouse) on each campaign\'s own stack, campaigns compared per dataset tier '
            '(D-189).</p><p class="mut sm">%s</p>%s</main></body></html>' % (
                escape(title), BASE_CSS + CSS, escape(title), escape(model["method"]), body))


def write(paths: list, out_dir: str, title: str = "") -> tuple:
    docs = [load(p) for p in paths]
    names = []
    for d, p in zip(docs, paths):
        n = campaign_name(d, os.path.basename(os.path.normpath(p)))
        names.append(n if n not in names else "%s (%d)" % (n, len(names) + 1))
    model = compare(docs, names)
    os.makedirs(out_dir, exist_ok=True)
    jp, hp = os.path.join(out_dir, FILE_JSON), os.path.join(out_dir, FILE_HTML)
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(model, f, indent=1, sort_keys=True)
        f.write("\n")
    with open(hp, "w", encoding="utf-8") as f:
        f.write(render(model, title))
    return hp, jp


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench report --compare", description=__doc__.split("\n\n")[0])
    ap.add_argument("--compare", nargs="+", required=True, help="campaign-report.json files or merged report dirs")
    ap.add_argument("--out", required=True)
    ap.add_argument("--name", default="")
    a = ap.parse_args(argv)
    hp, jp = write(a.compare, a.out, a.name)
    print(hp)
    print(jp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
