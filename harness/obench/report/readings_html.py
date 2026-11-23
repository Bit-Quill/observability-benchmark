# SPDX-License-Identifier: Apache-2.0
"""HTML of the readings obench.report.readings derives (D-93): every number is taken from the report JSON
(`readings` key) through the Explainer, so the page's numbers can be checked against the data."""
from __future__ import annotations

from html import escape

from .. import stats
from . import categories as CATS

SEC = "|"
EMPTY_WHY = {   # archived runs (source ids before D-104)
    "A7": "no error log joins a root span with a route in any window",
    "A9": "every root span of the pooled routes has a duration of 0 ns",
    "S10": "the pooled pod has no logs in the window (pods live hours; the pool is the top pods by 7-day volume)",
    "A3": "the trace id lies outside the 24 h window (the pool holds trace ids of the last day only)",
    "S6": "the trace id lies outside the 24 h window (the pool holds trace ids of the last day only)",
    "S2": "the pooled service logs no errors",
    "S5": "the pooled service has no WARN or higher logs in the window",
    "S7": "the pooled service logs no errors",
    "A11": "the pooled service has no error spans",
}
MIX_ORDER = ("M-SRE", "M-APM", "M-MIX", "M-Q")


def _t(head, rows, num=()):
    from .explain import _t as t
    return t(head, rows, num)


def _p(*k) -> str:
    return SEC.join(["readings"] + [str(x) for x in k])


def _has(doc, *k):
    cur = doc.get("readings") or {}
    for x in k:
        if not isinstance(cur, dict) or x not in cur:
            return False
        cur = cur[x]
    return cur is not None


def _sec_s(t_ms) -> str:
    t = float(t_ms) / 1000.0
    return ("%d s" % t) if t.is_integer() else ("%.1f s" % t)


# ------------------------------------------------------------------------------------------------ headline
def _qn(ex, key="published") -> str:
    """D-256: "the 40 scored queries" (or "the scored queries, per round 40, 39"): the queries a merged reading is
    taken over, those of the headline; "the scored queries" for a report built before the counts were recorded."""
    n = (((ex.doc.get("readings") or {}).get("headline") or {}).get("merged", {}).get(key) or {}).get("n") or []
    if not n:
        return "the scored queries"
    if len(set(n)) == 1:
        return "the %s scored %s" % (ex.v(_p("headline", "merged", key, "n", 0)), "query" if n[0] == 1 else "queries")
    return "the scored queries, per round %s" % ", ".join(ex.v(_p("headline", "merged", key, "n", i))
                                                        for i in range(len(n)))


def _failed_note(ex) -> str:
    """D-256: where the queries left out for failed executions are counted, when the report has any."""
    return (" The queries left out for failed executions are in neither: the sensitivity reading adds them back."
            if (ex.doc.get("merged") or {}).get("sensitivity") else "")


def headline_card(ex) -> str:
    """The "At a glance" card of the second latency reading, beside the published one."""
    d = ex.doc
    if not _has(d, "headline", "merged", "second"):
        return ""
    m = d["readings"]["headline"]["merged"]
    sec = m["second"]
    n = len(sec.get("per_round") or [])
    return ('<div class="gc"><div class="gl">Hot latency, second reading</div><div class="gv">%s</div>'
            '<div class="gd">OS-OPT/CH over %s, the headline\'s: %s; per round %s. Published (the headline, every '
            'timed execution of those queries): %s.%s <a href="#readings">Both readings per category</a>.</div>'
            '</div>') % (
        ex.better(_p("headline", "merged", "second", "overall"), None, "p50_ms"), _qn(ex, "second"),
        escape(sec["label"]),
        ", ".join(ex.v(_p("headline", "merged", "second", "per_round", i)) for i in range(n)),
        ex.v(_p("headline", "merged", "published", "overall")), _failed_note(ex))


def _model_text(ex) -> str:
    d = ex.doc
    if not _has(d, "headline", "merged", "model"):
        return ""
    m = d["readings"]["headline"]["merged"]["model"]
    n = len(m.get("per_round") or [])
    return ("A model, not a measurement: %s gives %s overall (per round %s). Only CH keeps a server-side record "
            "per query, so only CH can be corrected for repeated texts; the model leaves OS-OPT as published and "
            "moves the ratio the other way from the second reading, because OS-OPT slows more than CH on a text's "
            "first run." % (escape(m["label"]), ex.v(_p("headline", "merged", "model", "overall")),
                            ", ".join(ex.v(_p("headline", "merged", "model", "per_round", i)) for i in range(n))))


