# SPDX-License-Identifier: Apache-2.0
"""Explanations of the merged campaign report (and the round reports): every test group, test, query, gate,
decision, mix and unit id on the page opens an explanation, so the page explains itself without the repository.

Each id has ONE entry in the page's "Explanations" appendix (`<section class="xe" id="ex-ID">`), and every
occurrence of the id is ONE link to it (`<a class="xref" href="#ex-ID">ID</a>`). The page script
(obench.report.panel) opens the entry in a side panel beside the page; without script the link jumps to the
appendix entry, which is also the print form. Entries with several parts (overview, results, method, queries;
or overview, texts, results) mark each part `<div class="xt" data-tab="...">`; the panel shows them as tabs and
the appendix shows them one after the other.

Sources, all read at build time: docs/test-purpose.md (what, why, pass; gate meanings), docs/test-plan.md sections 7
and 11 (procedure, metrics; gate thresholds), docs/decisions.md (decision rows), queries/catalog/*.yaml (mixes,
rotation, unsupported forms), tools/workloads_appendix.py --json (query templates, the texts rendered for round 1,
the facts of each query and test). Every number comes from the report's own JSON (campaign-report.json): each one
is written as <span data-j="path"> (data-s: the scale shown, e.g. 0.001 for ms shown in s), and every ratio or
factor as <span data-a="path" data-b="path"> (data-inv: the inverse of one value), so a test can recompute it from
the JSON.
"""
from __future__ import annotations

import functools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from html import escape

NAME = {"os": "OS-OPT", "ch": "CH", "both": "both"}
SEP = "|"
KIND = {"group": "Group", "cat": "Category", "test": "Test", "query": "Query", "mix": "Mix", "gate": "Gate",
        "decision": "Decision", "rule": "Rule", "rotation": "Rule", "unit": "Unit"}

CSS = """
.xe{margin:12px 0;padding:8px 12px 10px;color:var(--fg);background:var(--panel);border:1px solid var(--border);
border-radius:6px}.xe::before{content:attr(data-kind);display:inline-block;font-size:11px;line-height:16px;padding:0 6px;
border-radius:8px;border:1px solid var(--border);color:var(--muted)}.xpb .xe::before{display:none}
.xe h3{margin:2px 0 2px;font-size:15px}.xe h4,.xe .xth{margin:12px 0 4px;font-size:13px}.xe .xk{color:var(--muted);
font-size:12px;margin:0 0 6px}.xe dl,.qp dl{display:grid;grid-template-columns:max-content 1fr;gap:3px 14px;margin:4px 0}
.xe dt{color:var(--muted)}.xe dd{margin:0}.xe pre{max-height:none;margin:2px 0 8px}.xe table{font-size:12px}
.qpair{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:4px 12px}.qpair>div{min-width:0}
.qlab{color:var(--muted);font-size:12px;margin:6px 0 0}
.vc{display:inline-block;font-size:12px;padding:0 7px;margin:2px 4px 2px 0;border-radius:9px;border:1px solid var(--border);
white-space:nowrap}.vc.st-ok{background:rgba(3,127,12,.14)}.vc.st-bad{background:rgba(176,0,30,.16);font-weight:600}
.vc.st-warn{background:rgba(201,164,0,.2)}.vc.rd{border-style:dashed;border-color:var(--fg)}
.bt{font-size:12px;font-weight:600;white-space:nowrap}.bt::before{content:"";display:inline-block;width:8px;height:8px;
margin-right:4px;vertical-align:0}.bt.b-os{color:var(--os)}.bt.b-os::before{background:var(--os);border-radius:50%}
.bt.b-ch{color:var(--ch)}.bt.b-ch::before{background:var(--ch)}.bt.b-eq{color:var(--muted)}.bt.b-eq::before{display:none}
td.nowrap{white-space:nowrap}td.rt-os{box-shadow:inset 3px 0 0 var(--os)}td.rt-ch{box-shadow:inset 3px 0 0 var(--ch)}
.tblk{margin:6px 0 4px}.tblk .pur{margin:2px 0 4px}.tblk .kn{width:auto;margin:4px 0}.tblk .det{font-size:13px}
h3.grp{font-size:17px;margin:28px 0 4px;padding-top:6px;border-top:1px dashed var(--border)}h4.tst{font-size:16px;margin:22px 0 4px}
.glance .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:12px;margin:8px 0}
.gc{border:1px solid var(--border);border-radius:8px;padding:10px 12px;background:var(--panel)}.gc .gl{color:var(--muted);
font-size:12px;text-transform:uppercase;letter-spacing:.03em}.gc .gv{font-size:22px;font-weight:700;margin:2px 0}
.gc .gd{font-size:12.5px;color:var(--muted)}.gc .gv .bt{font-size:21px}.gc table{font-size:12px;margin:4px 0 0}.gc.wide{grid-column:1/-1}
.callout{border-left:4px solid var(--warn-bd);background:var(--warn-bg);padding:8px 12px;margin:10px 0;border-radius:0 6px 6px 0}
.callout p{margin:3px 0}details.howto{margin:10px 0;border:1px solid var(--border);border-radius:6px;padding:6px 12px}
details.howto>summary{cursor:pointer;font-weight:600}details.howto dl{display:grid;grid-template-columns:max-content 1fr;
gap:4px 14px}details.howto dt{font-weight:600}details.howto dd{margin:0}
@media print{.xe{break-inside:avoid-page}.xe .xt{display:block!important}details.howto{display:block}}
"""


# ---------------------------------------------------------------------------------------------- sources
def _md(s) -> str:
    """Inline markdown of a source cell to HTML: `code`, **bold**, [text](target) as text; everything escaped."""
    s = "" if s is None else str(s)
    out, i = [], 0
    for m in re.finditer(r"`([^`]+)`", s):
        out.append(_md_plain(s[i:m.start()]))
        out.append("<code>%s</code>" % escape(m.group(1)))
        i = m.end()
    out.append(_md_plain(s[i:]))
    return "".join(out)


def _md_plain(s):
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = escape(s.replace("\\|", "|"))
    return re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)


def _cells(ln):
    return [x.strip() for x in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]


def decisions(root) -> dict:
    out = {}
    try:
        text = open(os.path.join(root, "docs", "decisions.md"), encoding="utf-8").read()
    except OSError:
        return out
    for ln in text.splitlines():
        if ln.startswith("| D-"):
            c = _cells(ln)
            if len(c) >= 5:
                out[c[0]] = {"date": c[1], "decision": c[2], "alternatives": c[3], "reason": c[4]}
    return out


def gate_rows(root) -> dict:
    """docs/test-plan.md section 11: {G-xx: {name, threshold, evidence}}."""
    out, on = {}, False
    try:
        text = open(os.path.join(root, "docs", "test-plan.md"), encoding="utf-8").read()
    except OSError:
        return out
    for ln in text.splitlines():
        if ln.startswith("## "):
            on = ln.startswith("## 11.")
            continue
        if on and ln.startswith("| G-"):
            c = _cells(ln)
            m = re.match(r"^(G-\d{2})\s*(.*)$", c[0])
            if m and len(c) >= 3:
                out[m.group(1)] = {"name": m.group(2), "threshold": c[1], "evidence": c[2]}
    return out


@functools.lru_cache(maxsize=2)
def appendix_json(root) -> dict:
    """tools/workloads_appendix.py --json, run on this tree (the same records Mission Control shows)."""
    tool = os.path.join(root, "tools", "workloads_appendix.py")
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "wa.json")
        subprocess.run([sys.executable, tool, "--json", out], cwd=root, check=True, capture_output=True,
                       timeout=600)
        with open(out, encoding="utf-8") as f:
            return json.load(f)


# D-250: the PPL distinct counts are written distinct_count_approx(x); before D-250 they were dc(x) or
# distinct_count(x)
APPROX = re.compile(r"\bdistinct_count_approx\(")
EARLIER = re.compile(r"\b(dc|distinct_count)\(")
PPL_TEXT_KEYS = ("ppl",)


def ran_texts(rounds) -> dict:
    """{query id: the PPL text a validation set of the report's runs sent} (texts the units stored, D-121; `rounds` as
    obench.report.evidence.load_run returns them)."""
    out = {}
    for rr in rounds or []:
        for x in rr.get("sets") or []:
            t = x.get("texts") or {}
            if t.get("source") == "stored" and t.get("os") and x.get("qid") not in out:
                out[x["qid"]] = t["os"]
    return out


CH_TEXT_KEYS = ("clickhouse_sql", "clickstack_sql")


def ran_ch_texts(rounds) -> dict:
    """D-293, D-346: {query id: [every distinct ClickHouse text the validation sets of the report's runs sent]}, for
    the queries whose ClickHouse text a timed revision changed (textcheck.ch_form: Q30, Q32; Q2, Q4, Q6, Q27, Q28);
    stored texts only."""
    from . import textcheck
    out = {}
    for rr in rounds or []:
        for x in rr.get("sets") or []:
            t = x.get("texts") or {}
            q = x.get("qid")
            if t.get("source") == "stored" and t.get("ch") and textcheck.ch_form(q, t["ch"]):
                if t["ch"] not in out.setdefault(q, []):
                    out[q].append(t["ch"])
    return out


def sent_texts(rounds) -> dict:
    """D-363: {query id: {round, literal_set, literals, os, ch}} from the validation set of the report's runs that comes
    first (lowest round, then lowest literal set) among those whose unit stored its texts (D-121; `rounds` as
    obench.report.evidence.load_run returns them)."""
    best = {}
    for rr in rounds or []:
        for x in rr.get("sets") or []:
            t = x.get("texts") or {}
            if t.get("source") != "stored" or not (t.get("os") or t.get("ch")):
                continue
            k = (int(x.get("round") or 1), int(x.get("literal_set") or 0))
            q = x.get("qid")
            if q not in best or k < best[q][0]:
                best[q] = (k, {"round": k[0], "literal_set": k[1], "literals": dict(x.get("literals") or {}),
                               "os": t.get("os"), "ch": t.get("ch")})
    return {q: v for q, (_, v) in best.items()}


def workload_appendix(wa: dict, workload: str, sent: dict | None = None) -> dict:
    """D-363: the appendix records of a report of another workload than W1: `wa` (the W1 appendix,
    tools/workloads_appendix.py) with its queries replaced by one record per query of that workload's catalog, in the
    shape of a W1 record (title, level, facts, the catalog's templates, the texts as sent), each marked with its
    `workload`. The texts as sent are those the report's runs stored (`sent`, sent_texts); a query no run stored a text
    for keeps its templates and has no rendered texts."""
    from .. import catalog
    cat = catalog.load_for(workload)
    qs = {}
    for qid in cat.ids():
        q, m = cat.queries[qid], cat.queries[qid].meta
        facts = [["What it measures", str(m.get("intent") or q.title)],
                 ["Level", ("level %d: %s" % (q.level, cat.levels.get(q.level, ""))) if q.level else ""],
                 ["Use cases", ", ".join(cat.use_case_names.get(u, u) for u in q.use_cases)],
                 ["Source", str(m.get("source") or "")],
                 ["File", "`queries/%s/%s`; reads the %s table" % (workload, q.source_file, workload.upper())],
                 ["Window", "all (the whole data range)" if q.window == "all" else q.window],
                 ["Selectivity", str(m.get("selectivity") or "")],
                 ["Parameters", ", ".join("`%s`" % p for p in q.params)],
                 ["Answer rule", "`%s`" % json.dumps(q.equivalence, ensure_ascii=False)],
                 ["Translation", str(m.get("translation") or "")]]
        s = (sent or {}).get(qid) or {}
        lit = s.get("literals") or {}
        db = lit.get("%s_database" % workload)
        rd = {"round": s["round"], "literal_set": s["literal_set"],
              "literals": {k: v for k, v in lit.items() if k in ("t0", "t1") or k in q.params},
              "ppl": s.get("os"), "opensearch_sql": None, "clickhouse_sql": s.get("ch"), "clickhouse_database": db,
              "clickstack_sql": s.get("ch"), "clickstack_database": db} if s else {}
        qs[qid] = {"id": qid, "title": q.title, "level": q.level, "level_label": cat.levels.get(q.level, ""),
                   "use_cases": list(q.use_cases), "use_case_labels": [cat.use_case_names.get(u, u) for u in q.use_cases],
                   "data": q.data, "source": m.get("source"),
                   "file": "queries/%s/%s" % (workload, q.source_file), "facts": facts, "limits": [],
                   "report_note": m.get("report_note"), "workload": workload,
                   "template": {"ppl": q.text("os", "ppl"), "opensearch_sql": q.text("os", "sql"),
                                "clickhouse_sql": q.text("ch", "chsql"), "clickstack_sql": q.text("cs", "chsql")},
                   "rendered": rd,
                   "markdown": ("**Rendered**, round %s, literal set %s, as the report's runs stored it (TC-VAL-01, "
                                "D-121):" % (s["round"], s["literal_set"])) if s else ""}
    return dict(wa or {}, queries=qs)


