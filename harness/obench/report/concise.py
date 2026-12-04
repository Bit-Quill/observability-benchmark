# SPDX-License-Identifier: Apache-2.0
"""The concise view of a merged campaign report (D-122): concise.html beside index.html, four parts only.

1. Test summary: the headline ratio, versions and hardware, the dataset, the tests run with a pass mark per round.
2. Latency per query: each system's hot median (ms) and the OS-OPT/CH ratio, grouped by level, with a dot plot; a
   query that is not scored says why. With two or more rounds (D-183), each system's round spread (slowest / fastest
   round) and, in the plot, each round's median with the range the rounds span; a table above it lists every query
   whose rounds differ by SPREAD_FLAG or more on either system, with the per-round medians and ratios.
3. Appendix 1: the table definitions, each ClickHouse column beside its OS-OPT field, with the exact DDL and index
   files folded away.
4. Appendix 2: the query set, every query with the texts sent to each system.

Every query id opens its Appendix 2 entry in the side panel of the full report (obench.report.panel), so the page
needs no other script; without script the id is a plain link to the entry, which is also the print form. Each
test and query links to its entry in the full report. Everything is read from campaign-report.json, the workloads
appendix (tools/workloads_appendix.py) and the repo schema files; no host name, instance id, address or account id
is read into the page.

    python -m obench.report.concise <campaign-report.json> <out.html> [--name NAME]
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import sys
from html import escape

from . import categories as CATS
from . import envinfo, panel
from .. import conndiag, loaderrors, mergefail
from .html import CSS as BASE_CSS

FILE = "concise.html"
FULL = "index.html"
NAME = {"os": "OS-OPT", "ch": "CH"}
DATA = {"logs": ("otel_logs", "obench-logs"), "spans": ("otel_spans", "obench-spans"),
        "qlogs": ("otel_logs", "obench-qlogs"), "logs+spans": ("otel_logs + otel_spans", "obench-logs + obench-spans")}

CSS = r"""
main.cv{max-width:1180px;margin:0 auto;padding:4px 32px 72px}.cv h2{font-size:19px}.cv h3{font-size:14px;margin:16px 0 4px}
.cnav{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;margin:8px 0 0}.cnav a{color:var(--link)}
.mut{color:var(--muted)}.sm{font-size:12px}.ok{color:var(--ok)}.bad{color:var(--bad)}
.kp{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}.kp .k{flex:1 1 150px;border:1px solid var(--border);border-radius:6px;
padding:6px 10px;background:var(--panel)}.kp .k.big{flex:2 1 300px}.kp .v{font-size:20px;font-weight:700;
font-variant-numeric:tabular-nums}.kp .big .v{font-size:28px}.kp .l{font-size:12px;color:var(--muted);line-height:1.3}
.two{display:grid;grid-template-columns:1fr 1fr;gap:24px}table.kv th{width:112px;font-weight:500;border-bottom:1px solid var(--grid)}
table.kv td,table.kv th{padding:3px 6px}table.tt td:first-child{white-space:nowrap}td.c,th.c{text-align:center;white-space:nowrap}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.cos{color:var(--os)}.cch{color:var(--ch)}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin:0 4px 0 2px;vertical-align:0}.dot.os{background:var(--os)}
.dot.ch{background:var(--ch)}table.pq td{padding:2px 6px;vertical-align:middle}tr.grp td{background:var(--code);font-weight:600;
font-size:12px}tr.dim td{color:var(--muted)}tr.dim td.cos,tr.dim td.cch{opacity:.6}th.db,td.db{width:34%;min-width:220px}
.trk{position:relative;height:14px}.trk i{position:absolute}.trk .ln{top:6px;height:2px;background:var(--border)}
.trk .d{top:2px;width:10px;height:10px;margin-left:-5px;border-radius:50%}.trk .d.os{background:var(--os)}
.trk .d.ch{background:var(--ch)}tr.dim .trk .d{opacity:.45}.trk.ax span{position:absolute;transform:translateX(-50%);
font-size:10.5px;color:var(--muted);font-weight:400}table.pq td.tl{min-width:240px}
td.rsp,th.rsp{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;width:1%}td.rsp.hi{color:var(--bad);
font-weight:700}.trk.rr{height:26px}.trk.rr .rg{height:8px;border-radius:4px;opacity:.35}.trk.rr .rg.ch{top:2px;
background:var(--ch)}.trk.rr .rg.os{top:16px;background:var(--os)}.trk.rr .p{width:9px;height:9px;margin-left:-4.5px;
border-radius:50%;border:1px solid var(--bg)}.trk.rr .p.ch{top:1.5px;background:var(--ch)}.trk.rr .p.os{top:15.5px;
background:var(--os)}tr.dim .trk.rr i{opacity:.45}.lgd{display:inline-block;width:22px;height:8px;border-radius:4px;
opacity:.35;margin:0 3px 0 6px;vertical-align:0}.lgd.os{background:var(--os)}.lgd.ch{background:var(--ch)}
.rcb{margin:8px 0 14px;padding:8px 12px;border:1px solid var(--warn-bd);background:var(--warn-bg);border-radius:6px}
.rcb table{border-collapse:collapse;margin-top:6px;font-variant-numeric:tabular-nums}.rcb td,.rcb th{padding:2px 8px;
text-align:right}.rcb td:first-child,.rcb th:first-child{text-align:left;padding-left:0}.rcb th.g{text-align:center;
border-bottom:1px solid var(--border)}.rcb .bl{border-left:1px solid var(--border)}.rcb .hi{color:var(--bad);font-weight:700}
.bdg{font-size:10.5px;border-radius:8px;padding:0 6px;margin-left:4px;
white-space:nowrap;border:1px solid var(--warn-bd);background:var(--warn-bg);color:var(--fg);cursor:help}
.bdg.untimed{border-color:var(--border);background:var(--code)}.why{font-size:11.5px;color:var(--muted)}
.xpl{font-size:11.5px;color:var(--muted);margin:2px 0}
.qp2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.qp2 pre{margin:2px 0 6px;max-height:260px;overflow:auto}
.ql{font-size:11.5px;color:var(--muted)}section.cq{border-top:1px solid var(--grid);padding:6px 0 4px}
section.cq h3{font-size:13.5px;margin:2px 0}section.cq .xk{font-size:12px;color:var(--muted);margin:0 0 4px}
section.cq p{margin:3px 0}.nn{font-size:10.5px;color:var(--muted)}.cqn{font-size:12.5px;font-variant-numeric:tabular-nums}.warn{background:var(--warn-bg);
border-left:3px solid var(--warn-bd);padding:3px 8px}table.sbs2 th.ch{border-top:3px solid var(--ch)}
table.sbs2 th.os{border-top:3px solid var(--os)}table.sbs2 td{padding:1px 6px;font-size:12px}
.flds{columns:3 220px;font-size:12px}.flds div{break-inside:avoid}
@media (max-width:900px){.two,.qp2{grid-template-columns:1fr}main.cv{padding:4px 12px 48px}}
@media print{section.cq{break-inside:avoid-page}.qp2 pre{max-height:none}}
"""


# ------------------------------------------------------------------ formatting

def _ms(x) -> str:
    if x is None:
        return "-"
    return "{:,.0f}".format(x) if x >= 100 else ("%.1f" % x if x >= 1 else "%.2f" % x)


def _x(x, nd=2) -> str:
    return "-" if x is None else "%.*f\u00d7" % (nd, x)


def _n(x) -> str:
    return "-" if x is None else "{:,.0f}".format(x)


def _geo(v):
    v = [x for x in v if x and x > 0]
    return math.exp(sum(math.log(x) for x in v) / len(v)) if v else None


def _pv(k: str, v, text: str) -> str:
    """D-442: a P95 figure the independent check (twosyscheck) recomputes: key, exact value, shown text."""
    return '<span class="pv" data-k="%s" data-v="%r">%s</span>' % (escape(k), v, text)


def _p95_cell(q, s) -> str:
    """One system's P95 cell of a query: the value and, under 20 timed executions in a round, its count."""
    p = q.get("p") or {}
    v, n = p.get(s), p.get("n_" + s)
    if v is None:
        return "-"
    k = "t|q|%s|p95|%s" % (q["id"], s)
    return _pv(k, v, _ms(v)) + ((' <span class="nn">%s</span>' % _pv(k + "|n", n, "n=%d" % n)) if n and n < 20 else "")


def _p95_tip(doc, q, s) -> str:
    from .p95two import tip
    return "; ".join(t for t in (tip(doc, q["id"], s, i) for i in range(len(q.get("per_" + s) or []))) if t)


def _r95(q, extra=True) -> str:
    p = q.get("p") or {}
    if p.get("ratio") is None:
        return "-"
    k = "t|q|%s|r95" % q["id"]
    return _pv(k, p["ratio"], _x(p["ratio"])) + ((' <span class="mut">[%s&ndash;%s]</span>' % (
        _pv(k + "|lo", p["lo"], _x(p["lo"])), _pv(k + "|hi", p["hi"], _x(p["hi"])))) if extra else "")


P95_NOTE = ("Numbers shown are P95; which system is lower and the no-difference band are decided on medians (D-441).")


def p95_against(med, p95):
    """D-459: the system lower at P95 when the P95 ratio (OS-OPT / CH) points away from the median one, else None.
    The median ratio decides the side as the tiles do (below 1: OS-OPT lower, else CH); a P95 ratio of exactly 1
    favours neither system."""
    if not med or not p95 or med <= 0 or p95 <= 0:
        return None
    if 0 < med < 1:
        return "ch" if p95 > 1 else None
    return "os" if p95 < 1 else None


def _pd(k: str, s: str, text: str) -> str:
    """D-459: a statement of which system is lower (data-v os or ch) the independent check recomputes."""
    return '<span class="pd" data-k="%s" data-v="%s">%s</span>' % (escape(k), s, text)


SPREAD_FLAG = 1.5          # D-183: rounds whose medians differ by this factor or more are listed above the latency table


def _spread(vals) -> float | None:
    """Slowest / fastest of a system's per-round hot medians; None with fewer than two rounds."""
    v = [x for x in vals or [] if x and x > 0]
    return max(v) / min(v) if len(v) > 1 else None


def _rounds_txt(rs) -> str:
    return ("round " if len(rs) == 1 else "rounds ") + ", ".join(str(r) for r in rs)


def _ex(key: str) -> str:
    """The DOM id of an entry in the full report (obench.report.explain.Explainer.dom)."""
    return "ex-" + re.sub(r"[^A-Za-z0-9_-]", "-", key)


# ------------------------------------------------------------------ queries

def _split(reason: str) -> list:
    """D-208: an answer-gate reason and a D-184 reason of one query (joined by "; also "), apart."""
    i = (reason or "").find("; also failed executions in a serial latency unit")
    return [reason[:i], reason[i + len("; also "):]] if i >= 0 else [reason]


def _plain(reason: str):
    """One exclusion reason of a round in plain words; G-20 as (empty sets, sets) so rounds can be merged."""
    r = re.sub(r"^answer gate: ", "", reason or "")
    m = re.search(r"G-20: empty answers in (\d+) of (\d+)", r)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"not passed in \d+ of (\d+) literal sets: answers differ in (\d+) \(.*?\); (OpenSearch|ClickHouse) "
                  r"HTTP (\S+) in (\d+) of \d+", r)
    if m:                       # D-229: from the literal sets' own entries (as obench.report.compare)
        return "The two systems return different answers in %s of %s literal sets, and %s answered HTTP %s in %s " \
               "(TC-VAL-01)." % (m.group(2), m.group(1), m.group(3), m.group(4), m.group(5))
    m = re.search(r"error in \d+ of \d+ literal sets: (OpenSearch|ClickHouse) HTTP (\S+) in (\d+) of (\d+)"
                  r"(?: \((.*?)\))?(?:; |$)", r)
    if m:
        return "%s answered HTTP %s in %s of %s literal sets (TC-VAL-01)%s." % (
            m.group(1), m.group(2), m.group(3), m.group(4), (": " + m.group(5).rstrip(".")) if m.group(5) else "")
    m = re.search(r"mismatch in (\d+) of (\d+) literal sets(?! \(\d+ error)(?: \(the other ([^)]*)\))?", r)
    if m:                       # D-232: how many sets answered differently, and the others
        return "The two systems return different answers in %s of %s literal sets%s (TC-VAL-01)." % (
            m.group(1), m.group(2), (", the other " + m.group(3)) if m.group(3) else "")
    if "mismatch" in r:
        return "The two systems return different answers (TC-VAL-01)."
    if "G-13" in r:
        return "The OS-OPT answer hits a PPL result-size or join limit (G-13)."
    m = re.search(r"execution failed: (os|ch) error", r)
    if m:
        return "%s returns an error for this query as written (TC-VAL-01)." % NAME[m.group(1)]
    return r


