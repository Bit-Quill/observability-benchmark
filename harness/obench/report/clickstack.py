# SPDX-License-Identifier: Apache-2.0
"""Report section "ClickHouse on the ClickStack schema (addendum, not scored)" (D-124), for an addendum run's own
report (run_section) and for the merged report of its rounds (campaign_section). Built from the archived unit results
of TC-CS-01..04 and, for the OS-OPT numbers and the scored query set, from the round run the addendum read
(`results_from`). Nothing in it enters a score.
"""
from __future__ import annotations

import math
import os
import re
from html import escape

from ..rundir import read_json
from .html import fmt, status_span, table

ANCHOR = "clickstack"
TITLE = "ClickHouse on the ClickStack schema (addendum, not scored)"
LAYOUTS = ("obench", "cs_mat", "cs_map")
LABEL = {"os": "OS-OPT (round)", "obench": "CH obench", "cs_mat": "CH cs_mat", "cs_map": "CH cs_map"}
COLOR = {"os": "#0072B2", "obench": "#D55E00", "cs_mat": "#009E73", "cs_map": "#CC79A7"}
INTRO = (
    "<p>This addendum runs ClickHouse on the ClickStack logs and traces tables, created from ClickStack's own DDL "
    "with only the substitutions listed below, on the same stack and the same data as the round. The tables were "
    "filled by copying the round's own loaded tables on the server (no new load), and the copy was checked row for "
    "row by checksums (G-03c). It answers one question: how does ClickHouse perform when the schema is the published "
    "OTel/ClickStack one, with attributes read from the attribute maps instead of from columns filled at load time? "
    "These numbers are reported next to the round's and are not scored.</p>"
    "<p>Two text sets run on the ClickStack tables. <b>cs_mat</b> is what ClickStack's own UI sends: where the "
    "ClickStack table has a MATERIALIZED column for an attribute (the pod and namespace of a log row), the UI reads "
    "that column instead of the map lookup. <b>cs_map</b> reads every attribute from the maps "
    "(ResourceAttributes['k8s.pod.name'], ...), so no value extracted at load time is read at all. <b>obench</b> is "
    "the round's own CH text on the round's tables, timed again in the same session, so the three CH layouts are "
    "compared under the same conditions. The OS-OPT numbers are the round's own (TC-SER-01), labelled as such.</p>")


def _unit_result(path: str, unit: str):
    from ..rundir import RunDir
    rd = RunDir(os.path.dirname(path.rstrip("/")), os.path.basename(path.rstrip("/")))
    atts = rd.attempts(unit) if os.path.exists(rd.p(unit, "manifest.json")) else []
    if not atts:
        return None, None, []
    a = atts[-1]
    ad = rd.p(unit, "a%d" % a["attempt"])
    return read_json(os.path.join(ad, "result.json"), {}) or {}, ad, atts


def _round_no(path: str) -> int | None:
    for u in sorted(os.listdir(path)) if os.path.isdir(path) else []:
        m = re.match(r"r(\d+)-TC-CS-01-ch$", u)
        if m:
            return int(m.group(1))
    return None