# D-293, D-346: the line both report views put before the catalog's report_note of a query whose ClickHouse text a
# timed revision changed, by the forms the report's runs sent (textcheck.ch_form); Q32's earlier text also ordered by
# Timestamp DESC
_KEY_DESC = "ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp) DESC"
_EARLIER_CH = {"Q30": "lower(Body) LIKE lower('%frag%')",
               "Q32": "lower(Body) LIKE lower('%frag%') with ORDER BY Timestamp DESC",
               "Q2": "ORDER BY Timestamp DESC", "Q6": "ORDER BY Timestamp DESC", "Q27": "ORDER BY Timestamp DESC",
               "Q28": "ORDER BY Timestamp DESC", "Q4": "ORDER BY Timestamp"}
_CURRENT_CH = {"Q30": "Body ILIKE '%frag%'",
               "Q32": "Body ILIKE '%frag%' with " + _KEY_DESC,
               "Q2": _KEY_DESC, "Q6": _KEY_DESC, "Q27": _KEY_DESC, "Q28": _KEY_DESC,
               "Q4": "ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp)"}


def ch_sent(qid: str, forms: tuple) -> str | None:
    """The sentence that says which ClickHouse text of a query a timed revision changed a report's runs sent (forms:
    (<decision>,), ("current",) or both, textcheck.CH_TEXT_DECISION)."""
    from . import textcheck
    dec = textcheck.CH_TEXT_DECISION.get(qid)
    if qid not in _EARLIER_CH or not dec:
        return None
    if forms == (dec,):
        return "These runs sent the earlier ClickHouse text, %s (before %s)." % (_EARLIER_CH[qid], dec)
    if forms == ("current",):
        return "These runs sent %s (%s)." % (_CURRENT_CH[qid], dec)
    if forms == (dec, "current"):
        return ("These runs sent both ClickHouse texts (%s before %s, %s after it), so their rounds of this query are "
                "not pooled." % (_EARLIER_CH[qid], dec, _CURRENT_CH[qid]))
    return None


def as_run(wa: dict, ran: dict | None, ran_ch: dict | None = None) -> dict:
    """D-250: a query whose runs sent its distinct count as `dc(` or `distinct_count(` (runs before D-250) shows its
    PPL texts in that form, the texts it ran. D-292: a query whose runs sent the text of before a query-scoped
    revision (textcheck.REVISIONS: Q25, Q36) shows its PPL and ClickHouse texts in that form. D-293: a query whose
    runs sent the earlier ClickHouse text (`ran_ch`, ran_ch_texts; D-346 likewise) shows its ClickHouse texts in that
    form, and its report_note starts with the text the runs sent (ch_sent). Every other record is unchanged."""
    from . import textcheck
    fix, early, early_ch, sent = {}, {}, {}, {}
    for q, ts in (ran_ch or {}).items():
        if q not in (wa.get("queries") or {}):
            continue
        fs = tuple(sorted({textcheck.ch_form(q, x) for x in ts} - {None}, key=lambda f: f == "current"))
        if fs:
            sent[q] = fs
        dec = next((textcheck.earlier(q, x, "ch") for x in ts if textcheck.earlier(q, x, "ch")), None)
        if dec:
            early_ch[q] = dec
    for q, t in (ran or {}).items():
        if q not in (wa.get("queries") or {}):
            continue
        m = EARLIER.search(t or "")
        if m and not APPROX.search(t):
            fix[q] = m.group(1) + "("
        dec = textcheck.earlier(q, t, "os")
        if dec:
            early[q] = dec
    if not fix and not early and not early_ch and not sent:
        return wa
    qs = dict(wa["queries"])
    for q in set(fix) | set(early) | set(early_ch) | set(sent):
        rec = dict(qs[q])
        for part in ("template", "rendered"):
            if isinstance(rec.get(part), dict):
                d = dict(rec[part])
                for k, v in d.items():
                    if not isinstance(v, str):
                        continue
                    if k in PPL_TEXT_KEYS and q in fix:
                        v = APPROX.sub(fix[q], v)
                    if q in early and (k in PPL_TEXT_KEYS or k in CH_TEXT_KEYS):
                        v = textcheck.as_earlier(q, v, "os" if k in PPL_TEXT_KEYS else "ch", early[q])
                    if q in early_ch and k in CH_TEXT_KEYS:
                        v = textcheck.as_earlier(q, v, "ch", early_ch[q])
                    d[k] = v
                rec[part] = d
        line = ch_sent(q, sent[q]) if q in sent else None
        if line:
            rec["report_note"] = (line + " " + str(rec.get("report_note") or "")).strip()
        qs[q] = rec
    out = dict(wa, queries=qs)
    if early:
        out = _untimed_before(out, sorted(early))
    return out


# the tests that ran a query marked `unsupported` (D-47): the answer check and the capability table
KEPT_UNSUPPORTED = ("TC-VAL-01", "TC-VAL-02", "TC-CAP-01")


def _untimed_before(wa: dict, qids: list) -> dict:
    """D-292: runs that sent the earlier text of these queries did not time them (D-47 kept them out of every timed
    test, mix and alert template): their ids leave the timed tests' query lists and texts, and their records list only
    the tests that ran them."""
    rx = re.compile(r"(?<![\w-])(?:%s)(?:, |(?=\s*[|)\n]|$))" % "|".join(re.escape(q) for q in qids))

    def strip(o):
        if isinstance(o, str):
            return re.sub(r", (?=\s*\|)", " ", rx.sub("", o))
        if isinstance(o, list):
            return [strip(x) for x in o if x not in qids]
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items()}
        return o
    tests = {t: (v if t in KEPT_UNSUPPORTED else strip(v)) for t, v in (wa.get("tests") or {}).items()}
    qs = dict(wa.get("queries") or {})
    for q in qids:
        if q not in qs:
            continue
        rec = dict(qs[q])
        facts = []
        for k, v in rec.get("facts") or []:
            if k in ("T0 tests", "T1 tests"):
                v = ", ".join(x for x in str(v).split(", ") if x in KEPT_UNSUPPORTED) or "none"
            elif k in ("Mixes", "Dashboards / alerts") and v and v != "none":
                v = "%s (listed, not sent: these runs ran the text before D-292, which one engine refused)" % v
            facts.append([k, v])
        rec["facts"] = facts
        qs[q] = rec
    return dict(wa, tests=tests, queries=qs)


def as_run_ppl(text: str, ran: str | None, qid: str | None = None) -> str:
    """D-250, as as_run: one PPL text in the distinct-count form of `ran`, the text the run sent (ran_texts); with
    `qid`, also in the earlier form of a D-292 revision when `ran` used it."""
    m = EARLIER.search(ran or "")
    out = APPROX.sub(m.group(1) + "(", text) if text and m and not APPROX.search(ran) else text
    if qid and out:
        from . import textcheck
        dec = textcheck.earlier(qid, ran, "os")
        if dec:
            out = textcheck.as_earlier(qid, out, "os", dec)
    return out


def as_run_ch(text: str, ran: str | None, qid: str, ran_ch: list | None = None) -> str:
    """D-292: one ClickHouse text of `qid` in the earlier form of a revision when the run's PPL text `ran` used the
    earlier form of the same revision (the two texts of one query changed together). D-293: or when a ClickHouse text
    the run sent (`ran_ch`, ran_ch_texts) used the earlier form of a ClickHouse-only revision (D-293, D-346)."""
    from . import textcheck
    dec = textcheck.earlier(qid, ran, "os")
    if not dec:
        dec = next((textcheck.earlier(qid, x, "ch") for x in ran_ch or [] if textcheck.earlier(qid, x, "ch")), None)
    return textcheck.as_earlier(qid, text, "ch", dec) if dec and text else text


def appendix_for(wa: dict, timed, ran: dict | None = None, ran_ch: dict | None = None) -> dict:
    """D-180: the appendix records as a report shows them: an unscored catalog query that the report's runs did not
    time or validate (`timed`: query ids) is left out, its record and its id in every test's query list, so the report
    of a run from before the query was added renders as before. `ran` (ran_texts): the texts the runs sent (D-250,
    as_run); `ran_ch` (ran_ch_texts): the ClickHouse texts the timed revisions changed (D-293, D-346)."""
    from . import categories as CATS
    wa = as_run(wa, ran, ran_ch)
    drop = [q for q in (wa.get("queries") or {}) if CATS.unscored(q) and q not in set(timed or ())]
    if not drop:
        return wa
    rx = re.compile(r"(?<![\w-])(?:%s), " % "|".join(re.escape(q) for q in drop))

    def strip(o):
        if isinstance(o, str):
            return rx.sub("", o)
        if isinstance(o, list):
            return [strip(x) for x in o if x not in drop]
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items()}
        return o
    out = {k: (strip(v) if k == "tests" else v) for k, v in wa.items()}
    out["queries"] = {q: v for q, v in (wa.get("queries") or {}).items() if q not in drop}
    return out


def report_timed(doc: dict, ctx: dict | None = None) -> set:
    """The query ids a report's runs timed: the merged per-query entries, and in a round report its query panels."""
    return set(((doc or {}).get("merged") or {}).get("queries") or {}) | set((ctx or {}).get("qpanels") or ())


def _yaml(p):
    import yaml
    try:
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except OSError:
        return {}