def reason(per_run: list) -> str:
    """Why a query is not scored, from its exclusion row (one reason per round, empty where the round kept it)."""
    hit = [(i + 1, _plain(y)) for i, x in enumerate(per_run or []) if x for y in _split(x)]
    if not hit:
        return "Not kept by every round's answer gate."
    g20 = [p for _, p in hit if isinstance(p, tuple)]
    parts = []
    if g20:
        ks = sorted({k for k, _ in g20})
        parts.append("Too many empty answers: %s of %d literal sets returned no rows (G-20, limit 25%%)." % (
            str(ks[0]) if len(ks) == 1 else "%d-%d" % (ks[0], ks[-1]), g20[0][1]))
    parts += list(dict.fromkeys(p for _, p in hit if isinstance(p, str)))
    txt = " ".join(parts)
    if len({r for r, _ in hit}) < len(per_run):
        txt += " (%s)" % _rounds_txt(sorted({r for r, _ in hit}))
    return txt


def query_rows(doc: dict, wa: dict, cat=None, P=None) -> list:
    """Every catalog query of the appendix in catalog order, then any other query the campaign compared; "p" is the
    query's P95 display block (D-442, obench.report.p95two)."""
    from . import p95two
    P = P if P is not None else p95two.block(doc)
    mg = doc.get("merged") or {}
    mq = mg.get("queries") or {}
    common = set((mg.get("common") or {}).get("ids") or [])
    excl = {e["qid"]: e.get("per_run") or [] for e in doc.get("exclusions") or []}
    # D-309: the W1 appendix lists W1 queries only; D-363: a W2 report lists the W2 records (explain.workload_appendix)
    wl = str((doc.get("workload") or {}).get("id") or "w1")
    wq = {q: v for q, v in (wa.get("queries") or {}).items() if str((v or {}).get("workload") or "w1") == wl}
    notes = doc.get("validation_notes") or {}       # the catalog's explanation of each outcome other than match
    out = []
    for qid in list(wq) + [q for q in mq if q not in wq]:
        w, v = wq.get(qid) or {}, mq.get(qid) or {}
        uns = CATS.unscored(qid)
        if uns and qid not in mq:
            continue            # D-180: an unscored query is listed only by a campaign that timed it
        facts = dict(w.get("facts") or [])
        st = "unscored" if uns else "scored" if qid in common else ("excluded" if v.get("geomean") else "untimed")
        why = uns
        if st not in ("scored", "unscored"):
            why = reason(excl[qid]) if qid in excl else ""
            uns = cat.unsupported(qid) if cat is not None and qid in getattr(cat, "queries", {}) else {}
            if not why and uns:
                why = "; ".join("%s cannot run it as written: %s" % (NAME.get(s, s), t) for s, t in sorted(uns.items()))
            why = why or ("Not timed in this campaign." if st == "untimed" else "Not kept by every round's answer gate.")
        out.append({"id": qid, "title": w.get("title") or qid, "level": w.get("level") or 0,
                    "level_label": w.get("level_label") or "",
                    "uc": facts.get("Use cases", ""), "data": w.get("data") or "", "what": facts.get("What it measures", ""),
                    "window": (facts.get("Window") or "").split(" (")[0], "status": st, "why": why,
                    "ratio": v.get("geomean"), "spread": v.get("spread"), "per": v.get("per_stack") or [],
                    "os": v.get("os_ms"), "ch": v.get("ch_ms"), "per_os": v.get("per_stack_os_ms") or [],
                    "per_ch": v.get("per_stack_ch_ms") or [], "readings": [] if uns else v.get("readings") or [],
                    "rd": w.get("rendered") or {}, "notes": notes.get(qid) or [],
                    "text_note": str(w.get("report_note") or "").strip(),    # D-292
                    "p": (P["q"].get(qid) or {}) if qid in mq else {}})
    return out


# ------------------------------------------------------------------ test summary

def _units(doc):
    return ((doc.get("tests") or {}).get("gates") or {}).get("units") or []


def _round_numbers(doc) -> list:
    rs = sorted({u["round"] for u in _units(doc) if u.get("round") is not None})
    return rs or [r for run in doc.get("runs") or [] for r in (run.get("rounds") or [])]


def test_result(tid: str, doc: dict, qs: list) -> str:
    """The one-line reading of a test, from campaign-report.json; empty when the test has no single number."""
    pt = ((doc.get("tests") or {}).get("per_test") or {}).get(tid) or {}
    mg = doc.get("merged") or {}
    o = mg.get("overall") or {}

    def vals(d):
        return [x for x in ((d or {}).get("rounds") or {}).values() if isinstance(x, (int, float))]

    if tid == "TC-SER-01" and o.get("geomean"):
        n = o.get("n") or 0
        return "OS-OPT / CH %s over %d %s on medians (the score); per round %s" % (
            _x(o["geomean"]), n, "query" if n == 1 else "queries", " / ".join("%.2f" % x for x in o.get("per_stack") or [] if x))
    if tid == "TC-SER-04":
        sec = ((doc.get("readings") or {}).get("headline") or {}).get("merged", {}).get("second") or {}
        if sec.get("source") == "TC-SER-04" and sec.get("overall"):
            n = sec.get("n") or []           # D-256: over the headline's scored queries, as the published reading
            return "OS-OPT / CH %s with the CH query condition cache off%s" % (_x(sec["overall"]), (
                " over the %d scored %s of the headline" % (n[0], "query" if n[0] == 1 else "queries"))
                if n and len(set(n)) == 1 else "")
    if tid == "TC-SER-02":
        common = set((mg.get("common") or {}).get("ids") or [])
        r = [(e.get("os") or {}).get("geomean_ms") / (e.get("ch") or {}).get("geomean_ms") for q, e in pt.items()
             if q in common and isinstance(e, dict) and (e.get("os") or {}).get("geomean_ms")
             and (e.get("ch") or {}).get("geomean_ms")]
        if r:
            ah = (doc.get("tests") or {}).get("first_run_after_hot_pass")
            return "first run%s, OS-OPT / CH %s over %d queries" % (
                (" after the hot pass (%s)" % ", ".join("%s round %s" % (NAME.get(k.split("-", 1)[1], k), k.split("-")[0][1:])
                                                        for k in ah)) if ah else "", _x(_geo(r)), len(r))
    if tid == "TC-CAL-01":
        p = [(NAME[s], (pt.get(s) or {}).get("geomean_p50")) for s in ("os", "ch")]
        if all(v for _, v in p):
            return "driver floor p50: " + ", ".join("%s %.1f ms" % (s, v) for s, v in p)
    if tid == "TC-CAL-02":
        from .floor import DIFFS
        p = [(NAME[s], (pt.get(s) or {}).get("differences") or {}) for s in ("os", "ch")]
        if any(d for _, d in p):
            return "unscored; p50 cost of entering the query engine / of reading 100 rows: " + ", ".join(
                "%s %s / %s ms" % (s, *("%+.2f" % d[k] if isinstance(d.get(k), (int, float)) else "-"
                                        for k, _ in DIFFS[:2])) for s, d in p)
    if tid == "TC-ING-01":
        ing = mg.get("ingest") or {}
        fl = ["%s round %s: %s" % (NAME.get(s, s), r, loaderrors.flag_text(v["with_retries"]))
              for s in ("os", "ch") for r, v in sorted(((pt.get(s) or {}).get("load_errors") or {}).items())
              if v.get("with_retries")]
        if (ing.get("os") or {}).get("mean") and (ing.get("ch") or {}).get("mean"):
            return "load rate: OS-OPT %s rows/s (NDJSON _bulk), CH %s rows/s (Parquet)%s" % (
                _n(ing["os"]["mean"]), _n(ing["ch"]["mean"]), (" [%s]" % "; ".join(fl)) if fl else "")
        if fl:                                   # D-176: the flag stays beside the test when no rate is merged
            return "[%s]" % "; ".join(fl)
    if tid in ("TC-VAL-01", "TC-VAL-02"):
        cs = [((pt.get(str(r)) or {}).get("counts")) for r in _round_numbers(doc)]
        cs = [c for c in cs if c]
        if cs:
            c = cs[0]
            same = all(x == c for x in cs)
            return "%s%d same, %d within tolerance, %d differ, %d errors" % (
                "every round: " if same and len(cs) > 1 else "round 1: ", c.get("match", 0), c.get("approx", 0),
                c.get("mismatch", 0), c.get("error", 0))
    if tid == "TC-CAP-01":
        n = sum(1 for q in qs if q["status"] == "untimed")
        return "%d %s not timed: one system cannot run %s as written" % (
            n, "query" if n == 1 else "queries", "it" if n == 1 else "them") if n else ""
    if tid == "TC-STO-01" and pt.get("summary"):            # D-295
        out = []
        for r, sm in sorted(pt["summary"].items()):
            b = sm.get("bytes") or {}
            o, c = (b.get("os_disk") or {}).get("total"), (b.get("ch_disk") or {}).get("total")
            if isinstance(o, (int, float)) and isinstance(c, (int, float)) and c:
                out.append("round %s stored, logs and spans (OS-OPT live segments, CH active parts): OS-OPT %.2f "
                           "GB, CH %.2f GB, OS-OPT / CH %s" % (
                    r, o / 1e9, c / 1e9, _x(o / c)))
        if out:
            return "; ".join(out)
    if tid == "TC-WIN-01" and pt.get("cells"):              # D-297
        w = pt["cells"]
        n = sum(len(ws) for qs in (w.get("rounds") or {}).values() for ws in qs.values())
        k = len(w.get("problems") or [])
        return "%d query and window cells; %s" % (n, ("%d failed or skipped (listed below)" % k) if k else
                                                  "none failed or skipped")
    if tid in ("TC-ENV-02", "TC-ENV-03", "TC-ENV-04"):
        v = vals(pt)
        if v:
            lab, unit = {"TC-ENV-02": ("lowest sequential read", "MiB/s per CH node"),
                         "TC-ENV-03": ("lowest network rate", "Gbit/s per CH node"),
                         "TC-ENV-04": ("CPU score", "(sysbench, mean per CH node)")}[tid]
            f = (lambda x: "%.1f" % x) if tid == "TC-ENV-03" else _n
            lo, hi = min(v), max(v)
            return "%s %s %s" % (lab, f(lo) if hi <= lo * 1.01 else "%s to %s" % (f(lo), f(hi)), unit)
    return ""


def _mf(doc) -> dict:
    """D-179: {round: record} of the rounds whose OS-OPT indexes had failed segment merges (campaign-report.json)."""
    return (doc.get("tests") or {}).get("merge_failures") or {}


def mf_mark(doc, rounds=None) -> str:
    """D-179: the "[merges failed: OS-OPT round 1]" link to this page's explanation, for the given rounds (default:
    every round with failed merges); "" when none."""
    mf = _mf(doc)
    rs = [r for r in (mergefail.marked_rounds(mf) if rounds is None else mf) if rounds is None or
          int(r) in {int(x) for x in rounds}]
    return mergefail.mark_html(rs, wrap="<b>%s</b>")


def merge_failures_html(doc: dict) -> str:
    """D-179: the failed OS-OPT segment merges of each round, per index, and what they mean; "" when none."""
    mf = _mf(doc)
    if not mf:
        return ""
    from .html import table
    rws = [[escape(c) for c in row] for r in sorted(mf, key=int) for row in mergefail.rows(r, mf[r])]
    return ('<h3 id="%s">%s</h3><div class="warn">%s</div><p class="mut sm">G-21 reads the merge and segment stats of '
            'every loaded OS-OPT index and never stops a round (D-179). Nothing waits for OS-OPT merges before a '
            'query unit; the last column says whether they had finished before the round\'s first OS-OPT query unit. '
            'The OS-OPT latency, throughput and storage '
            'figures of these rounds carry the marker <b>[merges failed]</b>; the <a href="%s#%s">full report</a> '
            'has the same table in its ingest section.</p>%s' % (
                mergefail.ANCHOR, escape(mergefail.TITLE), "".join("<p>%s</p>" % escape(mergefail.explanation(r, mf[r]))
                                                                    for r in sorted(mf, key=int)),
                FULL, mergefail.ANCHOR, table(mergefail.HEAD, rws)))