def _geo(v):
    v = [x for x in v if x and x > 0 and math.isfinite(x)]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def collect(path: str, round_path: str | None) -> dict:
    """Everything the section shows for one addendum run, from its archived units (and the round run)."""
    n = _round_no(path)
    run = read_json(os.path.join(path, "run.json"), {}) or {}
    if round_path is None and run.get("results_from"):
        cand = os.path.join(os.path.dirname(path.rstrip("/")), run["results_from"])
        round_path = cand if os.path.isdir(cand) else None
    out = {"run": os.path.basename(path.rstrip("/")), "round": n, "results_from": run.get("results_from"),
           "round_run_found": bool(round_path), "units": []}
    if n is None:
        return out
    for t, sy in (("TC-CS-01", "ch"), ("TC-CS-02", "both"), ("TC-CS-03", "ch"), ("TC-CS-04", "ch")):
        unit = "r%d-%s-%s" % (n, t, sy)
        res, ad, atts = _unit_result(path, unit)
        out["units"].append({"unit": unit, "test": t, "attempts": len(atts),
                             "status": atts[-1].get("status") if atts else "not run",
                             "result_status": (res or {}).get("status"), "reason": (res or {}).get("reason")})
        out[t] = {"result": res or {}, "dir": ad}
    v = out["TC-CS-02"]
    if v.get("dir"):
        v["validation"] = read_json(os.path.join(v["dir"], "clickstack-validation.json"), {}) or {}
    # the round's OS-OPT and CH hot medians, and the queries its answer gate kept (scored)
    rnd = {"os": {}, "ch": {}, "scored": None}
    if round_path:
        for sy in ("os", "ch"):
            res, _, _ = _unit_result(round_path, "r%d-TC-SER-01-%s" % (n, sy))
            for q, x in ((res or {}).get("queries") or {}).items():
                med = ((x or {}).get("summary") or {}).get("p50")
                if med is not None:
                    rnd[sy][q] = med
        res, _, _ = _unit_result(round_path, "r%d-TC-VAL-01-both" % n)
        if res and res.get("scored") is not None:
            rnd["scored"] = list(res["scored"])
    out["round_results"] = rnd
    lat = ((out["TC-CS-03"]["result"] or {}).get("per_layout")) or {}
    rows = []
    for q in sorted(set().union(*[set(lat.get(l) or {}) for l in LAYOUTS]) if lat else [],
                    key=lambda x: (int(x[1:]) if x[1:].isdigit() else 999, x)):
        r = {"q": q, "os": rnd["os"].get(q), "round_ch": rnd["ch"].get(q),
             **{l: ((lat.get(l) or {}).get(q) or {}).get("median_ms") for l in LAYOUTS}}
        r["scored"] = rnd["scored"] is None or q in rnd["scored"]
        for l in LAYOUTS:
            r["ratio_" + l] = (r["os"] / r[l]) if r["os"] and r[l] else None
        for l in ("cs_mat", "cs_map"):
            r["vs_obench_" + l] = (r[l] / r["obench"]) if r[l] and r["obench"] else None
        rows.append(r)
    out["latency"] = rows
    sc = [r for r in rows if r["scored"] and all(r[l] for l in LAYOUTS) and r["os"]]
    out["geomean"] = {"queries": len(sc), "set": "the round's scored queries (TC-VAL-01) timed in every layout",
                      **{"os_over_" + l: _geo([r["ratio_" + l] for r in sc]) for l in LAYOUTS},
                      **{"%s_over_obench" % l: _geo([r["vs_obench_" + l] for r in sc]) for l in ("cs_mat", "cs_map")}}
    return out


# ------------------------------------------------------------------ html pieces
def _pre(t):
    return "<pre>%s</pre>" % escape(t or "")


def ddl_html(setup: dict) -> str:
    o = []
    for sig, src in (setup.get("source") or {}).items():
        o.append("<h4>%s: %s</h4><p class=\"note\">Source <a href=\"%s\">%s</a>, commit <code>%s</code>, %s; the "
                 "repo copy <code>%s</code> holds it byte for byte below a header (sha256 of the source text "
                 "<code>%s</code>).</p>" % (
                     escape(sig), escape(src.get("file", "")), escape(src.get("source_url", "")),
                     escape(src.get("source_url", "").rsplit("/", 1)[-1]), escape(src.get("commit", "")),
                     escape(src.get("license", "")), escape(src.get("file", "")), escape(src.get("sha256_text", ""))))
        subs = (setup.get("substitutions") or {}).get(sig) or []
        o.append(table(["source text", "becomes", "why"], [[("", "<code>%s</code>" % escape(s["from"])),
                                                             ("", "<code>%s</code>" % escape(s["to"])),
                                                             escape(s["reason"])] for s in subs]))
    tabs = setup.get("tables") or {}
    for name, txt in sorted((tabs.get("show_create") or {}).items()):
        d = (tabs.get("diffs") or {}).get(name)
        verdict = ("" if d is None else ("<b class=\"pass\">normalized diff against the substituted source: no "
                                         "difference</b>" if not d else "<b class=\"fail\">normalized diff: %d "
                                         "difference(s)</b>%s" % (len(d), table(["kind", "source", "server"], [
                                             [escape(x["kind"]), _pre(x.get("source")), _pre(x.get("server"))]
                                             for x in d]))))
        o.append("<details><summary>SHOW CREATE TABLE %s</summary>%s<p>%s</p></details>" % (
            escape(name), _pre(txt), verdict))
    if setup.get("normalize_rules"):
        o.append("<p class=\"note\">The comparison puts both texts through the same rules first, each a form "
                 "ClickHouse writes back differently, not a change: %s.</p>" % escape("; ".join(
                     setup["normalize_rules"])))
    return "".join(o)