def headline_explain(ex) -> str:
    """The TC-SER-01 explanation entry's part on the two readings and the CH-only model."""
    if not _has(ex.doc, "headline", "merged", "second"):
        return ""
    sec = ex.doc["readings"]["headline"]["merged"]["second"]
    return ("<h4>Two readings</h4><p>Published: the headline, every timed execution of TC-SER-01 over %s, %s "
            "overall. Most timed texts "
            "repeat a text already run on the load (window-only queries rotate a few window offsets, and the "
            "answer checks run the same texts first), and ClickHouse's query condition cache, on by default, can "
            "answer a repeat from memory. Second reading: %s, over the same queries, %s overall.%s %s</p>" % (
                _qn(ex), ex.v(_p("headline", "merged", "published", "overall")), escape(sec["label"]),
                ex.v(_p("headline", "merged", "second", "overall")), _failed_note(ex), _model_text(ex)))


def headline_section(ex) -> str:
    d = ex.doc
    if not _has(d, "headline", "merged", "published"):
        return ""
    m = d["readings"]["headline"]["merged"]
    emp = (d["readings"].get("empty") or {})
    cols = [("published", "published (the headline)")]
    if "second" in m:
        cols.append(("second", "second reading"))
    if "model" in m:
        cols.append(("model", "CH-only model"))
    emp = emp if emp.get("flagged") else {}
    head = ["category"] + [c[1] for c in cols] + (["published, without the empty-answer queries"] if emp.get(
        "without") else [])
    rows = []
    for su in CATS.keys() + ["all"]:
        r = ["<!--x:cat:%s=%s-->" % (su, CATS.label(su)) if su != "all" else "all"]
        ok = False
        for k, _ in cols:
            p = _p("headline", "merged", k, "overall") if su == "all" else _p("headline", "merged", k, "categories", su)
            r.append(ex.v(p))
            ok = ok or r[-1] != "-"
        if emp.get("without"):
            r.append(ex.v(_p("empty", "without", "overall") if su == "all" else _p("empty", "without", "categories",
                                                                                     su)))
        if ok:
            rows.append(r)
    sec = m.get("second") or {}
    note = ('<p class="note">OS-OPT/CH hot latency ratio, geomean of the per-query ratios over the scored queries, '
            'geomean over rounds; above 1: CH lower latency. Every column is over %s.%s Second reading: %s.%s '
            '%s</p>' % (
                _qn(ex), _failed_note(ex), escape(sec.get("label") or "not available"),
                (" Executions it keeps: OS-OPT %s, CH %s (round 1; at most 12 per query, 1 for 7-day windows)." % (
                    ex.v(_p("headline", "rounds", next(iter(d["readings"]["headline"]["rounds"])), "second",
                            "executions", "os")),
                    ex.v(_p("headline", "rounds", next(iter(d["readings"]["headline"]["rounds"])), "second",
                            "executions", "ch")))) if sec.get("source") == "TC-VAL" else "",
                _model_text(ex)))
    return note + _t(head, rows, num=tuple(range(1, len(head))))


# --------------------------------------------------------------------------------------------- empty answers
def empty_rows(doc) -> dict:
    return ((doc.get("readings") or {}).get("empty") or {}).get("flagged") or {}