def mapping_accepted_html(units: list) -> str:
    """D-357: the mapping differences G-22 accepted, per load unit (the full report's gates section has the same
    lines); "" when none."""
    mu = [u for u in units if u.get("mapping_accepted")]
    if not mu:
        return ""
    from .campaign_tests import NAME as TNAME, fx_anchor
    out = ['<h3 id="mapping-accepted">Mapping differences accepted (G-22)</h3><p class="mut sm">An index of the '
           'composite data format sets <code>store: true</code> on every text field by itself; G-22 accepts that one '
           'difference from the schema file and fails every other (D-357). The <a href="%s#mapping-accepted">full '
           'report</a> has the same lines next to the gates.</p>' % FULL]
    for u in sorted(mu, key=lambda x: (x.get("round") or 0, x.get("test") or "", x.get("system") or "")):
        out.append('<p><b>Round %s, <a href="%s#ma-%s">%s</a>, %s</b>: G-22 %s</p><ul>%s</ul>' % (
            u.get("round"), FULL, escape(fx_anchor(u)), escape(str(u.get("test"))),
            TNAME.get(u.get("system"), u.get("system")),
            "fail" if "G-22" in (u.get("gates_failed") or []) else "pass",
            "".join("<li>%s</li>" % escape(str(x)) for x in u["mapping_accepted"])))
    return "".join(out)


def test_rows(doc: dict, wa: dict, qs: list) -> list:
    tests = (doc.get("tests") or {}).get("tests_ran") or []
    units, rounds = _units(doc), _round_numbers(doc)
    purpose, titles = wa.get("test_purpose") or {}, wa.get("tests") or {}
    out = []
    for tid in tests:
        marks = []
        for r in rounds:
            ur = [u for u in units if u.get("test") == tid and u.get("round") == r]
            if not ur:
                marks.append(("-", "not run in round %d" % r))
            elif all(u.get("status") == "done" and not u.get("gates_failed") for u in ur):
                marks.append(("pass", "round %d: %d unit%s passed" % (r, len(ur), "" if len(ur) == 1 else "s")))
            else:
                marks.append(("fail", "round %d: " % r + "; ".join("%s %s%s" % (
                    NAME.get(u.get("system"), u.get("system")), u.get("status"),
                    (" (%s)" % ", ".join(u["gates_failed"])) if u.get("gates_failed") else "") for u in ur)))
        p = purpose.get(tid) or {}
        mfr = [r for r in rounds if str(r) in _mf(doc) and any(
            u.get("test") == tid and u.get("round") == r and u.get("system") == "os" for u in units)] \
            if _mf(doc) and mergefail.marks_test(tid) else []
        out.append({"id": tid, "title": (titles.get(tid) or {}).get("title") or tid, "what": p.get("what") or "",
                    "pass": p.get("pass") or "", "result": test_result(tid, doc, qs), "marks": marks,
                    **({"mf": mf_mark(doc, mfr)} if mfr else {})})
    return out


def serial_failures_html(doc: dict) -> str:
    """D-184 / D-185: the queries left out of the headline for failed executions in a serial latency unit, with what
    the client recorded and the over-limit probe's reading, and the sensitivity reading; empty when there are none."""
    rows = doc.get("serial_failures") or []
    if not rows:
        return ""
    from .campaign import serfail_table
    from .html import table
    sv = (doc.get("merged") or {}).get("sensitivity") or {}
    return ('<h3 id="serial-failures">Queries left out for failed executions</h3><p class="mut sm">An execution that '
            'failed on the engine\'s side (no answer within the time limit, a refusal, an engine error) is a result: '
            'the query is not in the headline and is listed here (D-184). The over-limit probe (TC-SER-06, unscored, '
            'D-185) times each query that timed out again with a 300 s limit.</p>' + serfail_table(rows, table)
            + ('<p class="sm"><b>Sensitivity reading</b> (not the headline): %s over %d queries against the headline '
               '%s, every query left out for failed executions added back (%s), each failed TC-SER-01 execution '
               'counted at the time limit or at the probe\'s median; values used: %s.%s</p>' % (
                   _x(sv.get("geomean")), sv.get("n") or 0, _x(sv.get("headline")), ", ".join(sv.get("added") or []) or
                   "none", escape("; ".join("%s %s" % (q, " | ".join(v)) for q, v in sorted((sv.get("values") or {}).items())))
                   or "-",
                   # D-241: as the full report, the queries another gate (the answer check) left out as well
                   escape(" Not added, left out by another gate in some round as well: %s." % ", ".join(sv["other_gate"]))
                   if sv.get("other_gate") else "") if sv else ""))


def failed_html(units: list) -> str:
    """D-173: the executions the client recorded as failed, per invalid or failed unit; empty when there are none."""
    fu = [u for u in units if u.get("failed_executions")]
    if not fu:
        return failed_loads_html(units) + row_checks_html(units)
    from .campaign_tests import FX_HEAD, NAME as TNAME, fx_anchor, fx_rows
    from .html import table
    out = ['<h3 id="failed-executions">Failed executions</h3><p class="mut sm">What the client recorded for each '
           'failed execution of an invalid or failed unit (its requests.parquet); the <a href="%s#failed-executions">'
           'full report</a> has the same rows next to the gates.</p>' % FULL]
    for u in sorted(fu, key=lambda x: (x.get("round") or 0, x.get("test") or "", x.get("system") or "")):
        fx = u["failed_executions"]
        more = fx["failed_total"] - len(fx["failed"])
        out.append('<p><b>Round %s, <a href="%s#fx-%s">%s</a>, %s</b>: %s, gates failed %s; %d failed execution%s%s</p>%s'
                   % (u.get("round"), FULL, escape(fx_anchor(u)), escape(str(u.get("test"))),
                      TNAME.get(u.get("system"), u.get("system")), escape(str(u.get("status"))),
                      escape(", ".join(u.get("gates_failed") or []) or "-"), fx["failed_total"],
                      "" if fx["failed_total"] == 1 else "s", " (first %d listed)" % len(fx["failed"]) if more > 0
                      else "", table(FX_HEAD, fx_rows(fx))))
    return "".join(out) + failed_loads_html(units) + row_checks_html(units)


def reruns_html(doc: dict) -> str:
    """D-462: every unit attempt and run that was rerun and is not scored, with why, as the full report's attempts
    table lists them; empty when nothing was rerun."""
    t = doc.get("tests") or {}
    rr, sup = t.get("reruns") or [], t.get("superseded") or []
    if not rr and not sup:
        return ""
    from .campaign_tests import NAME as TNAME
    from .html import table
    rows = [[escape(str(x.get("round"))), escape(str(x.get("test") or x.get("unit"))),
             escape(str(TNAME.get(x.get("system"), x.get("system") or "-"))), "a%s" % escape(str(x.get("attempt"))),
             escape(str(x.get("status"))), escape(str(x.get("started") or "-")), escape(str(x.get("ended") or "-")),
             escape(", ".join(x.get("gates_failed") or [])) or "-",
             escape("%s; attempt a%s is the one scored" % (x.get("why"), x.get("current")))] for x in rr]
    rows += [[escape(str(x.get("round"))), escape(str(x.get("unit"))), "-", escape(str(x.get("run"))),
              escape(str(x.get("status"))), "-", "-", "-",
              escape("superseded by %s%s" % (x.get("by"), (": " + str(x["why"])) if x.get("why") else ""))]
             for x in sup]
    return ('<h3 id="reruns">Reruns</h3><p class="mut sm">Every attempt is kept; only the current attempt of each unit '
            'is scored. Each earlier attempt and superseded run, with why it was rerun; the <a href="%s#attempts">full '
            'report</a> has the same rows.</p>' % FULL
            + table(["round", "test", "system", "attempt", "status", "started", "ended", "gates failed", ""], rows))


def row_checks_html(units: list) -> str:
    """D-178: the row check (G-03) queries the target did not answer, per failed or invalid load unit; empty when there
    are none."""
    fu = [u for u in units if u.get("row_checks_unread")]
    if not fu:
        return ""
    from .. import failedexec
    from .campaign_tests import NAME as TNAME, fx_anchor, rc_rows
    from .html import table
    out = ['<h3 id="row-checks-unread">Row checks not answered</h3><p class="mut sm">Each row check (G-03) query the '
           'target did not answer, as the client got it; the <a href="%s#row-checks-unread">full report</a> has the '
           'same rows next to the gates.</p>' % FULL]
    for u in sorted(fu, key=lambda x: (x.get("round") or 0, x.get("test") or "", x.get("system") or "")):
        out.append('<p><b>Round %s, <a href="%s#rc-%s">%s</a>, %s</b>: %s, gates failed %s</p>%s' % (
            u.get("round"), FULL, escape(fx_anchor(u)), escape(str(u.get("test"))),
            TNAME.get(u.get("system"), u.get("system")), escape(str(u.get("status"))),
            escape(", ".join(u.get("gates_failed") or []) or "-"), table(failedexec.ROWCHECK_HEAD,
                                                                         rc_rows(u["row_checks_unread"]))))
    return "".join(out)


def failed_loads_html(units: list) -> str:
    """D-174: the load requests the clients recorded as not accepted, per failed or invalid load unit; empty when
    there are none."""
    fu = [u for u in units if u.get("failed_loads")]
    if not fu:
        return ""
    from .campaign_tests import NAME as TNAME, fl_rows, fx_anchor
    from .. import failedexec
    from .html import table
    out = ['<h3 id="failed-loads">Failed load requests</h3><p class="mut sm">What the clients recorded for each load '
           'request that was not accepted (their request records); a bulk answered 502 may have been applied in part '
           'and stops the load, with nothing sent again (D-174). The <a href="%s#failed-loads">full report</a> has '
           'the same rows next to the gates.</p>' % FULL]
    for u in sorted(fu, key=lambda x: (x.get("round") or 0, x.get("test") or "", x.get("system") or "")):
        fl = u["failed_loads"]
        more = fl["failed_total"] - len(fl["failed"])
        out.append('<p><b>Round %s, <a href="%s#fl-%s">%s</a>, %s</b>: %s, gates failed %s; %d failed load request%s%s</p>%s'
                   % (u.get("round"), FULL, escape(fx_anchor(u)), escape(str(u.get("test"))),
                      TNAME.get(u.get("system"), u.get("system")), escape(str(u.get("status"))),
                      escape(", ".join(u.get("gates_failed") or []) or "-"), fl["failed_total"],
                      "" if fl["failed_total"] == 1 else "s", " (first %d listed)" % len(fl["failed"]) if more > 0
                      else "", table(failedexec.LOAD_HEAD, fl_rows(fl))))
    return "".join(out)