def placement_html(setup: dict) -> str:
    g = ((setup.get("g03c") or {}).get("signals")) or {}
    rows = []
    for sig, pl in (setup.get("placement") or {}).items():
        sets = {r["check"][4:]: (r["obench"], r["cs"]) for r in (g.get(sig) or {}).get("rows") or []
                if r["check"].startswith("set.")}
        for p in pl:
            s = sets.get(p["field"])
            rows.append([escape(sig), escape(p["field"]), escape(p["placed"]),
                         fmt(s[0]) if s else "-", fmt(s[1]) if s else "-"])
        for p in (setup.get("not_stored") or {}).get(sig) or []:
            rows.append([escape(sig), escape(p["field"]), "not stored: " + escape(p["why"]), "-", "-"])
    return table(["signal", "canonical field", "ClickStack location", "rows with a value (obench)",
                  "rows with a value (ClickStack)"], rows)


def g03c_html(setup: dict) -> str:
    g = setup.get("g03c") or {}
    rows = []
    for sig, v in (g.get("signals") or {}).items():
        for r in v.get("rows") or []:
            rows.append([escape(sig), escape(r["check"]), fmt(r["obench"]), fmt(r["cs"]),
                         status_span("pass" if r["ok"] else "fail")])
        for nd in v.get("nodes") or []:
            rows.append([escape(sig), "rows on node %d" % ((v.get("nodes") or []).index(nd) + 1), fmt(nd["obench"]),
                         fmt(nd["cs"]), status_span("pass" if nd["ok"] else "fail")])
    cp = setup.get("copy") or {}
    ps = cp.get("per_signal") or {}
    head = ("<p>G-03c %s. %s. Copy: %s s wall over the nodes in parallel (%s); %s.</p>" % (
        status_span(g.get("status", "-")), escape(g.get("method", "")), fmt(cp.get("wall_s")),
        escape(cp.get("label", "")), escape("; ".join("%s %s rows in %s statement-seconds, %s partition(s) "
                                                       "copied again" % (k, fmt(v.get("rows")), fmt(v.get(
                                                           "statement_s")), v.get("retried", 0))
                                                       for k, v in ps.items()))))
    return head + table(["signal", "check", "obench", "ClickStack", "verdict"], rows)


def storage_html(st: dict) -> str:
    if not st:
        return "<p class=\"note\">TC-CS-04 has no result.</p>"
    rows = [[escape(x["database"]), escape(x["table"]), fmt(x.get("parts")), fmt(x.get("rows")),
             fmt((x.get("bytes_on_disk") or 0) / 1e6), fmt((x.get("compressed") or 0) / 1e6),
             fmt((x.get("uncompressed") or 0) / 1e6)] for x in st.get("tables") or []]
    cols = [[escape(x["database"]), escape(x["table"]), escape(x["column"]), escape(x.get("type") or ""),
             fmt((x.get("compressed") or 0) / 1e6), fmt((x.get("uncompressed") or 0) / 1e6)]
            for x in st.get("columns") or []]
    idx = [[escape(x["database"]), escape(x["table"]), escape(x["name"]), escape(x.get("type") or ""),
            fmt((x.get("compressed") or 0) / 1e6)] for x in st.get("indexes") or []]
    return (table(["database", "table", "active parts", "rows", "MB on disk", "MB compressed", "MB uncompressed"], rows)
            + "<details><summary>Per column (%d)</summary>%s</details>" % (len(cols), table(
                ["database", "table", "column", "type", "MB compressed", "MB uncompressed"], cols))
            + "<details><summary>Skip indexes (%d)</summary>%s</details>" % (len(idx), table(
                ["database", "table", "index", "type", "MB compressed"], idx)))