def empty_section(ex) -> str:
    d = ex.doc
    e = (d.get("readings") or {}).get("empty") or {}
    if not e.get("flagged"):
        return ""
    rows = []
    for q in sorted(e["flagged"], key=lambda q: (-e["flagged"][q], q)):
        rg = (e.get("ranges") or {}).get(q) or {}
        cells = []
        for s in ("os", "ch"):
            v = rg.get(s)
            cells.append("-" if not v else ("%.0f%%" % (100 * v[0]) if v[0] == v[1] else "%.0f-%.0f%%" % (
                100 * v[0], 100 * v[1])))
        rows.append([q] + cells + [escape(EMPTY_WHY.get(q, "-"))])
    return ('<h3 id="empty-answers">Queries with empty answers</h3><p class="note">Share of the timed TC-SER-01 '
            'executions that returned no row, per system, over the rounds; marked when above %.0f%%. Both systems '
            'return the same empty answers, so the answer checks pass; the cause is the parameter lists the queries '
            'draw from (trace ids, pods, services, routes), not the systems. A query that answers nothing measures '
            'how fast each system finds nothing. Overall OS-OPT/CH without these queries: %s (with them: %s).</p>'
            % (100 * float(e.get("limit") or 0.25), ex.v(_p("empty", "without", "overall")),
               ex.v(_p("empty", "with", "overall")))
            + _t(["query", "OS-OPT empty", "CH empty", "why (from the literals that ran)"], rows))


def empty_mark(doc, q) -> str:
    v = empty_rows(doc).get(q)
    return (' <a class="note" href="#empty-answers">(empty answers %.0f%%)</a>' % (100 * v)) if v else ""


# ------------------------------------------------------------------------------------------------- knees
def _kcell(ex, mix, s, r, t) -> str:
    rec = (((((ex.doc.get("readings") or {}).get("knees") or {}).get(mix) or {}).get("systems") or {}).get(s) or {})
    k = ((rec.get(r) or {}).get("targets") or {}).get(t)
    if not k:
        return "-"
    note = "" if rec[r]["scored"] else " (not scored)"
    if k.get("knee_rps") is None:
        return "no step met" + note
    v = ex.v(_p("knees", mix, "systems", s, r, "targets", t, "knee_rps"))
    kind = k.get("kind")
    if kind == stats.TOOL_LIMIT:
        return "at least %s (tool limit)" % v + note
    if kind == "highest":
        return "&gt;= %s (highest step run)" % v + note
    if kind == "gap":
        return "between %s and %s (the next step run)" % (v, ex.v(_p("knees", mix, "systems", s, r, "targets", t,
                                                                       "next_rps"))) + note
    return v + note


def _rounds(ex, mix, s):
    rec = ((((ex.doc.get("readings") or {}).get("knees") or {}).get(mix) or {}).get("systems") or {}).get(s) or {}
    return sorted((r for r in rec if r != "merged"), key=int)


def knee_cell(ex, mix, s, t) -> str:
    """One mix, system and target: the per-round readings, joined by " / "."""
    return " / ".join(_kcell(ex, mix, s, r, t) for r in _rounds(ex, mix, s)) or "-"


def knee_section(ex) -> str:
    kn = (ex.doc.get("readings") or {}).get("knees") or {}
    if not kn:
        return ""
    tg = [str(int(t)) for t in stats.KNEE_TARGETS_MS]
    rows = []
    for mix in [m for m in MIX_ORDER if m in kn] + sorted(m for m in kn if m not in MIX_ORDER):
        m = kn[mix]
        pl = str(int(m["planned_ms"])) if m.get("planned_ms") else None
        for s in ("os", "ch"):
            if s not in m["systems"]:
                continue
            cells = []
            for t in tg:
                c = knee_cell(ex, mix, s, t)
                cells.append("<b>%s</b> <span class=\"note\">scored</span>" % c if t == pl else c)
            rows.append([escape(mix), {"os": "OS-OPT", "ch": "CH"}[s], ", ".join(escape(x) for x in m["tests"]),
                         ex.v(_p("knees", mix, "planned_ms"), "p99_ms", unit=True)] + cells)
    return ('<p class="note">Knee per mix at four p99 targets, read offline from the step records of every sweep of '
            'the mix (steps merged over their samples, D-85): the highest rate whose step met the target with '
            'errors under the limit; per round, separated by " / ". The scored cell (bold) is the mix\'s planned '
            'target from the plan. "No step met": the lowest step run was already above the target. "&gt;= X '
            '(highest step run)": every step met it. "Between X and Y (the next step run)": the sweep searched '
            'around its own target, so the next step run is more than 10% above X and the knee at this target lies '
            'between them. "At least X (tool limit)": D-93, the knee step or the next step above it had a full '
            'in-flight cap while it met the target, or while the cap held fewer requests than rate x target (Little\'s '
            'law), so a larger cap could raise the knee: a lower bound.</p>' + _t(
                ["mix", "system", "sweeps", "planned target"] + [_sec_s(t) for t in tg], rows, num=(3,)))