def load_errors_html(doc: dict) -> str:
    """D-176: every item and request error of each round's load, per system and target, as in the full report;
    empty when no load recorded an error."""
    pt = ((doc.get("tests") or {}).get("per_test") or {}).get("TC-ING-01") or {}
    les = {(s, int(r)): v for s in ("os", "ch") for r, v in ((pt.get(s) or {}).get("load_errors") or {}).items()}
    # D-427: the load errors of earlier attempts of the same load unit, after the current ones
    early = [((s, int(r)), x) for s in ("os", "ch") for r, lst in
             sorted(((pt.get(s) or {}).get("load_errors_earlier") or {}).items()) for x in lst or []]
    ovs = {(s, int(r)): v["loader_override"] for s in ("os", "ch")
           for r, v in ((pt.get(s) or {}).get("rounds") or {}).items() if (v or {}).get("loader_override")}
    # D-448: a rerun's request the load's own records do not show applied
    na = {(s, int(r)): v["loader_override_not_applied"] for s in ("os", "ch")
          for r, v in ((pt.get(s) or {}).get("rounds") or {}).items() if (v or {}).get("loader_override_not_applied")}
    # D-458: the loads whose override is the job's own (D-455)
    job = {(s, int(r)) for s in ("os", "ch") for r, v in ((pt.get(s) or {}).get("rounds") or {}).items()
           if (v or {}).get("loader_override_source") == "job"}
    na = {k: (dict(v, source="job") if k in job else v) for k, v in na.items()}
    if not les and not early and not ovs and not na:
        return ""
    from .campaign_tests import _nores_note, le_group_rows, le_req_rows
    from .html import table
    out = ['<h3 id="load-errors">Load errors</h3><p class="mut sm">Every item and request error of each round\'s load '
           'as its clients recorded them, grouped by kind, status and type, with what happened to them; the per-item '
           'list is linked per load, and the <a href="%s#load-errors">full report</a> has the same tables in its '
           'ingest section.</p>' % FULL]
    from .campaign_tests import not_applied_html, overrides_html
    out.append(overrides_html(ovs, job) + not_applied_html(na))
    items = [((s, r), le, None) for (s, r), le in sorted(les.items(), key=lambda kv: (kv[0][1], kv[0][0]))]
    items += [((s, r), x, "earlier attempt a%s, %s to %s, failed gates %s; not scored" % (
        x.get("attempt"), x.get("started") or "?", x.get("ended") or "?", ", ".join(x.get("gates_failed") or [])
        or "none")) for (s, r), x in sorted(early, key=lambda kv: (kv[0][1], kv[0][0], int(kv[1].get("attempt") or 0)))]
    for (s, r), le, label in items:
        fl = le.get("with_retries")
        out.append('<p><b>Round %s, %s</b> (%s)%s%s: <a href="%s">per-item list</a></p>' % (
            r, NAME.get(s, s), escape(str(le.get("status"))), (", " + escape(label)) if label else "",
            (" &mdash; <b>%s</b>" % escape(loaderrors.flag_text(fl))) if fl else "", escape(le["evidence"])))
        g, q = [], []
        for tgt, v in sorted((le.get("targets") or {}).items()):
            g += le_group_rows(s, r, tgt, v)
            q += le_req_rows(s, r, tgt, v)
            if v.get("conn_spread"):         # D-279: counts only, no address
                out.append('<p class="mut sm">%s: %s.</p>' % (escape(tgt), escape(conndiag.spread_text(v["conn_spread"]))))
            rc = v.get("rowcheck")
            if rc:
                out.append('<p><span class="bad">Row check (G-03) of %s differs</span>: %s rows expected, %s stored '
                           '(%+d); %s groups differ%s.</p>' % (escape(tgt), _n(rc.get("rows_expected")),
                                                              _n(rc.get("rows_got")), rc.get("rows_more") or 0,
                                                              _n(rc.get("groups_differ")), _nores_note(v)))
        if g:
            out.append(table(loaderrors.GROUP_HEAD, g))
        if q:
            out.append(table(loaderrors.REQ_HEAD, q))
    return "".join(out)


# ------------------------------------------------------------------ systems and data

def _spec(itype) -> str:
    s = envinfo.INSTANCE_SPECS.get(itype)
    return (" (%d vCPU, %d GiB)" % s) if s else ""


def _ebs(e) -> str:
    e = e or {}
    return "gp3 %s GB, %s IOPS, %s MiB/s per node" % (_n(e.get("gb")), _n(e.get("iops")), _n(e.get("throughput")))


def _hw_lines(h: dict) -> dict:
    """The comparable hardware of one round: role -> text (no instance id, host name, address or ARN)."""
    o, c = h.get("os") or {}, h.get("ch") or {}
    cl = h.get("clients") or []
    out = {}
    if o:
        ms = o.get("masters") or {}
        out["OS-OPT"] = "%s &times; %s%s data nodes%s; %s replicas; %s" % (
            o.get("count"), escape(str(o.get("instance_type"))), _spec(o.get("instance_type")),
            (", %s &times; %s dedicated masters" % (ms.get("count"), escape(str(ms.get("instance_type"))))) if ms else "",
            o.get("replicas"), _ebs(o.get("ebs")))
    if c:
        it = c.get("instance_type") or ((c.get("hosts") or [{}])[0]).get("instance_type")
        out["CH"] = "%s &times; %s%s, one shard per node, no replicas; data volume %s" % (
            c.get("count"), escape(str(it)), _spec(it), _ebs(c.get("data")))
    if cl:
        it = cl[0].get("instance_type") or (h.get("client_spec") or {}).get("instance_type")
        out["Load clients"] = "%d &times; %s%s, drive both systems" % (len(cl), escape(str(it)), _spec(it))
    return out


def systems_html(doc: dict) -> str:
    sysd = doc.get("systems") or {}
    vers, hw = sysd.get("versions") or {}, sysd.get("hardware") or {}
    runs = [r.get("run_id") for r in doc.get("runs") or []]
    order = [r for r in runs if r in hw or r in vers] or list(hw) or list(vers)
    rnd = {r.get("run_id"): (r.get("rounds") or [None])[0] for r in doc.get("runs") or []}
    rows = []
    vset = {}
    for rid in order:
        v = vers.get(rid) or {}
        mode = ((hw.get(rid) or {}).get("os") or {}).get("engine_mode")
        from ..swupdate import report_note
        osv = "Amazon OpenSearch Service %s (%s), service software %s%s%s" % (
            escape(str(v.get("os_version_number") or "n/a")), escape(str(v.get("os_engine_version") or "n/a")),
            escape(str(v.get("os_service_software") or "n/a")),
            # D-344: the domain's update, from the run env's os.service_software_updates
            escape(report_note((hw.get(rid) or {}).get("os") or {}, v.get("os_service_software"))),
            ", OpenSearch Optimized engine" if str(mode).upper() == "OPTIMIZED" else (
                ", engine mode %s" % escape(str(mode)) if mode else ""))
        chv = "ClickHouse %s, open source%s" % (escape(", ".join(v.get("ch_versions") or ["n/a"])), (
            " (git %s)" % escape(", ".join(x[:12] for x in v.get("ch_git_hashes") or []))) if v.get("ch_git_hashes") else "")
        vset.setdefault((osv, chv), []).append(rnd.get(rid))
    lines = {}
    for rid in order:
        for role, txt in _hw_lines(hw.get(rid) or {}).items():
            lines.setdefault(role, {}).setdefault(txt, []).append(rnd.get(rid))
    many = len(vset) > 1
    for (osv, chv), rs in vset.items():
        tag = (' <span class="mut">(%s)</span>' % _rounds_txt(rs)) if many else ""
        rows.append(("OS-OPT", "<b>%s</b>%s<br><span class=\"mut\">%s</span>" % (osv, tag, "<br>".join(
            "%s%s" % (t, (" (%s)" % _rounds_txt(r2)) if len(lines.get("OS-OPT", {})) > 1 else "")
            for t, r2 in (lines.get("OS-OPT") or {}).items()))))
        rows.append(("CH", "<b>%s</b>%s<br><span class=\"mut\">%s</span>" % (chv, tag, "<br>".join(
            "%s%s" % (t, (" (%s)" % _rounds_txt(r2)) if len(lines.get("CH", {})) > 1 else "")
            for t, r2 in (lines.get("CH") or {}).items()))))
    if lines.get("Load clients"):
        rows.append(("Load clients", "<br>".join(lines["Load clients"])))
    from .campaign import attempt_text          # D-202: a round whose job needed more than one attempt
    att = [(rnd.get(r.get("run_id")), attempt_text(r)) for r in doc.get("runs") or []]
    if any(t for _, t in att):
        rows.append(("Attempts", "<br>".join("round %s: %s" % (escape(str(n)), escape(t)) for n, t in att if t)))
    az = {}
    for rid in order:
        az.setdefault((hw.get(rid) or {}).get("az_id") or "n/a", []).append(rnd.get(rid))
    reg = {(hw.get(rid) or {}).get("region") for rid in order} - {None}
    topo = {(hw.get(rid) or {}).get("topology") for rid in order} - {None}
    rows.append(("Placement", "%s; %s; each round on its own fresh stack%s" % (
        escape(", ".join(sorted(reg)) or "n/a"), "; ".join("%s in %s" % (_rounds_txt(rs), escape(str(a)))
                                                            for a, rs in az.items()),
        (", topology %s" % escape(", ".join(sorted(topo)))) if topo else "")))
    head = ('<p class="sm %s">%s</p>' % ("bad" if many or not sysd.get("same_versions", True) else "mut",
                                         "The rounds ran different versions: see the rows below." if many else
                                         "Every round ran the same versions and the same hardware." if all(
                                             len(x) <= 1 for x in lines.values()) else
                                         "Every round ran the same versions; the hardware differs, see below."))
    from . import clustersettings, osident, shardplacement
    return (head + '<table class="kv">%s</table>' % "".join("<tr><th>%s</th><td>%s</td></tr>" % r for r in rows)
            + osident.html(sysd.get("os_identity") or {}, "<h3>Identity</h3>")           # D-188
            + clustersettings.html(_cs_recs(doc), concise=True)                           # D-271
            + shardplacement.concise_html(_sp_recs(doc))                                  # D-274
            + _caches_html(sysd))                                                         # D-317


def _caches_html(sysd: dict) -> str:
    from .caches import html as chtml
    body = chtml(sysd.get("caches") or {}, concise=True)
    return ("<h3>Caches</h3>" + body) if body else ""


def _sp_recs(doc: dict) -> dict:
    """D-274: {round run: its shard placement record} of the merged document, every round named (None: not
    recorded, a run before D-274 or a report built before it)."""
    rec = (doc.get("systems") or {}).get("os_shard_placement") or {}
    return {r.get("run_id"): rec.get(r.get("run_id")) for r in doc.get("runs") or [] if r.get("run_id")}


def _cs_recs(doc: dict) -> dict:
    """D-271: {round run: its cluster settings record} of the merged document, every round named (None for a round
    the document holds no record of: a report built before D-271)."""
    rec = (doc.get("systems") or {}).get("os_cluster_settings") or {}
    return {r.get("run_id"): rec.get(r.get("run_id")) for r in doc.get("runs") or [] if r.get("run_id")}