def answers_html(val: dict, round_scored) -> str:
    summ = (val or {}).get("summary") or {}
    if not summ:
        return "<p class=\"note\">TC-CS-02 has no validation record.</p>"
    qs = sorted({q for ref in summ.values() for d in ref.values() for q in d},
                key=lambda x: (int(x[1:]) if x[1:].isdigit() else 999, x))
    rows = []
    for q in qs:
        cells = [q]
        for ref in ("os", "obench"):
            for l in ("cs_mat", "cs_map"):
                s = ((summ.get(ref) or {}).get(l) or {}).get(q) or {}
                why = "; ".join(s.get("reasons") or [])[:160]
                cells.append(status_span(s.get("outcome", "-")) + (" <span class=\"note\">%s</span>" % escape(why)
                                                                     if why and s.get("outcome") not in (
                                                                         "match", "approx") else ""))
        cells.append("scored" if round_scored is None or q in round_scored else "not scored in the round")
        rows.append(cells)
    return ("<p class=\"note\">Each text checked on %s literal sets: the round's TC-VAL-01 sets and windows (block "
            "%s), under the query's catalog rule. Against OS-OPT: the same rule as the round; against obench: the "
            "round's own CH text on the round's tables, the expected answer of the copy.</p>" % (
                escape(str(val.get("literal_sets"))), escape(str(val.get("literal_block"))))
            + table(["query", "cs_mat vs OS-OPT", "cs_map vs OS-OPT", "cs_mat vs obench", "cs_map vs obench",
                     "round"], rows))


def chart(rows, cid: str) -> tuple:
    """A dot chart of the hot medians per query and layout (log axis), and the check that every plotted point equals
    its table value. -> (svg, check text)."""
    keys = ("os",) + LAYOUTS
    pts = [(r["q"], k, r[k]) for r in rows for k in keys if r.get(k)]
    if not pts:
        return "", "no points"
    lo, hi = min(p[2] for p in pts), max(p[2] for p in pts)
    lo, hi = 10 ** math.floor(math.log10(lo)), 10 ** math.ceil(math.log10(hi))
    x0, x1, rh = 60, 700, 14
    qs = list(dict.fromkeys(p[0] for p in pts))
    h = rh * len(qs) + 40

    def x(v):
        return x0 + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * (x1 - x0)
    o = ['<svg viewBox="0 0 %d %d" role="img" aria-label="hot median per query and layout" id="%s">' % (
        x1 + 20, h, cid)]
    d = lo
    while d <= hi * 1.0001:
        o.append('<line class="grid" x1="%.1f" y1="4" x2="%.1f" y2="%d"/><text x="%.1f" y="%d" text-anchor="middle">'
                 '%s ms</text>' % (x(d), x(d), h - 30, x(d), h - 16, fmt(d)))
        d *= 10
    for i, q in enumerate(qs):
        y = 12 + i * rh
        o.append('<text class="ql" x="4" y="%.1f">%s</text>' % (y + 4, escape(q)))
        for j, k in enumerate(keys):
            v = next((p[2] for p in pts if p[0] == q and p[1] == k), None)
            if v:
                o.append('<circle cx="%.1f" cy="%.1f" r="3.2" fill="%s" data-q="%s" data-k="%s" data-v="%r">'
                         '<title>%s %s: %s ms</title></circle>' % (x(v), y + (j - 1.5) * 2, COLOR[k], q, k, v,
                                                                    escape(q), LABEL[k], fmt(v)))
    o.append("</svg>")
    svg = "".join(o)
    got = re.findall(r'data-q="([^"]+)" data-k="([^"]+)" data-v="([^"]+)"', svg)
    want = {(q, k): v for q, k, v in pts}
    ok = len(got) == len(want) and all(float(v) == want[(q, k)] for q, k, v in got)
    leg = " ".join('<span class="sw" style="background:%s"></span>%s' % (COLOR[k], LABEL[k]) for k in keys)
    return (svg + "<p>%s</p>" % leg, "chart check: %d points, %s the table" % (
        len(got), "each equal to its value in" if ok else "NOT all equal to"))


