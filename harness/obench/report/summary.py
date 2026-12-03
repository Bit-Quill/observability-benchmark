# SPDX-License-Identifier: Apache-2.0
"""D-366: a one-page summary of one or more campaigns, from their merged reports.

    obench report --summary <merged report dir or campaign-report.json>... --out <dir> [--notes NOTES.md]
                  [--title TITLE] [--publish NAME (--home DIR | --bindings B.yaml)]

writes <dir>/summary.html (one self-contained page: no external file, font or script) and <dir>/summary.json (the
inputs with their SHA-256, the check result, and the campaigns and runs the page covers). Each input is one merged
report (any workload, any tier). The page has the sections of the hand-built summary the owner approved: the answer,
every run at a glance (the overall ratio with its 95% interval, p90/p95/p99 and first-run ticks, the verdict counts),
every query in every run (a heat map), where OpenSearch is faster, where ClickHouse leads most (the category scores),
how much results change between repeat runs (only when the inputs hold repeat runs), load, storage and answer checks,
setup, all numbers per run, and one panel per query with the texts sent, the literal values and the raw responses of
one example request.

Every statement is derived from the inputs; `--notes` adds a curated paragraph, shown as such. Every number carries a
data-k attribute, and the build runs an independent check (obench.report.summarycheck, a second implementation that
shares no code with this module) of every number on the page against the inputs. On any difference nothing is
written and the command exits 2. The page footer gives the check result and the SHA-256 of every input file.

Inputs, all from the merged report (campaign-report.json): the per-query hot executions and percentiles of TC-SER-01
(`tests.per_test`), the first runs (TC-SER-02), the verdicts (`merged.queries`), the overall result (`runs[0].overall`),
the categories, storage, ingest, load errors, serial failures and the catalog; and the `summary` block the merge step
writes (`block`, below): each run's TC-AA-01 p90 drift per system, each query's comparison (ratio, 95% interval,
noise limit, reading) as the run's own scoring computed it, and one example request per query (TC-VAL-01 round 1,
literal set 0). A report built before D-366 has no such block: its intervals and noise limits show as not recorded,
and its panels say the example request is not recorded.

D-443: the page shows P95 where it shows one latency number per query or one summary ratio (D-441, by
obench.report.p95two, the two-system report's figures): the heat-map cells, the overview dot and interval, the run's
overall result, the category cells, the OpenSearch-faster tables, the size charts and the largest gaps. Which system
is faster, the verdict counts, the no-difference band, the stored scores and the repeat-run figures stay on medians,
and the page says so. A report without execution lists shows its medians.

Repeat runs: two or more inputs of the same workload and tier whose first runs ran the same plan (name and file hash)
on the same code tree (the engine's code hash). The repeatability section compares the first of them with each other
one; it appears only when the inputs hold such a group.

With `--publish NAME` the page is also installed as <home>/www/summaries/NAME/ (summary.html and summary.json), where
the Mission Control publisher reads it and lists it under Summaries (obench.mc.publish.Publisher.publish_summaries).
The engine builds the summary of a campaign into <home>/www/reports/<campaign>-summary/ when its merged reports are
built (obench.campaign.campreport.build_summary).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import html
import json
import math
import os
import re
import shutil
import statistics as _st
import sys

from .. import stats

FILE_HTML, FILE_JSON = "summary.html", "summary.json"
BLOCK_VERSION = 1
PREVIEW = 4000            # characters of each raw response body shown (and kept in the summary block)
TIERS = ("XS", "S", "M", "L", "XL")
VERDICT = {"ch": "lower latency: ch", "os": "lower latency: os", "nd": "no measurable difference"}
OSC, CHC = "#0F766E", "#C2410C"
WL_DESC = {"W1": "OpenTelemetry logs and spans", "W2": "one flat container-log table"}
HIDE_LITERALS = {"clickhouse_database", "clickstack_database", "w2_database", "load"}
e = html.escape


# ------------------------------------------------------------------ merge step (campaign.py writes this block)

def block(runs: list, evr: list, model_of=None) -> dict:
    """The `summary` block of campaign-report.json (D-366), from the merge step's own data: per run, the TC-AA-01 p90
    drift of each system (the run's scored TC-AA-01 result) and each query's comparison as the run's report computed
    it (report.json per_query: obench.stats.compare_query); one example request per query (TC-VAL-01 round 1, literal
    set 0 of the first run, from the answer evidence the raw-response pages are built from). Texts are kept only
    when the unit stored them as sent. model_of(path) -> RunModel (tests pass a fake)."""
    if model_of is None:
        from .model import RunModel

        def model_of(p):
            return RunModel(p, recorded_gates=True)
    out = {"version": BLOCK_VERSION, "runs": {}, "examples": {}}
    for r in runs:
        aa = {}
        try:
            m = model_of(r["path"])
            for s in ("os", "ch"):
                res = m.scored_result("TC-AA-01", s, 1) or {}
                if res.get("drift_p90") is not None:
                    aa[s] = float(res["drift_p90"])
        except Exception:  # noqa: BLE001  a run whose A/A unit cannot be read shows "not recorded"
            aa = {}
        qs = {}
        for q, c in sorted((r.get("per_query") or {}).items()):
            if isinstance(c, dict) and c.get("ratio") is not None:
                qs[q] = {k: c.get(k) for k in ("ratio", "lo", "hi", "threshold", "reading")}
        out["runs"][str(r.get("run_id"))] = {"aa_drift_p90": aa or None, "queries": qs}
    first = str((runs[0] if runs else {}).get("run_id"))
    for rr in evr or []:
        if rr.get("run") != first or rr.get("round") != 1:
            continue
        for s in rr.get("sets") or []:
            if s.get("test") != "TC-VAL-01" or s.get("literal_set") != 0 or s["qid"] in out["examples"]:
                continue
            out["examples"][s["qid"]] = example_of(s)
    return out


def example_of(s: dict) -> dict:
    """One example request of the summary block: texts as sent (None when the unit did not store them), literals,
    each side's status, rows, bytes and latency, and the first PREVIEW characters of each raw response body with
    its byte count and SHA-256 (no body when it is not UTF-8 text)."""
    t = s.get("texts") or {}
    stored = t.get("source") == "stored"
    raw = {}
    for side, r in ((s.get("raw") or {}).items()):
        if side not in ("os", "ch"):
            continue
        utf8 = r.get("encoding") == "utf-8"
        raw[side] = {"http_status": r.get("http_status"), "bytes": r.get("bytes"), "sha256": r.get("sha256"),
                     "truncated": bool(r.get("truncated")), "kept": r.get("kept"),
                     "preview": (r.get("body") or "")[:PREVIEW] if utf8 else None}
    return {"run": s.get("run"), "literal_key": s.get("literal_key"),
            "literals": {k: str(v) for k, v in (s.get("literals") or {}).items()},
            "texts": {"os": t.get("os"), "ch": t.get("ch")} if stored else None,
            "outcome": s.get("outcome"), "rule": s.get("rule"),
            "sides": {x: {k: (s.get(x) or {}).get(k) for k in ("status", "http_status", "n_rows", "n_bytes",
                                                                 "latency_ms")} for x in ("os", "ch")},
            "raw": raw or None}


# ------------------------------------------------------------------ inputs

def input_file(path: str) -> str:
    return os.path.join(path, "campaign-report.json") if os.path.isdir(path) else path


def sha256_file(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def qkey(q: str):
    m = re.match(r"^([A-Z]+)(\d+)$", q)
    return (m.group(1), int(m.group(2))) if m else (q, 0)


def tier_rank(t: str) -> int:
    return TIERS.index(t) if t in TIERS else len(TIERS)


def load_inputs(paths: list) -> list:
    """[{key, path, file, sha256, doc, camp, wl, tier, label, run}] in the page's order: workload, tier, label. The
    key (r0, r1, ...) is the input's place on the command line."""
    out = []
    for i, p in enumerate(paths):
        f = input_file(p)
        with open(f, encoding="utf-8") as fh:
            doc = json.load(fh)
        r0 = (doc.get("runs") or [{}])[0]
        camp = str((r0.get("record") or {}).get("name") or os.path.basename(os.path.dirname(os.path.abspath(f))))
        tier = "+".join(sorted((doc.get("systems") or {}).get("datasets") or {})) or "?"
        wl = str((doc.get("workload") or {}).get("id") or "w1").upper()
        d = os.path.basename(os.path.dirname(os.path.abspath(f)))
        label = d[len(camp) + 1:] if d.startswith(camp + "-") else tier
        out.append({"key": "r%d" % i, "path": p, "file": f, "sha256": sha256_file(f), "doc": doc, "camp": camp,
                    "wl": wl, "tier": tier, "label": label or tier, "run": str(r0.get("run_id"))})
    out.sort(key=lambda x: (x["wl"], tier_rank(x["tier"]), x["tier"], x["label"], x["key"]))
    return out


# ------------------------------------------------------------------ formatting (summarycheck repeats these rules)

def fac(r): return max(r, 1 / r)


def fx(r):
    f = fac(r)
    return ("%.1f×" % f) if f >= 10 else ("%.2f×" % f)


def lower(r): return "%.0f%%" % ((1 - 1 / fac(r)) * 100)


def fms(v):
    if v is None:
        return "–"
    return ("%.1f" % v) if v < 100 else ("{:,.0f}".format(v) if v < 10000 else "%.1f s" % (v / 1000))


def who(r): return "CH" if r >= 1 else "OS"


def pc(v): return "%.1f%%" % (v * 100)


# D-443: the page shows P95 (D-441); which system is lower and the no-difference band stay on medians.
P95_NOTE = ("Numbers shown are P95; which system is lower and the no-difference band are decided on medians "
            "(D-441).")


def dfx(r, ch):
    """A P95 ratio in the direction a median decided (ch: ClickHouse lower): unmarked when it agrees, else marked
    with the system that is lower at P95."""
    return fx(r) if (r >= 1) == ch else ("CH " if r >= 1 else "OS ") + fx(r)


def ofx(r):
    """A P95 ratio of a query OpenSearch is faster on (by its median): the factor, marked CH when not at P95."""
    return fx(r) if r < 1 else "CH " + fx(r)


def nmk(n):
    """The count shown beside a P95 of fewer than 20 timed executions."""
    return " n=%d" % n if n is not None and n < 20 else ""


def q95(a, q) -> dict:
    """One query's shown figures: P95 ms per system, the P95 ratio and interval (obench.report.p95two); a report
    without execution lists falls back to the medians and the scoring's ratio (p95 False)."""
    x = (a.get("P") or {}).get(q) or {}
    R = a["Q"][q]
    if x.get("ratio"):
        return {"r": x["ratio"], "lo": x["lo"], "hi": x["hi"], "o": x["os"], "c": x["ch"], "no": x["n_os"],
                "nc": x["n_ch"], "p95": True}
    cm = R.get("cmp") or {}
    return {"r": cm.get("ratio"), "lo": cm.get("lo"), "hi": cm.get("hi"), "o": R["os"].get("p50"),
            "c": R["ch"].get("p50"), "no": None, "nc": None, "p95": False}


def sub95(x) -> str:
    ns = [n for n in (x["no"], x["nc"]) if n is not None]
    return "%s/%s%s" % (fms(x["o"]), fms(x["c"]), nmk(min(ns)) if ns else "")


def p95_other(a) -> bool:
    """D-459: the run's overall P95 ratio favours the system its median headline does not (the rule of dfx)."""
    r, g = a["head"]["geomean"], a.get("ov95")
    return bool(g) and (g["geo"] >= 1) != (r >= 1)


def head_text(a) -> str:
    """A run's overall result as the page states it: the side decided on the median headline, the P95 ratio; when the
    P95 ratio favours the other system both are named (D-459)."""
    r = a["head"]["geomean"]
    g = a.get("ov95")
    if p95_other(a):
        return "%s faster on medians; %s lower at P95, %s" % (who(r), who(g["geo"]), fx(g["geo"]))
    return "%s faster, %s %s" % (who(r), "P95" if g else "median", dfx(g["geo"] if g else r, r >= 1))


def rowsfmt(n):
    if not n:
        return "–"
    return ("%.1f M" % (n / 1e6)) if n < 1e9 else ("%.2f B" % (n / 1e9))


def geo(a):
    a = [x for x in a if x and x > 0]
    return math.exp(sum(math.log(x) for x in a) / len(a)) if a else None


# ------------------------------------------------------------------ the model

def _round1(d):
    rs = (d or {}).get("rounds") or {}
    return [rs[k] for k in sorted(rs, key=lambda x: int(x) if str(x).isdigit() else 0)]


def query_stats(doc: dict, blk: dict) -> dict:
    """{q: {os: {p50, p90, p95, p99, n, errors, first: {ms, failed}}, ch: {...}, cmp: {ratio, lo, hi, threshold}}}.
    One round of one run: p50 is the scoring's median (merged.queries os_ms/ch_ms), p90/p99 as the report's TC-SER-01
    round gives them and p95 by obench.stats.pct over its executions; with several rounds every percentile is taken
    over the pooled executions."""
    pt = (doc.get("tests") or {}).get("per_test") or {}
    ser, s2 = pt.get("TC-SER-01") or {}, pt.get("TC-SER-02") or {}
    sf = {(x.get("query"), x.get("system")) for x in doc.get("serial_failures") or [] if x.get("test") == "TC-SER-02"}
    mq = (doc.get("merged") or {}).get("queries") or {}
    out = {}
    for q, v in ser.items():
        if not isinstance(v, dict):
            continue
        row = {}
        for s in ("os", "ch"):
            rs = _round1(v.get(s))
            ms = [float(x) for r in rs for x in (r.get("ms") or [])]
            x = {"n": len(ms), "errors": sum(int(r.get("errors") or 0) for r in rs)}
            if ms:
                if len(rs) == 1:
                    x.update(p50=rs[0]["p50"], p90=rs[0]["p90"], p99=rs[0]["p99"])
                    med = (mq.get(q) or {}).get(s + "_ms")
                    if med and len(doc.get("runs") or []) == 1:
                        x["p50"] = med        # the scoring's own median (its full precision, not 4 decimals)
                else:
                    x.update(p50=stats.pct(ms, 50), p90=stats.pct(ms, 90), p99=stats.pct(ms, 99))
                x["p95"] = stats.p95(ms)            # D-443: the exact type-7 rule of the shown P95s
                x["max"] = max(ms)
            fr = list((((s2.get(q) or {}).get(s) or {}).get("rounds") or {}).values())
            x["first"] = {"ms": fr[0] if fr and fr[0] else None, "failed": (q, s) in sf}
            row[s] = x
        c = (blk or {}).get(q)
        m = mq.get(q) or {}
        if c:
            row["cmp"] = {k: c.get(k) for k in ("ratio", "lo", "hi", "threshold")}
        elif m.get("os_ms") and m.get("ch_ms"):
            row["cmp"] = {"ratio": m["os_ms"] / m["ch_ms"], "lo": None, "hi": None, "threshold": None}
        out[q] = row
    return out


def run_model(x: dict) -> dict:
    from .osengine import doc_mode
    d = x["doc"]
    runs = d.get("runs") or [{}]
    r0 = runs[0]
    sblk = d.get("summary") or {}
    rb = (sblk.get("runs") or {}).get(x["run"]) or {}
    cat = d.get("catalog") or {}
    unsc = set(cat.get("unscored") or {})
    failed = list((r0.get("excluded") or {}).get("failed") or [])
    sc = [q for q in r0.get("scored_ids") or [] if q not in failed and q not in unsc and
          q in ((d.get("merged") or {}).get("queries") or {})]
    sc.sort(key=qkey)
    rd = {q: ((m.get("readings") or [None])[0]) for q, m in ((d.get("merged") or {}).get("queries") or {}).items()}
    Q = query_stats(d, rb.get("queries") or {})
    sc = [q for q in sc if q in Q and Q[q].get("cmp") and Q[q]["os"]["n"] and Q[q]["ch"]["n"]]
    v = {k: [q for q in sc if rd.get(q) == VERDICT[k]] for k in ("ch", "os", "nd")}
    head = dict(r0.get("overall") or {}) if len(runs) == 1 else dict((d.get("merged") or {}).get("overall") or {})
    head.setdefault("lo", None)
    head.setdefault("hi", None)
    from . import p95two                       # D-443: the P95 figures the page shows (scoring stays on medians)
    P95 = p95two.block(d)
    ov95 = p95two.suite(P95, sc)
    c95 = {}
    for k in (d.get("merged") or {}).get("categories") or {}:
        m = [q for q in sc if k in ((cat.get("categories") or {}).get(q) or [])]
        rs = [(P95["q"].get(q) or {}).get("ratio") for q in m]
        c95[k] = geo(rs) if m and all(rs) else None
    pct = {p: geo([Q[q]["os"][p] / Q[q]["ch"][p] for q in sc]) for p in ("p90", "p95", "p99")}
    fq = [q for q in sc if Q[q]["os"]["first"]["ms"] and Q[q]["ch"]["first"]["ms"]]
    first = geo([Q[q]["os"]["first"]["ms"] / Q[q]["ch"]["first"]["ms"] for q in fq])
    pt = (d.get("tests") or {}).get("per_test") or {}
    ing = pt.get("TC-ING-01") or {}
    sto = (((pt.get("TC-STO-01") or {}).get("summary") or {}).get("1") or {}).get("bytes") or {}
    rows = ((((ing.get("os") or {}).get("rounds") or {}).get("1") or {}).get("rows"))
    sec = (((((d.get("readings") or {}).get("headline") or {}).get("rounds") or {}).get(x["run"]) or {})
           .get("second") or {}).get("overall")
    lerr = []
    for s in ("os", "ch"):
        for t in (((ing.get(s) or {}).get("load_errors") or {}).get("1") or {}).get("targets", {}).values():
            for g in t.get("groups") or []:
                lerr.append(dict(g, system=s))
    aa = rb.get("aa_drift_p90")
    thr = max([0.05] + list((aa or {}).values())) if aa else None
    plan = r0.get("plan") or {}
    return dict(x, Q=Q, sc=sc, rd=rd, v=v, head=head, pct=pct, first=first, failed=failed, unsc=sorted(unsc),
                reasons=r0.get("exclusion_reasons") or {}, sec=sec, rows=rows,
                ing_os=(ing.get("os") or {}).get("mean_rows_per_s"), ing_ch=(ing.get("ch") or {}).get("mean_rows_per_s"),
                sto_os=(sto.get("os_disk") or {}).get("total"), sto_ch=(sto.get("ch_disk") or {}).get("total"),
                sto_pq=(sto.get("parquet") or {}).get("total"), aa=aa, thr=thr,
                sto_pending=storage_pending(d),            # D-392, D-398: kept, left out of the range
                val1=(pt.get("TC-VAL-01") or {}).get("1") or {}, gates=((d.get("tests") or {}).get("gates") or {})
                .get("counts") or {}, cats=(d.get("merged") or {}).get("categories") or {},
                sfail=d.get("serial_failures") or [], lerr=lerr, cat=cat, P=P95["q"], ov95=ov95, c95=c95,
                examples=sblk.get("examples") or {}, has_block=bool(sblk),
                repeat_key=(x["wl"], x["tier"], plan.get("name"), plan.get("hash"),
                            str((r0.get("record") or {}).get("code_hash") or "")[:12] or None,
                            doc_mode(d, x["run"])))          # D-417: runs on another engine are not repeats


def repeat_groups(R: list) -> list:
    """Groups of two or more runs of the same workload and tier, plan (name and hash) and code tree. D-422: a run
    without a headline (a partial report of a halted job, which scored no query) is not compared."""
    g = {}
    for a in R:
        k = a["repeat_key"]
        if k[2] and k[3] and k[4] and (a.get("head") or {}).get("geomean"):
            g.setdefault(k, []).append(a)
    return [v for v in g.values() if len(v) > 1]


def ab(a, b) -> dict:
    """A against B (D-366 repeatability): per query, the change of the ratio, of each system's p50 and of the
    first-run ratio, as |log(B/A)| (median and the 90th value), verdicts that differ, B inside A's interval."""
    X, Y = a["Q"], b["Q"]
    com = sorted(set(a["sc"]) & set(b["sc"]), key=qkey)

    def ch(f):
        lr = sorted(abs(math.log(f(Y, q) / f(X, q))) for q in com if f(X, q) and f(Y, q))
        if not lr:
            return dict(med=None, p90=None)
        return dict(med=math.exp(_st.median(lr)) - 1, p90=math.exp(lr[int(0.9 * (len(lr) - 1) + 0.5)]) - 1)

    def fr(R, q):
        o, c = R[q]["os"]["first"]["ms"], R[q]["ch"]["first"]["ms"]
        return o / c if o and c else None
    big = max(com, key=lambda q: abs(math.log(Y[q]["cmp"]["ratio"] / X[q]["cmp"]["ratio"]))) if com else None
    inside = [q for q in com if X[q]["cmp"]["lo"] is not None and
              X[q]["cmp"]["lo"] <= Y[q]["cmp"]["ratio"] <= X[q]["cmp"]["hi"]]
    ha, hb = a["head"], b["head"]
    return dict(n=len(com), com=com, ratio=ch(lambda R, q: R[q]["cmp"]["ratio"]), os=ch(lambda R, q: R[q]["os"]["p50"]),
                ch=ch(lambda R, q: R[q]["ch"]["p50"]), first=ch(fr), big=big,
                flips=[q for q in com if a["rd"].get(q) != b["rd"].get(q)],
                cross=[q for q in com if {a["rd"].get(q), b["rd"].get(q)} == {VERDICT["ch"], VERDICT["os"]}],
                inside=len(inside), has_ci=all(X[q]["cmp"]["lo"] is not None for q in com),
                head_gap=abs(hb["geomean"] / ha["geomean"] - 1),
                overlap=None if None in (ha["lo"], hb["lo"]) else (ha["lo"] <= hb["hi"] and hb["lo"] <= ha["hi"]))


# ------------------------------------------------------------------ CSS (the approved page's)

CSS = """
:root{color-scheme:light;--bg:#fff;--panel:#F8FAFB;--text:#111827;--muted:#5F6B7A;--line:#D5DBE2;--hair:#E8ECF0;--os:%s;--ch:%s;--nd:#9CA3AF}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","Helvetica Neue",Arial,sans-serif}
main{max-width:1240px;margin:0 auto;padding:28px 20px 56px}
h1{font-size:1.6rem;line-height:1.25;font-weight:680;letter-spacing:-.015em;margin:0 0 6px}
h2{font-size:1.12rem;font-weight:660;margin:34px 0 8px;padding-top:12px;border-top:1px solid var(--hair)}
h3{font-size:.95rem;font-weight:650;margin:14px 0 6px}
p{margin:6px 0;max-width:92ch;color:#374151}
.meta{color:var(--muted);font-size:.86rem;max-width:none}
a{color:var(--os)}
.os{color:var(--os);font-weight:650}.ch{color:var(--ch);font-weight:650}.nd{color:#4B5563;font-weight:650}
.small{font-size:.8rem;color:var(--muted)}
nav.toc{font-size:.84rem;margin:12px 0 0;display:flex;flex-wrap:wrap;gap:4px 16px}
nav.toc a{text-decoration:none}
ul.find{margin:10px 0 0;padding-left:1.15em;max-width:100ch}
ul.find li{margin:5px 0;color:#374151}
ul.find b{color:var(--text)}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:.8rem;color:var(--muted);margin:8px 0}
.legend i{display:inline-block;vertical-align:-2px;margin-right:5px}
.sw{width:12px;height:12px;border-radius:2px}
.ov{border:1px solid var(--hair);border-radius:8px;padding:6px 12px 10px;margin-top:6px}
.ovr{display:grid;grid-template-columns:150px minmax(260px,1fr) 150px 250px;gap:6px 14px;align-items:center;padding:7px 0;border-bottom:1px solid var(--hair)}
.ovr:last-child{border-bottom:0}
.ovr.axis{padding:2px 0 0;border-bottom:1px solid var(--line)}
.ovr.grp{grid-template-columns:1fr;padding:10px 0 2px;border-bottom:0;font-weight:650;font-size:.86rem;color:var(--muted)}
.lab b{display:block;font-size:.92rem}.lab span{font-size:.78rem;color:var(--muted)}
.trk{position:relative;height:30px}
.trk .base{position:absolute;left:0;right:0;top:14px;height:2px;background:var(--hair)}
.trk .one{position:absolute;top:0;bottom:0;width:1px;background:#111827}
.trk .band{position:absolute;top:4px;bottom:4px;background:#F3F4F6}
.trk .ci{position:absolute;top:12px;height:6px;border-radius:3px;background:#9CA3AF}
.trk .dot{position:absolute;top:9px;width:12px;height:12px;margin-left:-6px;border-radius:50%%;border:2px solid #fff;box-shadow:0 0 0 1px #11182733}
.trk .tk{position:absolute;width:2px;margin-left:-1px;background:#111827}
.trk .fr{position:absolute;top:10px;width:9px;height:9px;margin-left:-4.5px;border:1.5px solid #111827;transform:rotate(45deg);background:#fff}
.axl{position:relative;height:18px;font-size:.72rem;color:var(--muted)}
.axl span{position:absolute;transform:translateX(-50%%);white-space:nowrap}
.val b{font-size:.98rem}.val span{display:block;font-size:.78rem;color:var(--muted)}
.vb{display:flex;height:20px;border-radius:4px;overflow:hidden;font-size:.74rem;font-weight:650;color:#fff}
.vb div{display:flex;align-items:center;justify-content:center;min-width:0}
.vb .c{background:var(--ch)}.vb .n{background:#D1D5DB;color:#111827}.vb .o{background:var(--os)}
.vbl{font-size:.74rem;color:var(--muted);margin-top:2px;line-height:1.35}
@media (max-width:860px){.ovr{grid-template-columns:1fr auto}.ovr .trk,.ovr .vbw,.ovr .axl{grid-column:1/-1}.ovr.axis .lab,.ovr.axis .val,.ovr.axis .vbw{display:none}}
.scroll{overflow-x:auto;border:1px solid var(--hair);border-radius:8px;margin-top:6px}
table{border-collapse:collapse;width:100%%}
th{font-size:.74rem;font-weight:620;color:var(--muted);text-align:left;padding:6px 8px;background:var(--panel);border-bottom:1px solid var(--line);white-space:nowrap;vertical-align:bottom}
td{padding:5px 8px;border-bottom:1px solid var(--hair);vertical-align:top}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
table.hm{min-width:720px}
table.hm td.q{position:sticky;left:0;background:#fff;z-index:1;min-width:230px;max-width:330px;border-right:1px solid var(--hair)}
table.hm th:first-child{position:sticky;left:0;z-index:2}
table.hm td.q b{font-variant-numeric:tabular-nums}
table.hm td.q span{display:block;font-size:.76rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
table.hm td.c{text-align:center;padding:3px 4px;min-width:74px;font-variant-numeric:tabular-nums;border-left:1px solid #fff}
table.hm td.c b{display:block;font-size:.86rem;line-height:1.2}
table.hm td.c span{display:block;font-size:.68rem;opacity:.85;white-space:nowrap}
table.hm tr.lv td{background:var(--panel);font-size:.74rem;font-weight:650;color:var(--muted);padding:4px 8px}
table.hm td.ns{background:#fff;color:#9CA3AF;outline:1px dashed #D1D5DB;outline-offset:-3px}
table.hm td.nd{background:#E5E7EB;color:#111827}
details{margin:8px 0}summary{cursor:pointer;color:var(--os);font-size:.86rem}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px;margin-top:8px}
.card{border:1px solid var(--hair);border-radius:8px;padding:10px 12px}
.card h3{margin-top:0}
.card svg{width:100%%;height:auto;display:block}
.card.sq svg{max-width:440px;margin:0 auto}
td.rn{white-space:nowrap}
.box{background:var(--panel);border:1px solid var(--hair);border-radius:8px;padding:10px 14px;margin:10px 0}
.box table td{border-bottom:1px solid var(--hair);background:transparent}
.box.notes{border-left:3px solid var(--muted)}
dl.setup{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:6px 0;font-size:.86rem}
dl.setup dt{font-weight:620}dl.setup dd{margin:0;color:#374151}
pre{background:var(--panel);border:1px solid var(--hair);border-radius:6px;padding:8px 10px;font:12px/1.45 ui-monospace,Menlo,monospace;overflow-x:auto;white-space:pre}
a.ql{color:inherit;text-decoration:none;display:block;cursor:pointer}
a.ql b{color:var(--os);text-decoration:underline dotted 1px;text-underline-offset:2px}
a.ql:hover b{text-decoration-style:solid}
section.qx{border:1px solid var(--hair);border-radius:8px;padding:12px 14px;margin:12px 0}
section.qx h3{margin:0 0 4px;font-size:1rem}
.qx .lab2{font-size:.72rem;font-weight:650;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:12px 0 4px}
.qx pre.t{white-space:pre-wrap;word-break:break-word;margin:0}
.qx pre.r{max-height:340px;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:6px 0 0;font-size:11.5px}
.qx .two{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.qx .two>div{min-width:0}
.qx .http{font:12px ui-monospace,Menlo,monospace;color:#374151;margin:0 0 4px;word-break:break-all}
.qx table td,.qx table th{padding:3px 6px;font-size:.8rem}
.qx dl.lits{display:grid;grid-template-columns:max-content 1fr;gap:2px 12px;margin:0;font:12px ui-monospace,Menlo,monospace}
.qx dl.lits dt{color:var(--muted)}.qx dl.lits dd{margin:0;word-break:break-all}
dialog#qd{width:min(1100px,96vw);max-height:92vh;padding:0;border:1px solid var(--line);border-radius:10px;box-shadow:0 12px 40px #0003}
dialog#qd::backdrop{background:#1118274d}
#qd .qdh{position:sticky;top:0;display:flex;justify-content:space-between;align-items:center;gap:8px;background:#fff;border-bottom:1px solid var(--hair);padding:8px 14px;z-index:2}
#qd .qdh span{font-size:.8rem;color:var(--muted)}
#qd button{font:inherit;font-size:.85rem;border:1px solid var(--line);background:var(--panel);border-radius:6px;padding:4px 10px;cursor:pointer}
#qdb{padding:4px 16px 16px;overflow:auto;max-height:calc(92vh - 46px)}
#qdb section.qx{border:0;padding:0;margin:8px 0 0}
ul.inputs{font-size:.78rem;color:var(--muted);padding-left:1.15em}
ul.inputs code{font-size:.74rem;word-break:break-all}
@media (max-width:760px){.qx .two{grid-template-columns:1fr}}
@media (max-width:600px){table.hm td.q{min-width:112px;max-width:132px}table.hm td.q span{font-size:.68rem}table.hm td.c{min-width:66px}main{padding:18px 12px 40px}h1{font-size:1.3rem}dl.setup{grid-template-columns:1fr}dl.setup dt{margin-top:6px}}
@media print{.scroll{overflow:visible}details{display:block}}
""" % (OSC, CHC)

SCRIPT = """<script>(function(){var d=document.getElementById('qd'),b=document.getElementById('qdb');if(!d||!d.showModal)return;
document.addEventListener('click',function(ev){var a=ev.target.closest&&ev.target.closest('a.ql');if(!a)return;var s=document.getElementById(a.getAttribute('href').slice(1));if(!s)return;
ev.preventDefault();b.innerHTML=s.outerHTML.replace(/ id="qx-[^"]*"/,'');if(!d.open)d.showModal();b.scrollTop=0;});
document.getElementById('qdx').addEventListener('click',function(){d.close();});
d.addEventListener('click',function(ev){if(ev.target===d)d.close();});})();</script>"""

CHECK_MARK = "<!--summary-check-->"


# ------------------------------------------------------------------ render

def shade(r):
    f = min(fac(r), 16.0)
    a = 0.16 + 0.80 * math.log(f) / math.log(16)
    base = (0xC2, 0x41, 0x0C) if r >= 1 else (0x0F, 0x76, 0x6E)
    rgb = tuple(round(255 + (c - 255) * a) for c in base)
    return "#%02X%02X%02X" % rgb, ("#FFFFFF" if a > 0.5 else "#111827")


def claim(kind: str, text: str, *args) -> str:
    """A derived statement: data-k="claim|<kind>|<args>", recomputed by summarycheck from its kind and args."""
    return '<span data-k="claim|%s">%s</span>' % ("|".join((kind,) + tuple(str(a) for a in args)), e(text))


def ids(qs) -> str:
    return ", ".join(qs) if qs else "none"


class Page:
    def __init__(self, R: list, notes: str | None = None, title: str | None = None, left: list | None = None):
        self.R, self.notes, self.title, self.left = R, notes, title, left or []
        self.K = {a["key"]: a for a in R}
        self.wls = list(dict.fromkeys(a["wl"] for a in R))
        self.by = {w: [a for a in R if a["wl"] == w] for w in self.wls}
        self.cat = {w: max((a["cat"] for a in self.by[w]), key=lambda c: len(c.get("titles") or {})) for w in self.wls}
        self.groups = repeat_groups(R)
        self.pairs = [(g[0], b) for g in self.groups for b in g[1:]]
        self.AB = {(a["key"], b["key"]): ab(a, b) for a, b in self.pairs}
        self.H = []

    def w(self, s):
        self.H.append(s)

    def name(self, a):
        return "%s %s" % (a["wl"], a["label"]) + ("" if len({x["camp"] for x in self.R}) == 1 else " (%s)" % a["camp"])

    def largest(self, w):
        """The runs of the workload's largest tier."""
        rs = self.by[w]
        t = max(rs, key=lambda a: tier_rank(a["tier"]))["tier"]
        return [a for a in rs if a["tier"] == t]

    # -------------------------------------------------------------- sections
    def render(self) -> str:
        R = self.R
        v0 = {}
        for a in R:
            v0 = next(iter(((a["doc"].get("systems") or {}).get("versions") or {}).values()), {}) or v0
            if v0:
                break
        osv = v0.get("os_version_number") or "?"
        chv = (v0.get("ch_versions") or ["?"])[0]
        camps = list(dict.fromkeys(a["camp"] for a in R))
        title = self.title or "OpenSearch %s vs ClickHouse %s: summary of %d run%s" % (
            osv, chv, len(R), "" if len(R) == 1 else "s")
        w = self.w
        w('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
          'content="width=device-width,initial-scale=1"><title>%s</title><style>%s</style></head><body><main>' % (e(title), CSS))
        w("<h1>%s</h1>" % e(title))
        w('<p class="meta">Summary of %d run%s from %d campaign%s: %s. OpenSearch %s (service software %s) and ClickHouse '
          '%s. Lower latency is better. A ratio is OpenSearch time / ClickHouse time.</p>' % (
              len(R), "" if len(R) == 1 else "s", len(camps), "" if len(camps) == 1 else "s",
              "; ".join("<b>%s</b> (%s)" % (e(c), ", ".join(e("%s %s" % (a["wl"], a["label"])) for a in R
                                                              if a["camp"] == c)) for c in camps),
              e(osv), e(str(v0.get("os_service_software") or "?")), e(chv)))
        toc = [("answer", "Answer"), ("overview", "All runs"), ("queries", "Every query"),
               ("osfaster", "Where OpenSearch is faster"), ("chfaster", "Where ClickHouse leads most")]
        if self.pairs:
            toc.append(("stats", "How much results change between runs"))
        toc += [("other", "Load, storage, answers"), ("setup", "Setup and checks"), ("all", "All numbers"),
                ("qx", "Query texts and raw responses")]
        w('<nav class="toc">%s</nav>' % "".join('<a href="#%s">%s</a>' % t for t in toc))
        if self.left:                      # D-430
            w('<p class="meta">Left out of this page until they have a scored query: %s.</p>' % e(", ".join(
                "%s (%s)" % (d, lab) for d, lab in self.left)))
        if self.notes:
            w('<div class="box notes"><p><b>Notes</b> (curated by whoever built this page, not derived from the '
              'data):</p>%s</div>' % notes_html(self.notes))
        self.answer()
        self.overview()
        self.heatmap()
        self.osfaster()
        self.chfaster()
        if self.pairs:
            self.repeat()
        self.other()
        self.setup()
        self.allnumbers()
        self.panels()
        w('<dialog id="qd" aria-label="Query details"><div class="qdh"><span>Exact texts sent and a raw response · Esc '
          'closes</span><button type="button" id="qdx">Close</button></div><div id="qdb"></div></dialog>')
        w(SCRIPT)
        w('<h2 id="inputs">Inputs and check</h2><p class="small" id="checkres">%s</p><ul class="inputs">%s</ul>' % (
            CHECK_MARK, "".join('<li data-k="input|%s">%s %s: <code>%s</code>, SHA-256 <code>%s</code></li>' % (
                a["key"], e(a["camp"]), e(a["label"]), e(os.path.basename(os.path.dirname(os.path.abspath(a["file"])))
                                                         + "/" + os.path.basename(a["file"])), a["sha256"]) for a in R)))
        w("</main></body></html>")
        return "".join(self.H)

    def answer(self):
        w = self.w
        w('<h2 id="answer">The answer</h2><p class="meta" data-k="note95">%s</p><ul class="find">' % e(P95_NOTE))
        for wl in self.wls:
            rs = self.by[wl]
            n = max(len(a["sc"]) for a in rs)
            ch = [a for a in rs if a["head"].get("geomean") and a["head"]["geomean"] >= 1]
            side = ("ClickHouse has lower latency in %s" % ("all %d runs" % len(rs) if len(ch) == len(rs) else
                                                             "%d of %d runs" % (len(ch), len(rs)))) if ch else \
                "OpenSearch has lower latency in all %d runs" % len(rs)
            w("<li><b>%s, %s (up to %d scored queries):</b> %s. Overall ratio per run: %s.</li>" % (
                e(wl), e(WL_DESC.get(wl, "workload %s" % wl)), n, e(side), "; ".join(
                    "%s %s" % (e(a["label"]), claim("head", head_text(a), a["key"])) for a in rs)))
            w("<li><b>%s queries where OpenSearch is faster:</b> %s.</li>" % (e(wl), "; ".join(
                "%s: %s" % (e(a["label"]), claim("oslist", ids(a["v"]["os"]), a["key"])) for a in rs)))
        sto = [a["sto_os"] / a["sto_ch"] for a in self.R if a["sto_os"] and a["sto_ch"] and not a["sto_pending"]]
        pending = [a for a in self.R if a["sto_os"] and a["sto_ch"] and a["sto_pending"]]
        # D-387: say where the setup section states what each system indexes and compresses differently
        differs = any(k in ("OpenSearch layout", "Compression") for a in self.R for k, _ in setup_of(a)["lines"])
        ing = [a["ing_ch"] / a["ing_os"] for a in self.R if a["ing_os"] and a["ing_ch"]]
        pend = (" Storage pending a settled measurement (left out of this range): %s." % "; ".join(
            "%s (%s)" % (e(self.name(a)), e(", ".join(a["sto_pending"]))) for a in pending)) if pending else ""
        if (sto or pending) and ing:
            disk = ("OpenSearch stores %s to %s the bytes of ClickHouse (live segments against active parts, "
                    "D-467)." % (
                claim("sto_lo", "%.2f×" % min(sto)), claim("sto_hi", "%.2f×" % max(sto)))) if sto else ""
            w("<li><b>Storage and load:</b> %s ClickHouse loads %s to %s more rows per second.%s%s</li>" % (
                disk, claim("ing_lo", "%.1f×" % min(ing)), claim("ing_hi", "%.1f×" % max(ing)), pend,
                ' What each system indexes and how it compresses differ as listed under <a href="#setup">Setup</a>.'
                if differs else ""))
        for a, b in self.pairs:
            x = self.AB[(a["key"], b["key"])]
            if x["ratio"]["p90"] is None:
                continue
            w("<li><b>Repeatability, %s %s against %s:</b> the two runs (same workload, tier, plan and code) agree "
              "within %s on the overall result. In 1 of 10 queries the ratio changes by %s or more.</li>" % (
                  e(a["wl"]), e(a["label"]), e(b["label"]), claim("ab_head", pc(x["head_gap"]), a["key"], b["key"]),
                  claim("ab_p90", "%.0f%%" % (x["ratio"]["p90"] * 100), a["key"], b["key"])))
        parts = []
        for a in self.R:
            g = a["gates"]
            parts.append("%s %s" % (e(self.name(a)), claim("gates", "%d of %d" % (g.get("done", 0), sum(g.values())),
                                                           a["key"])))
        w("<li><b>Test units done (gates passed) per run:</b> %s.</li>" % "; ".join(parts))
        fl = [(a, sorted({x["query"] for x in a["sfail"]}, key=qkey)) for a in self.R if a["sfail"]]
        if fl:
            w("<li><b>Queries left out for failed executions (not scored in that run):</b> %s.</li>" % "; ".join(
                "%s: %s" % (e(self.name(a)), claim("sfail", ids(q), a["key"])) for a, q in fl))
        w("</ul>")

    LO, HI = 0.4, 4.6

    def pos(self, r):
        return max(0.0, min(100.0, (math.log(r) - math.log(self.LO)) / (math.log(self.HI) - math.log(self.LO)) * 100))

    def overview(self):
        w, pos = self.w, self.pos
        rs = [a["head"]["geomean"] for a in self.R if a["head"].get("geomean")] + [
            a["ov95"]["geo"] for a in self.R if a["head"].get("geomean") and a.get("ov95")]
        lo, hi = (min(rs + [1]), max(rs + [1])) if rs else (1, 1)
        self.LO, self.HI = min(0.4, lo / 1.15), max(4.6, hi * 1.15)
        ticks = [(t, l) for t, l in ((0.5, "OS 2×"), (2 / 3, "OS 1.5×"), (1, "equal"), (1.5, "CH 1.5×"), (2, "CH 2×"),
                                      (3, "CH 3×"), (4, "CH 4×"), (8, "CH 8×")) if self.LO <= t <= self.HI]
        w('<h2 id="overview">All %d runs at a glance</h2>' % len(self.R))
        w("<p>Each row is one run. The dot is the overall P95 ratio: the geometric mean of the per-query ratios of the "
          "hot P95, and the grey bar its 95% interval. The black ticks show the same mean for the median (p50), p90 and "
          "p99 (short to tall), and the diamond the first run of each query. Which system is faster, and the verdict "
          "counts, are decided on the medians. Right of the black line, ClickHouse is faster; left of it, OpenSearch is "
          "faster. The bar on the right counts the scored queries by verdict.</p>")
        w('<div class="legend"><span><i class="sw" style="background:var(--ch)"></i>ClickHouse faster</span><span><i class="sw" '
          'style="background:#D1D5DB"></i>no measurable difference</span><span><i class="sw" style="background:var(--os)">'
          '</i>OpenSearch faster</span><span>▮ ticks: p50 · p90 · p99</span><span>◇ first run</span><span><i class="sw" '
          'style="background:#F3F4F6;border:1px solid #E5E7EB"></i>±5%, the smallest noise limit of a verdict</span></div>')
        w('<div class="ov"><div class="ovr axis"><div class="lab"></div><div class="axl">%s</div><div class="val"></div>'
          '<div class="vbw"></div></div>' % "".join('<span style="left:%.2f%%">%s</span>' % (pos(t), l) for t, l in ticks))
        for wl in self.wls:
            w('<div class="ovr grp">%s: %s</div>' % (e(wl), e(WL_DESC.get(wl, ""))))
            for a in self.by[wl]:
                h = a["head"]
                r = h.get("geomean")
                if not r:
                    continue
                g = a.get("ov95")
                v, vlo, vhi = (g["geo"], g["lo"], g["hi"]) if g else (r, h["lo"], h["hi"])
                col = CHC if r >= 1 else OSC
                tr = ['<div class="base"></div><div class="band" style="left:%.2f%%;width:%.2f%%"></div>' % (
                    pos(1 / 1.05), pos(1.05) - pos(1 / 1.05)), '<div class="one" style="left:%.2f%%"></div>' % pos(1)]
                if vlo is not None:
                    tr.append('<div class="ci" style="left:%.2f%%;width:%.2f%%"></div>' % (
                        pos(vlo), max(0.6, pos(vhi) - pos(vlo))))
                for p, hh, x_ in (("p50", 10, r if g else None), ("p90", 14, a["pct"]["p90"]),
                                  ("p99", 18, a["pct"]["p99"])):
                    if x_:
                        tr.append('<div class="tk" style="left:%.2f%%;top:%dpx;height:%dpx" title="%s %s"></div>' % (
                            pos(x_), 15 - hh // 2, hh, p, fx(x_)))
                if a["first"]:
                    tr.append('<div class="fr" style="left:%.2f%%" title="first run %s"></div>' % (pos(a["first"]), fx(a["first"])))
                tr.append('<div class="dot" style="left:%.2f%%;background:%s"></div>' % (pos(v), col))
                n = len(a["sc"]) or 1
                c, nd, o = len(a["v"]["ch"]), len(a["v"]["nd"]), len(a["v"]["os"])
                seg = "".join('<div class="%s" style="width:%.3f%%">%s</div>' % (cl, x / n * 100, x if x else "")
                              for cl, x in (("c", c), ("n", nd), ("o", o)) if x)
                notes = []
                if o:
                    notes.append('<span class="os">OS faster:</span> ' + ", ".join(a["v"]["os"]))
                if nd:
                    notes.append('<span class="nd">≈:</span> ' + ", ".join(a["v"]["nd"]))
                ex = [q for q in sorted(a["cat"].get("titles") or {}, key=qkey) if q not in a["sc"]]
                if ex:
                    notes.append("not scored: " + ", ".join(ex))

                def side(x):
                    if not x:
                        return "–"
                    return fx(x) if (x >= 1) == (r >= 1) else ("OS " if x < 1 else "CH ") + fx(x)
                ci = "[%.2f, %.2f]" % (vlo, vhi) if vlo is not None else "interval not recorded"
                w('<div class="ovr" data-k="ov|%s"><div class="lab"><b>%s %s</b><span>%s rows · %d queries</span></div>'
                  '<div class="trk">%s</div><div class="val"><b style="color:%s">%s</b><span>%s lower latency at %s · '
                  '%s</span><span>median %s · p90 %s · p99 %s · first %s</span></div><div class="vbw"><div class="vb">%s'
                  '</div><div class="vbl">%s</div></div></div>' % (
                      a["key"], e(a["wl"]), e(a["label"]), rowsfmt(a["rows"]), len(a["sc"]), "".join(tr), col,
                      e(head_text(a)), (who(v) + " " if p95_other(a) else "") + lower(v), "P95" if g else "the median",
                      ci, side(r), side(a["pct"]["p90"]),
                      side(a["pct"]["p99"]), side(a["first"]), seg, " · ".join(notes)))
        w("</div>")
        w('<p class="small">The median, percentile and first-run values are in the direction of the overall result '
          'unless marked OS or CH. Each line gives the run\'s data size (tier) and row count.</p>')

    def cell(self, a, q):
        R = a["Q"].get(q)
        if not R or not R["os"]["n"] or not R["ch"]["n"] or not R.get("cmp"):
            return '<td class="c ns">–</td>'
        o, c = R["os"]["p50"], R["ch"]["p50"]
        cm = R["cmp"]
        r = cm["ratio"]
        x9 = q95(a, q)
        r9 = x9["r"]
        pcx = (1 - min(o, c) / max(o, c)) * 100
        tip = "%s %s %s: OpenSearch %s ms, ClickHouse %s ms (p50 of %d and %d runs). %s faster by %s ms (%.0f%% lower " \
              "latency). Ratio %.3f, 95%% interval %s, noise limit %s. p90 OS %s / CH %s ms; p99 OS %s / CH %s ms." % (
                  a["wl"], a["label"], q, fms(o), fms(c), R["os"]["n"], R["ch"]["n"],
                  "ClickHouse" if o > c else "OpenSearch", fms(abs(o - c)), pcx, r,
                  "[%.3f, %.3f]" % (cm["lo"], cm["hi"]) if cm["lo"] is not None else "not recorded",
                  "%.0f%%" % (cm["threshold"] * 100) if cm["threshold"] is not None else "not recorded",
                  fms(R["os"]["p90"]), fms(R["ch"]["p90"]), fms(R["os"]["p99"]), fms(R["ch"]["p99"]))
        tip += (" P95 OS %s / CH %s ms, P95 ratio %.3f [%.3f, %.3f]; max OS %s / CH %s ms." % (
            fms(x9["o"]), fms(x9["c"]), r9, x9["lo"], x9["hi"], fms(R["os"]["max"]), fms(R["ch"]["max"]))
                if x9["p95"] else " No execution lists recorded: the cell shows the median.")
        sub = sub95(x9)
        if q not in a["sc"]:
            why = a["reasons"].get(q) or (a["cat"].get("unscored") or {}).get(q) or ""
            lab = "fail" if q in a["failed"] else ("ref" if q in a["unsc"] else "n/s")
            return '<td class="c ns" data-k="cell|%s|%s" title="%s"><b>%s</b><span>%s · %s</span></td>' % (
                a["key"], q, e("Not scored: " + why[:300] + " " + tip), fx(r9), lab, sub)
        v = a["rd"].get(q)
        if v == VERDICT["nd"]:
            return '<td class="c nd" data-k="cell|%s|%s" data-verdict="nd" title="%s"><b>≈%s</b><span>%s</span></td>' % (
                a["key"], q, e("No measurable difference. " + tip), ("OS " if r9 < 1 else "") + "%.2f" % fac(r9), sub)
        os_ = v == VERDICT["os"]
        bg, fg = shade(1 / fac(r9) if os_ else fac(r9))      # the hue of the verdict, the depth of the P95 ratio
        return '<td class="c" data-k="cell|%s|%s" data-verdict="%s" style="background:%s;color:%s" title="%s"><b>%s</b>' \
               '<span>%s</span></td>' % (a["key"], q, "os" if os_ else "ch", bg, fg, e(tip),
                                         ("OS " + ofx(r9) if r9 < 1 else ofx(r9)) if os_ else dfx(r9, True), sub)

    def heatmap(self):
        w = self.w
        w('<h2 id="queries">Every query in every run</h2>')
        w("<p>Each cell is the hot P95 ratio of one query in one run, as the factor of the faster system; the colour and "
          "the verdict are decided on the medians. Orange: ClickHouse faster. Teal: OpenSearch faster (marked OS). Grey "
          "≈: no measurable difference (its P95 factor marked OS when OpenSearch is lower at P95). A factor marked CH or "
          "OS against its colour is the system lower at P95. The small "
          "line is OpenSearch ms / ClickHouse ms at P95, with n=N when a system had fewer than 20 timed executions. "
          "Hover a cell for the medians, the absolute difference, the percent, the 95% intervals, p90/p95/p99 and the "
          "slowest execution. <b>Click a query name</b> to see the exact texts sent to OpenSearch and ClickHouse and a raw "
          "response. Dashed cells are not scored (reason in the hover text): <b>ref</b> is a request-path reference "
          "query, <b>fail</b> a query with failed executions, <b>n/s</b> a query left out by the answer check.</p>")
        w('<div class="legend">%s<span><i class="sw" style="background:#E5E7EB"></i>≈ no measurable difference</span></div>'
          % "".join('<span><i class="sw" style="background:%s"></i>%s</span>' % (shade(r)[0], l) for r, l in (
              (1.2, "CH 1.2×"), (2, "CH 2×"), (5, "CH 5×"), (16, "CH 16× or more"), (1 / 1.2, "OS 1.2×"), (1 / 5, "OS 5×"))))
        for wl in self.wls:
            cat, ks = self.cat[wl], self.by[wl]
            order = cat.get("order") or []
            lv = [x for x in order if x.startswith("lvl")]
            w('<h3>%s: %s</h3><div class="scroll"><table class="hm"><thead><tr><th>Query</th>%s</tr></thead><tbody>' % (
                e(wl), e(WL_DESC.get(wl, "")), "".join('<th class="num">%s<br><span class="small">%s</span></th>' % (
                    e(a["label"]), rowsfmt(a["rows"])) for a in ks)))
            allq = sorted(cat.get("titles") or {}, key=qkey)
            groups = [(L, [q for q in allq if L in (cat.get("categories") or {}).get(q, [])]) for L in lv]
            rest = [q for q in allq if not any(q in g for _, g in groups)]
            if rest:
                groups.append((None, rest))
            for L, qs in groups:
                if not qs:
                    continue
                if L:
                    w('<tr class="lv"><td colspan="%d">%s</td></tr>' % (len(ks) + 1, e((cat.get("labels") or {}).get(L, L))))
                for q in qs:
                    t = (cat.get("titles") or {}).get(q, "")
                    w('<tr><td class="q" title="%s"><a class="ql" href="#qx-%s"><b>%s</b><span>%s</span></a></td>%s</tr>' % (
                        e(q + ": " + t + " (click for the exact texts sent and a raw response)"), q, q, e(t),
                        "".join(self.cell(a, q) for a in ks)))
            w("</tbody></table></div>")

    def mini(self, wl, q, runs):
        vals = [(q95(a, q)["o"], q95(a, q)["c"]) for a in runs]
        lo = min(min(v) for v in vals) / 1.6
        hi = max(max(v) for v in vals) * 1.6
        W_, H_, L0, R0, T0, B0 = 300, 170, 34, 54, 14, 26
        n = max(1, len(runs) - 1)

        def X(i): return L0 + i * (W_ - L0 - R0) / n

        def Y(v): return T0 + (math.log(hi) - math.log(v)) / (math.log(hi) - math.log(lo)) * (H_ - T0 - B0)
        s = ['<svg viewBox="0 0 %d %d" role="img" aria-label="%s latency by data size">' % (W_, H_, q)]
        for i, a in enumerate(runs):
            s.append('<line x1="%.1f" x2="%.1f" y1="%d" y2="%d" stroke="#E5E7EB"/>' % (X(i), X(i), T0, H_ - B0))
            s.append('<text x="%.1f" y="%d" font-size="11" text-anchor="middle" fill="#6B7280">%s %s</text>' % (
                X(i), H_ - 8, e(a["label"]), rowsfmt(a["rows"]).replace(".0 ", " ")))
        last = len(runs) - 1
        for j, col in enumerate((OSC, CHC)):
            pts = [(X(i), Y(v[j])) for i, v in enumerate(vals)]
            s.append('<polyline fill="none" stroke="%s" stroke-width="2.2" points="%s"/>' % (
                col, " ".join("%.1f,%.1f" % p for p in pts)))
            for i, (x_, y_) in enumerate(pts):
                s.append('<circle cx="%.1f" cy="%.1f" r="3.2" fill="%s"/>' % (x_, y_, col))
                dy = -7 if (vals[i][j] >= vals[i][1 - j]) else 15
                s.append('<text x="%.1f" y="%.1f" font-size="10.5" text-anchor="%s" fill="%s" font-weight="600">%s</text>' % (
                    x_ + (6 if i == last else 0), y_ + dy, "start" if i == last else "middle", col, fms(vals[i][j])))
        s.append("</svg>")
        return "".join(s)

    def osfaster(self):
        w = self.w
        w('<h2 id="osfaster">Where OpenSearch is faster</h2>')
        for wl in self.wls:
            cat = self.cat[wl]
            for a in self.largest(wl):
                osm = sorted(a["v"]["os"], key=lambda q: a["Q"][q]["cmp"]["ratio"])
                w("<p><b>%s %s:</b> OpenSearch is faster on %s of %d scored queries.</p>" % (
                    e(a["wl"]), e(a["label"]), claim("osn", "%d" % len(osm), a["key"]), len(a["sc"])))
                if not osm:
                    continue
                w('<div class="scroll"><table><thead><tr><th>Query</th><th>What it does</th><th class="num">OpenSearch P95 '
                  'ms</th><th class="num">ClickHouse P95 ms</th><th class="num">Difference ms</th><th class="num">OpenSearch '
                  'faster at P95</th></tr></thead><tbody>')
                for q in osm:
                    x9 = q95(a, q)
                    w('<tr data-k="osm|%s|%s"><td><a class="ql" href="#qx-%s"><b>%s</b></a></td><td>%s</td><td class="num">'
                      '%s</td><td class="num">%s</td><td class="num">%s</td><td class="num os">%s</td></tr>' % (
                          a["key"], q, q, q, e((cat.get("titles") or {}).get(q, "")), fms(x9["o"]) + nmk(x9["no"]),
                          fms(x9["c"]) + nmk(x9["nc"]), fms(x9["c"] - x9["o"]),
                          ("%s (%s lower)" % (fx(x9["r"]), lower(x9["r"]))) if x9["r"] < 1 else
                          "not at P95 (CH %s)" % fx(x9["r"])))
                w("</tbody></table></div>")
            # every other run of the workload with an OpenSearch-faster query
            for a in self.by[wl]:
                if a in self.largest(wl) or not a["v"]["os"]:
                    continue
                w("<p>%s %s: OpenSearch is faster on %s.</p>" % (e(a["wl"]), e(a["label"]), claim(
                    "oslistx", ", ".join("%s (%s)" % (q, ofx(q95(a, q)["r"])) for q in sorted(
                        a["v"]["os"], key=lambda q: a["Q"][q]["cmp"]["ratio"])), a["key"])))
            # by data size: one run per tier
            tiers = []
            for a in self.by[wl]:
                if a["tier"] not in [t["tier"] for t in tiers]:
                    tiers.append(a)
            if len(tiers) < 2:
                continue
            big = tiers[-1]
            com = [q for q in big["sc"] if all(q in t["Q"] and t["Q"][q]["os"]["n"] and t["Q"][q]["ch"]["n"]
                                              for t in tiers)]
            pick = sorted([q for q in com if q in big["v"]["os"]], key=lambda q: big["Q"][q]["cmp"]["ratio"])[:4]
            pick += sorted([q for q in com if q in big["v"]["ch"]], key=lambda q: -big["Q"][q]["cmp"]["ratio"])[:2]
            if not pick:
                continue
            w("<p>%s by data size: the hot P95 of each system at each size (log scale), for the queries where "
              "OpenSearch is faster at %s (up to 4, by the medians) and the two with the largest ClickHouse lead "
              "there.</p>" % (e(wl), e(big["label"])))
            w('<div class="grid">')
            for q in pick:
                r = big["Q"][q]["cmp"]["ratio"]
                w('<div class="card" data-k="mini|%s|%s"><h3>%s · %s</h3><p class="small">at %s: <span class="%s">%s faster, '
                  'P95 %s</span> · <span class="os">— OpenSearch</span> <span class="ch">— ClickHouse</span>, ms</p>%s'
                  '</div>' % (big["key"], q, q, e((cat.get("titles") or {}).get(q, "")), e(big["label"]),
                              "os" if r < 1 else "ch", who(r), dfx(q95(big, q)["r"], r >= 1), self.mini(wl, q, tiers)))
            w("</div>")

    def chfaster(self):
        w = self.w
        w('<h2 id="chfaster">Where ClickHouse leads most</h2>')
        w("<p>The geometric mean of the per-query P95 ratios in each query level and use case, over the queries each "
          "report's own category score counts (n). Use cases overlap: one query can serve several.</p>")
        for wl in self.wls:
            cat, ks = self.cat[wl], self.by[wl]
            order = [c for c in cat.get("order") or [] if any(c in a["cats"] for a in ks)]
            if order:
                w('<h3>%s</h3><div class="scroll"><table class="hm"><thead><tr><th>Level or use case (n: scored queries in '
                  'that run)</th>%s</tr></thead><tbody>' % (e(wl), "".join('<th class="num">%s</th>' % e(a["label"])
                                                                          for a in ks)))
                for c_ in order:
                    cells = []
                    for a in ks:
                        x = a["cats"].get(c_)
                        if not x or not x.get("geomean"):
                            cells.append('<td class="c ns">–</td>')
                            continue
                        g9 = a["c95"].get(c_) or x["geomean"]
                        bg, fg = shade(g9)
                        cells.append('<td class="c" data-k="cat|%s|%s" style="background:%s;color:%s"><b>%s%s</b>'
                                     '<span>n %d</span></td>' % (a["key"], c_, bg, fg, "OS " if g9 < 1 else "",
                                                                 fx(g9), x["n"]))
                    w('<tr><td class="q"><b>%s</b></td>%s</tr>' % (e((cat.get("labels") or {}).get(c_, c_)), "".join(cells)))
                w("</tbody></table></div>")
            for a in self.largest(wl):
                top = sorted(a["v"]["ch"], key=lambda q: -q95(a, q)["r"])[:5]
                if top:
                    w("<p>The largest %s gaps at %s, at P95: %s.</p>" % (e(wl), e(a["label"]), claim("top", "; ".join(
                        "%s %s vs %s ms (%s)" % (q, fms(q95(a, q)["o"]), fms(q95(a, q)["c"]), dfx(q95(a, q)["r"], True))
                        for q in top), a["key"])))

    def scatter(self, a, b):
        X_, Y_ = a["Q"], b["Q"]
        x = self.AB[(a["key"], b["key"])]
        rs = [X_[q]["cmp"]["ratio"] for q in x["com"]] + [Y_[q]["cmp"]["ratio"] for q in x["com"]]
        lo, hi = min([0.5] + rs) / 1.1, max([25.0] + rs) * 1.1
        S_, M_ = 360, 34

        def P(v): return M_ + (math.log(v) - math.log(lo)) / (math.log(hi) - math.log(lo)) * (S_ - 2 * M_)
        s = ['<svg viewBox="0 0 %d %d" role="img" aria-label="per-query ratio, run %s against run %s">' % (
            S_, S_, e(a["label"]), e(b["label"]))]
        s.append('<polygon points="%s" fill="#F3F4F6"/>' % " ".join("%.1f,%.1f" % (P(u), S_ - P(v)) for u, v in [
            (lo, lo * 1.2), (hi / 1.2, hi), (hi, hi), (hi, hi / 1.2), (lo * 1.2, lo), (lo, lo)]))
        for tv in (0.5, 1, 2, 5, 10, 20):
            if not lo <= tv <= hi:
                continue
            s.append('<line x1="%.1f" x2="%.1f" y1="%d" y2="%d" stroke="#E5E7EB"/><line y1="%.1f" y2="%.1f" x1="%d" '
                     'x2="%d" stroke="#E5E7EB"/>' % (P(tv), P(tv), M_, S_ - M_, S_ - P(tv), S_ - P(tv), M_, S_ - M_))
            s.append('<text x="%.1f" y="%d" font-size="10" text-anchor="middle" fill="#6B7280">%g</text><text x="%d" '
                     'y="%.1f" font-size="10" text-anchor="end" fill="#6B7280">%g</text>' % (
                         P(tv), S_ - M_ + 14, tv, M_ - 4, S_ - P(tv) + 3, tv))
        s.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="#111827" stroke-width="1"/>' % (
            P(lo), S_ - P(lo), P(hi), S_ - P(hi)))
        for q in x["com"]:
            ra, rb = X_[q]["cmp"]["ratio"], Y_[q]["cmp"]["ratio"]
            flip = a["rd"].get(q) != b["rd"].get(q)
            s.append('<circle cx="%.1f" cy="%.1f" r="%s" fill="%s" stroke="%s" stroke-width="1.5"><title>%s: A %.2f, '
                     'B %.2f%s</title></circle>' % (P(ra), S_ - P(rb), 4.2 if flip else 3.2, "#fff" if flip else CHC + "CC",
                                                    "#7C3AED" if flip else "#fff", q, ra, rb,
                                                    " (verdicts differ)" if flip else ""))
            if flip or abs(math.log(rb / ra)) > math.log(1.3):
                s.append('<text x="%.1f" y="%.1f" font-size="10" fill="#374151">%s</text>' % (P(ra) + 6, S_ - P(rb) + 3, q))
        s.append('<text x="%d" y="%d" font-size="11" text-anchor="middle" fill="#374151">run %s ratio (OS/CH)</text>' % (
            S_ // 2, S_ - 4, e(a["label"])))
        s.append('<text x="12" y="%d" font-size="11" text-anchor="middle" fill="#374151" transform="rotate(-90 12 %d)">run '
                 '%s ratio</text>' % (S_ // 2, S_ // 2, e(b["label"])))
        s.append("</svg>")
        return "".join(s)

    def repeat(self):
        w = self.w
        w('<h2 id="stats">How much results change between runs</h2>')
        w("<p>Repeat runs are runs of the same workload and data size whose rounds ran the same plan (name and file hash) "
          "on the same code tree. The difference between two of them shows how much a result can move without any real "
          "change. Use it to read every other comparison on this page. Here: %s.</p>" % "; ".join(
              "%s %s: %s" % (e(g[0]["wl"]), e(g[0]["tier"]), ", ".join(e(a["label"]) for a in g)) for g in self.groups))
        w('<div class="grid">')
        for a, b in self.pairs:
            x = self.AB[(a["key"], b["key"])]
            w('<div class="card sq" data-k="ab|%s|%s"><h3>%s %s against %s, per query</h3><p class="small">%d queries '
              'scored in both. Diagonal: same result. Grey band: ±20%%. Open purple circle: the verdicts differ.</p>%s</div>'
              % (a["key"], b["key"], e(a["wl"]), e(a["label"]), e(b["label"]), x["n"], self.scatter(a, b)))
        w("</div>")
        head = "".join("<th>%s %s vs %s</th>" % (e(a["wl"]), e(a["label"]), e(b["label"])) for a, b in self.pairs)
        rows = []

        def row(label, f, means):
            rows.append("<tr><td>%s</td>%s<td class=\"small\">%s</td></tr>" % (
                label, "".join("<td>%s</td>" % f(a, b, self.AB[(a["key"], b["key"])]) for a, b in self.pairs), means))

        def opt(v, kind, a, b, f=pc):
            return claim(kind, f(v), a["key"], b["key"]) if v is not None else "–"
        row("Overall result (geomean of p50 ratios)", lambda a, b, x: "%s vs %s: %s apart%s" % (
            fx(a["head"]["geomean"]), fx(b["head"]["geomean"]), claim("st_head", pc(x["head_gap"]), a["key"], b["key"]),
            "" if x["overlap"] is None else ("; 95%% intervals %s" % ("overlap" if x["overlap"] else "do not overlap"))),
            "The difference of the overall result between two identical runs.")
        row("One query, hot p50 ratio: half of the queries change by less than",
            lambda a, b, x: opt(x["ratio"]["med"], "st_med", a, b), "Typical run-to-run noise of one query.")
        row("One query: 9 of 10 queries change by less than", lambda a, b, x: opt(x["ratio"]["p90"], "st_p90", a, b),
            "A per-query gap below this can come from the stack alone.")
        row("One query: largest change", lambda a, b, x: "%s: %s vs %s" % (
            x["big"], fx(a["Q"][x["big"]]["cmp"]["ratio"]), fx(b["Q"][x["big"]]["cmp"]["ratio"])) if x["big"] else "–", "")
        row("Verdicts that agree", lambda a, b, x: "%s of %d (differ: %s)" % (
            claim("st_agree", "%d" % (x["n"] - len(x["flips"])), a["key"], b["key"]), x["n"], ids(x["flips"])),
            "Queries whose verdict changes from one system to the other: %s." % "; ".join(
                "%s vs %s: %s" % (e(a["label"]), e(b["label"]), ids(self.AB[(a["key"], b["key"])]["cross"]))
                for a, b in self.pairs))
        row("B ratio inside the 95% interval of A", lambda a, b, x: ("%s of %d" % (
            claim("st_in", "%d" % x["inside"], a["key"], b["key"]), x["n"])) if x["has_ci"] else "interval not recorded",
            "One run's interval shows the noise inside that run only.")
        row("Median change of each system's p50", lambda a, b, x: "OpenSearch %s, ClickHouse %s" % (
            opt(x["os"]["med"], "st_os", a, b), opt(x["ch"]["med"], "st_ch", a, b)), "")
        row("A/A noise inside one run (p90 drift between two back-to-back passes)", lambda a, b, x: " · ".join(
            "%s: OS %s, CH %s" % (e(y["label"]), pc(y["aa"]["os"]) if (y["aa"] or {}).get("os") is not None else "–",
                                  pc(y["aa"]["ch"]) if (y["aa"] or {}).get("ch") is not None else "–") for y in (a, b)),
            "The larger value is the run's noise limit for a verdict (5% at least).")
        row("One query, first run (one execution): 9 of 10 change by less than",
            lambda a, b, x: opt(x["first"]["p90"], "st_first", a, b), "A single execution is noisier than a median.")
        w('<div class="scroll"><table><thead><tr><th>Measure</th>%s<th>What it means</th></tr></thead><tbody>%s'
          '</tbody></table></div>' % (head, "".join(rows)))
        box = []
        for wl in self.wls:
            t = [max(abs(a["pct"][p] / a["head"]["geomean"] - 1) for p in ("p90", "p95", "p99") if a["pct"][p])
                 for a in self.by[wl] if a["head"].get("geomean") and any(a["pct"].values())]
            if t:
                box.append("<p><b>Tails, %s.</b> The p90, p95 and p99 ratios stay within %s of the p50 ratio in every run."
                           "</p>" % (e(wl), claim("tail", pc(max(t)), wl)))
        sec = [abs(a["sec"] / a["head"]["geomean"] - 1) for a in self.R if a["sec"] and a["head"].get("geomean")]
        if sec:
            box.append("<p><b>Second reading.</b> TC-SER-04 times ClickHouse again with its query condition cache off. "
                       "The overall ratio changes by %s or less in every run.</p>" % claim("sec_gap", pc(max(sec))))
        if box:
            w('<div class="box">%s</div>' % "".join(box))

    def other(self):
        w = self.w
        w('<h2 id="other">Load, storage and answer checks</h2>')
        w('<div class="scroll"><table><thead><tr><th>Run</th><th class="num">Rows</th><th class="num">Load OS rows/s</th>'
          '<th class="num">Load CH rows/s</th><th class="num">CH/OS</th><th>Load errors</th><th class="num">Stored OS GB</th>'
          '<th class="num">Stored CH GB</th><th class="num">OS/CH</th><th class="num">Parquet GB</th><th class="num">OS bytes'
          '/row</th><th>Answer check TC-VAL-01 (= same, ≈ within tolerance, ≠ differs)</th><th>Failed executions</th>'
          '<th class="num">Gates</th></tr></thead><tbody>')

        def f1(v, d=1, k=1.0):
            return ("%%.%df" % d) % (v / k) if v else "–"
        for a in self.R:
            c1 = a["val1"].get("counts") or {}
            le = "; ".join("%s %s × HTTP %s" % ("OS" if g["system"] == "os" else "CH", g.get("count"), g.get("status"))
                           for g in a["lerr"]) or "none"
            sf = "; ".join("%s %s%s %d of %d (%s)" % ("OS" if x.get("system") == "os" else "CH", x["query"],
                                                      " first run" if x.get("test") == "TC-SER-02" else "",
                                                      x["failed"], x["total"], ", ".join(x.get("kinds") or []))
                           for x in a["sfail"]) or "none"
            mm = (a["val1"].get("by_outcome") or {}).get("mismatch") or []
            g = a["gates"]
            w('<tr data-k="oth|%s"><td class="rn"><b>%s</b></td><td class="num">%s</td><td class="num">%s</td><td class="num">'
              '%s</td><td class="num">%s</td><td>%s</td><td class="num">%s</td><td class="num">%s</td><td class="num">%s</td>'
              '<td class="num">%s</td><td class="num">%s</td><td>= %d · ≈ %d · ≠ %d%s</td><td>%s</td><td class="num">%d/%d'
              '</td></tr>' % (
                  a["key"], e(self.name(a)), rowsfmt(a["rows"]),
                  "{:,.0f}".format(a["ing_os"]) if a["ing_os"] else "–", "{:,.0f}".format(a["ing_ch"]) if a["ing_ch"] else "–",
                  "%.1f×" % (a["ing_ch"] / a["ing_os"]) if a["ing_os"] and a["ing_ch"] else "–", e(le),
                  f1(a["sto_os"], 1, 1e9), f1(a["sto_ch"], 1, 1e9),
                  ("%.2f×" % (a["sto_os"] / a["sto_ch"]) + (" (pending)" if a["sto_pending"] else ""))
                  if a["sto_os"] and a["sto_ch"] else "–", f1(a["sto_pq"], 1, 1e9),
                  "%.0f" % (a["sto_os"] / a["rows"]) if a["sto_os"] and a["rows"] else "–",
                  c1.get("match", 0), c1.get("approx", 0), c1.get("mismatch", 0), (" (%s)" % ", ".join(mm)) if mm else "",
                  e(sf), g.get("done", 0), sum(g.values())))
        w("</tbody></table></div>")
        ns = []
        for a in self.R:
            qs = [q for q in (a["doc"].get("runs") or [{}])[0].get("excluded", {}).get("answers") or []]
            if qs:
                ns.append("%s: %s" % (e(self.name(a)), "; ".join("%s (%s)" % (q, e(str(a["reasons"].get(q) or "")[:200]))
                                                                 for q in qs)))
        w('<p class="small">Rows: every row loaded (W1 counts logs plus spans). Load rates are each system\'s mean over the '
          'whole load. Stored is OS-OPT\'s live segments and ClickHouse\'s '
          'active parts (D-467), %s. Answer checks compare every query\'s answer on '
          'both systems; ≈ is an approximate function inside its tolerance.%s</p>' % (
              settled_text(self.R), (" Not scored because of the answer check: " + "; ".join(ns) + ".") if ns else ""))

    def setup(self):
        w = self.w
        w('<h2 id="setup">Setup and how this page was checked</h2>')
        sig = {}
        for a in self.R:
            sig.setdefault(json.dumps(setup_of(a), sort_keys=True), []).append(a)
        for s, rs in sig.items():
            x = json.loads(s)
            if len(sig) > 1:
                w("<h3>%s</h3>" % e(", ".join(self.name(a) for a in rs)))
            w('<dl class="setup">')
            for k, v in x["lines"]:
                w("<dt>%s</dt><dd>%s</dd>" % (e(k), e(v)))
            w("</dl>")
        if len(sig) == 1:
            w('<p class="small">All %d runs have the same setup (instance types, counts, storage, region, software).</p>'
              % len(self.R))
        thr = [(a, a["thr"]) for a in self.R]
        w('<dl class="setup"><dt>Verdict</dt><dd>A query is faster on one system when the 95%% bootstrap interval of its '
          'ratio excludes 1 and the gap is larger than the run\'s noise limit: the larger of 5%% and the A/A p90 drift '
          '(%s). Otherwise it is "no measurable difference".</dd></dl>' % "; ".join(
              "%s %s" % (e(self.name(a)), pc(t) if t is not None else "not recorded") for a, t in thr))
        nexec = sum(a["Q"][q][s]["n"] for a in self.R for q in a["Q"] for s in ("os", "ch"))
        w('<div class="box"><p><b>How the numbers were checked.</b></p><ul class="find"><li>Every number comes from the '
          '%d merged report%s listed at the end (their campaign-report.json, with its SHA-256): %s timed hot '
          'executions, the verdicts, intervals and noise limits the reports\' own scoring computed, and the reports\' '
          'category scores.</li><li>The build ran an independent check (obench.report.summarycheck, its own code) that '
          'recomputed every number on this page from those files. Its result is at the end of the page; the page is '
          'written only when nothing differs.</li></ul></div>' % (
              len(self.R), "" if len(self.R) == 1 else "s", claim("nexec", "{:,}".format(nexec))))

    def allnumbers(self):
        w = self.w
        w('<h2 id="all">All numbers, per run</h2><p>Every query of each run: p50, p90, p95 and p99 of the hot runs on each '
          'system, the ratio of the medians with its 95% interval, the verdict, the difference and the first run, and the '
          'P95 ratio (the figure the rest of the page shows).</p>')
        VN = {VERDICT["ch"]: '<span class="ch">ClickHouse</span>', VERDICT["os"]: '<span class="os">OpenSearch</span>',
              VERDICT["nd"]: '<span class="nd">≈ none</span>'}
        for a in self.R:
            w('<details><summary>%s · %s rows · %d queries</summary><div class="scroll"><table><thead><tr><th>Query</th>'
              '<th class="num">OS p50</th><th class="num">p90</th><th class="num">p95</th><th class="num">p99</th><th '
              'class="num">n</th><th class="num">CH p50</th><th class="num">p90</th><th class="num">p95</th><th class="num">'
              'p99</th><th class="num">n</th><th class="num">OS/CH</th><th class="num">95%% interval</th><th>Faster</th><th '
              'class="num">Diff. ms</th><th class="num">Lower by</th><th class="num">First run OS / CH</th><th class="num">'
              'P95 OS/CH</th></tr></thead>'
              '<tbody>' % (e(self.name(a)), rowsfmt(a["rows"]), len(a["Q"])))
            for q in sorted(a["Q"], key=qkey):
                R = a["Q"][q]
                o, c = R["os"], R["ch"]
                if not (o["n"] and c["n"] and R.get("cmp")):
                    w('<tr><td><b>%s</b></td><td colspan="17">no timed result on one system</td></tr>' % q)
                    continue
                cm = R["cmp"]
                ver = VN.get(a["rd"].get(q), "–") if q in a["sc"] else '<span class="small">not scored (%s)</span>' % (
                    "failed executions" if q in a["failed"] else "reference query" if q in a["unsc"] else "answer check")

                def first(x):
                    return fms(x["first"]["ms"]) if x["first"]["ms"] else ("failed" if x["first"]["failed"] else "–")
                w('<tr data-k="row|%s|%s"><td><a class="ql" href="#qx-%s"><b>%s</b></a></td><td class="num">%s</td><td '
                  'class="num">%s</td><td class="num">%s</td><td class="num">%s</td><td class="num">%d%s</td><td class="num">'
                  '%s</td><td class="num">%s</td><td class="num">%s</td><td class="num">%s</td><td class="num">%d%s</td><td '
                  'class="num">%.3f</td><td class="num">%s</td><td>%s</td><td class="num">%s</td><td class="num">%.0f%%</td>'
                  '<td class="num">%s / %s</td><td class="num">%s</td></tr>' % (
                      a["key"], q, q, q, fms(o["p50"]), fms(o["p90"]), fms(o["p95"]), fms(o["p99"]), o["n"],
                      (" (+%d failed)" % o["errors"]) if o["errors"] else "", fms(c["p50"]), fms(c["p90"]), fms(c["p95"]),
                      fms(c["p99"]), c["n"], (" (+%d failed)" % c["errors"]) if c["errors"] else "", cm["ratio"],
                      "[%.3f, %.3f]" % (cm["lo"], cm["hi"]) if cm["lo"] is not None else "not recorded", ver,
                      fms(abs(o["p50"] - c["p50"])), (1 - min(o["p50"], c["p50"]) / max(o["p50"], c["p50"])) * 100,
                      first(o), first(c), ("%.3f" % q95(a, q)["r"]) if q95(a, q)["p95"] else "–"))
            w("</tbody></table></div></details>")

    def panels(self):
        w = self.w
        w('<h2 id="qx">Query texts and raw responses</h2>')
        w("<p>One panel per query. Each shows the exact OpenSearch PPL and ClickHouse SQL texts of one request, as the "
          "test client sent and stored them, its literal values, and the raw HTTP response body of that same request: "
          "the first answer-check request (TC-VAL-01, literal set 0) of the run named in the panel, the largest data "
          "size of the workload that recorded one. The timed runs (TC-SER-01) send the same text with other literal "
          "values. A report that did not record the texts or the bodies says so. Click a query name anywhere on the "
          "page to open its panel.</p>")
        w('<p class="small">How each request is sent. OpenSearch: <code>POST /_plugins/_ppl</code> with the JSON body '
          '<code>{"query": "&lt;PPL text&gt;"}</code>. ClickHouse: <code>POST /</code> to one ClickHouse node, with the '
          'SQL text as the body and the URL parameters <code>database</code> and <code>default_format=JSONCompact</code>.'
          '</p>')
        for wl in self.wls:
            cat, ks = self.cat[wl], self.by[wl]
            src = next((a for a in sorted(ks, key=lambda a: -tier_rank(a["tier"])) if a["examples"]), None)
            for q in sorted(cat.get("titles") or {}, key=qkey):
                cs = (cat.get("categories") or {}).get(q) or []
                lv = [c_ for c_ in cs if c_.startswith("lvl")]
                labels = cat.get("labels") or {}
                ucs = ", ".join(labels.get(c_, c_) for c_ in cs if not c_.startswith("lvl"))
                cells = []
                for a in ks:
                    R = a["Q"].get(q)
                    if not R or not (R["os"]["n"] and R["ch"]["n"] and R.get("cmp")):
                        cells.append("<td>–</td>")
                        continue
                    if q in a["sc"]:
                        v = a["rd"].get(q)
                        vt = ('<span class="ch">CH %s</span>' % fx(R["cmp"]["ratio"])) if v == VERDICT["ch"] else (
                            '<span class="os">OS %s</span>' % fx(R["cmp"]["ratio"])) if v == VERDICT["os"] else \
                            '<span class="nd">≈</span>'
                    else:
                        vt = '<span class="small">not scored</span>'
                    cells.append('<td class="num">%s / %s<br>%s</td>' % (fms(R["os"]["p50"]), fms(R["ch"]["p50"]), vt))
                w('<section class="qx" id="qx-%s" data-k="qx|%s"><h3>%s · %s</h3><p class="small">%s%s</p>' % (
                    q, q, q, e((cat.get("titles") or {}).get(q, "")), e(labels.get(lv[0], lv[0]) if lv else ""),
                    (" · " + e(ucs)) if ucs else ""))
                w('<div class="lab2">Hot p50, OpenSearch ms / ClickHouse ms</div><div class="scroll"><table><thead><tr>%s'
                  '</tr></thead><tbody><tr>%s</tr></tbody></table></div>' % (
                      "".join('<th class="num">%s %s</th>' % (e(a["wl"]), e(a["label"])) for a in ks), "".join(cells)))
                ex = (src or {}).get("examples", {}).get(q) if src else None
                if not ex:
                    w('<p class="small" data-k="qxnone|%s">Example request: not recorded (no report of this workload '
                      'carries one for this query).</p></section>' % q)
                    continue
                w('<div class="lab2">Example request: %s %s, answer check TC-VAL-01, literal set 0 (key %s)</div>' % (
                    e(src["wl"]), e(src["label"]), e(str(ex.get("literal_key")))))
                tx = ex.get("texts") or {}
                db = next((ex["literals"].get(k) for k in ("w2_database", "clickstack_database", "clickhouse_database")
                           if (ex.get("literals") or {}).get(k)), "")

                def text(side):
                    t = tx.get(side)
                    return '<pre class="t" data-k="qxt|%s|%s|%s">%s</pre>' % (src["key"], q, side, e(t)) if t else \
                        '<p class="small" data-k="qxt|%s|%s|%s">not recorded</p>' % (src["key"], q, side)
                w('<div class="two"><div><p class="http"><b class="os">OpenSearch</b> POST /_plugins/_ppl</p>%s</div><div>'
                  '<p class="http"><b class="ch">ClickHouse</b> POST /?database=%s&amp;default_format=JSONCompact</p>%s'
                  '</div></div>' % (text("os"), e(db), text("ch")))
                lits = "".join("<dt>%s</dt><dd>%s</dd>" % (e(k), e(v)) for k, v in sorted((ex.get("literals") or {}).items())
                               if k not in HIDE_LITERALS)
                w('<div class="lab2">Literal values of this request</div><dl class="lits">%s</dl>' % lits)
                sd = ex.get("sides") or {}

                def line(name, x):
                    n = x.get("n_rows")
                    return "%s: %s, HTTP %s, %s, %s bytes, %s ms." % (
                        name, x.get("status"), x.get("http_status"),
                        ("%d row%s" % (n, "" if n == 1 else "s")) if n is not None else "rows not recorded",
                        "{:,}".format(x["n_bytes"]) if x.get("n_bytes") is not None else "–", fms(x.get("latency_ms")))
                w('<div class="lab2">Response of this request</div><p class="small" data-k="qxr|%s|%s">%s %s Answer check: '
                  '%s (rule %s).</p>' % (src["key"], q, e(line("OpenSearch", sd.get("os") or {})),
                                         e(line("ClickHouse", sd.get("ch") or {})),
                                         e({"match": "same answer", "approx": "within tolerance",
                                            "mismatch": "differs"}.get(ex.get("outcome"), str(ex.get("outcome")))),
                                         e(str(ex.get("rule")))))
                raws = ex.get("raw") or {}
                w('<div class="two"><div>%s</div><div>%s</div></div></section>' % (
                    rawblock("OpenSearch", raws.get("os"), src["key"], q, "os"),
                    rawblock("ClickHouse", raws.get("ch"), src["key"], q, "ch")))


def rawblock(name, r, key, q, side):
    if not r:
        return '<p class="small" data-k="qxb|%s|%s|%s">Raw %s response: not recorded.</p>' % (key, q, side, name)
    full = r.get("bytes") or 0
    pv = r.get("preview")
    if pv is None:
        return ('<p class="small" data-k="qxb|%s|%s|%s">Raw %s response: HTTP %s, %s bytes, SHA-256 <code>%s</code>; the '
                'body is not UTF-8 text and is not shown.</p>' % (key, q, side, name, r.get("http_status"),
                                                                    "{:,}".format(full), e(str(r.get("sha256")))))
    shown = ("all %s bytes" % "{:,}".format(full)) if len(pv.encode("utf-8")) == full else \
        ("the first %s characters of %s bytes" % ("{:,}".format(len(pv)), "{:,}".format(full)))
    return ('<details><summary>Raw %s response: HTTP %s, %s bytes (%s shown), SHA-256 <code>%s</code></summary><pre '
            'class="r" data-k="qxb|%s|%s|%s">%s</pre></details>' % (name, r.get("http_status"), "{:,}".format(full), shown,
                                                                     e(str(r.get("sha256"))), key, q, side, e(pv)))


def unsettled_targets(doc: dict) -> list:
    """D-387: ["OS-OPT logs", ...] of the TC-STO-01 readings of round 1 that had not settled when read (D-417: OS-GEN
    for a run on a general-engine domain)."""
    from ..systems import os_names
    from .osengine import doc_mode
    sto1 = ((((doc.get("tests") or {}).get("per_test") or {}).get("TC-STO-01") or {}).get("summary") or {}).get("1") or {}
    out = []
    osn = os_names(doc_mode(doc))[0]
    for k, r in sorted((sto1.get("read") or {}).items()):
        for t, v in sorted((r.get("targets") or {}).items()):
            if (v or {}).get("settled") is False:
                out.append("%s %s" % (osn if k == "os" else "CH", t))
    return out


def storage_pending(doc: dict) -> list:
    """D-392, D-398: why a run's round-1 storage is not yet a comparable figure: the targets that had not settled
    and, when the storage reading recorded any error (a failed unit: rows against the manifest, an unreadable size,
    ...), "storage unit failed: <first error>"; [] when it is one."""
    sto1 = ((((doc.get("tests") or {}).get("per_test") or {}).get("TC-STO-01") or {}).get("summary") or {}).get("1") or {}
    out = ["%s not settled" % t for t in unsettled_targets(doc)]
    other = [x for x in (sto1.get("errors") or []) if "not settled" not in x and "merging again" not in x
             and "a merge was running" not in x]
    if other:
        out.append("storage unit failed: %s" % other[0][:200])
    return out


def settled_text(R: list) -> str:
    """D-387: "after the load settled", or which runs' readings had not settled."""
    bad = ["%s (%s)" % (a["label"] if "label" in a else a["run"], ", ".join(u)) for a in R
           for u in [unsettled_targets(a["doc"])] if u]
    if not bad:
        return "after the load settled"
    return "after the load settled, except in %s, read before the merges ended" % "; ".join(bad)


def setup_of(a) -> dict:
    """The setup lines of a run, from its hardware and versions records."""
    d = a["doc"]
    sysd = d.get("systems") or {}
    hw = (sysd.get("hardware") or {}).get(a["run"]) or next(iter((sysd.get("hardware") or {}).values()), {}) or {}
    v = (sysd.get("versions") or {}).get(a["run"]) or next(iter((sysd.get("versions") or {}).values()), {}) or {}
    dc = (hw.get("os") or {}).get("domain_config") or {}
    cost = ((((d.get("tests") or {}).get("cost") or {}).get("1") or {}).get("sut_usd_per_h") or {})
    lines = []
    dn, ms, ebs = dc.get("data_nodes") or {}, dc.get("masters") or {}, dc.get("ebs") or {}
    if dn:
        lines.append(("OpenSearch", "OpenSearch %s, %s, engine mode %s. %s × %s data nodes, %s × %s dedicated masters, %s "
                      "GB %s per node (%s IOPS, %s MB/s).%s" % (
                          v.get("os_version_number"), v.get("os_service_software"), dc.get("engine_mode"), dn.get("count"),
                          dn.get("instance_type"), ms.get("count") or 0, ms.get("instance_type") or "-", ebs.get("gb"),
                          ebs.get("type") or "gp3", ebs.get("iops"), ebs.get("throughput"),
                          (" List price $%.2f/h." % cost["os"]) if cost.get("os") else "")))
    ch = hw.get("ch") or {}
    if ch.get("hosts"):
        it = sorted({h.get("instance_type") for h in ch["hosts"]})
        dd = ch.get("data") or {}
        lines.append(("ClickHouse", "%s, %d × %s, %s GB per node (%s IOPS, %s MB/s).%s" % (
            (v.get("ch_versions") or ["?"])[0], len(ch["hosts"]), "/".join(map(str, it)), dd.get("gb"), dd.get("iops"),
            dd.get("throughput"), (" List price $%.2f/h." % cost["ch"]) if cost.get("ch") else "")))
    # D-387: what the two systems index and compress differently, and the slice count, as the runs recorded them
    lay = ((sysd.get("os_logs_layout") or {}).get(a["run"]) or next(iter((sysd.get("os_logs_layout") or {}).values()),
                                                                      {}) or {})
    if lay.get("label") or lay.get("layout"):
        from .. import oslayout, osspans
        diffs = [oslayout.NP_FAIRNESS] if lay.get("layout") == "ch-exact-np" else []
        diffs += [oslayout.GEN_FAIRNESS] if lay.get("layout") == "ch-exact-gen" else []        # D-416
        diffs += [osspans.NP_FAIRNESS] if lay.get("spans_layout") == "improved-np" else []
        diffs += [osspans.GEN_FAIRNESS] if lay.get("spans_layout") == "improved-gen" else []
        lines.append(("OpenSearch layout", "%s.%s" % (lay.get("label") or "logs: %s" % lay.get("layout"),
                                                      (" " + " ".join(diffs)) if diffs else "")))
    sto1 = ((((d.get("tests") or {}).get("per_test") or {}).get("TC-STO-01") or {}).get("summary") or {}).get("1") or {}
    from .storage import compression_line
    from .osengine import doc_mode
    comp = compression_line(sto1, doc_mode(d, a["run"])) if sto1 else ""
    if comp:
        lines.append(("Compression", comp.replace("Compression as read with the sizes: ", "As read with the sizes: ")))
    csr = (sysd.get("os_cluster_settings") or {}).get(a["run"])
    if csr:
        from .clustersettings import cell
        lines.append(("OpenSearch slices", "search.concurrent.max_slice_count %s." % cell(csr, "search.concurrent."
                                                                                            "max_slice_count")))
    cl = hw.get("clients") or []
    if cl:
        lines.append(("Clients and place", "%d × %s per stack, %s (%s)." % (
            len(cl), "/".join(sorted({str(c.get("instance_type")) for c in cl})), hw.get("region"), hw.get("az_id"))))
    sp = (d.get("tests") or {}).get("serial_params") or {}
    if sp:
        lines.append(("Hot latency", "TC-SER-01: %s warm-up runs, then %s to %s timed runs per query with rotating literal "
                      "values, %s s time limit, one query at a time." % (sp.get("warmup"), sp.get("min_iter"),
                                                                          sp.get("max_iter"), sp.get("timeout_s"))))
    return {"lines": lines}


def notes_html(md: str) -> str:
    """A curated notes file (plain text or simple Markdown): paragraphs and '- ' lists, every character escaped."""
    out, items = [], []
    for para in re.split(r"\n\s*\n", md.strip()):
        lines = [x.strip() for x in para.splitlines() if x.strip()]
        if lines and all(x.startswith(("- ", "* ")) for x in lines):
            out.append("<ul>%s</ul>" % "".join("<li>%s</li>" % e(x[2:]) for x in lines))
        elif lines:
            out.append("<p>%s</p>" % e(" ".join(x.lstrip("# ") for x in lines)))
    return "".join(out + items)


# ------------------------------------------------------------------ build, check, write

def build(paths: list, notes: str | None = None, title: str | None = None, left: list | None = None) -> tuple:
    """(html with the check mark, manifest) for the inputs; nothing is written. `left`: [(input name, label)] of the
    inputs left out (D-430), named on the page."""
    R = [run_model(x) for x in load_inputs(paths)]
    page = Page(R, notes=notes, title=title, left=left).render()
    manifest = {"version": 1, "built": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "title": re.search(r"<title>(.*?)</title>", page).group(1),
                "campaigns": list(dict.fromkeys(a["camp"] for a in R)),
                "runs": [{"campaign": a["camp"], "workload": a["wl"], "tier": a["tier"], "label": a["label"],
                          "run": a["run"]} for a in R],
                "inputs": [{"file": a["file"], "sha256": a["sha256"]} for a in R],
                "repeat_groups": [[a["label"] for a in g] for g in repeat_groups(R)]}
    return page, manifest


def links_html(links: list) -> str:
    """D-454: the line that links each stack's multi-system report ([(directory, label)], beside this page's)."""
    return ('<p class="meta" id="multi">Each stack\'s report of all its systems: %s.</p>' % "; ".join(
        '<a href="../%s/concise.html">%s</a> (<a href="../%s/index.html">full view</a>)' % (
            e(d), e(lab or d), e(d)) for d, lab in links)) if links else ""


def write(paths: list, out_dir: str, notes_path: str | None = None, title: str | None = None, log=print,
          links: list | None = None) -> int:
    """Build, check, then write summary.html and summary.json. 0 when written; 2 when the check found a difference
    (nothing is written). `links` (D-454): [(directory, label)] of the campaign's multi-system reports, linked under
    the contents."""
    from . import summarycheck
    notes = None
    if notes_path:
        with open(notes_path, encoding="utf-8") as f:
            notes = f.read()
    # D-430: an input that scored no query yet (the partial report of a job that halted before its timed units) has
    # no headline; it is left out of the page, which names it, instead of failing the whole summary
    kept, left = [], []
    for p in paths:
        try:
            a = run_model(load_inputs([p])[0])
        except Exception:  # noqa: BLE001  an unreadable input fails the build as before
            kept.append(p)
            continue
        if (a.get("head") or {}).get("geomean"):
            kept.append(p)
        else:
            left.append((p, a.get("label")))
    if left and kept:
        for p, lab in left:
            log("summary: left out %s (%s): no scored query yet" % (p, lab))
        paths = kept
    else:
        left = []
    page, man = build(paths, notes, title, [(os.path.basename(str(p).rstrip("/")), lab) for p, lab in left])
    if left and kept:
        man["left_out"] = [{"input": str(p), "label": lab, "why": "no scored query yet"} for p, lab in left]
    res = summarycheck.check(page, paths)
    man["check"] = {"values": res["checked"], "differences": len(res["diffs"]), "at": man["built"],
                    "by": "obench.report.summarycheck"}
    if res["diffs"]:
        for d in res["diffs"][:50]:
            log("summary check: DIFF %s" % (d,))
        log("summary check: %d values checked, %d differ; nothing written" % (res["checked"], len(res["diffs"])))
        return 2
    page = page.replace(CHECK_MARK, e("Check: obench.report.summarycheck, %s: %d values on this page recomputed from "
                                      "the inputs below, 0 differences." % (man["built"].replace("T", " ")
                                                                          .replace("Z", " UTC"), res["checked"])))
    if links:                              # D-454: the stacks' multi-system reports, under the contents
        i = page.find("</nav>")
        if i >= 0:
            page = page[:i + 6] + links_html(links) + page[i + 6:]
        man["multi_system"] = [{"dir": d, "label": lab} for d, lab in links]
    os.makedirs(out_dir, exist_ok=True)
    for name, body in ((FILE_HTML, page), (FILE_JSON, json.dumps(man, indent=1, sort_keys=True) + "\n")):
        tmp = os.path.join(out_dir, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, os.path.join(out_dir, name))
    log(os.path.join(out_dir, FILE_HTML))
    return 0


NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def install(out_dir: str, home: str, name: str) -> str:
    """--publish: copy the built page to <home>/www/summaries/<name>/, where the publisher lists it (one rename)."""
    if not NAME.match(name):
        raise ValueError("summary name %r: 1 to 40 of a-z 0-9 '-', starting with a letter or digit" % name)
    root = os.path.join(home, "www", "summaries")
    os.makedirs(root, exist_ok=True)
    tmp = os.path.join(root, ".%s.tmp" % name)
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    for f in (FILE_HTML, FILE_JSON):
        shutil.copy2(os.path.join(out_dir, f), os.path.join(tmp, f))
    dst = os.path.join(root, name)
    old = os.path.join(root, ".%s.old" % name)
    shutil.rmtree(old, ignore_errors=True)
    if os.path.isdir(dst):
        os.rename(dst, old)
    os.rename(tmp, dst)
    shutil.rmtree(old, ignore_errors=True)
    return dst


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench report --summary", description=__doc__.split("\n\n")[0])
    ap.add_argument("--summary", nargs="+", required=True, help="merged report dirs or campaign-report.json files")
    ap.add_argument("--out", required=True)
    ap.add_argument("--notes", help="a curated notes file (kept outside the repo), shown as such")
    ap.add_argument("--title")
    ap.add_argument("--publish", metavar="NAME", help="install it as <home>/www/summaries/NAME/ for Mission Control")
    ap.add_argument("--home", help="the campaign home (with --publish)")
    ap.add_argument("--bindings", help="the controller's bindings file, whose home is used (with --publish)")
    a = ap.parse_args(argv)
    home = a.home
    if a.publish and not home:
        if not a.bindings:
            ap.error("--publish needs --home or --bindings")
        import yaml
        with open(a.bindings) as f:
            home = (yaml.safe_load(f) or {}).get("home")
    if a.publish and not NAME.match(a.publish):
        ap.error("--publish NAME: 1 to 40 of a-z 0-9 '-'")
    rc = write(a.summary, a.out, a.notes, a.title)
    if rc == 0 and a.publish:
        print(install(a.out, home, a.publish))
    return rc


if __name__ == "__main__":
    sys.exit(main())