def _day(ns) -> str:
    try:
        return datetime.datetime.fromtimestamp(int(ns) / 1e9, datetime.timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return "n/a"


def dataset_html(doc: dict) -> str:
    ds = (doc.get("systems") or {}).get("datasets") or {}
    if not ds:
        return '<p class="mut sm">Dataset summary missing from this report.</p>'
    out = []
    for tier, d in sorted(ds.items()):
        rows, pq, sh, w = d.get("rows") or {}, d.get("parquet") or {}, d.get("shape") or {}, d.get("window") or {}
        tb = sum((v or {}).get("bytes", 0) for v in pq.values())
        nf = sum((v or {}).get("files", 0) for v in pq.values())
        if d.get("workload") == "w2":             # D-309: the one W2 table
            kv = [("Rows", "%s container log lines (W2)" % _n(rows.get("w2"))),
                  ("Size", "%.2f GB of Parquet in %d files (%.0f bytes per row)" % (
                      tb / 1e9, nf, tb / rows["w2"] if rows.get("w2") else 0)),
                  ("Time range", "%s days, %s to %s (UTC)" % (w.get("days"), _day(w.get("start_ns")),
                                                             escape(str(w.get("end") or "n/a"))[:10])),
                  ("Shape", "%s apps, %s namespaces, %s pods, %s nodes, %s clients, %s traces" % (
                      sh.get("apps"), sh.get("namespaces"), _n(sh.get("pods")), sh.get("nodes"), _n(sh.get("clients")),
                      _n(sh.get("traces")))),
                  ("Generator", "%s %s (w2), seed %s; manifest sha256 <code>%s</code>" % (
                      escape(str(d.get("generator"))), escape(str(d.get("generator_version"))), d.get("seed"),
                      escape(str(d.get("manifest_sha256") or "n/a"))[:16]))]
            out.append(('<h3>Dataset, tier %s</h3>' % escape(str(tier))) + '<table class="kv">%s</table>' % "".join(
                "<tr><th>%s</th><td>%s</td></tr>" % r for r in kv))
            continue
        bpr = ", ".join("%s %.0f" % (s, pq[s]["bytes"] / rows[s]) for s in ("logs", "spans")
                        if (pq.get(s) or {}).get("bytes") and rows.get(s))
        kv = [("Logs", "%s rows" % _n(rows.get("logs"))), ("Spans", "%s rows%s" % (_n(rows.get("spans")), (
                  ", %s traces" % _n(rows["trace_instances"])) if rows.get("trace_instances") else "")),
              ("Size", "%.2f GB of Parquet in %d files (bytes per row: %s)" % (tb / 1e9, nf, bpr or "n/a")),
              ("Time range", "%s days, %s to %s (UTC)" % (w.get("days"), _day(w.get("start_ns")),
                                                         escape(str(w.get("end") or "n/a"))[:10])),
              ("Shape", "%s simulated users, %s nodes, %s replicas per service, %s pod names, %s planted incidents" % (
                  _n(sh.get("users")), sh.get("nodes"), sh.get("replicas_per_service"), _n(sh.get("pod_names_total")),
                  sh.get("incidents"))),
              ("Log formats", ", ".join("%s %.0f%%" % (escape(k), 100 * v) for k, v in (d.get("log_formats") or {}).items())
               or "n/a"),
              ("Generator", "%s %s, seed %s; manifest sha256 <code>%s</code>" % (
                  escape(str(d.get("generator"))), escape(str(d.get("generator_version"))), d.get("seed"),
                  escape(str(d.get("manifest_sha256") or "n/a"))[:16]))]
        out.append(('<h3>Dataset, tier %s</h3>' % escape(str(tier))) + '<table class="kv">%s</table>' % "".join(
            "<tr><th>%s</th><td>%s</td></tr>" % r for r in kv))
    return "".join(out)


def kpis(doc: dict, qs: list, units: list, P=None) -> str:
    from . import p95two
    P = P if P is not None else p95two.block(doc)
    po = P["overall"]
    o = (doc.get("merged") or {}).get("overall") or {}
    g = o.get("geomean")
    sc = [q for q in qs if q["status"] == "scored"]
    ch_all = sum(1 for q in sc if q["readings"] and all(r == "lower latency: ch" for r in q["readings"]))
    os_all = sum(1 for q in sc if q["readings"] and all(r == "lower latency: os" for r in q["readings"]))
    if not any(q["readings"] for q in sc):        # a report.json written before D-122: the merged ratio only
        ch_all, os_all = sum(1 for q in sc if (q["ratio"] or 0) > 1), sum(1 for q in sc if (q["ratio"] or 2) < 1)
    ok = sum(1 for u in units if u.get("status") == "done" and not u.get("gates_failed"))
    per = [x for x in o.get("per_stack") or [] if x]
    # D-369: the tile shows the leader's advantage (a value of at least 1), so when OS-OPT leads it shows CH / OS-OPT
    # and must say so; the per-round tile and the test table keep OS-OPT / CH
    os_leads = g is not None and 0 < g < 1
    lead = "OS-OPT" if os_leads else "CH"
    ratio_label = "CH latency / OS-OPT latency" if os_leads else "OS-OPT latency / CH latency"
    # D-442: the tile shows the P95 ratio, the leader decided on the median headline (D-441)
    pg, plo, phi = (po.get("geo"), po.get("lo"), po.get("hi"))
    if pg and os_leads:
        pg, plo, phi = 1 / pg, 1 / phi, 1 / plo
    pval = _pv("t|ov|lead", pg, _x(pg)) if pg else _x(1 / g if os_leads else g)
    pint = (' (95%% interval %s&ndash;%s)' % (_pv("t|ov|lead|lo", plo, _x(plo)), _pv("t|ov|lead|hi", phi, _x(phi)))
            ) if pg and plo else ""
    per95 = [x for x in po.get("per_stack") or [] if x]
    w95 = p95_against(g, po.get("geo"))
    if w95:
        # D-459: P95 favours the other system, so the tile names both sides; the P95 ratio is the one of the system
        # lower at P95 (at least 1) and never sits under the median leader's name
        r9, l9, h9 = (po["geo"], po["lo"], po["hi"]) if w95 == "ch" else (1 / po["geo"], 1 / po["hi"], 1 / po["lo"])
        lead_tile = (
            '<div class="k big"><div class="v">%s</div><div class="l">at P95 %s is lower: %s P95 ratio, geometric '
            'mean over the %d queries every round scored (95%% interval %s&ndash;%s)%s; on medians, which decide, %s '
            'has the lower hot latency (median ratio %s %s)</div></div>' % (
                _pv("t|ov|lead95", r9, _x(r9)), _pd("t|ov|side95", w95, NAME[w95]),
                "OS-OPT / CH" if w95 == "ch" else "CH / OS-OPT", o.get("n") or len(sc),
                _pv("t|ov|lead95|lo", l9, _x(l9)) if l9 else "-", _pv("t|ov|lead95|hi", h9, _x(h9)) if h9 else "-",
                mf_mark(doc), _pd("t|ov|side50", "os" if os_leads else "ch", lead),
                "CH / OS-OPT" if os_leads else "OS-OPT / CH", _x(1 / g if os_leads else g)))
    else:
        lead_tile = (
            '<div class="k big"><div class="v">%s</div><div class="l">%s has the lower hot latency: %s, %s, '
            'geometric mean over the %d queries every round scored%s%s; decided on medians%s</div></div>' % (
                pval, lead, ratio_label, "P95 ratio" if pg else "median ratio (no execution lists recorded)",
                o.get("n") or len(sc), pint, mf_mark(doc), (" (median ratio %s)" % _x(1 / g if os_leads else g)) if pg
                else ""))
    tiles = [
        lead_tile,
        ('<div class="k"><div class="v">%d / %d</div><div class="l">queries lower on CH in every round%s</div></div>' % (
            ch_all, len(sc), ("; %d lower on OS-OPT" % os_all) if os_all else "")),
        ('<div class="k"><div class="v">%s</div><div class="l">%s OS-OPT / CH per round (%d rounds, one fresh '
         'stack each)</div></div>' % (
            ("%s&ndash;%s" % (_pv("t|ov|per|min", min(per95), "%.2f" % min(per95)),
                              _pv("t|ov|per|max", max(per95), "%.2f" % max(per95)))) if per95 else
            ("%.2f&ndash;%.2f" % (min(per), max(per))) if per else "-", "P95 ratio" if per95 else "median ratio",
            len(per95) if per95 else len(per))),
        ('<div class="k"><div class="v %s">%d / %d</div><div class="l">test units passed every gate</div></div>' % (
            "ok" if units and ok == len(units) else "bad", ok, len(units))),
        ('<div class="k"><div class="v">%d of %d</div><div class="l">queries scored; %d excluded, %d not timed%s</div></div>' % (
            len(sc), len(qs), sum(1 for q in qs if q["status"] == "excluded"), sum(1 for q in qs if q["status"] == "untimed"),
            "".join("; %d unscored (in no score)" % n for n in [sum(1 for q in qs if q["status"] == "unscored")] if n)))]
    return '<div class="kp">%s</div><p class="mut sm p95n">%s</p>' % ("".join(tiles), P95_NOTE)


def tests_html(rows: list, full_ids: set) -> str:
    mk = {"pass": '<span class="ok" title="%s">&#10003;</span>', "fail": '<span class="bad" title="%s">&#10007;</span>',
          "-": '<span class="mut" title="%s">&middot;</span>'}
    body = []
    for t in rows:
        tid = escape(t["id"])
        link = ('<a href="%s#%s"><code>%s</code></a>' % (FULL, _ex(t["id"]), tid)) if _ex(t["id"]) in full_ids else (
            "<code>%s</code>" % tid)
        res = escape(t["result"]) if t["result"] else ('<span class="mut">passes when %s</span>' % escape(t["pass"])
                                                       if t["pass"] else "")
        res += t.get("mf") or ""           # D-179: the failed merges marker of the test's OS-OPT figures
        body.append('<tr><td>%s</td><td>%s<div class="mut sm">%s</div></td><td class="c">%s</td><td title="%s">%s</td></tr>' % (
            link, escape(t["title"]), escape(t["what"]), " ".join(mk[m] % escape(tip) for m, tip in t["marks"]),
            escape(("Passes when " + t["pass"]) if t["pass"] and t["result"] else ""), res))
    return ('<table class="tt"><tr><th>test</th><th>what it checks</th><th class="c">%s</th><th>result</th></tr>%s</table>'
            '<p class="mut sm">&#10003; every unit of the test passed its gates in that round, &#10007; one did not, '
            '&middot; not run in that round (the plan runs some tests in one round only). Hover a mark for the units; '
            'a test id opens it in the full report.</p>' % (
                " ".join("R%d" % i for i in range(1, len(rows[0]["marks"]) + 1)) if rows else "", "".join(body)))


# ------------------------------------------------------------------ latency per query

class _Axis:
    def __init__(self, qs):
        v = [x for q in qs for x in [(q.get("p") or {}).get("os"), (q.get("p") or {}).get("ch")]
             + list((q.get("p") or {}).get("per_os") or []) + list((q.get("p") or {}).get("per_ch") or []) if x]
        self.lo = math.log10(max(min(v) * 0.7, 0.1)) if v else 0.0
        self.hi = math.log10(max(v) * 1.4) if v else 1.0

    def x(self, ms) -> float:
        return 100 * (math.log10(ms) - self.lo) / ((self.hi - self.lo) or 1)

    def html(self) -> str:
        ts = [t for t in (0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1e3, 2e3, 5e3, 1e4, 2e4, 5e4, 1e5)
              if self.lo <= math.log10(t) <= self.hi]
        return '<div class="trk ax" aria-hidden="true">%s</div>' % "".join('<span style="left:%.2f%%">%s</span>' % (
            self.x(t), ("%gs" % (t / 1000)) if t >= 1000 else ("%g ms" % t if i == 0 else "%g" % t))
            for i, t in enumerate(ts))

    def rounds(self, q) -> str:
        """Each system's per-round P95s (D-442) as dots on its own lane, with a bar over the range they span (D-183)."""
        out = []
        p = q.get("p") or {}
        for side, vals, name in (("ch", p.get("per_ch") or [], "CH"), ("os", p.get("per_os") or [], "OS-OPT")):
            xs = [self.x(v) for v in vals if v]
            out.append('<i class="rg %s" style="left:%.2f%%;width:%.2f%%"></i>' % (side, min(xs), max(max(xs) - min(xs), 0.4)))
            out += ['<i class="p %s" style="left:%.2f%%" title="%s round %d: P95 %s ms"></i>' % (
                side, self.x(v), name, i + 1, _ms(v)) for i, v in enumerate(vals) if v]
        label = "; ".join("%s rounds P95 %s ms" % (name, ", ".join(_ms(v) for v in vals))
                          for vals, name in ((p.get("per_os") or [], "OS-OPT"), (p.get("per_ch") or [], "CH")))
        return '<div class="trk rr" role="img" aria-label="%s">%s</div>' % (escape(label), "".join(out))

    def dots(self, q) -> str:
        p = q.get("p") or {}
        if not (p.get("os") and p.get("ch")):
            return '<span class="mut sm">not timed</span>'
        if _spread(q["per_os"]) and _spread(q["per_ch"]):
            return self.rounds(q)
        a, b = self.x(p["ch"]), self.x(p["os"])
        return ('<div class="trk" role="img" aria-label="OS-OPT P95 %s ms, CH P95 %s ms"><i class="ln" style="left:%.2f%%;'
                'width:%.2f%%"></i><i class="d ch" style="left:%.2f%%"></i><i class="d os" style="left:%.2f%%"></i></div>'
                % (_ms(p["os"]), _ms(p["ch"]), min(a, b), abs(a - b), a, b))


def _notes(q, tag="div") -> str:
    """The catalog's explanation of each validation outcome other than match that occurred (TC-VAL-01, TC-VAL-02)."""
    return "".join('<%s class="xpl"><b>%s:</b> %s</%s>' % (tag, escape(n["outcome"]), escape(n["text"]), tag)
                   for n in q.get("notes") or [])


def _badge(q) -> str:
    if q["status"] == "scored":
        return ""
    return '<span class="bdg %s" title="%s">%s</span>' % (q["status"], escape(q["why"]), {
        "untimed": "not timed", "unscored": "unscored"}.get(q["status"], "not scored"))


def _rsp(vals, cls="rsp") -> str:
    s = _spread(vals)
    c = " ".join(x for x in (cls, "hi" if s and s >= SPREAD_FLAG else "") if x)
    return '<td%s>%s</td>' % (' class="%s"' % c if c else "", _x(s))


def consistency_html(doc: dict, qs: list) -> str:
    """D-183: the queries whose per-round medians differ by SPREAD_FLAG or more on either system, round by round."""
    timed = [q for q in qs if _spread(q["per_os"]) and _spread(q["per_ch"])]
    if not timed:
        return ""
    flagged = sorted((q for q in timed if max(_spread(q["per_os"]), _spread(q["per_ch"])) >= SPREAD_FLAG),
                     key=lambda q: q["level"])     # the latency table's order: by level, catalog order within one
    nr = max(len(q["per_os"]) for q in timed)
    head = "".join('<th%s>R%d</th>' % (' class="bl"' if i == 0 else "", i + 1) for i in range(nr))
    def cells(vals, f):
        return "".join('<td%s>%s</td>' % (' class="bl"' if i == 0 else "", f(v)) for i, v in enumerate(vals))
    rows = []
    for q in flagged:
        ratios = [(a / b) if a and b else None for a, b in zip(q["per_os"], q["per_ch"])]
        rows.append('<tr><td><a href="#lat-%s"><code>%s</code></a></td>%s%s%s%s%s</tr>' % (
            escape(q["id"]), escape(q["id"]), cells(q["per_os"], _ms), _rsp(q["per_os"], ""),
            cells(q["per_ch"], _ms), _rsp(q["per_ch"], ""), cells(ratios, _x)))
    per = ((doc.get("merged") or {}).get("overall") or {}).get("per_stack") or []
    if per and flagged:          # with no flagged query the summary's per-round range already says it
        rows.append('<tr><td><b>headline</b></td><td class="bl" colspan="%d"></td><td class="bl" colspan="%d"></td>%s</tr>'
                    % (nr + 1, nr + 1, "".join('<td%s><b>%s</b></td>' % (' class="bl"' if i == 0 else "", _x(v))
                                               for i, v in enumerate(per))))
    lead = ('<b>%d of %d</b> timed queries have a hot median that differs by <b>%.1f&times; or more</b> between rounds on '
            'one system. For these, the per-query ratio depends on which round is read: compare them over all rounds, '
            'not round against round.' % (len(flagged), len(timed), SPREAD_FLAG)) if flagged else (
            'Every timed query&rsquo;s rounds agree within %.1f&times; on both systems.' % SPREAD_FLAG)
    table = ('<table><tr><th></th><th class="g bl" colspan="%d">OS-OPT hot median, ms</th><th class="g bl" colspan="%d">'
             'CH hot median, ms</th><th class="g bl" colspan="%d">OS-OPT / CH ratio</th></tr><tr><th>query</th>%s'
             '<th>spread</th>%s<th>spread</th>%s</tr>%s</table>' % (nr + 1, nr + 1, nr, head, head, head, "".join(rows))
             ) if rows else ""
    return ('<div class="rcb"><h3>Round-to-round consistency</h3><div>%s</div>%s<div class="mut sm">Spread = slowest / '
            'fastest round. Headline = the OS-OPT/CH ratio of each round over the common query set.</div></div>' % (
                lead, table))


def latency_html(doc: dict, qs: list, P=None) -> str:
    from . import p95two
    P = P if P is not None else p95two.block(doc)
    cats = P["cats"]
    ax = _Axis(qs)
    multi = any(_spread(q["per_os"]) and _spread(q["per_ch"]) for q in qs)     # D-183: two or more rounds
    rows = []
    for lv in sorted({q["level"] for q in qs}):
        key = "lvl%d" % lv
        lab = CATS.label(key) if lv else "Other queries"
        g = cats.get(key)
        rows.append('<tr class="grp"><td colspan="%d">%s%s</td></tr>' % (8 if multi else 6, escape(lab), (
            ' <span class="mut">OS-OPT / CH P95 %s</span>' % _pv("t|cat|%s|r95" % key, g, _x(g))) if g else ""))
        for q in [q for q in qs if q["level"] == lv]:
            qid = escape(q["id"])
            spreads = (_rsp(q["per_os"]) + _rsp(q["per_ch"])) if multi else ""
            rows.append('<tr id="lat-%s"%s><td><a href="#q-%s"><code>%s</code></a></td><td class="tl">%s%s%s</td>'
                        '<td class="n cos" title="%s">%s</td><td class="n cch" title="%s">%s</td><td class="n" title="%s">%s'
                        '</td>%s<td class="db">%s</td></tr>'
                        % (qid, "" if q["status"] == "scored" else ' class="dim"', qid, qid, escape(q["title"]),
                           _badge(q), (('<div class="why">%s</div>' % escape(q["why"])) if q["why"] else "") + _notes(q),
                           escape(_p95_tip(doc, q, "os")), _p95_cell(q, "os"), escape(_p95_tip(doc, q, "ch")),
                           _p95_cell(q, "ch"), escape("median ratio %s, %s" % (_x(q["ratio"]), ", ".join(
                               r for r in q["readings"] if r) or "no reading")), _r95(q, False), spreads, ax.dots(q)))
    return (('<p class="mut sm">%s The OS-OPT figures of these rounds were measured on indexes whose segment merges '
             'failed.</p>' % mf_mark(doc).strip() if mf_mark(doc) else "")
            + '<p class="mut sm">Hot latency of each query: the P95 of its timed executions (with n=&hellip; where a '
            'round had fewer than 20), the geometric mean over the rounds. <span class="dot os">'
            '</span>OS-OPT <span class="dot ch"></span>CH, log scale; the grey line is the gap. Ratio: OS-OPT P95 / CH '
            'P95, so above 1 means CH is faster. %s Hover a cell for the median, p90, p95, p99, max and n of each '
            'round. Greyed queries are not in the headline figure, with the reason under the '
            'title. Click a query for its texts and per-round numbers.%s</p>%s'
            '<table class="pq"><tr><th>query</th><th>title</th><th class="n">OS-OPT P95 ms</th><th class="n">CH P95 ms'
            '</th><th class="n">P95 ratio</th>%s<th class="db">%s</th></tr>%s</table>' % (
                P95_NOTE,
                (' With several rounds the plot shows each round&rsquo;s P95 as a dot and the range of the rounds as a '
                 'bar<span class="lgd ch"></span>CH<span class="lgd os"></span>OS-OPT; a short bar means the rounds '
                 'agree. Round spread = slowest / fastest round median (the noise rule, D-183), in red at %.1f&times; '
                 'or more.' % SPREAD_FLAG)
                if multi else "", consistency_html(doc, qs) if multi else "",
                '<th class="rsp">OS-OPT<br>round spread (median)</th><th class="rsp">CH<br>round spread (median)</th>'
                if multi else "",
                ax.html(), "".join(rows)))


# ------------------------------------------------------------------ appendices

def field_counts(run_paths) -> dict:
    """{signal: (leaf fields, source)} of the OS-OPT indexes: the leaf fields of the live mapping the first run's load
    recorded (G-22, D-162), else the fields the schema file lists (the templated fields appear only after a load).
    Leaf fields, not counting multi-fields such as body.keyword."""
    from .. import osmapping
    from . import targetmap
    rec = {}
    for p in run_paths or []:
        rec = targetmap.recorded_fields(p) if p and os.path.isdir(p) else {}
        if rec:
            break
    out = {}
    for sig in ("logs", "spans"):
        if rec.get(sig):
            out[sig] = (len(rec[sig]), "the live mapping the load recorded")
        else:
            out[sig] = (len(osmapping.listed_types(sig)), "the schema file's listed fields; the templates add one "
                                                          "field per attribute key at load")
    return out


def _run_env(run_paths) -> dict:
    """The env of the report's first run that has one ({} when none)."""
    from ..rundir import read_json
    for p in run_paths or []:
        if p and os.path.isdir(p):
            env = read_json(os.path.join(p, "env.redacted.json"), {}) or read_json(os.path.join(p, "env.json"), {})
            if env:
                return env
    return {}


W2_OS_FILE = "w2/obench-w2-index.json"


def _w2_schema(run_paths=()) -> dict:
    """D-369: the one W2 table: the OS-OPT index body as TC-ING-01 sends it (w2schema.os_body) beside the ClickHouse
    w2_logs table. Both systems name every W2 field alike (D-306), so each field pairs with the column of its name.
    D-383: the body has the run's cache policy (caches.create_settings), and a run that recorded another version of
    the W2 file gets the notice the W1 tables have (`loaded`), with the settings its index reported."""
    from .. import caches, chschema, w2schema
    from .model import ch_system
    cs = ch_system()
    # the W2 DDL takes a plain identifier as its database; the appendix shows the placeholder the W1 tables show
    ddl = chschema.local_ddl(cs, "db", chschema.W2).replace(" db.", " <db>.", 1)
    body = w2schema.os_body()
    body["settings"].update(caches.create_settings(_run_env(run_paths)))
    cols, idx, keys = envinfo._ch_table(ddl)
    keys = dict(keys, **{"PARTITION BY": keys.get("PARTITION BY") or "(none)"})     # W2 is not partitioned
    ch_types = dict(cols)
    props = (body.get("mappings") or {}).get("properties") or {}
    pairs = []
    for f, v in props.items():
        ft = str(v.get("type", "object")) + (" (index: false)" if v.get("index") is False else "")
        if f in ch_types:
            pairs.append((f, ft, f, ch_types[f], ""))
        else:
            pairs.append((f, ft, "(none)", "", "no ClickHouse column"))
    pairs += [("(none)", "", c, t, "no OS-OPT field") for c, t in cols if c not in props]
    return {"label": "W2 logs", "ch": chschema.table(cs, chschema.W2), "os": "obench-w2", "cols": cols, "idx": idx,
            "keys": keys, "pairs": pairs, "ddl": ddl, "osj": json.dumps(body, indent=2), "nos": len(props),
            "fields": (len(props), "the W2 schema file's fields"),
            "loaded": loaded_from_other_file(run_paths, "w2", W2_OS_FILE, w2schema.os_file_text())}


# D-370: the OS-OPT schema file each W1 layout creates its indices from, relative to schemas/opensearch
DEFAULT_OS_FILES = {"logs": "obench-logs-index.json", "spans": "obench-spans-index.json"}
LOGS_LAYOUT_FILES = {"single": "obench-logs-index.json", "daily": "daily/obench-logs-ch-exact-template.json",
                     "ch-exact": "chexact/obench-logs-chexact-index.json",
                     "ch-exact-np": "chexact/obench-logs-chexact-np-index.json",
                     "ch-exact-gen": "gen/obench-logs-gen-index.json"}                  # D-416
SPANS_LAYOUT_FILES = {"current": "obench-spans-index.json", "improved": "improved/obench-spans-improved-index.json",
                      "improved-np": "improved/obench-spans-improved-np-index.json",
                      "improved-gen": "gen/obench-spans-gen-index.json"}                 # D-416


def os_schema_files(run_paths=()) -> dict:
    """D-370: {signal: schema file} of the OS-OPT logs and spans layouts the report's runs used (their env's
    `os_logs_layout` and `os_spans_layout`; the first run that names a layout decides). A run that names none, and
    every run before D-299 and D-320, had the single logs index and the current spans index."""
    from .. import oslayout, osspans
    from ..rundir import read_json
    logs = spans = None
    for p in run_paths or []:
        if not p or not os.path.isdir(p):
            continue
        env = read_json(os.path.join(p, "env.redacted.json"), {}) or read_json(os.path.join(p, "env.json"), {}) or {}
        if logs is None and env.get("os_logs_layout"):
            logs = (env["os_logs_layout"] or {}).get("layout") or oslayout.DEFAULT
        if spans is None and env.get("os_spans_layout"):
            spans = (env["os_spans_layout"] or {}).get("layout") or osspans.DEFAULT
    return {"logs": LOGS_LAYOUT_FILES.get(logs or "single", DEFAULT_OS_FILES["logs"]),
            "spans": SPANS_LAYOUT_FILES.get(spans or "current", DEFAULT_OS_FILES["spans"])}


def _index_part(b: dict) -> dict:
    """The settings and mappings of an index body, or of an index template's `template` part."""
    return b["template"] if isinstance(b.get("template"), dict) else b


def _os_name(osn: str) -> str:
    """The index name a schema file stands for in the table header: obench-logs, obench-logs-chexact, ..."""
    return re.sub(r"(-index|-template)?\.json$", "", os.path.basename(osn))


def _no_index_paths(props: dict, pre: str = "") -> set:
    out = set()
    for k, v in (props or {}).items():
        if v.get("properties"):
            out |= _no_index_paths(v["properties"], pre + k + ".")
        elif v.get("index") is False:
            out.add(pre + k)
    return out


def _pairs_of_layout(pairs: list, body: dict) -> list:
    """D-370: the field map of the default file (targetmap.pairs) for another layout's file: its fields with
    `index: false` marked, the default file's listed fields it does not have left out, and its own extra fields
    (the attribute key and item arrays, the 5-minute bucket) added with no ClickHouse column. Dynamic-template rows
    and ClickHouse-only rows are kept."""
    from .. import osmapping
    props = (body.get("mappings") or {}).get("properties") or {}
    mine = osmapping.leaves(props)
    off = _no_index_paths(props)
    out, seen = [], set()
    for f, ft, c, ct, n in pairs:
        is_template_row = "*" in f or "dynamic template" in ft
        if f != "(none)" and not is_template_row and f not in mine:
            continue
        seen.add(f)
        out.append((f, ft + (" (index: false)" if f in off else ""), c, ct, n))
    for f, t in mine.items():
        if f not in seen:
            out.append((f, t + (" (index: false)" if f in off else ""), "(none)", "",
                        "OS-OPT field of this layout; no ClickHouse column"))
    return out


def _schemas(root: str, run_paths=(), workload: str = "w1") -> list:
    """The tables of the current comparison (model.ch_system): the OS-OPT index beside the ClickHouse table; a W2
    report has the one W2 table (D-369)."""
    from .. import chschema
    from . import targetmap
    from .model import ch_system
    if workload == "w2":
        return [_w2_schema(run_paths)]
    cs = ch_system()
    counts = field_counts(run_paths)
    files = os_schema_files(run_paths)
    out = []
    for sig, label in (("logs", "Logs"), ("spans", "Spans")):
        osn = files[sig]
        try:
            ddl = chschema.local_ddl(cs, "<db>", sig)
            osj = open(os.path.join(root, "schemas", "opensearch", osn), encoding="utf-8").read()
            pairs = targetmap.pairs(sig, cs)
        except (OSError, ValueError):
            continue
        body = _index_part(json.loads(osj))
        fields = counts[sig]
        if osn != DEFAULT_OS_FILES[sig]:
            pairs = _pairs_of_layout(pairs, body)
            if fields[1] != "the live mapping the load recorded":     # the layout's own file, not the default's
                from .. import osmapping
                fields = (len(osmapping.leaves((body.get("mappings") or {}).get("properties") or {})), fields[1])
        cols, idx, keys = envinfo._ch_table(ddl)
        flat = envinfo._os_props(body)
        out.append({"label": label, "ch": chschema.table(cs, sig), "os": _os_name(osn), "cols": cols, "idx": idx,
                    "keys": keys, "pairs": pairs, "ddl": ddl, "osj": osj, "fields": fields,
                    "nos": sum(1 for k, _ in flat if "." not in k),
                    "loaded": loaded_from_other_file(run_paths, sig, osn, osj)})
    return out


def loaded_from_other_file(run_paths, sig: str, osn: str, osj: str) -> dict | None:
    """D-248, D-251: when a run of the report recorded another sha256 for the OS-OPT index file than this tree's
    (versions.lock.json `schema_files`), the settings of its loaded index that differ from this file, as the index
    reported them after the load (os-indices.json): {run, recorded, diff: [{setting, want, live}]}; None otherwise."""
    import hashlib
    from ..ossettings import settings_diff
    from ..rundir import read_json
    here = hashlib.sha256(osj.encode("utf-8")).hexdigest()
    for p in run_paths or []:
        if not p or not os.path.isdir(p):
            continue
        rec = ((read_json(os.path.join(p, "versions.lock.json"), {}) or {}).get("schema_files") or {}).get(
            "opensearch/" + osn)
        if not rec or rec == here:
            continue
        live = envinfo.os_live(p)
        ix = next((v for k, v in sorted(((live.get("indices") or {}) if isinstance(live, dict) else {}).items())
                   if re.match(r"^obench-%s-" % sig, str(k))), None)
        st = (ix or {}).get("settings") if isinstance(ix, dict) else None
        if not isinstance(st, dict):
            return {"run": os.path.basename(p.rstrip("/")), "recorded": rec, "diff": None}
        return {"run": os.path.basename(p.rstrip("/")), "recorded": rec,
                "diff": settings_diff(_index_part(json.loads(osj)).get("settings") or {}, st)}
    return None


def _loaded_html(t) -> str:
    ld = t.get("loaded")
    if not ld:
        return ""
    head = ("The runs of this report created <code>%s</code> from another version of this file (sha256 %s recorded by "
            "run %s)" % (escape(t["os"]), escape(ld["recorded"][:12]), escape(ld["run"])))
    if ld["diff"] is None:
        return '<p class="mut sm">%s; the run recorded no live settings of the index.</p>' % head
    if not ld["diff"]:
        return '<p class="mut sm">%s; its live settings match this file\'s.</p>' % head
    return '<p class="mut sm">%s. As the index reported them after the load (os-indices.json): %s.</p>' % (
        head, "; ".join("<code>%s</code> %s (this file: %s)" % (
            escape(x["setting"][len("index."):]), escape(json.dumps(x["live"])),
            "not set" if x["want"] is None else escape(json.dumps(x["want"]))) for x in ld["diff"]))


def tables_html(root: str, run_paths=(), workload: str = "w1") -> str:
    from ..systems import NAME as SYS_NAME
    from .model import ch_system
    out = ['<p class="mut sm">Each OS-OPT field beside the ClickHouse column or map key that holds the same value, from '
           'the schema files of this code tree. Both systems load the same rows (gate G-03 checks counts per group '
           'and totals after each load).</p>']
    for t in _schemas(root, run_paths, workload):
        k = t["keys"]
        rows = "".join('<tr><td><code>%s</code></td><td class="mut">%s</td><td><code>%s</code></td><td class="mut">%s'
                       '</td></tr>' % (escape(f), escape(ft), escape(c if c != "(none)" else "-"), escape(n or ct))
                       for f, ft, c, ct, n in t["pairs"])
        out.append('<h3>%s</h3><p class="sm">ClickHouse (%s) <code>%s</code>: %d columns, engine %s, partitioned by '
                   '<code>%s</code>, sorted by <code>%s</code>, %d data-skipping or text indexes. OS-OPT index '
                   '<code>%s</code>: %d leaf fields (%s; not counting multi-fields such as body.keyword).</p>'
                   '<table class="sbs2"><tr><th colspan="2" class="os">OS-OPT '
                   '<code>%s</code></th><th colspan="2" class="ch">ClickHouse <code>%s</code></th></tr><tr><th>field</th>'
                   '<th>type</th><th>column</th><th>type or note</th></tr>%s</table><details><summary class="sm">Exact '
                   'ClickHouse DDL and OS-OPT index file</summary><div class="qp2"><pre>%s</pre><pre>%s</pre></div>'
                   '</details>' % (t["label"], escape(SYS_NAME[ch_system()]), t["ch"], len(t["cols"]), escape(str(k.get("ENGINE ="))),
                                   escape(str(k.get("PARTITION BY"))), escape(str(k.get("ORDER BY"))), len(t["idx"]),
                                   t["os"], t["fields"][0], escape(t["fields"][1]), t["os"], t["ch"], rows, escape(t["ddl"].rstrip()),
                                   escape(t["osj"].rstrip())))
        out.append(_loaded_html(t))
    return "".join(out)


def _pair(rd: dict) -> str:
    from .model import ch_system
    cs = ch_system() == "cs"         # D-158: a ClickStack comparison shows the ClickStack text that ran
    db = rd.get("clickstack_database") if cs else rd.get("clickhouse_database")
    sql = rd.get("clickstack_sql") if cs else rd.get("clickhouse_sql")
    return ('<div class="qp2"><div><div class="ql"><span class="dot os"></span>PPL sent to OS-OPT</div><pre>%s</pre></div>'
            '<div><div class="ql"><span class="dot ch"></span>SQL sent to %s%s</div><pre>%s</pre></div></div>' % (
                escape(rd.get("ppl") or "(not sent)"), "ClickHouse (ClickStack)" if cs else "CH",
                (" (database %s)" % escape(db)) if db else "", escape(sql or "(not sent)")))


def _level_label(q: dict) -> str:
    """'Level 2: Group-by count': the W1 catalog's label, or the label of the query's own workload catalog (D-363)."""
    return ("Level %d: %s" % (q["level"], q["level_label"])) if q.get("level_label") else CATS.label("lvl%d" % q["level"])


def query_entry(q: dict, full_ids: set, doc=None) -> str:
    doc = doc or {}
    qid = escape(q["id"])
    per = " / ".join(("%.2f" % x) if x else "-" for x in q["per"])
    p = q.get("p") or {}
    nums = ('<p class="cqn"><span class="cos">OS-OPT P95 %s ms</span> &middot; <span class="cch">CH P95 %s ms</span> '
            '&middot; OS-OPT / CH P95 <b>%s</b></p><p class="cqn mut">medians (decide which is lower): OS-OPT %s ms, '
            'CH %s ms, ratio %s%s</p>' % (_p95_cell(q, "os"), _p95_cell(q, "ch"), _r95(q), _ms(q["os"]), _ms(q["ch"]),
                                          _x(q["ratio"]), (" &middot; per round %s" % per) if len(q["per"]) > 1 else "")
            ) if q["ratio"] and p.get("ratio") else ""
    for s, nm in (("os", "OS-OPT"), ("ch", "CH")):
        if nums and _p95_tip(doc, q, s):
            nums += '<p class="cqn mut sm">%s %s</p>' % (nm, escape(_p95_tip(doc, q, s)))
    lit = q["rd"].get("literals") or {}
    rd_note = ('<p class="mut sm">As sent in round %s, literal set %s%s; other rounds and iterations draw other '
               'literals from the same rotation, the same on both systems.</p>' % (
                   escape(str(q["rd"].get("round", 1))), escape(str(q["rd"].get("literal_set", 0))), (": " + ", ".join(
                       "<code>%s=%s</code>" % (escape(str(a)), escape(str(b))) for a, b in lit.items())) if lit else "")
               ) if q["rd"] else ""
    tbl = DATA.get(q["data"])
    full = ('<p class="sm"><a href="%s#%s">Answer checks, every round and every literal set in the full report</a></p>' % (
        FULL, _ex(q["id"]))) if _ex(q["id"]) in full_ids else ""
    return ('<section class="xe cq" id="q-%s" data-kind="Query" data-key="%s" data-home="lat-%s"><h3><code>%s</code> %s'
            '%s</h3><p class="xk">%s%s%s%s</p>%s%s%s%s%s%s</section>' % (
                qid, qid, qid, qid, escape(q["title"]), _badge(q),
                escape(_level_label(q)) if q["level"] else "query outside the catalog",
                (" &middot; " + escape(q["uc"])) if q["uc"] else "",
                (" &middot; reads <code>%s</code> on CH, <code>%s</code> on OS-OPT" % tbl) if tbl else "",
                (" &middot; window " + escape(q["window"])) if q["window"] else "",
                ("<p>%s</p>" % escape(q["what"])) if q["what"] else "",
                (('<p class="warn sm">%s</p>' % escape(q["why"])) if q["why"] else "") + _notes(q, "p")
                + (('<p class="sm"><b>Text change:</b> %s</p>' % escape(q["text_note"])) if q.get("text_note") else ""),
                nums, rd_note,
                _pair(q["rd"]), full))


def queries_html(qs: list, full_ids: set, doc=None) -> str:
    out = ['<p class="mut sm">Every query of the catalog, by level, with the texts sent to each system. A query id in '
           'the latency table opens its entry here in the side panel.</p>']
    for lv in sorted({q["level"] for q in qs}):
        out.append("<h3>%s</h3>" % escape(_level_label(next(q for q in qs if q["level"] == lv)) if lv else
                                          "Other queries"))
        out += [query_entry(q, full_ids, doc) for q in qs if q["level"] == lv]
    return "".join(out)


# ------------------------------------------------------------------ page

def _ch_schema(doc: dict) -> str:
    """D-261: the ClickHouse schema CH stands for on the page ("ClickStack schema"), as the full report's header names
    it: the report's own `ch_system`, else the comparison being built."""
    from ..systems import LONG_NAME
    from .model import ch_system
    return LONG_NAME.get(doc.get("ch_system") or ch_system(), LONG_NAME[ch_system()]).split(", ", 1)[1]


def storage_html(doc: dict) -> str:
    """TC-STO-01: the full report's storage table per round (report.storage, the same values), or "" when the
    campaign has no TC-STO-01 record with its cross-checks."""
    sm = ((((doc.get("tests") or {}).get("per_test") or {}).get("TC-STO-01") or {}).get("summary")) or {}
    if not sm:
        return ""
    from . import storage as sto
    from .html import table
    tiers = sorted(((doc.get("systems") or {}).get("datasets") or {}))
    from .summary import unsettled_targets
    bad = unsettled_targets(doc)                       # D-387: say so when a reading had not settled
    when = ("read after the data settled" if not bad else
            "read at the settle limit, before the merges ended, for %s (the others after the data settled)"
            % ", ".join(bad))
    from .campaign_tests import append_only_html          # D-446: the loads whose indices were append-only
    sto_pt = (((doc.get("tests") or {}).get("per_test") or {}).get("TC-STO-01") or {})
    ao = append_only_html([tuple(x) for x in (sto_pt.get("append_only") or [])], cls="mut sm",
                          job=[tuple(x) for x in (sto_pt.get("append_only_job") or [])])      # D-458
    return ('<p class="mut sm">What the stored data takes on each system, %s. The figures '
            'come from the systems\' own statistics, in exact bytes, shown in GB (10^9 bytes). Every size counts '
            'every stored copy; OS-OPT is counted by its live segments, ClickHouse by its active parts (D-467). The <a href="%s#test-TC-STO-01">full report</a> has the same tables.</p>' % (when, FULL)
            + ao + sto.html(sm, table, tier=tiers[0] if len(tiers) == 1 else None, cls="mut sm",
                            mark=lambda r: mf_mark(doc, [r])))


def storage_errors_html(doc: dict) -> str:
    """Every TC-STO-01 error and failed cross-check, listed in the test summary as well."""
    from . import storage as sto
    es = sto.errors(((((doc.get("tests") or {}).get("per_test") or {}).get("TC-STO-01") or {}).get("summary")))
    if not es:
        return ""
    return ('<h3 id="storage-errors">Storage errors (TC-STO-01)</h3><div class="warn"><ul>%s</ul></div>'
            % "".join("<li>%s</li>" % escape(e) for e in es))


def window_errors_html(doc: dict) -> str:
    """Every failed or skipped TC-WIN-01 cell, listed in the test summary as well."""
    es = (((((doc.get("tests") or {}).get("per_test") or {}).get("TC-WIN-01") or {}).get("cells")) or {}).get(
        "problems") or []
    if not es:
        return ""
    return ('<h3 id="window-errors">Time-range scaling: failed or skipped cells (TC-WIN-01)</h3><div class="warn">'
            '<ul>%s</ul></div>' % "".join("<li>%s</li>" % escape(e) for e in es))


def aa_errors_html(doc: dict) -> str:
    """D-451: every failed timed execution of TC-AA-01 (the A/A noise floor), listed in the test summary as well."""
    es = ((((doc.get("tests") or {}).get("per_test") or {}).get("TC-AA-01") or {}).get("failed")) or []
    if not es:
        return ""
    return ('<h3 id="aa-errors">A/A noise floor: failed timed executions (TC-AA-01)</h3><div class="warn">'
            '<p>A result of the engine; the drift reads only the answered executions (D-451).</p>'
            '<ul>%s</ul></div>' % "".join("<li>%s</li>" % escape(e) for e in es))


def window_html(doc: dict) -> str:
    """TC-WIN-01: the median latency of every query at every window on both systems, OS-OPT / CH per window, each
    system's ratio to the shortest window, and every failed or skipped cell by name; "" without TC-WIN-01."""
    w = ((((doc.get("tests") or {}).get("per_test") or {}).get("TC-WIN-01") or {}).get("cells")) or {}
    if not w:
        return ""
    from .html import table
    out = ['<p class="mut sm">Each query at each time window: %d warm-up and %d timed executions per cell, each on '
           'a window of its own. The value is the median of the timed executions in ms. "x 15m" is the ratio to the '
           'same system\'s shortest window. A cell is skipped when its answer reaches the result limit. The <a '
           'href="%s#test-TC-WIN-01">full report</a> has the charts.</p>' % (
               w.get("warmup") or 0, w.get("iters") or 0, FULL)]
    wins = w.get("windows") or []
    for rnd, qs in sorted((w.get("rounds") or {}).items()):
        rows = []
        for q in sorted(qs, key=lambda x: (len(x), x)):
            for win in wins:
                c = qs[q].get(win) or {}
                o, h = c.get("os") or {}, c.get("ch") or {}
                rows.append([escape(q), escape(win), _ms(o.get("median_ms")), _ms(h.get("median_ms")),
                             _x(c.get("os_vs_ch")), _x(o.get("ratio_to_first")), _x(h.get("ratio_to_first")),
                             escape("; ".join(c.get("problems") or []))])
        head = ["query", "window", "OS-OPT ms", "CH ms", "OS-OPT / CH", "OS-OPT x 15m", "CH x 15m", "failed or skipped"]
        if not any(r[-1] for r in rows):          # the column only where a cell failed or was skipped
            head, rows = head[:-1], [r[:-1] for r in rows]
        out.append("<h4>Round %s</h4>" % escape(str(rnd)) + '<div style="overflow-x:auto">%s</div>' % table(head, rows))
    errs = w.get("problems") or []
    if errs:
        out.insert(1, '<div class="warn"><b>Failed or skipped cells</b><ul>%s</ul></div>'
                   % "".join("<li>%s</li>" % escape(e) for e in errs))
    return "".join(out)


def render(doc: dict, name: str, root: str, wa: dict, cat=None, full_ids=frozenset()) -> str:
    from . import p95two
    P = p95two.block(doc)                          # D-442: the P95 figures both views show
    qs = query_rows(doc, wa, cat, P)
    units = _units(doc)
    trows = test_rows(doc, wa, qs)
    tiers = sorted(((doc.get("systems") or {}).get("datasets") or {}))
    n = len(doc.get("runs") or [])
    from .reused import html as reused_html
    secs = [("summary", "Test summary", reused_html(doc.get("reused_data")) + kpis(doc, qs, units, P) + '<div class="two"><div><h3>Systems and hardware</h3>%s'
             '</div><div>%s</div></div><h3>Tests run</h3>%s' % (systems_html(doc), dataset_html(doc), tests_html(trows, full_ids))
             + serial_failures_html(doc) + failed_html(units) + load_errors_html(doc) + merge_failures_html(doc)
             + mapping_accepted_html(units) + storage_errors_html(doc) + window_errors_html(doc) + aa_errors_html(doc)
             + reruns_html(doc)),
            ("latency", "Latency per query", latency_html(doc, qs, P))]
    from .logslayout import html as layout_html
    lay = layout_html((doc.get("systems") or {}).get("os_logs_layout") or {}, concise=True)
    if lay:                                       # D-299: the OpenSearch logs layout and the pre-filter
        secs.append(("logs-layout", "OpenSearch logs layout", lay))
    if storage_html(doc):
        secs.append(("storage", "Storage (TC-STO-01)", storage_html(doc)))
    if window_html(doc):
        secs.append(("window", "Time-range scaling (TC-WIN-01)", window_html(doc)))
    secs += [("tables", "Appendix 1. Table definitions",
             tables_html(root, [r.get("path") for r in doc.get("runs") or [] if isinstance(r, dict)],
                         str((doc.get("workload") or {}).get("id") or "w1"))),
            ("queries", "Appendix 2. Query set", queries_html(qs, full_ids, doc))]
    body = "".join('<h2 id="%s">%s</h2>%s' % (a, escape(t), h) for a, t, h in secs)
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><title>%s (concise)</title><style>%s</style></head><body>%s'
            '<main class="cv"><header id="top"><h1 style="font-size:22px;margin:14px 0 2px">%s</h1><div class="sub">'
            'Concise view: %d scored round%s, one fresh stack each%s; OS-OPT (Amazon OpenSearch Service, Optimized '
            'engine) vs CH (open-source ClickHouse, %s). The <a href="%s">full report</a> has every test, gate, '
            'chart and explanation.</div>%s<nav class="cnav" aria-label="Contents">%s</nav></header>%s</main>%s%s</body></html>' % (
                escape(name), BASE_CSS + panel.CSS + CSS,
                panel.top_bar(name, howto=False, views=("concise", {"concise": FILE, "full": FULL})), escape(name), n,
                "" if n == 1 else "s", ("; tier " + escape(", ".join(tiers))) if tiers else "",
                escape(_ch_schema(doc)), FULL,
                ('<p class="note" id="workload"><b>%s</b></p>' % escape(doc["workload"]["note"])
                 if doc.get("workload") else ""),     # D-309: the W2 headline is its own
                "".join('<a href="#%s">%s</a>' % (a, escape(t)) for a, t, _ in secs), body, panel.PANEL,
                panel.script()))