def knee_glance(ex) -> str:
    """The "At a glance" knee table: each mix at its planned target; M-Q also at the 5 s target D-80 ran it at."""
    kn = (ex.doc.get("readings") or {}).get("knees") or {}
    rows = []
    for mix in [m for m in MIX_ORDER if m in kn] + sorted(m for m in kn if m not in MIX_ORDER):
        m = kn[mix]
        if not m.get("planned_ms"):
            continue
        pl = str(int(m["planned_ms"]))
        cells = [knee_cell(ex, mix, s, pl) for s in ("os", "ch")]
        extra = ""
        if mix == "M-Q" and pl != "5000":
            extra = '5 s (D-80): OS-OPT %s; CH %s' % (knee_cell(ex, mix, "os", "5000"), knee_cell(ex, mix, "ch",
                                                                                                    "5000"))
        if mix == "M-MIX" and pl != "10000":
            extra = '10 s (D-84): OS-OPT %s; CH %s' % (knee_cell(ex, mix, "os", "10000"), knee_cell(ex, mix, "ch",
                                                                                                      "10000"))
        rows.append([escape(mix),
                     ex.v(_p("knees", mix, "planned_ms"), "p99_ms", unit=True)] + cells + [extra or "-"])
    return _t(["mix", "planned target", "OS-OPT knee req/s (per round)", "CH knee req/s (per round)",
               "other target"], rows, num=(1,))


# ------------------------------------------------------------------------------------- open-loop window shift
def window_note(ex, anchor: bool = True) -> str:
    """Shown when open-loop units of the campaign cycled fixed windows (their results lack `window_shift`, D-94)."""
    w = (ex.doc.get("readings") or {}).get("window_shift") or {}
    if not w.get("without"):
        return ""
    cache = ""
    if w.get("repeat_cache_pct") is not None:
        cache = " (in the serial runs of %s, %s%% of repeated texts used it)" % (
            escape(str(w.get("repeat_cache_source") or "this campaign")), ex.v(_p("window_shift", "repeat_cache_pct")))
    return ('<p class="callout" role="note"%s><b>Repeated filters in the open-loop tests.</b> Open-loop requests in '
            'this campaign cycled each query\'s fixed windows (12 for the 15 min and 1 h windows), so the same filter '
            'values recurred within a step. ClickHouse\'s query condition cache serves a repeated filter%s, so its '
            'throughput knees partly reflect repeated filters, most for the ERROR-filtered queries; OS-OPT keeps no '
            'per-query server record, so its reuse of a repeated filter cannot be read from the archive. Later runs '
            'move each request\'s window (D-94).</p>' % (' id="window-shift"' if anchor else "", cache))


# ------------------------------------------------------------------------------------------------ timeouts
def timeout_note(ex) -> str:
    to = ((ex.doc.get("readings") or {}).get("timeouts") or {}).get("os") or {}
    if not to.get("timeouts"):
        return ""
    gap = to.get("gap_s")
    return ('<p class="note" id="os-timeouts"><b>OS-OPT client timeouts.</b> ClickHouse stops a query at the client '
            'timeout; OS-OPT has no such stop, so it kept running queries the client had abandoned. OS-OPT timed out '
            '%s requests in %s of %s open-loop step instances.%s The node statistics (sampled every second, read in '
            '10 s bins) show the analytics thread pool draining at the step boundary, with no carry-over visible at '
            'that resolution. The rerun waits before each open-loop step until neither system runs a query of the '
            'previous step (drain wait).</p>' % (
                ex.v(_p("timeouts", "os", "timeouts")), ex.v(_p("timeouts", "os", "with_timeouts")),
                ex.v(_p("timeouts", "os", "instances")),
                (" In each of the %s that had a next step, the next step started %s to %s s after the last abandoned "
                 "request started." % (ex.v(_p("timeouts", "os", "with_next")), ex.v(_p("timeouts", "os", "gap_s", 0)),
                                       ex.v(_p("timeouts", "os", "gap_s", 1)))) if gap else ""))