def latency_html(c: dict, cid: str) -> str:
    rows = c.get("latency") or []
    if not rows:
        return "<p class=\"note\">TC-CS-03 has no result.</p>"
    g = c.get("geomean") or {}
    svg, check = chart(rows, cid)
    trows = [[r["q"] + ("" if r["scored"] else " <span class=\"note\">(not scored in the round)</span>"),
              fmt(r["os"]), fmt(r["round_ch"]), fmt(r["obench"]), fmt(r["cs_mat"]), fmt(r["cs_map"]),
              fmt(r["ratio_obench"], 2), fmt(r["ratio_cs_mat"], 2), fmt(r["ratio_cs_map"], 2),
              fmt(r["vs_obench_cs_mat"], 2), fmt(r["vs_obench_cs_map"], 2)] for r in rows]
    head = ("<p>Hot medians (ms) per query. OS-OPT and \"CH round\" are the round's TC-SER-01 (labelled: OS-OPT "
            "numbers come from the round, not from this session); obench, cs_mat and cs_map are this addendum's "
            "serial session (TC-CS-03: passes obench, cs_mat, cs_map, cs_map, cs_mat, obench, each with its own "
            "time windows). Ratio OS-OPT/CH above 1: CH lower latency. Geomean over %s queries (%s): OS-OPT/obench "
            "%s, OS-OPT/cs_mat %s, OS-OPT/cs_map %s; cs_mat/obench %s, cs_map/obench %s (above 1: the ClickStack "
            "layout is slower than obench).</p>" % (
                g.get("queries"), escape(g.get("set", "")), fmt(g.get("os_over_obench"), 2),
                fmt(g.get("os_over_cs_mat"), 2), fmt(g.get("os_over_cs_map"), 2), fmt(g.get("cs_mat_over_obench"), 2),
                fmt(g.get("cs_map_over_obench"), 2)))
    return head + svg + "<p class=\"note\">%s.</p>" % escape(check) + "<div class=\"sortable\">" + table(
        ["query", "OS-OPT (round)", "CH round", "CH obench", "CH cs_mat", "CH cs_map", "OS-OPT/obench",
         "OS-OPT/cs_mat", "OS-OPT/cs_map", "cs_mat/obench", "cs_map/obench"], trows) + "</div>"


def texts_html(cat, ids=None) -> str:
    from ..clickstack import overlay
    from ..clickstack.drivers import expand_macros
    lay = overlay.layouts(cat)
    o = []
    for q in ids or list(lay["cs_map"]):
        qo = lay["obench"].get(q)
        if qo is None:
            continue
        parts = ["<h5>PPL (OS-OPT)</h5>" + _pre(qo.text("os", "ppl"))]
        for l in LAYOUTS:
            qq = lay[l][q]
            parts.append("<h5>CH %s</h5>%s" % (l, _pre(expand_macros(qq.text("ch", "chsql") or "", qq.macros))))
            ch = (qq.meta or {}).get("clickstack_changes") or []
            if ch:
                parts.append("<ul>%s</ul>" % "".join("<li><code>%s</code> &rarr; <code>%s</code>: %s</li>" % (
                    escape(x["from"]), escape(x["to"]), escape(x["reason"])) for x in ch))
        if lay["cs_map"][q].equivalence != qo.equivalence:
            parts.append("<p class=\"note\">Equivalence on the ClickStack texts: <code>%s</code></p>" % escape(
                str(lay["cs_map"][q].equivalence)))
        o.append('<details class="csq" id="csq-%s"><summary>%s: %s</summary>%s</details>' % (
            q, q, escape(qo.title), "".join(parts)))
    return "".join(o)


def units_html(c: dict) -> str:
    return table(["unit", "attempts", "status", "result", "reason"], [
        [escape(u["unit"]), u["attempts"], status_span(u["status"]), status_span(u["result_status"] or "-"),
         escape(str(u.get("reason") or ""))[:300]] for u in c.get("units") or []])