# ---------------------------------------------------------------------------------------------- values
def fmtv(v) -> str:
    """How a JSON number is written in an explanation (the test re-formats the JSON value the same way)."""
    if isinstance(v, bool) or v is None:
        return str(v)
    if isinstance(v, int):
        return "{:,}".format(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            return "n/a"
        a = abs(v)
        if a >= 100 and v.is_integer():
            return "{:,.0f}".format(v)
        return "{:,.1f}".format(v) if a >= 100 else "%.2f" % v if a >= 1 else "%.4g" % v
    return str(v)


def fmtr(x) -> str:
    """How a ratio or factor computed from two JSON numbers is written."""
    if x is None or not math.isfinite(x):
        return "n/a"
    return "{:,.0f}".format(x) if x >= 100 else "%.2f" % x if x >= 0.01 else "%.3g" % x


def jget(doc, path):
    cur = doc
    for k in path.split(SEP):
        if isinstance(cur, list):
            cur = cur[int(k)]
        else:
            cur = cur[k]
    return cur


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and (not isinstance(v, float) or math.isfinite(v))


# a reading's unit and which direction is better, from its JSON key (first match wins)
UNITS = (
    (r"(^|_)(slo|target)|_target_|knee_p99_ms", None, None),
    (r"(^|_)ratio_vs_parquet$", "x Parquet", "low"),
    (r"rows_per_s$", "rows/s", "high"),
    (r"(_rps|^rps|max_rate_at_slo)$", "req/s", "high"),
    (r"bytes_per_row$", "B/row", "low"),
    (r"(^|_)gb$", "GB", "low"),
    (r"per_usd", "per $", "high"),
    (r"usd_per_1b_rows$", "$ per 1B rows", "low"),
    (r"usd_per_h$", "$/h", "low"),
    (r"(^|_)usd$", "$", "low"),
    (r"(_ms|^p\d\d|_p\d\d|^max|^min)$", "ms", "low"),
    (r"(^|_)(seconds|hours)$", None, "low"),
    (r"gbps$", "Gbit/s", "high"),
    (r"mib_s$", "MiB/s", "high"),
    (r"iops$", "IOPS", "high"),
)
NICE = {"rows_per_s": "ingest rate", "all_targets_rows_per_s": "ingest rate, all targets", "knee_rps": "knee",
        "max_rate_at_slo": "highest rate meeting the target", "bytes_per_row": "stored size per row",
        "ratio_vs_parquet": "size vs the Parquet files", "slo_p99_ms": "p99 target", "mix_p99_ms": "mix p99 target",
        "step_above_p99_ms": "step above the knee: p99 per sample", "step_above": "step above the knee",
        "geomean_p50": "geomean p50", "spread": "spread (largest / smallest round)", "first_saturated":
        "first saturated step", "label": "saturation verdict", "engine_label": "saturation verdict at run time",
        "engine_status": "status at run time", "stop_reason": "stopped by", "gb": "stored size", "n": "samples",
        "seconds": "seconds", "rows": "rows", "agree": "timing cross-check agrees", "tag": "re-derived by"}
WORD = {"ms": "faster", "req/s": "higher", "rows/s": "faster", "B/row": "smaller", "GB": "smaller",
        "x Parquet": "smaller", "per $": "more per $", "$ per 1B rows": "cheaper", "$/h": "cheaper", "$": "cheaper"}


def unit_of(key: str):
    k = str(key).lower()
    for rx, unit, better in UNITS:
        if re.search(rx, k):
            if unit is None and better is None and k.endswith("_ms"):
                return "ms", None
            return unit, better
    return None, None


def _natural(k):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", str(k))]


# ---------------------------------------------------------------------------------------------- groups
GROUPS = (
    ("serial", "Serial latency",
     "Each query alone, one at a time, on an otherwise idle cluster: hot latency, first-run latency, run-to-run "
     "noise, cold caches, time-range and volume scaling, and the round-trip floor under every latency.",
     ("TC-SER-01", "TC-SER-02", "TC-AA-01", "TC-SER-03", "TC-WIN-01", "TC-SCL-01", "TC-SCL-02", "TC-CAL-01",
      "TC-CAL-02")),
    ("throughput", "Throughput: sweeps, holds and peaks",
     "Open-loop rate sweeps over a query mix: the highest rate whose p99 meets the target (the knee), whether that "
     "rate holds for 20 minutes, the peak without a latency target, read capacity under ingest, and the probe that "
     "shows the load clients can drive each system to its limit.",
     ("SAT-PROBE", "TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-03S", "TC-CON-04", "TC-CON-05", "TC-HOLD-01",
      "TC-HOLD-01S", "TC-PEAK-01", "TC-PEAK-01S", "TC-SOAK-01")),
    ("workload", "Workload shapes",
     "Queries while data is written, how soon new rows are visible, dashboards that refresh many panels at once, "
     "alert rules on a schedule, and whether heavy queries slow everyone else down.",
     ("TC-MIX-01", "TC-FRS-01", "TC-DSH-01", "TC-ALR-01", "TC-ISO-01", "TC-LIM-01")),
    ("ingest", "Ingest and storage",
     "The bulk load of the round's data into both engines from the same files, its row identity check, and the "
     "stored size of the loaded data.",
     ("TC-ING-01", "TC-STO-01")),
    ("validity", "Validity and qualification",
     "What makes a number comparable: identical ClickHouse hosts and clients, pinned versions and settings, the same "
     "answer on both engines, and the forms one engine cannot express. A unit that fails a blocking gate is invalid "
     "and not scored.",
     ("COMPAT", "TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04", "TC-VAL-01", "TC-VAL-02", "TC-CAP-01")),
    ("cost", "Cost and price-performance",
     "The on-demand list price of each round (both systems and the clients) and what the measured rates cost.", ()),
    ("mixes", "Query mixes",
     "The weighted query mixes the sweeps, holds and peaks draw their requests from (queries/catalog/mixes.yaml).",
     ()),
)
# the sweeps of the headline throughput comparison, in the order the summary lists them
KNEES = ("TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-04", "TC-CON-03S")


def group_of(tid: str) -> str:
    for k, _, _, tests in GROUPS:
        if tid in tests:
            return k
    return "other"


def _t(head, rows, num=()) -> str:
    """A small table: rows of HTML cells; columns in `num` are right-aligned numbers."""
    h = "".join("<th%s>%s</th>" % (' class="n"' if i in num else "", c) for i, c in enumerate(head))
    b = "".join("<tr>%s</tr>" % "".join(
        "<td%s>%s</td>" % (' class="n"' if i in num else (' class="%s"' % c[1] if isinstance(c, tuple) else ""),
                           c[0] if isinstance(c, tuple) else c) for i, c in enumerate(r)) for r in rows)
    return "<table><tr>%s</tr>%s</table>" % (h, b)


# ---------------------------------------------------------------------------------------------- the explainer

def _scored_set(doc) -> str:
    """D-263: the query set of merged.overall (the headline's scored queries), named by its count."""
    n = ((((doc or {}).get("merged") or {}).get("overall")) or {}).get("n")
    return "the %d scored queries" % n if isinstance(n, int) else "the scored queries"

class Explainer:
    def __init__(self, root: str, doc: dict, ctx: dict | None = None, wa: dict | None = None,
                 round_report: bool = False):
        """doc: the campaign-report.json dict; ctx: {current: [unit dicts], plans: {run: plan name},
        titles: {test: title}, roles: {run: role text}, superseded: [unit dicts]}. round_report: the entries of
        a round report (texts only; the round's numbers are in that report's own tables and panels)."""
        from .. import catalog
        self.root, self.doc, self.ctx, self.round = root, doc, ctx or {}, round_report
        # D-363: a report of another workload than W1 lists that workload's queries (workload_appendix)
        wl = str(((doc or {}).get("workload") or {}).get("id") or (ctx or {}).get("workload") or "w1")
        base = wa if wa is not None else appendix_json(root)
        if wl != "w1" and not any(str((v or {}).get("workload") or "w1") == wl
                                  for v in (base.get("queries") or {}).values()):
            base = workload_appendix(base, wl, (ctx or {}).get("sent_texts"))
        self.wa = appendix_for(base, report_timed(doc, ctx),
                               (ctx or {}).get("ran_texts"), (ctx or {}).get("ran_ch_texts"))
        self.dec = decisions(root)
        self.gates = gate_rows(root)
        self.mixes = (_yaml(os.path.join(root, "queries", "catalog", "mixes.yaml")).get("mixes") or {})
        self.params = _yaml(os.path.join(root, "queries", "catalog", "params.yaml"))
        try:
            self.cat = catalog.load() if wl == "w1" else catalog.load_for(wl)
        except Exception:  # noqa: BLE001  the explanations still build without the unsupported notes
            self.cat = None
        tests = set(self.wa.get("test_purpose") or {}) | set(self.wa.get("tests") or {}) | set(
            (doc.get("tests") or {}).get("tests_ran") or [])
        self.keys = {}
        for t in tests:
            self.keys[t] = "test"
        for q in self.wa.get("queries") or {}:
            self.keys[q] = "query"
        for g in set(self.wa.get("gate_meaning") or {}) | set(self.gates):
            self.keys[g] = "gate"
        for d in self.dec:
            self.keys[d] = "decision"
        for m in self.mixes:
            self.keys[m] = "mix"
        self.keys["H-30"] = "rule"
        alt = "|".join(re.escape(k) for k in sorted(self.keys, key=lambda k: (-len(k), k)))
        self.rx = re.compile(r"(?<![\w-])(%s)(?![\w-])" % alt) if alt else None
        self.used = []            # keys whose entry the page needs, in first-use order
        self.used_set = set()
        self.homes = {}           # key -> the id of the page element "show in report" scrolls to

    # -------------------------------------------------------------------------------- triggers
    @staticmethod
    def dom(key: str) -> str:
        return "ex-" + re.sub(r"[^A-Za-z0-9_-]", "-", key)

    def use(self, key):
        if key not in self.used_set:
            self.used_set.add(key)
            self.used.append(key)

    def trig(self, key: str, label: str | None = None, escaped: bool = False, cls: str = "") -> str:
        """The one link of an id: it opens the entry in the side panel (script), or jumps to the appendix entry."""
        lab = label if escaped and label is not None else escape(label if label is not None else key)
        if self.round and key in ((self.ctx or {}).get("qpanels") or ()):     # a round report's own query panel
            return '<a class="xref%s" href="#q-%s">%s</a>' % ((" " + cls) if cls else "", escape(key), lab)
        self.use(key)
        return '<a class="xref%s" href="#%s">%s</a>' % ((" " + cls) if cls else "", self.dom(key), lab)

    def text(self, s: str) -> str:
        """Plain text with every known id turned into a link (s must already be HTML-escaped)."""
        if not self.rx or not s:
            return s
        return self.rx.sub(lambda m: self.trig(m.group(1)), s)

    def md(self, s) -> str:
        return self.linkify(_md(s))

    def v(self, path: str, key: str | None = None, unit: bool = False) -> str:
        """A number from the report JSON, tagged with its path; unit=True appends its unit (ms >= 10 s in s)."""
        try:
            val = jget(self.doc, path)
        except (KeyError, IndexError, TypeError, ValueError):
            return "-"
        if val is None:
            return "-"
        if not _isnum(val):
            return escape(str(val))
        u = unit_of(key or path.rsplit(SEP, 1)[-1])[0] if unit else None
        if u == "ms" and abs(val) >= 10000:
            return '<span data-j="%s" data-s="0.001">%s</span> s' % (escape(path), fmtv(val * 0.001))
        s = '<span data-j="%s">%s</span>' % (escape(path), fmtv(val))
        if u == "$":
            return "$" + s
        return s + (" " + escape(u) if u else "")

    def _num(self, path):
        try:
            x = jget(self.doc, path)
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        return float(x) if _isnum(x) else None

    def ratio(self, pa, pb) -> str:
        """value(pa) / value(pb), recomputable from the JSON."""
        a, b = self._num(pa), self._num(pb)
        if a is None or not b:
            return "-"
        return '<span data-a="%s" data-b="%s">%s</span>' % (escape(pa), escape(pb), fmtr(a / b))

    def better(self, pa, pb, unit_key, inv=False) -> str:
        """Which system is better and by how much: pa is OS-OPT, pb is CH (pb None: pa is already the ratio
        OS-OPT/CH). Direction from the reading's unit (lower latency, higher rate, smaller size...)."""
        unit, d = unit_of(unit_key)
        if d is None:
            return ""
        a = self._num(pa)
        b = self._num(pb) if pb else 1.0
        if a is None or not b or a <= 0:
            return ""
        r = a / b
        if abs(r - 1) < 0.005:
            return '<span class="bt b-eq">same</span>'
        os_better = (r < 1) if d == "low" else (r > 1)
        word = WORD.get(unit, "better") if unit else "better"
        if pb:
            num, den = (pa, pb) if r >= 1 else (pb, pa)
            f = '<span data-a="%s" data-b="%s">%s</span>' % (escape(num), escape(den), fmtr(max(r, 1 / r)))
        elif r >= 1:
            f = '<span data-a="%s">%s</span>' % (escape(pa), fmtr(r))
        else:
            f = '<span data-a="%s" data-inv="1">%s</span>' % (escape(pa), fmtr(1 / r))
        s = "os" if os_better else "ch"
        return '<span class="bt b-%s">%s %s&#xD7; %s</span>' % (s, NAME[s], f, escape(word))

    # -------------------------------------------------------------------------------- linkify a whole page
    SKIP = ("style", "title", "a", "button", "pre", "code", "script", "textarea", "svg")
    TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b[^>]*?(/?)>")

    def linkify(self, html: str) -> str:
        """Every known id in a text node becomes its link, outside links, buttons, code, styles and SVG; an SVG
        query label (<text class="ql">) becomes a link to its entry; a link to a test panel (#t-ID) its link
        (merged report only: a round report keeps its own panels); <!--xb:ID--> the head of a test block."""
        if not self.rx:
            return html
        html = re.sub(r"<!--xb:([^>]+?)-->", lambda m: self.block_head(m.group(1)), html)
        html = re.sub(r"<!--x:([^=>]+?)(?:=(.*?))?-->", lambda m: self.trig(m.group(1), m.group(2), escaped=True),
                      html)
        if not self.round:
            html = re.sub(r'<a href="#t-([^"]+)">([^<]+)</a>',
                          lambda m: self.trig(m.group(1)) if m.group(1) == m.group(2) and m.group(1) in self.keys
                          else m.group(0), html)
        out, depth, pos = [], {k: 0 for k in self.SKIP}, 0
        ql = None
        for m in re.finditer(r"<!--.*?-->|<[^>]+>", html, re.S):
            txt = html[pos:m.start()]
            if txt:
                if ql is not None:
                    k = txt.strip()
                    if k in self.keys and depth["a"] == 0:
                        self.use(k)
                        out.append('<a class="xs" href="#%s">%s%s' % (self.dom(k), ql, txt))
                        ql = "open"
                    else:
                        out.append(ql + txt)
                        ql = None
                elif not any(depth.values()):
                    out.append(self.text(txt))
                else:
                    out.append(txt)
            tag = m.group(0)
            pos = m.end()
            t = self.TAG.match(tag)
            if ql is not None and ql != "open":      # a <text class="ql"> with no text after it
                out.append(ql)
                ql = None
            if t:
                name = t.group(2).lower()
                if name == "text" and not t.group(1) and 'class="ql"' in tag and depth["a"] == 0:
                    ql = tag
                    continue
                if name == "text" and t.group(1) and ql == "open":
                    out.append(tag + "</a>")
                    ql = None
                    continue
                if name in depth and not t.group(3):
                    depth[name] += -1 if t.group(1) else 1
                    depth[name] = max(depth[name], 0)
            out.append(tag)
        rest = html[pos:]
        out.append(self.text(rest) if rest and not any(depth.values()) else rest)
        return "".join(out)

    # -------------------------------------------------------------------------------- entries
    def appendix(self) -> str:
        """Every entry the page used, and every entry those use (to closure), in kind and id order."""
        done, html = set(), {}
        while True:
            todo = [k for k in self.used if k not in done]
            if not todo:
                break
            for k in todo:
                done.add(k)
                html[k] = self.entry(k)
        order = {"group": 0, "cat": 1, "layout": 1, "test": 2, "query": 3, "mix": 4, "gate": 5, "decision": 6,
                 "rule": 7, "rotation": 8, "unit": 9}
        gi = {"grp:" + g[0]: i for i, g in enumerate(GROUPS)}
        from . import categories as CATS
        si = {"cat:" + s: i for i, s in enumerate(CATS.keys())}
        keys = sorted(html, key=lambda k: (order.get(self.kind(k), 10), gi.get(k, si.get(k, 0)), _natural(k)))
        return ('<p class="note">One entry per id used on this page: test groups, query categories, tests, queries, mixes, '
                'gates, decisions, rules and units. Every id on the page opens its entry beside the page; in print '
                'and without script the id links here. Texts come from the repository at build time; numbers from '
                'this report\'s %s.</p>' % ("own tables" if self.round else "campaign-report.json")
                + "".join(html[k] for k in keys))

    def kind(self, key):
        for p in ("group", "cat", "unit"):
            if key.startswith({"group": "grp"}.get(p, p) + ":"):
                return p
        if key.startswith("layout:"):
            return "layout"
        if key == "rotation":
            return "rotation"
        return self.keys.get(key, "other")

    def home(self, key):
        if key in self.homes:
            return self.homes[key]
        k = self.kind(key)
        return {"test": "test-" + key, "query": "qrow-" + key, "group": "grp-" + key.split(":", 1)[-1],
                "cat": "across", "gate": "gates", "decision": "note-" + key, "unit": "validity-matrix",
                "layout": "across",
                "mix": "mmix" if key == "M-MIX" else "grp-throughput"}.get(k)

    def _wrap(self, key, title, kind_line, parts):
        """parts: HTML, or [(tab name, HTML)] for an entry the panel shows behind tabs."""
        if isinstance(parts, str):
            body = self.linkify(parts)
        else:
            parts = [(n, h) for n, h in parts if h]
            body = "".join('<div class="xt" data-tab="%s"><h4 class="xth">%s</h4>%s</div>' % (
                escape(n), escape(n), self.linkify(h)) for n, h in parts) if len(parts) > 1 else \
                (self.linkify(parts[0][1]) if parts else "")
        hm = self.home(key)
        return ('<section class="xe" id="%s" data-kind="%s" data-key="%s"%s><h3>%s</h3><p class="xk">%s</p>%s'
                '</section>' % (self.dom(key), KIND.get(self.kind(key), "Entry"), escape(key.split(":")[-1]
                                                                                       if self.kind(key) != "unit"
                                                                                       else key[5:]),
                                (' data-home="%s"' % escape(hm)) if hm else "", title, self.linkify(kind_line), body))

    def entry(self, key) -> str:
        k = self.kind(key)
        fn = {"group": self.e_group, "cat": self.e_cat, "test": self.e_test, "query": self.e_query,
              "mix": self.e_mix, "gate": self.e_gate, "decision": self.e_decision, "rule": self.e_rule,
              "rotation": self.e_rotation, "unit": self.e_unit, "layout": self.e_layout}.get(k)
        return fn(key) if fn else self._wrap(key, escape(key), "unknown id", "")

    # ---- units of the report
    def _units(self, tid=None):
        return [u for u in ((self.doc.get("tests") or {}).get("gates") or {}).get("units") or []
                if tid is None or u.get("test") == tid]

    def _unit_index(self):
        return {(u["round"], u["test"], u["system"]): i for i, u in enumerate(self._units())}

    def unit_key(self, u) -> str:
        return "unit:%s:%s:%s" % (u["round"], u["test"], u["system"])

    def chips(self, units, link=True) -> str:
        """One chip per unit: round, system, verdict (a re-derived verdict dashed, with its rule)."""
        from .charts import status_class
        out = []
        for u in sorted(units, key=lambda x: (x["round"], {"os": 0, "ch": 1}.get(x["system"], 2))):
            rd = u.get("engine_status") is not None
            lab = "r%s %s %s" % (u["round"], NAME.get(u["system"], u["system"]), u["status"])
            tip = ("re-derived (%s); run time: %s" % (u.get("rederived"), u["engine_status"])) if rd else ""
            c = '<span class="vc %s%s"%s>%s</span>' % (status_class(u["status"]), " rd" if rd else "",
                                                      (' title="%s"' % escape(tip)) if tip else "", escape(lab))
            out.append(self.trig(self.unit_key(u), c, escaped=True) if link else c)
        return "".join(out)

    def _status_table(self, tests):
        per = {}
        for u in self._units():
            if u.get("test") in tests:
                per.setdefault(u["system"], {}).setdefault(u["status"], 0)
                per[u["system"]][u["status"]] += 1
        if not per:
            return '<p class="note">No unit of these tests ran in this campaign.</p>'
        sts = sorted({s for c in per.values() for s in c})
        return "<h4>Unit verdicts</h4>" + _t(["system"] + [escape(s) for s in sts], [
            [NAME.get(s, s)] + [str(c.get(x, 0)) for x in sts]
            for s, c in sorted(per.items(), key=lambda kv: {"os": 0, "ch": 1}.get(kv[0], 2))],
            num=range(1, len(sts) + 1))

    # ---- group
    def e_group(self, key):
        g = key.split(":", 1)[1]
        spec = next((x for x in GROUPS if x[0] == g), None)
        if spec is None:
            return self._wrap(key, escape(g), "test group", "")
        _, title, desc, tests = spec
        ran = (self.doc.get("tests") or {}).get("tests_ran") or []
        mine = [t for t in ran if t in tests] if not self.round else [t for t in tests if t in self.used_set]
        ov = ["<p>%s</p>" % self.text(escape(desc))]
        if mine:
            ov.append("<h4>Tests in this group%s</h4>" % ("" if self.round else " that ran") + _t(
                ["test", "title"], [[self.trig(t), escape(self._title(t))] for t in mine]))
            nr = [x["test"] for x in (self.doc.get("tests") or {}).get("not_run") or [] if x.get("test") in tests]
            if nr:
                ov.append('<p class="note">Defined but not run at this tier: %s.</p>' % ", ".join(
                    self.trig(t) for t in nr))
        if g == "mixes":
            ov.append("<p>%s</p>" % ", ".join(self.trig(m) for m in self.mixes))
        res = "" if self.round else self._group_summary(g, mine)
        return self._wrap(key, escape(title), "test group", [("Overview", "".join(ov)), ("Results", res)])

    def _title(self, tid):
        wa_t = (self.wa.get("tests") or {}).get(tid) or {}
        tp = (self.wa.get("test_plan") or {}).get(tid) or {}
        return (self.ctx.get("titles") or {}).get(tid) or wa_t.get("title") or tp.get("test") or ""

    def _retries_note(self) -> str:
        """D-176: " [with retries: OS-OPT round 2]" when a round's load re-sent anything, else nothing."""
        pt = ((self.doc.get("tests") or {}).get("per_test") or {}).get("TC-ING-01") or {}
        fl = ["%s round %s" % ({"os": "OS-OPT", "ch": "CH"}.get(s, s), r) for s in ("os", "ch")
              for r, v in sorted(((pt.get(s) or {}).get("load_errors") or {}).items()) if v.get("with_retries")]
        return " [with retries: %s]" % ", ".join(fl) if fl else ""

    def _merges_note(self) -> str:
        """D-179: the "[merges failed: OS-OPT round 1]" marker of an OS-OPT figure merged over rounds whose indexes had
        failed segment merges, linking to their explanation; else nothing."""
        from .. import mergefail
        return mergefail.mark_html(mergefail.marked_rounds((self.doc.get("tests") or {}).get("merge_failures")))

    def _merges_caveat(self) -> str:
        """D-179: the caveat of the rounds with failed segment merges, in plain words; else nothing."""
        from .. import mergefail
        mf = (self.doc.get("tests") or {}).get("merge_failures") or {}
        if not mf:
            return ""
        return '<p><b>%s.</b> %s <a href="#%s">Per index</a>.</p>' % (
            escape(mergefail.TITLE), " ".join(escape(mergefail.explanation(r, mf[r]))
                                             for r in sorted(mf, key=int)), mergefail.ANCHOR)

    def _cmp_row(self, label, pa, pb, key):
        return [label, self.v(pa, key, unit=True), self.v(pb, key, unit=True), self.better(pa, pb, key)]

    def _group_summary(self, g, tests):
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        out = []
        if g == "serial":
            from . import categories as CATS
            out.append("<h4>OS-OPT/CH hot latency ratio (TC-SER-01 medians)</h4>" + _t(
                ["category", "geomean", "between-round spread", "per round", ""],
                [[self.trig("cat:" + su, CATS.label(su)) if su != "all" else "all", self.v(p + "|geomean"),
                  self.v(p + "|spread"), ", ".join(self.v(p + "|per_stack|%d" % i) for i in range(len(
                      self._list(p + "|per_stack")))), self.better(p + "|geomean", None, "p50_ms")]
                 for su, p in [(su, "merged|categories|" + su) for su in CATS.ordered((self.doc.get("merged") or {}).get(
                     "categories") or {})] + [("all", "merged|overall")]], num=(1, 2)))
            if pt.get("TC-CAL-01"):
                b = "tests|per_test|TC-CAL-01|%s|geomean_p50"
                out.append("<h4>Round-trip floor (TC-CAL-01)</h4>" + _t(
                    ["", "OS-OPT", "CH", "comparison"], [self._cmp_row("no-op p50, geomean", b % "os", b % "ch",
                                                                       "p50_ms")], num=(1, 2)))
            if pt.get("TC-CAL-02"):
                from .floor import DIFFS, KINDS
                b = "tests|per_test|TC-CAL-02|%s|"
                out.append("<h4>Query-path floor (TC-CAL-02, unscored; median over rounds)</h4>" + _t(
                    ["", "OS-OPT", "CH", ""],
                    [[escape(lab) + ", p50", self.v(b % "os" + "p50|" + k, "p50_ms", unit=True),
                      self.v(b % "ch" + "p50|" + k, "p50_ms", unit=True), ""] for k, lab in KINDS]
                    + [[escape(lab) + ", p50", self.v(b % "os" + "differences|" + k, "p50_ms", unit=True),
                        self.v(b % "ch" + "differences|" + k, "p50_ms", unit=True), ""] for k, lab in DIFFS],
                    num=(1, 2)))
        elif g == "throughput":
            out.append("<h4>Knee per sweep (geomean over rounds)</h4>" + self._knee_table(tests))
            if "SAT-PROBE" in pt:
                b = "tests|per_test|SAT-PROBE|%s|geomean"
                out.append(_t(["", "OS-OPT", "CH", "comparison"], [self._cmp_row(
                    "SAT-PROBE highest rate meeting the probe target", b % "os", b % "ch", "knee_rps")], num=(1, 2)))
        elif g == "ingest":
            out.append(self._ingest_table())
        elif g == "cost":
            out.append(self._cost_table())
        return "".join(out) + (self._status_table(tests) if tests else "")

    def _list(self, path):
        try:
            x = jget(self.doc, path)
        except (KeyError, IndexError, TypeError, ValueError):
            return []
        return x if isinstance(x, list) else []

    def _mix_of(self, tid):
        for c in ((self.wa.get("tests") or {}).get(tid) or {}).get("conditions") or []:
            m = (c.get("params") or {}).get("mix")
            if m:
                return m
        return {"TC-CON-03S": "M-MIX"}.get(tid)

    def _knee_table(self, tests=None, why_link=True):
        sw = ((self.doc.get("tests") or {}).get("per_test") or {}).get("sweeps") or {}
        rows = []
        for t in [x for x in KNEES if x in sw] + sorted(x for x in sw if x not in KNEES):
            if tests is not None and t not in tests:
                continue
            b = "tests|per_test|sweeps|%s|%%s|merged|geomean_knee_rps" % t
            r1 = next((r for r in sorted((sw[t].get("os") or sw[t].get("ch") or {})) if r != "merged"), None)
            tgt = self.v("tests|per_test|sweeps|%s|%s|%s|slo_p99_ms" % (t, "os" if "os" in sw[t] else "ch", r1),
                         "p99_ms", unit=True) if r1 else "-"
            cells = []
            for s in ("os", "ch"):
                rounds = [v for k, v in (sw[t].get(s) or {}).items() if k != "merged"]
                if "merged" in (sw[t].get(s) or {}):
                    cells.append(self.v(b % s, "knee_rps", unit=True))
                elif rounds and not any(v.get("status") == "done" for v in rounds):
                    cells.append("not scored: no round ended as done")
                elif s in sw[t]:
                    cells.append('no knee: no rate met the target%s' % (
                        ' (<a href="#mmix">why</a>)' if why_link and t == "TC-CON-03" else ""))
                else:
                    cells.append("-")
            cmp_ = self.better(b % "os", b % "ch", "knee_rps") if all(
                "merged" in (sw[t].get(s) or {}) for s in ("os", "ch")) else ""
            m = self._mix_of(t)
            rows.append([self.trig(t), self.trig(m) if m in self.keys else escape(str(m or "-")), tgt] + cells
                        + [cmp_ + (' <span class="note">secondary, not scored</span>' if t.endswith("S") else "")])
        return _t(["sweep", "mix", "p99 target", "OS-OPT knee", "CH knee", "comparison"], rows, num=(2,))

    def _ingest_table(self):
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        rows = []
        if pt.get("TC-ING-01"):
            b = "tests|per_test|TC-ING-01|%s|mean_rows_per_s"
            rows.append(self._cmp_row("ingest rate, mean over rounds (TC-ING-01)%s" % self._retries_note(),
                                      b % "os", b % "ch", "rows_per_s"))
        sto = pt.get("TC-STO-01") or {}
        for tgt in sorted({k.split("/", 1)[1] for k in sto if "/" in k}):   # "summary": report.storage
            pa, pb = "os/" + tgt, "ch/" + tgt
            b = "tests|per_test|TC-STO-01|%s|mean_bytes_per_row"
            rows.append(["stored size per row, %s (TC-STO-01)%s" % (escape(tgt), self._merges_note()),
                         self.v(b % pa, "bytes_per_row", unit=True) if pa in sto else "-",
                         self.v(b % pb, "bytes_per_row", unit=True) if pb in sto else "-",
                         self.better(b % pa, b % pb, "bytes_per_row") if pa in sto and pb in sto else ""])
        return _t(["", "OS-OPT", "CH", "comparison"], rows, num=(1, 2)) if rows else ""

    def _cost_table(self):
        cost = (self.doc.get("tests") or {}).get("cost") or {}
        rows = []
        ext = any((c or {}).get("os_external") for c in cost.values())
        for r in sorted(cost, key=_natural):
            b = "tests|cost|%s|" % r
            if (cost[r] or {}).get("os_external"):
                # D-257: with an external OpenSearch domain the round's own hosts and the domain at list price apart,
                # as the cost table of the Cost group and the comparison show them (D-200)
                usd = "%s ours (+ external OpenSearch %s at list price, not ours)" % (
                    self.v(b + "own_usd", "usd", unit=True), self.v(b + "external_os_usd", "usd", unit=True))
                rate = "%s ours (+ %s external OpenSearch)" % (
                    self.v(b + "own_usd_per_h", "usd_per_h", unit=True),
                    self.v(b + "external_os_usd_per_h", "usd_per_h", unit=True))
            else:
                usd, rate = self.v(b + "usd", "usd", unit=True), self.v(b + "usd_per_h", "usd_per_h", unit=True)
            rows.append(["round %s" % escape(r), usd, self.v(b + "hours"), rate,
                         self.v(b + "queries_per_usd_at_knee|os"), self.v(b + "queries_per_usd_at_knee|ch"),
                         self.better(b + "queries_per_usd_at_knee|os", b + "queries_per_usd_at_knee|ch",
                                     "queries_per_usd")])
        return _t(["round", "cost", "hours", "our hosts (+ an external domain)" if ext else "all hosts",
                   "OS-OPT queries per $", "CH queries per $", "price-performance"], rows, num=(1, 2, 3, 4, 5)) + (
            '<p class="note">Queries per $ = the %s knee (M-Q mix, req/s) x 3,600 / the system\'s $/h.</p>'
            % self.trig("TC-CON-04")) if rows else ""

    # ---- category (D-104)
    def e_cat(self, key):
        from . import categories as CATS
        su = key.split(":", 1)[1]
        qs = sorted((q for q in (self.wa.get("queries") or {}) if su in CATS.of(q)), key=_natural)
        body = "<p>%s %d queries. %s</p>" % (
            "Complexity level of the unified query set: each query has exactly one." if su.startswith("lvl") else
            "Use case of the unified query set: a query can serve several.", len(qs), CATS.NOTE)
        body += _t(["query", "title"], [[self.trig(q), escape(self.wa["queries"][q].get("title") or "")] for q in qs])
        if su in ((self.doc.get("merged") or {}).get("categories") or {}):
            p = "merged|categories|%s" % su
            body = ("<h4>Result</h4><dl><dt>OS-OPT/CH hot latency ratio</dt><dd>%s (between-round spread %s; per "
                    "round %s) %s</dd></dl><p class=\"note\">Geomean of the per-query ratios of the TC-SER-01 hot "
                    "medians; above 1: CH lower latency.</p>" % (
                        self.v(p + "|geomean"), self.v(p + "|spread"), ", ".join(
                            self.v(p + "|per_stack|%d" % i) for i in range(len(self._list(p + "|per_stack")))),
                        self.better(p + "|geomean", None, "p50_ms"))) + body
        return self._wrap(key, escape(CATS.label(su)), "query category (%s)" % (
            "level" if su.startswith("lvl") else "use case"), body)

    # ---- test
    def e_test(self, tid):
        wa_t = (self.wa.get("tests") or {}).get(tid) or {}
        pur = (self.wa.get("test_purpose") or {}).get(tid) or {}
        tp = (self.wa.get("test_plan") or {}).get(tid) or {}
        title = self._title(tid)
        g = group_of(tid)
        gl = next((x[1] for x in GROUPS if x[0] == g), None)
        units = self._units(tid)
        cur = [u for u in self.ctx.get("current") or [] if u.get("test") == tid]
        ov = ["<dl>"]
        for lab, val in (("What it does", pur.get("what")), ("Why it is needed", pur.get("why")),
                         ("Pass", pur.get("pass"))):
            if val:
                ov.append("<dt>%s</dt><dd>%s</dd>" % (lab, self.md(val)))
        if units:
            sec = any("not scored" in str((self.ctx.get("roles") or {}).get(u.get("run")) or "") for u in units)
            ov.append("<dt>Scored</dt><dd>%s</dd>" % (
                "no: a secondary reading, not scored" if sec else
                "units with status done count; a unit that failed a blocking gate is invalid and not scored"))
        named = sorted(set(re.findall(r"\bD-\d{2}\b", " ".join(str(x) for x in (
            pur.get("pass"), pur.get("why"), pur.get("what"), tp.get("procedure"), tp.get("metrics"))))) & set(self.dec),
            key=_natural)
        if named:
            ov.append("<dt>Decisions it names</dt><dd>%s</dd>" % ", ".join(self.trig(d) for d in named))
        ov.append("</dl>")
        if units:
            ov.append("<h4>Verdict per round and system</h4><p>%s</p>" % self.chips(units))
        # results
        res = []
        if units:
            res.append(self._no_knee(tid))
            res.append(self._test_results(tid, units))
            res.append(self.readings_table(tid, units))
            res.append(self.merged_readings(tid))
            if tid == "TC-SER-01":
                from . import readings_html as RH
                res.append(RH.headline_explain(self))
        elif not self.round:
            nr = next((x for x in (self.doc.get("tests") or {}).get("not_run") or [] if x.get("test") == tid), None)
            res.append("<p>Not run in this campaign%s.</p>" % (self.text(escape(": " + nr["reason"])) if nr else ""))
        else:
            res.append('<p class="note">This run\'s results of the test are in this report\'s sections%s.</p>' % (
                ' and its <a href="#t-%s">unit panel</a>' % escape(tid) if self.ctx.get("panels") and
                tid in self.ctx["panels"] else ""))
        # method
        me = ["<dl>"]
        for lab, val in (("Procedure", tp.get("procedure")), ("Primary metrics", tp.get("metrics")),
                         ("Tier", tp.get("tier")), ("Method (harness)", (self.ctx.get("methods") or {}).get(tid))):
            if val:
                me.append("<dt>%s</dt><dd>%s</dd>" % (lab, self.md(val)))
        if units:
            plans = sorted({(self.ctx.get("plans") or {}).get(u.get("run")) or "?" for u in units})
            roles = sorted({(self.ctx.get("roles") or {}).get(u.get("run")) or "" for u in units} - {""})
            me.append("<dt>Plans</dt><dd>%s</dd>" % escape(", ".join(plans)))
            if roles:
                me.append("<dt>Runs</dt><dd>%s</dd>" % self.text(escape("; ".join(roles))))
        me.append("</dl>")
        params = next((u.get("params") for u in cur if u.get("params")), None)
        if params:
            me.append("<h4>Parameters as run</h4>" + params_table(params))
        gates = sorted(set(re.findall(r"\bG-\d{2}\b", " ".join([str(pur.get("pass") or ""), str(
            wa_t.get("markdown") or "")]))) | {x for u in units for x in u.get("gates_failed") or []}, key=_natural)
        if gates:
            me.append("<h4>Gates applied</h4><p>%s</p>" % ", ".join(self.trig(x) for x in gates if x in self.keys))
        qs = [q for q in wa_t.get("queries") or [] if q in self.keys]
        qt = (_t(["query", "title"], [[self.trig(q), escape(((self.wa.get("queries") or {}).get(q) or {}).get(
            "title") or "")] for q in qs]) if len(qs) <= 12 else "<p>%d queries: %s.</p>" % (
            len(qs), ", ".join(self.trig(q) for q in qs))) if qs else ""
        return self._wrap(tid, "%s: %s" % (escape(tid), escape(title)), "test%s" % (
            " in group " + self.trig("grp:" + g, gl) if gl else ""),
            [("Overview", "".join(ov)), ("Results", "".join(res)), ("Method", "".join(me)), ("Queries", qt)])

    def _test_results(self, tid, units):
        rd = {(x.get("unit")): x for x in (self.doc.get("tests") or {}).get("rederived_h30") or []}
        rows = []
        for u in sorted(units, key=lambda x: (x["round"], x["system"] != "os")):
            st = escape(str(u["status"]))
            if u.get("engine_status"):
                unit = "r%s-%s-%s" % (u["round"], tid, u["system"])
                x = rd.get(unit) or {}
                st += ' <span class="note">re-derived (%s); run time: %s%s</span>' % (
                    self.text(escape(str(u.get("rederived")))), escape(str(u["engine_status"])),
                    ("; label %s, run time %s" % (escape(str(x.get("label"))), escape(str(x.get("engine_label")))))
                    if x.get("label") else "")
            role = (self.ctx.get("roles") or {}).get(u["run"]) or ""
            rows.append([self.trig(self.unit_key(u), "r%s %s" % (u["round"], escape(NAME.get(u["system"],
                                                                                             u["system"]))),
                                   escaped=True),
                         escape(u["run"]) + ((' <span class="note">%s</span>' % self.text(escape(role))) if role
                                             else ""), st,
                         self.text(escape(", ".join(u.get("gates_failed") or []))) or "-"])
        return "<h4>Units</h4>" + _t(["unit", "run", "verdict", "gates failed"], rows)

    def _no_knee(self, tid):
        """A sweep in which no rate met the target on a system: say so, and where the reason is shown."""
        sw = (((self.doc.get("tests") or {}).get("per_test") or {}).get("sweeps") or {}).get(tid) or {}
        no = [s for s in ("os", "ch") if sw.get(s) and "merged" not in sw[s]]
        if not no:
            return ""
        return ('<p class="callout">%s: no knee: no rate met the p99 target in any round, so the unit is not scored.%s'
                '</p>' % (" and ".join(NAME[s] for s in no), (
                    ' When one query of the mix takes longer than the target on its own, no rate can meet it; the '
                    'query that sets that floor and its single-query time are shown in <a href="#mmix">the M-MIX '
                    'section</a> (%s).' % self.trig("D-84")) if tid == "TC-CON-03" else ""))

    def _paths(self, tid, s, r):
        """The JSON path of a (test, system, round) in tests.per_test, in the layout that test's table uses."""
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        base = "tests|per_test"
        t = pt.get(tid)
        sw = (pt.get("sweeps") or {}).get(tid)
        r = str(r)
        if sw and r in (sw.get(s) or {}):
            return "%s|sweeps|%s|%s|%s" % (base, tid, s, r)
        if isinstance(t, dict):
            if r in ((t.get(s) or {}).get("rounds") or {}):
                return "%s|%s|%s|rounds|%s" % (base, tid, s, r)
            if isinstance(t.get(s), dict) and r in t[s]:
                return "%s|%s|%s|%s" % (base, tid, s, r)
            if r in ((t.get("points") or {}).get(s) or {}):
                return "%s|%s|points|%s|%s" % (base, tid, s, r)
            if r in (t.get("rounds") or {}) and s in ("ch", "both"):
                return "%s|%s|rounds|%s" % (base, tid, r)
            if r in t and s == "both":
                return "%s|%s|%s" % (base, tid, r)
        return None

    def _readings(self, tid, s, r):
        """[(label, path, value, key)] of one (test, system, round)."""
        p = self._paths(tid, s, r)
        out = []
        if p:
            out += self._flat(p, jget(self.doc, p))
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        if tid == "TC-STO-01":
            for t in sorted(pt.get(tid) or {}):
                if t.startswith(s + "/") and str(r) in (pt[tid][t].get("rounds") or {}):
                    out += self._flat("tests|per_test|%s|%s|rounds|%s" % (tid, t, r), pt[tid][t]["rounds"][str(r)],
                                      prefix=t.split("/", 1)[1] + ": ")
        return out

    def _flat(self, path, val, prefix="", depth=0, key=None):
        key = key or path.rsplit(SEP, 1)[-1]
        if val is None:
            return []
        if _isnum(val) or isinstance(val, (str, bool)):
            return [((prefix + NICE.get(key, key.replace("_", " "))).strip(": "), path, val, key)]
        out = []
        if isinstance(val, dict):
            for k2 in val:
                if k2 in ("steps",) or depth > 2:
                    continue
                if k2.startswith("engine_") and val.get(k2[7:]) == val[k2]:     # the run-time value, unchanged
                    continue
                out += self._flat(path + SEP + k2, val[k2], (prefix + k2.replace("_", " ") + " ") if isinstance(
                    val[k2], dict) else prefix, depth + 1, k2)
        elif isinstance(val, list):
            out.append(((prefix + NICE.get(key, key.replace("_", " "))).strip(": "), path, val, key))
        return out

    def _cell(self, path, val, key):
        if key in ("knee_rps", "max_rate_at_slo") and _isnum(val) and val <= 0:
            return "no knee (no rate met the target)"
        if _isnum(val):
            return self.v(path, key, unit=True)
        if isinstance(val, list):
            if len(val) <= 12 and all(_isnum(x) for x in val):
                return ", ".join(self.v(path + SEP + str(i), key, unit=True) for i in range(len(val)))
            if len(val) <= 8 and all(isinstance(x, list) and len(x) == 2 and all(_isnum(y) for y in x) for x in val):
                return ", ".join("%s: %s" % (self.v(path + SEP + "%d|0" % i), self.v(path + SEP + "%d|1" % i))
                                 for i in range(len(val)))
            return '%d points (in the chart\'s plotted values)' % len(val)
        return self.text(escape(str(val)))

    def readings_table(self, tid, units) -> str:
        """Readings per round: OS-OPT and CH side by side with the comparison (a reading without a system pair is
        shown in its system's column)."""
        rounds = sorted({u["round"] for u in units})
        syss = [s for s in ("os", "ch", "both") if any(u["system"] == s for u in units)]
        data, order = {}, []
        for r in rounds:
            for s in syss:
                for lab, path, val, key in self._readings(tid, s, r):
                    if lab not in data:
                        data[lab] = {}
                        order.append(lab)
                    data[lab][(r, s)] = (path, val, key)
        if not order:
            return ""
        cols = [s for s in syss]
        pair = "os" in cols and "ch" in cols
        rows = []
        for lab in order:
            for r in rounds:
                cell = {s: data[lab].get((r, s)) for s in cols}
                if not any(cell.values()):
                    continue
                row = [escape(lab), str(r)] + [(self._cell(*cell[s]), "n") if cell[s] and _isnum(cell[s][1]) else
                                                self._cell(*cell[s]) if cell[s] else "-" for s in cols]
                if pair:
                    a, b = cell.get("os"), cell.get("ch")
                    row.append(self.better(a[0], b[0], a[2]) if a and b and _isnum(a[1]) and _isnum(b[1]) else "")
                rows.append(row)
        more = ""
        if len(rows) > 80:
            more = '<p class="note">%d more rows in the report\'s tables.</p>' % (len(rows) - 80)
            rows = rows[:80]
        return "<h4>Readings</h4>" + _t(["reading", "round"] + [NAME.get(s, s) for s in cols] + (
            ["comparison"] if pair else []), rows, num=(1,)) + more

    def merged_readings(self, tid) -> str:
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        rows = []
        sw = (pt.get("sweeps") or {}).get(tid) or {}
        if any("merged" in (sw.get(s) or {}) for s in ("os", "ch")):
            b = "tests|per_test|sweeps|%s|%%s|merged|" % tid
            for k in ("geomean_knee_rps", "spread"):
                rows.append([NICE.get(k, k.replace("_", " ")) if k != "geomean_knee_rps" else "knee, geomean",
                             self.v(b % "os" + k, "knee_rps" if k != "spread" else k, unit=True)
                             if "merged" in (sw.get("os") or {}) else "-",
                             self.v(b % "ch" + k, "knee_rps" if k != "spread" else k, unit=True)
                             if "merged" in (sw.get("ch") or {}) else "-",
                             self.better(b % "os" + k, b % "ch" + k, "knee_rps") if k != "spread" and all(
                                 "merged" in (sw.get(s) or {}) for s in ("os", "ch")) else ""])
        t = pt.get(tid) if isinstance(pt.get(tid), dict) else {}
        for k in ("geomean", "geomean_p50", "mean_rows_per_s", "spread"):
            if any(_isnum((t.get(s) or {}).get(k)) for s in ("os", "ch") if isinstance(t.get(s), dict)):
                uk = {"geomean": "knee_rps" if tid == "SAT-PROBE" else "x", "geomean_p50": "p50_ms",
                      "mean_rows_per_s": "rows_per_s"}.get(k, k)
                b = "tests|per_test|%s|%%s|%s" % (tid, k)
                has = {s: isinstance(t.get(s), dict) and _isnum(t[s].get(k)) for s in ("os", "ch")}
                rows.append([NICE.get(k, k.replace("_", " ")), self.v(b % "os", uk, unit=True) if has["os"] else "-",
                             self.v(b % "ch", uk, unit=True) if has["ch"] else "-",
                             self.better(b % "os", b % "ch", uk) if all(has.values()) and k != "spread" else ""])
        if tid == "TC-SER-01" and (self.doc.get("merged") or {}).get("overall"):
            rows.append(["OS-OPT/CH hot latency ratio, %s%s" % (_scored_set(self.doc), self._merges_note()),
                         self.v("merged|overall|geomean"), "", self.better("merged|overall|geomean", None, "p50_ms")])
        if not rows:
            return ""
        return "<h4>Merged over rounds</h4>" + _t(["", "OS-OPT", "CH", "comparison"], rows, num=(1, 2))

    # ---- the head of a test block on the page
    def block_head(self, tid) -> str:
        if self.round:
            return ""
        pur = (self.wa.get("test_purpose") or {}).get(tid) or {}
        units = self._units(tid)
        out = ['<div class="tblk">']
        if pur.get("what"):
            out.append('<p class="pur">%s</p>' % self.md(pur["what"]))
        if units:
            out.append("<div>%s</div>" % self.chips(units))
        kn = self.key_numbers(tid)
        if kn:
            out.append(kn)
        out.append('<p class="det">%s</p></div>' % self.trig(
            tid, "Details: why, pass rule, method, readings and queries of %s" % escape(tid), escaped=True,
            cls="det"))
        return "".join(out)

    def key_numbers(self, tid) -> str:
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        rows = []
        sw = (pt.get("sweeps") or {}).get(tid) or {}
        if all("merged" in (sw.get(s) or {}) for s in ("os", "ch")):
            b = "tests|per_test|sweeps|%s|%%s|merged|geomean_knee_rps" % tid
            rows.append(self._cmp_row("knee, geomean over rounds%s" % self._merges_note(), b % "os", b % "ch",
                                      "knee_rps"))
        elif sw:
            return ""
        b = None
        if tid == "TC-SER-01" and (self.doc.get("merged") or {}).get("overall"):
            rows.append(["OS-OPT/CH hot latency ratio, %s%s" % (_scored_set(self.doc), self._merges_note()),
                         self.v("merged|overall|geomean"), "", self.better("merged|overall|geomean", None, "p50_ms")])
        elif tid == "TC-ING-01" and pt.get(tid):
            b = "tests|per_test|TC-ING-01|%s|mean_rows_per_s"
            rows.append(self._cmp_row("ingest rate, mean over rounds%s" % self._retries_note(), b % "os", b % "ch",
                                      "rows_per_s"))
        elif tid == "TC-STO-01" and pt.get(tid):
            rows = self._sto_rows()
        elif tid == "TC-CAL-01" and pt.get(tid):
            b = "tests|per_test|TC-CAL-01|%s|geomean_p50"
            rows.append(self._cmp_row("no-op round trip p50, geomean", b % "os", b % "ch", "p50_ms"))
        elif tid == "SAT-PROBE" and pt.get(tid):
            b = "tests|per_test|SAT-PROBE|%s|geomean"
            rows.append(self._cmp_row("highest rate meeting the probe target, geomean%s" % self._merges_note(),
                                      b % "os", b % "ch", "knee_rps"))
        if not rows:
            return ""
        return _t(["", "OS-OPT", "CH", "comparison"], rows, num=(1, 2)).replace("<table>", '<table class="kn">', 1)

    def _sto_rows(self):
        sto = ((self.doc.get("tests") or {}).get("per_test") or {}).get("TC-STO-01") or {}
        b = "tests|per_test|TC-STO-01|%s|mean_bytes_per_row"
        rows = []
        for tgt in sorted({k.split("/", 1)[1] for k in sto if "/" in k}):   # "summary": report.storage
            pa, pb = "os/" + tgt, "ch/" + tgt
            rows.append(["stored size per row, %s%s" % (escape(tgt), self._merges_note()),
                         self.v(b % pa, "bytes_per_row", unit=True) if pa in sto else "-",
                         self.v(b % pb, "bytes_per_row", unit=True) if pb in sto else "-",
                         self.better(b % pa, b % pb, "bytes_per_row") if pa in sto and pb in sto else ""])
        return rows

    # ---- unit
    def e_unit(self, key):
        _, r, tid, s = key.split(":", 3)
        u = next((x for x in self.ctx.get("current") or [] if str(x.get("round")) == r and x.get("test") == tid and
                  x.get("system") == s), None)
        j = next((x for x in self._units(tid) if str(x["round"]) == r and x["system"] == s), None)
        title = "round %s, %s, %s" % (escape(r), escape(tid), escape(NAME.get(s, s)))
        if not u or not j:
            return self._wrap(key, title, "unit", '<p class="note">No current attempt.</p>')
        body = ["<p>%s</p><dl>" % self.chips([j], link=False)]
        body.append("<dt>Test</dt><dd>%s: %s</dd>" % (self.trig(tid), escape(self._title(tid))))
        role = (self.ctx.get("roles") or {}).get(u.get("run")) or ""
        body.append("<dt>Run</dt><dd>%s%s</dd>" % (escape(u.get("run") or ""), (" (%s)" % self.text(escape(role)))
                                                   if role else ""))
        body.append("<dt>Verdict</dt><dd>%s%s</dd>" % (escape(str(j["status"])), (
            " (re-derived offline by %s; recorded at run time: %s)" % (self.text(escape(str(j.get("rederived")))),
                                                                        escape(str(j["engine_status"]))))
            if j.get("engine_status") else ""))
        res = u.get("result") or {}
        why = res.get("error") or res.get("reason") or "; ".join(((res.get("d77") or {}).get("reasons") or []) if (
            res.get("d77") or {}).get("failed") else [])
        sw = self._paths(tid, s, r) or ""
        if not why and j["status"] != "done" and "|sweeps|" in sw and self._num(sw + "|knee_rps") == 0:
            why = "no knee: no rate met the p99 target"
        if j["status"] != "done" and why:
            body.append("<dt>Why</dt><dd>%s%s</dd>" % (self.text(escape(str(why)[:600])), (
                '; the query that sets the floor: <a href="#mmix">the M-MIX section</a>' if tid == "TC-CON-03"
                else "")))
        body.append("<dt>Gates failed</dt><dd>%s</dd>" % (", ".join(self.trig(g) if g in self.keys else escape(g)
                                                                    for g in j.get("gates_failed") or []) or "none"))
        rdx = next((x for x in (self.doc.get("tests") or {}).get("rederived_h30") or [] if x.get("unit") == u.get(
            "unit") and x.get("run") == u.get("run")), None)
        if rdx and rdx.get("label"):
            body.append("<dt>Saturation verdict</dt><dd>%s (recorded at run time: %s)</dd>" % (
                escape(str(rdx.get("label"))), escape(str(rdx.get("engine_label")))))
        body.append("<dt>Attempt</dt><dd>a%s of %d</dd></dl>" % (escape(str(u.get("current"))),
                                                                  len(u.get("attempts") or [])))
        att = []
        for a in u.get("attempts") or []:
            att.append(["a%s" % escape(str(a.get("attempt"))), escape(str(a.get("status"))),
                        escape(str(a.get("started") or "-")), escape(str(a.get("ended") or "-")),
                        self.text(escape(", ".join(a.get("gates_failed") or []))) or "-",
                        "current" if a.get("attempt") == u.get("current") else self.text(escape(str(
                            (a.get("superseded") or {}).get("reason") or (a.get("superseded") or {}).get("label") or
                            "earlier attempt")))])
        for x in self.ctx.get("superseded") or []:
            if str(x.get("round")) == r and x.get("test") == tid and x.get("system") == s:
                att.append(["%s a%s" % (escape(x["run"]), escape(str(x.get("current")))), escape(str(x["status"])),
                            escape(str(((x.get("attempts") or [{}])[0]).get("started") or "-")),
                            escape(str(((x.get("attempts") or [{}])[-1]).get("ended") or "-")),
                            self.text(escape(", ".join(x.get("gates_failed") or []))) or "-",
                            "superseded by %s%s" % (escape(str(x.get("by"))), (": " + self.text(escape(x["why"])))
                                                    if x.get("why") else "")])
        if att:
            body.append("<h4>Attempts</h4>" + _t(["attempt", "status", "started", "ended", "gates failed", ""], att))
        return self._wrap(key, title, "unit: one test on one system in one round", "".join(body))

    # ---- query
    def e_query(self, q):
        w = (self.wa.get("queries") or {}).get(q) or {}
        facts = dict(w.get("facts") or [])
        ov = ["<dl>"]
        for lab in ("What it measures", "Level", "Use cases", "Source", "File", "Window", "Selectivity", "Parameters", "Answer rule",
                    "Translation", "Mixes", "Dashboards / alerts", "T0 tests", "Query sets"):
            if facts.get(lab):
                ov.append("<dt>%s</dt><dd>%s</dd>" % (escape(lab), self.md(facts[lab])))
        uq = self.cat.queries.get(q) if self.cat else None
        uns = (uq.meta.get("unsupported") if uq else None) or {}
        if uns:
            ov.append("<dt>Not timed</dt><dd>%s</dd>" % "; ".join("%s: %s" % (NAME.get(s, s), self.md(t))
                                                                    for s, t in sorted(uns.items())))
        rn = w.get("report_note") or ((uq.meta.get("report_note") if uq else None) or "")
        if rn:                          # D-292: how the text differs from its source query and why
            ov.append("<dt>Text change</dt><dd>%s</dd>" % self.md(str(rn).strip()))
        for lim in w.get("limits") or []:
            ov.append("<dt>Limit</dt><dd>%s</dd>" % self.md(lim))
        ov.append("</dl>")
        lay = ((self.doc.get("ch_layout") or {}).get("labels") or {}).get(q)
        if lay:
            ov.append('<p class="note">CH layout: %s (see %s).</p>' % (escape(lay), self.trig("D-88")))
        if self.round and self.ctx.get("qpanels") and q in self.ctx["qpanels"]:
            ov.append('<p class="note">This run\'s latency and ratio of %s: <a href="#q-%s">its panel</a>.</p>' % (
                escape(q), escape(q)))
        # texts
        tm = w.get("template") or {}
        rd = w.get("rendered") or {}
        cap = re.search(r"^\*\*Rendered\*\*, (.+?):", w.get("markdown") or "", re.M)
        tx = ["<h4>As sent, %s</h4>" % escape(cap.group(1) if cap else "round %s, literal set %s" % (
            rd.get("round"), rd.get("literal_set")))]
        lits = rd.get("literals") or {}
        tx.append('<p class="note">Literals: %s</p>' % ", ".join("<code>%s=%s</code>" % (escape(a), escape(str(b)))
                                                                for a, b in lits.items()))
        from .model import ch_system
        cs = ch_system() == "cs"          # D-158: a ClickStack comparison shows the ClickStack text that ran
        ck = "clickstack" if cs else "clickhouse"
        tx.append(self._pair([("ppl", "PPL sent to OS-OPT", rd.get("ppl"), "rendered"),
                              ("clickhouse_sql", "ClickHouse SQL sent to %s (database %s)" % (
                                  "ClickHouse (ClickStack)" if cs else "CH", rd.get(ck + "_database")),
                               rd.get(ck + "_sql"), "rendered")]))
        if rd.get("opensearch_sql"):
            tx.append(self._pair([("opensearch_sql", "OpenSearch SQL sent to OS-OPT (reported, not scored)",
                                   rd.get("opensearch_sql"), "rendered")]))
        tx.append("<h4>As stored in the catalog</h4>")
        tx.append(self._pair([("ppl", "OS-OPT, PPL", tm.get("ppl"), "template"),
                              ("clickhouse_sql", "ClickHouse SQL" + (" (ClickStack)" if cs else ""),
                               tm.get("clickstack_sql") if cs and tm.get("clickstack_sql") else tm.get("clickhouse_sql"),
                               "template")]))
        if tm.get("opensearch_sql"):
            tx.append(self._pair([("opensearch_sql", "OS-OPT, OpenSearch SQL (reported, not scored)",
                                   tm.get("opensearch_sql"), "template")]))
        mac = re.search(r"^Macros of the file used here: (.+)$", w.get("markdown") or "", re.M)
        if mac:
            tx.append('<p class="note">%s</p>' % _md("Macros: " + mac.group(1)))
        tx.append('<p class="note">How literals and windows rotate: %s. Each round and each iteration draws a '
                  'different element; both engines get the same sequence.</p>' % self.trig("rotation",
                                                                                          "the rotation rule"))
        res = "" if self.round else self._query_latency(q) + self._query_answers(q)
        evh = (self.ctx.get("evidence") or {}).get(q) if not self.round else None
        from . import categories as CATS
        if w.get("workload"):       # D-363: the query's own level and use cases (the category entries are W1's)
            kind = escape(", ".join((["level %d" % w["level"]] if w.get("level") else []) +
                                    list(w.get("use_case_labels") or [])))
        else:
            kind = ", ".join(self.trig("cat:" + k, CATS.short(k)) for k in CATS.of(q)) or "plan-local"
        return self._wrap(q, "%s: %s" % (escape(q), escape(w.get("title") or "")), "query, %s" % kind,
            [("Overview", "".join(ov)), ("Texts", "".join(tx)), ("Results", res), ("Answer evidence", evh or "")])

    @staticmethod
    def _pair(items):
        cols = ['<div><p class="qlab">%s</p><pre data-t="%s-%s">%s</pre></div>' % (
            escape(lab), kind, k, escape(txt.rstrip("\n") if kind == "template" else txt))
            for k, lab, txt, kind in items if txt]
        return '<div class="qpair">%s</div>' % "".join(cols) if cols else ""

    def _query_answers(self, q):
        rows = []
        for i, a in enumerate(self.doc.get("answers") or []):
            if a.get("qid") != q:
                continue
            ap = self._num("answers|%d|approx" % i)
            rows.append(["%s %s%s" % (escape(a["unit"][:2]), escape(a["unit"].split("-both")[0][3:]),
                                      " (re-derived)" if a.get("rederived") else ""),
                         "%s%s" % (escape(str(a.get("outcome"))), "" if a.get("scored") else ", not scored"),
                         "%s of %s match%s" % (self.v("answers|%d|match" % i), self.v("answers|%d|sets" % i),
                                               (", %s approx" % self.v("answers|%d|approx" % i)) if ap else ""),
                         escape("; ".join(a.get("bad") or []))])
        if not rows:
            return ""
        return ("<h4>Answer check (%s, %s)</h4>" % (self.trig("TC-VAL-01"), self.trig("TC-VAL-02")) + _t(
            ["unit", "outcome", "literal sets", "mismatch / error"], rows))

    def _query_latency(self, q):
        pt = (self.doc.get("tests") or {}).get("per_test") or {}
        s1 = (pt.get("TC-SER-01") or {}).get(q) or {}
        s2 = (pt.get("TC-SER-02") or {}).get(q) or {}
        rows = []
        rounds = sorted({r for s in ("os", "ch") for r in ((s1.get(s) or {}).get("rounds") or {})} |
                        {r for s in ("os", "ch") for r in ((s2.get(s) or {}).get("rounds") or {})}, key=int)
        for r in rounds:
            for s in ("os", "ch"):
                b = "tests|per_test|TC-SER-01|%s|%s|rounds|%s" % (q, s, r)
                has1 = r in ((s1.get(s) or {}).get("rounds") or {})
                rows.append([r, NAME[s]] + [self.v(b + SEP + k, k if k != "n" else "n", unit=k != "n" and k !=
                                                   "errors") if has1 else "-" for k in ("p50", "p90", "p99", "n",
                                                                                        "errors")]
                            + [self.v("tests|per_test|TC-SER-02|%s|%s|rounds|%s" % (q, s, r), "first_ms", unit=True)
                               if r in ((s2.get(s) or {}).get("rounds") or {}) else "-"])
        out = ""
        if rows:
            out += ("<h4>Latency per round and system</h4>" + _t(
                ["round", "system", "p50", "p90", "p99", "n", "errors", "first run%s (%s)" % (
                    ", after the hot pass" if (self.doc.get("tests") or {}).get("first_run_after_hot_pass") else "",
                    self.trig("TC-SER-02"))],
                rows, num=(2, 3, 4, 5, 6, 7)))
            out += '<p class="note">Hot latency from %s.</p>' % self.trig("TC-SER-01")
            gm = []
            for s in ("os", "ch"):
                if s in s1:
                    gm.append(self.v("tests|per_test|TC-SER-01|%s|%s|geomean_p50" % (q, s), "p50", unit=True))
                else:
                    gm.append("-")
            b = "tests|per_test|TC-SER-01|%s|%%s|geomean_p50" % q
            out += _t(["", "OS-OPT", "CH", "comparison"], [["p50, geomean over rounds"] + gm + [
                self.better(b % "os", b % "ch", "p50_ms") if "os" in s1 and "ch" in s1 else ""]], num=(1, 2))
        mq = ((self.doc.get("merged") or {}).get("queries") or {}).get(q)
        if mq:
            out += ('<p class="note">OS-OPT/CH ratio of the hot medians: per round %s; geomean %s, spread %s (above '
                    '1: CH lower latency).</p>' % (", ".join(self.v("merged|queries|%s|per_stack|%d" % (q, i))
                                                             for i in range(len(mq.get("per_stack") or []))),
                                                   self.v("merged|queries|%s|geomean" % q),
                                                   self.v("merged|queries|%s|spread" % q)))
        return out

    # ---- mix
    def e_mix(self, m):
        spec = self.mixes.get(m) or {}
        wts = spec.get("weights") or {}
        tot = sum(float(x) for x in wts.values()) or 1.0
        sent = set()
        users = []
        for tid, t in (self.wa.get("tests") or {}).items():
            ps = [c.get("params") or {} for c in t.get("conditions") or []]
            if any(p.get("mix") == m for p in ps):
                users.append(tid)
                sent |= set(t.get("queries") or [])
        rows = [[self.trig(q), escape(((self.wa.get("queries") or {}).get(q) or {}).get("title") or ""),
                 escape(str(wv)), "%.2f%%" % (100.0 * float(wv) / tot),
                 "" if not users or q in sent else "not sent by the timed tests (unsupported in the catalog these runs used, D-47)"]
                for q, wv in wts.items()]
        slo = spec.get("slo") or {}
        body = ("<dl><dt>Persona</dt><dd>%s</dd><dt>Mix target</dt><dd>p99 &lt;= %s ms, errors &lt; %s</dd></dl>"
                "<h4>Composition</h4>%s"
                '<p class="note">Open-loop Poisson arrivals; each request draws its query by weight and its literals '
                'by the %s, the same sequence on both engines.</p>' % (
                    escape(str(spec.get("persona"))), escape(str(slo.get("p99_ms"))),
                    escape(str(slo.get("max_error_rate"))),
                    _t(["query", "title", "weight", "share", ""], rows, num=(2, 3)),
                    self.trig("rotation", "rotation rule")))
        if users:
            body += "<h4>Tests that use it</h4><p>%s</p>" % ", ".join(self.trig(t) for t in sorted(users, key=_natural))
        return self._wrap(m, "%s: query mix" % escape(m), "mix, %s" % self.trig("grp:mixes", "query mixes"), body)

    # ---- gate
    def e_gate(self, g):
        mean = (self.wa.get("gate_meaning") or {}).get(g)
        row = self.gates.get(g) or {}
        body = "<dl>%s%s%s</dl>" % (
            "<dt>Meaning</dt><dd>%s</dd>" % self.md(mean) if mean else "",
            "<dt>Threshold</dt><dd>%s</dd>" % self.md(row["threshold"]) if row.get("threshold") else "",
            "<dt>Evidence</dt><dd>%s</dd>" % self.md(row["evidence"]) if row.get("evidence") else "")
        if not self.round:
            failed = [u for u in self._units() if g in (u.get("gates_failed") or [])]
            body += ('<p class="note">In this campaign: %s</p>' % (
                "current attempts that failed it: %s" % self.chips(failed) if failed else
                "no current attempt failed it."))
        return self._wrap(g, "%s: %s" % (escape(g), escape(row.get("name") or mean or "")), "validity gate", body)

    # ---- decision
    def e_decision(self, d):
        row = self.dec.get(d) or {}
        body = "<dl><dt>Date</dt><dd>%s</dd><dt>Decision</dt><dd>%s</dd><dt>Reason</dt><dd>%s</dd></dl>" % (
            escape(row.get("date") or ""), self.md(row.get("decision")), self.md(row.get("reason")))
        return self._wrap(d, escape(d), "decision (docs/decisions.md)", body)

    # ---- rule
    def e_rule(self, r):
        from .. import rederive_d77
        units = [x for x in (self.doc.get("tests") or {}).get("rederived_h30") or []
                 if "H-30" in (x.get("rules") or []) or not x.get("rules")]
        body = ("<dl><dt>Rule</dt><dd>%s</dd></dl><p class=\"note\">A verdict recorded at run time by an earlier rule "
                "is judged again offline from the saved steps; the run-time verdict stays beside it. %s</p>" % (
                    self.text(escape(rederive_d77.RULE)), ("Units re-derived by it here: " + self.text(escape(", ".join(
                        "%s %s -> %s" % (x["unit"], x.get("engine_status"), x.get("status")) for x in units))))
                    if units else "No unit of this report was re-derived by it."))
        return self._wrap(r, "%s: offline re-derivation of the D-77 verdict" % escape(r), "rule", body)

    # ---- layout
    def e_layout(self, key):
        return self._wrap(key, "OTel logs set layouts", "test plan sections 3.1 and 3.2", "<p>%s</p>" % self.text(
            escape(QLAYOUT_TEXT)))

    # ---- rotation
    def e_rotation(self, key):
        rot = self.params.get("rotation") or {}
        wins = self.params.get("windows") or {}
        pools = self.params.get("pools") or {}
        body = ["<dl><dt>Rule</dt><dd>%s</dd>" % escape(str(rot.get("rule")))]
        if rot.get("first_run"):
            body.append("<dt>First run</dt><dd>%s</dd>" % self.text(escape(str(rot["first_run"]))))
        body.append("<dt>Both engines</dt><dd>%s</dd>" % ("the same sequence" if rot.get("same_sequence_both_engines")
                                                           else "-"))
        body.append("<dt>Dataset end</dt><dd><code>%s</code>; a window ends at the dataset end minus its rotated "
                    "offset (never now())</dd></dl>" % escape(str(self.params.get("dataset_end"))))
        body.append("<h4>Windows</h4>" + _t(["window", "length", "offsets"], [
            [escape(k), escape(str(v.get("length"))), escape(", ".join(str(x) for x in v.get("offsets") or []))]
            for k, v in wins.items()]))
        body.append("<h4>Literal pools</h4>" + _t(["parameter", "size", "note"], [
            [escape(k), escape(str(v.get("size") or len(v.get("values") or []) or "-")), escape(str(v.get("note") or ""))]
            for k, v in pools.items()]))
        return self._wrap(key, "Literal and window rotation", "query parameters (queries/catalog/params.yaml)",
                          "".join(body))

    # -------------------------------------------------------------------------------- summary first
    def glance(self, deviation: str | None = None) -> str:
        """The "At a glance" section: the headline comparisons, validity counts, the caveats, how to read."""
        mg = self.doc.get("merged") or {}
        tests = self.doc.get("tests") or {}
        pt = tests.get("per_test") or {}
        nr = len(self.doc.get("runs") or [])
        cards = []
        ov = mg.get("overall") or {}
        if _isnum(ov.get("geomean")):
            cards.append(('<div class="gc"><div class="gl">Hot latency, the scored queries</div><div class="gv">%s</div>'
                          '<div class="gd">OS-OPT/CH ratio of the per-query hot medians over %s, geomean over %d '
                          'round%s (per round %s); above 1: CH lower latency. %s%s</div></div>') % (
                self.better("merged|overall|geomean", None, "p50_ms"), _scored_set(self.doc), nr, "" if nr == 1 else "s",
                ", ".join(self.v("merged|overall|per_stack|%d" % i) for i in range(len(ov.get("per_stack") or []))),
                self.trig("TC-SER-01"), self._merges_note()))
        from . import readings_html as RH
        hc = RH.headline_card(self)
        if hc:
            cards.append(hc)
        if mg.get("categories"):
            from . import categories as CATS
            rows = [[self.trig("cat:" + su, CATS.short(su)), self.v("merged|categories|%s|geomean" % su),
                     self.better("merged|categories|%s|geomean" % su, None, "p50_ms")]
                    for su in CATS.ordered(mg["categories"])]
            cards.append('<div class="gc"><div class="gl">Hot latency per level and use case</div>%s<div class="gd">'
                         'Levels 1 (filter and count) to 9 (join) partition the queries; use cases overlap. The queries '
                         'of the OTel logs set read the same logs index and tables as every logs query (%s).'
                         '</div></div>' % (
                             _t(["", "OS-OPT/CH", "comparison"], rows, num=(1,)),
                             self.trig("layout:Q", "the layouts")))
        if pt.get("TC-ING-01") or pt.get("TC-STO-01"):
            cards.append('<div class="gc wide"><div class="gl">Ingest and storage</div>%s<div class="gd">Bulk load of the '
                         'same files (%s), stored size after load (%s).</div></div>' % (
                             self._ingest_table(), self.trig("TC-ING-01"), self.trig("TC-STO-01")))
        sw = pt.get("sweeps") or {}
        if (self.doc.get("readings") or {}).get("knees"):
            cards.append('<div class="gc wide"><div class="gl">Throughput: knee per mix at its planned target (highest '
                         'rate whose p99 meets the target)</div>%s<div class="gd">Per round; open-loop rate sweeps. '
                         '"At least X (tool limit)": the in-flight cap, not the system, set the reading (D-93). '
                         '<a href="#knees">Knees at 1, 2, 5 and 10 s</a>; %s. M-Q reads the same logs index and tables '
                         'as every logs query (%s).%s</div></div>' % (RH.knee_glance(self), self.trig("grp:throughput",
                                                                                         "Throughput group"),
                                                         self.trig("layout:Q", "the layouts"),
                                                         self._merges_note()))
        elif sw:
            cards.append('<div class="gc wide"><div class="gl">Throughput: knee per mix (highest rate whose p99 meets '
                         'the target)</div>%s<div class="gd">Geomean over rounds; open-loop rate sweeps. %s. M-Q reads the '
                         'same logs index and tables as every logs query (%s).%s</div></div>'
                         % (self._knee_table(), self.trig("grp:throughput", "Throughput group"),
                            self.trig("layout:Q", "the layouts"), self._merges_note()))
        cost = tests.get("cost") or {}
        if cost:
            cards.append('<div class="gc wide"><div class="gl">Cost per round and price-performance</div>%s</div>'
                         % self._cost_table())
        cnt = (tests.get("gates") or {}).get("counts") or {}
        if cnt:
            bad = [u for u in self._units() if u.get("status") != "done"]
            cards.insert(2, '<div class="gc"><div class="gl">Validity</div><div class="gv">%s</div><div class="gd">'
                         'Unit verdicts of the current attempts. Not done: %s. Each chip opens the unit (verdict, '
                         'gates, attempts); <a href="#validity-matrix">the verdict matrix</a> shows every unit.'
                         '</div></div>' % (" &#xB7; ".join(
                             '%s <span class="gd">%s</span>' % (self.v("tests|gates|counts|%s" % k), escape(k))
                             for k in sorted(cnt, key=lambda k: (k != "done", k))),
                             self.chips(bad) if bad else "none"))
        cav = []
        if deviation:
            first = re.split(r"(?<=\.)\s", deviation, maxsplit=1)
            cav.append('<p><b>Scope.</b> %s</p>%s' % (self.text(escape(first[0])), (
                '<details id="deviation"><summary>Deviation from the plan: full text</summary><p>%s</p></details>'
                % self.text(escape(first[1]))) if len(first) > 1 else ""))
        cav += RH.caveats(self)
        if self._merges_caveat():            # D-179: failed OS-OPT segment merges, reported
            cav.append(self._merges_caveat())
        if (self.doc.get("ch_layout") or {}).get("previous"):
            n = len((self.doc.get("ch_layout") or {}).get("labels") or {})
            cav.append("<p><b>CH logs layout.</b> CH ran the logs layout before %s; %d full-text queries are labelled "
                       "\"previous CH layout\" (their CH numbers are as measured, with no index used by those "
                       "predicates). <a href=\"#notes\">Method notes</a>.</p>" % (self.trig("D-88"), n))
        out = []
        if cav:
            out.append('<div class="callout" role="note">%s</div>' % "".join(cav))
        out.append('<div class="cards">%s</div>' % "".join(cards))
        out.append(HOWTO)
        return '<div class="glance">%s</div>' % "".join(out)


QLAYOUT_TEXT = ("The queries taken from the OTel logs query set v1.2 (the M-Q mix) read the same logs index and "
                "tables as every other logs query since the target schemas (D-140): OS-OPT's obench-logs, sorted by "
                "time, then service (D-273; the schema section gives each run's order), with one typed field per "
                "attribute "
                "key, and each ClickHouse schema's otel_logs, sorted by 5-minute bucket, then service, then time, "
                "with the attributes in maps (D-248). How the "
                "schemas keep attributes differs as the schema section states (D-141). Runs before D-140 served them on OS-OPT from obench-qlogs, the "
                "mapping that query set specifies (no index sort, no low_cardinality field, D-38).")


HOWTO = ('<details class="howto" id="howto"><summary>How to read this report</summary><dl>'
         '<dt>Ratio</dt><dd>OS-OPT value / CH value. For latency, above 1 means CH has the lower latency. Each '
         'comparison names the better system and the factor, e.g. "CH 6.9&#xD7; faster" (lower latency), '
         '"higher" (rate), "smaller" (stored size), "more per $".</dd>'
         '<dt>Knee</dt><dd>The highest offered rate (req/s) whose p99 met the mix\'s target with errors under the '
         'limit, found by an open-loop rate sweep that steps up, steps down and bisects. "No knee": no rate met the '
         'target.</dd>'
         '<dt>p50 / p99</dt><dd>Median and 99th percentile of the measured requests; latencies of 10 s and more are '
         'given in seconds. A p99 of fewer than 100 samples is close to the largest sample and is labelled with its '
         'n.</dd>'
         '<dt>Merged, spread</dt><dd>Merged: geometric mean over rounds for latencies and rates, mean for sizes and '
         'ingest. Spread: largest / smallest round value (1.00 = identical rounds).</dd>'
         '<dt>Verdicts</dt><dd><span class="vc st-ok">done</span> counted; <span class="vc st-bad">invalid</span> '
         'or <span class="vc st-bad">failed</span>: a blocking gate failed, not scored; <span class="vc st-warn">'
         'skipped</span> other. <span class="vc st-ok rd">dashed</span>: re-derived offline from the saved records '
         'by the named rule; the verdict recorded at run time is shown beside it.</dd>'
         '<dt>Systems</dt><dd><span class="sw os"></span>OS-OPT: blue, circles. <span class="sw ch"></span>CH: '
         'vermilion, squares. In charts with two rounds, round 1 is filled and later rounds are outlined.</dd>'
         '<dt>Ids</dt><dd>Every test, query, gate, decision, mix and unit id is a link: it opens its explanation '
         'beside the page (back and forward move between entries, Esc closes). Without script or in print it jumps '
         'to the Explanations appendix.</dd></dl></details>')


def params_table(params, prefix="") -> str:
    """A unit's parameters as key / value rows (nested keys joined with a dot)."""
    rows = []

    def walk(d, pre):
        for k in sorted(d, key=str):
            v = d[k]
            if isinstance(v, dict) and v:
                walk(v, pre + str(k) + ".")
            else:
                if isinstance(v, list):
                    txt = ", ".join(json.dumps(x, sort_keys=True, default=str) if isinstance(x, (dict, list))
                                    else str(x) for x in v)
                elif isinstance(v, (int, float)) and not isinstance(v, bool):
                    txt = "{:,}".format(v) if isinstance(v, int) else str(v)
                else:
                    txt = str(v)
                rows.append(["<code>%s</code>" % escape(pre + str(k)), escape(txt[:600])])
    walk(params or {}, prefix)
    return _t(["parameter", "value"], rows)