# ------------------------------------------------------------------------------------------------ caveats
def caveats(ex) -> list:
    """The "At a glance" caveat lines the readings call for (each a short paragraph with a link to its section)."""
    r = ex.doc.get("readings") or {}
    out = []
    sec = (r.get("headline") or {}).get("merged", {}).get("second")
    if sec:
        # D-256: what the second reading is, by its source, and the queries both readings are over
        what = ("times ClickHouse again with its query condition cache off (TC-SER-04)" if sec.get("source") ==
                "TC-SER-04" else "keeps first executions only")
        out.append('<p><b>Repeated texts.</b> Most timed executions repeat a text already run on the load; the second '
                   'reading %s (%s overall against %s published, both over %s). <a href="#readings">Both '
                   'readings</a>.</p>' % (what, ex.v(_p("headline", "merged", "second", "overall")),
                                          ex.v(_p("headline", "merged", "published", "overall")), _qn(ex)))
    fl = (r.get("empty") or {}).get("flagged") or {}
    if fl:
        out.append('<p><b>Empty answers.</b> %d queries return no row in more than %.0f%% of their timed executions, '
                   'on both systems (%s): a property of their parameter lists. Overall without them: %s. <a '
                   'href="#empty-answers">Details</a>.</p>' % (
                       len(fl), 100 * float((r.get("empty") or {}).get("limit") or 0.25),
                       ", ".join(sorted(fl, key=lambda q: (q[0], len(q), q))), ex.v(_p("empty", "without", "overall"))))
    if any(k.get("kind") == stats.TOOL_LIMIT for m in (r.get("knees") or {}).values()
           for s in (m.get("systems") or {}).values() for rr in s.values() if isinstance(rr, dict)
           for k in (rr.get("targets") or {}).values()):
        out.append('<p><b>Tool limit (D-93).</b> Where a full in-flight cap, not the system, set a knee, the knee is a '
                   'lower bound, "at least X (tool limit)". <a href="#knees">Knees per target</a>.</p>')
    if (r.get("window_shift") or {}).get("without"):
        out.append('<p><b>Repeated filters.</b> Open-loop requests cycled fixed windows, so filter values recurred '
                   'within a step; ClickHouse\'s query condition cache serves a repeated filter, so its throughput '
                   'knees partly reflect them. <a href="#window-shift">Details</a>.</p>')
    if ((r.get("timeouts") or {}).get("os") or {}).get("timeouts"):
        out.append('<p><b>OS-OPT timeouts.</b> OS-OPT kept running requests the client had abandoned. <a '
                   'href="#os-timeouts">What the records show</a>.</p>')
    for tid in ("TC-ING-01", "TC-STO-01"):
        c = (r.get("comparable") or {}).get(tid) or {}
        if c and not c.get("same"):
            out.append('<p><b>%s not comparable.</b> The systems scored different targets (OS-OPT %s, CH %s).</p>' % (
                tid, escape(", ".join(c["targets"].get("os") or [])), escape(", ".join(c["targets"].get("ch") or []))))
    if (r.get("qscope") or {}).get("t1"):
        out.append('<p><b>qlogs scope.</b> The timed queries on the OTel v1.2 layout read the last %s h%s.</p>' % (
            ex.v(_p("qscope", "hours")), (" (%s%% of the rows)" % ex.v(_p("qscope", "share_pct")))
            if (r.get("qscope") or {}).get("rows") else ""))
    return out


# --------------------------------------------------------------------------------------------- qlogs scope
def qscope_note(ex) -> str:
    q = (ex.doc.get("readings") or {}).get("qscope") or {}
    if not q.get("t1"):
        return ""
    return ('<p class="note qscope">qlogs scope: the timed queries on the OTel v1.2 layout read the last %s h of the data (%s to %s, '
            '%s windows of 15 min)%s.%s</p>' % (
                ex.v(_p("qscope", "hours")), escape(q["t0"]), escape(q["t1"]), ex.v(_p("qscope", "windows")),
                (": %s rows, %s%% of %s" % (ex.v(_p("qscope", "rows")), ex.v(_p("qscope", "share_pct")),
                                            ex.v(_p("qscope", "total_rows")))) if q.get("rows") else "",
                (" Wider windows, up to 7 days, are in TC-WIN-01." if q.get("win_test") else "")))