def write(doc: dict, out_dir: str, name: str, root: str, wa: dict | None = None, full_html: str = "") -> str:
    """Write <out_dir>/concise.html. A failure writes a page that says so and links the full report, so the switch in
    the full report never leads to a missing file; the error goes to stderr."""
    p = os.path.join(out_dir, FILE)
    try:
        from .. import catalog
        try:
            cat = catalog.load_for((doc.get("workload") or {}).get("id"))       # D-308: the rounds' workload
        except Exception:  # noqa: BLE001  the view still builds without the unsupported notes
            cat = None
        from .explain import appendix_for, appendix_json, report_timed
        if wa is None:
            wa = appendix_json(root)
        wa = appendix_for(wa, report_timed(doc))
        ids = set(re.findall(r'<section class="xe" id="(ex-[^"]+)"', full_html or ""))
        html = render(doc, name, root, wa or {}, cat, ids)
    except Exception as e:  # noqa: BLE001  the full report is written already; it must stay usable
        print("concise view not built: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        html = ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>%s (concise)</title></head><body>'
                '<p>The concise view could not be built for this report (%s). See the <a href="%s">full report</a>.</p>'
                '</body></html>' % (escape(name), escape(type(e).__name__), FULL))
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html)
    os.replace(tmp, p)
    return p


def main(argv=None) -> int:
    import argparse
    from ..catalog import REPO_ROOT
    ap = argparse.ArgumentParser(description="Write the concise view of a merged campaign report (D-122).")
    ap.add_argument("report_json")
    ap.add_argument("out_html")
    ap.add_argument("--name", default=None)
    a = ap.parse_args(argv)
    with open(a.report_json) as f:
        doc = json.load(f)
    full = os.path.join(os.path.dirname(os.path.abspath(a.report_json)), FULL)
    full_html = open(full, encoding="utf-8").read() if os.path.exists(full) else ""
    out_dir = os.path.dirname(os.path.abspath(a.out_html))
    p = write(doc, out_dir, a.name or os.path.basename(out_dir), REPO_ROOT, full_html=full_html)
    if os.path.abspath(a.out_html) != p:
        os.replace(p, a.out_html)
    from . import twosyscheck           # D-442
    chk = twosyscheck.check({"concise": open(a.out_html, encoding="utf-8").read()}, doc)
    print("%s (P95 check: %d values, %d differences)" % (a.out_html, chk["values"], chk["differences"]))
    if chk["differences"]:
        print(json.dumps(chk["diffs"][:5]), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