def body(c: dict, cat, cid: str) -> str:
    s = c.get("TC-CS-01", {}).get("result") or {}
    st = c.get("TC-CS-04", {}).get("result") or {}
    val = (c.get("TC-CS-02") or {}).get("validation") or {}
    return ("<h3>Units</h3>" + units_html(c)
            + "<h3>Tables: the source DDL and every substitution</h3>" + ddl_html(s)
            + "<h3>Gates before the copy</h3><p>Timezone: %s (every node UTC; the DDL has DateTime64(9) without a "
              "zone). G-11 (Production-tier settings and index types): %s %s.</p>" % (
                  status_span((s.get("tz") or {}).get("status", "-")), status_span((s.get("g11") or {}).get(
                      "status", "-")), escape(", ".join((s.get("g11") or {}).get("table_settings") or [])))
            + "<h3>Field placement</h3>" + placement_html(s)
            + "<h3>Identity of the copy (G-03c)</h3>" + g03c_html(s)
            + "<h3>Storage</h3>" + storage_html(st)
            + "<h3>Answers</h3>" + answers_html(val, (c.get("round_results") or {}).get("scored"))
            + "<h3>Latency</h3>" + latency_html(c, cid)
            + "<h3>Query texts</h3><p class=\"note\">Each query opens its PPL and its three CH texts (macros "
              "expanded), with the reason for every change.</p>" + texts_html(cat))


def run_section(r) -> None:
    """Add the section to an addendum run's own report (no-op for any other run)."""
    m = r.m
    if not any(re.match(r"r\d+-TC-CS-01-ch$", u) for u in m.units):
        return
    c = collect(m.path, None)
    r.data["clickstack"] = {k: v for k, v in c.items() if not k.startswith("TC-")}
    note = "" if c.get("round_run_found") else ("<p class=\"note\">The round run %s is not beside this run: the "
                                                "OS-OPT and round columns are empty here (the merged report has "
                                                "them).</p>" % escape(str(c.get("results_from"))))
    r.add(ANCHOR, TITLE, INTRO + note + body(c, m.cat, "cs-chart"))
    g = c.get("geomean") or {}
    r.summary_lines.append("ClickStack addendum (not scored): geomean OS-OPT/obench %s, OS-OPT/cs_mat %s, "
                           "OS-OPT/cs_map %s over %s queries" % (fmt(g.get("os_over_obench"), 2), fmt(
                               g.get("os_over_cs_mat"), 2), fmt(g.get("os_over_cs_map"), 2), g.get("queries")))


def campaign_section(addendum_paths: list, round_paths: list):
    """(section, doc) for the merged report: one block per addendum run, matched to its round run by
    `results_from`; then the geomeans side by side."""
    from .. import catalog
    cat = catalog.default()
    by = {os.path.basename(p.rstrip("/")): p for p in round_paths}
    docs, parts, grows = [], [], []
    for p in addendum_paths:
        run = read_json(os.path.join(p, "run.json"), {}) or {}
        c = collect(p, by.get(run.get("results_from")))
        docs.append({k: v for k, v in c.items() if not k.startswith("TC-")} | {
            "setup": {k: v for k, v in ((c.get("TC-CS-01") or {}).get("result") or {}).items() if k != "tables"},
            "storage": (c.get("TC-CS-04") or {}).get("result"),
            "answers": ((c.get("TC-CS-02") or {}).get("validation") or {}).get("summary")})
        g = c.get("geomean") or {}
        grows.append(["round %s (%s)" % (c.get("round"), escape(c["run"])), g.get("queries"),
                      fmt(g.get("os_over_obench"), 2), fmt(g.get("os_over_cs_mat"), 2), fmt(g.get("os_over_cs_map"), 2),
                      fmt(g.get("cs_mat_over_obench"), 2), fmt(g.get("cs_map_over_obench"), 2)])
        parts.append("<details%s><summary>Round %s: addendum run %s</summary>%s</details>" % (
            " open" if not parts else "", c.get("round"), escape(c["run"]), body(c, cat, "cs-chart-%s" % c["run"])))
    if not docs:
        return None
    html = (INTRO + "<h3>Geomeans per round</h3>" + table(
        ["round", "queries", "OS-OPT/obench", "OS-OPT/cs_mat", "OS-OPT/cs_map", "cs_mat/obench", "cs_map/obench"],
        grows) + "<p class=\"note\">Per round over the round's scored queries; OS-OPT from the round's TC-SER-01. Not "
                 "merged into the scored figures above.</p>" + "".join(parts))
    return (ANCHOR, TITLE, html), {"runs": docs}