# ----------------------------------------------------------------------------------------- comparability
def not_comparable(ex, tid) -> str:
    c = (((ex.doc.get("readings") or {}).get("comparable") or {}).get(tid)) or {}
    if not c or c.get("same"):
        return ""
    tg = c.get("targets") or {}
    return ('<p class="callout" role="note"><b>Not comparable.</b> %s scored different targets on the two systems '
            '(OS-OPT %s, CH %s): their rows differ in fields and size, so the OS-OPT/CH ratio of this test does not '
            'compare the systems.</p>' % (tid, escape(", ".join(tg.get("os") or [])), escape(", ".join(
                tg.get("ch") or []))))


# -------------------------------------------------------------------------------------------- future runs
def future_section(ex) -> str:
    f = (ex.doc.get("readings") or {}).get("future") or {}
    out = []
    s5 = f.get("TC-SER-05")
    if s5:
        rows = []
        for q in sorted(s5["queries"], key=lambda q: (len(q), q)):
            for r in sorted(s5["queries"][q], key=int):
                b = ("TC-SER-05", "queries", q, r)
                rows.append([q, r, ex.v(_p("future", *b, "tpl_ms"), "p50_ms", unit=True),
                             ex.v(_p("future", *b, "os_ms"), "p50_ms", unit=True),
                             ex.v(_p("future", *b, "ch_ms"), "p50_ms", unit=True),
                             ex.v(_p("future", *b, "ratio_tpl_ch")),
                             escape(str((s5["queries"][q][r].get("check") or {}).get("outcome", "-")
                                        if isinstance(s5["queries"][q][r].get("check"), dict) else
                                        s5["queries"][q][r].get("check") or "-"))])
        ing = []
        for tid, rr in sorted((s5.get("qlogs_tpl") or {}).items()):
            for r, v in sorted(rr.items()):
                ing.append([tid, r] + [ex.v(_p("future", "TC-SER-05", "qlogs_tpl", tid, r, k), k, unit=True)
                                       for k in ("rows", "rows_per_s", "bytes_per_row", "ratio_vs_parquet")])
        out.append('<h3 id="ser05">The qlogs queries on the OS-OPT template layout (TC-SER-05, addendum, not '
                   'scored)</h3><p class="note">OS-OPT serves the qlogs queries from obench-qlogs-tpl, the qlogs mapping with the '
                   'AWS template\'s index settings; hot p50 per query beside OS-OPT on obench-qlogs (TC-SER-01) and CH '
                   '(TC-SER-01). Geomean OS-OPT template / CH: %s (OS-OPT qlogs / CH: %s).</p>' % (
                       ex.v(_p("future", "TC-SER-05", "ratio_tpl_ch")), ex.v(_p("future", "TC-SER-05", "ratio_os_ch")))
                   + _t(["query", "round", "OS-OPT template p50", "OS-OPT qlogs p50", "CH p50", "template / CH",
                         "answer check"], rows, num=(2, 3, 4, 5))
                   + (("<h4>Ingest and storage of qlogs_tpl (unscored)</h4>" + _t(
                       ["test", "round", "rows", "rows/s", "B/row", "x Parquet"], ing, num=(2, 3, 4, 5))) if ing else ""))
    dr = f.get("drain")
    if dr:
        out.append('<p class="note" id="drain">Drain wait before each open-loop step (until neither system runs a query '
                   'of the previous step, at most 300 s): %s steps, longest %s s, %s capped at 300 s.</p>' % (
                       len(dr["steps"]), ex.v(_p("future", "drain", "max_s")), ex.v(_p("future", "drain", "capped"))))
    g = f.get("G-20")
    if g:
        bad = [x for x in g if x.get("status") == "fail"]
        out.append('<p class="note" id="g20">G-20 (empty answers in more than 25%% of a query\'s '
                   'parameter sets fail validation): %d unit(s) checked, %d failed%s.</p>' % (
                       len(g), len(bad), (": " + escape("; ".join("%s: %s" % (x["unit"], x.get("detail") or "")
                                                                for x in bad))) if bad else ""))
    return "".join(out)
