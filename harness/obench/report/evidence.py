# SPDX-License-Identifier: Apache-2.0
"""Answer evidence in the reports (D-121).

For every literal set the answer units (TC-VAL-01, TC-VAL-02) checked, the reports show what was sent, what came
back and why the check passed or failed:

  texts       the exact PPL and ClickHouse SQL sent, literal values filled in (stored by runs since D-121; for older
              runs rendered again from the catalog with the round's literals and load names)
  answers     OS-OPT, CH and the exact reference side by side, columns matched by name, the first rows of each, with
              each cell marked identical, within tolerance, different or free (the rule lets the engines differ)
  rule        the comparison rule in plain words, with its tolerances and the catalog's note
  gates       G-02 (the verdict and its reason), G-13 (row counts against the OS-OPT size limit), G-20 (empty
              answers), G-17 (the round's invariants), HTTP status, latency, bytes, errors in full
  timed rows  the row counts the timed executions (TC-SER-01, other windows, D-94) returned, beside the validated ones
  agreement   the same literal values asked in several rounds: are the answers identical (answer digests)
  raw         each OS-OPT and CH response body as the engine sent it (D-130, runs that kept them), with the OpenSearch
              SQL variant's and each os_variants index's: one page per query beside the report (raw-<qid>.html,
              split over raw-<qid>-part<k>.html when even the shortest previews pass the page budget), opened from a
              link, so the report page itself does not grow; a body that is not UTF-8 shows only its size and hash

Everything is rebuilt from the run folders (validation.json and the answers-*.jsonl and raw-*.jsonl.gz files the
units archive), so archived runs get it with no rerun. Nothing here changes a verdict or a score.
"""
from __future__ import annotations

import json
import os
import re
import statistics
from html import escape

from .. import answers as answers_mod
from .. import context, evidence, rawresp, render
from ..rundir import read_json

SYS = ("os", "ch")
NAME = {"os": "OS-OPT", "ch": "CH", "ref": "exact reference"}
UNITS = ("TC-VAL-01", "TC-VAL-02")
JSON_ROWS = 20             # rows per answer in the evidence files
JSON_BUDGET = 3_500_000    # per file: Mission Control returns it through a 6 MB (base64) Lambda response
CELL_SHOWN = 80
JSON_CELL = 200
RAW_PREVIEW = 16384        # characters of each response body on its raw-response page (D-130)
RAW_PAGE_BUDGET = 3_000_000  # UTF-8 bytes per raw-response page, under the same Lambda response limit (base64)
RAW_LEVELS = (RAW_PREVIEW, 4096, 1024, 256)   # characters per body, largest first, until a page fits the budget
RAW_NAV_RESERVE = 65_536   # bytes of a split raw-response page kept for its heading and its links to the other parts
RAW_SIDES = ("os", "ch", rawresp.SQL_SIDE)
RAW_SHORT = {"os": "OS-OPT", "ch": "CH", rawresp.SQL_SIDE: "OS-OPT SQL"}
RAW_NAME = dict(RAW_SHORT, **{rawresp.SQL_SIDE: "OS-OPT SQL variant (reported, not scored)"})
RAW_FILE = re.compile(r"^raw-[A-Za-z0-9._-]+\.html$")
RAW_LINK = re.compile(r'href="(raw-[A-Za-z0-9._-]+\.html)#([A-Za-z0-9_-]+)"')
CLS_TEXT = {evidence.SAME: "identical", evidence.WITHIN: "within tolerance", evidence.DIFF: "different",
            evidence.FREE: "allowed to differ (ties or any matching rows)", evidence.NONE: ""}

CSS = """
.xpl{font-size:11.5px;color:var(--muted);max-width:520px;margin-top:2px;white-space:normal}
.ev-t td,.ev-t th{font-size:11.5px;padding:2px 6px}.ev-t td{font-family:ui-monospace,Menlo,Consolas,monospace;
max-width:260px;overflow-wrap:anywhere}.ev-t td.e{font-family:inherit;color:var(--muted);white-space:nowrap}
.ev-t tr.r0 td{border-top:2px solid var(--border)}.ev-t td.c-w{background:var(--warn-bg)}
.ev-t td.c-d{color:var(--bad);font-weight:600;background:rgba(176,0,30,.08)}.ev-t td.c-f{color:var(--muted);font-style:italic}
.ev-k{display:inline-block;padding:0 5px;margin-right:6px;border-radius:3px;font-size:11px;border:1px solid var(--border)}
.ev-k.c-w{background:var(--warn-bg)}.ev-k.c-d{color:var(--bad);background:rgba(176,0,30,.08)}.ev-k.c-f{font-style:italic}
details.ev>summary{font-size:13px}details.ev{border-left:3px solid var(--grid);padding-left:8px}
details.ev.bad{border-left-color:var(--bad)}.ev dl{display:grid;grid-template-columns:130px 1fr;gap:2px 10px;margin:4px 0}
.ev dt{color:var(--muted)}.ev dd{margin:0}.ev-t code{background:none;font-size:inherit;padding:0}
"""
CLS_CSS = {evidence.WITHIN: "c-w", evidence.DIFF: "c-d", evidence.FREE: "c-f"}


# ------------------------------------------------------------------------------------------------ loading
def _cur_dir(run: str, unit: str) -> str | None:
    man = read_json(os.path.join(run, unit, "manifest.json"), {}) or {}
    atts = man.get("attempts") or []
    cur = man.get("current") or (atts[-1].get("attempt") if atts else None)
    d = os.path.join(run, unit, "a%s" % cur) if cur else None
    return d if d and os.path.isdir(d) else None


def _answers(ad: str, side: str) -> dict:
    out = {}
    from .model import answers_file
    p = os.path.join(ad, answers_file(side))
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    a = json.loads(line)
                except ValueError:
                    continue
                out[(a.get("qid"), a.get("literal_key"))] = a
    return out


def _texts(q, e: dict, env: dict, rnd: int, run_id: str, size_limit) -> dict:
    """The texts sent: stored by the unit (D-121), else rendered again from the literals and the round's names."""
    if e.get("texts"):
        return dict(e["texts"], source="stored")
    lit = dict(context.targets_for(env or {}, rnd, run_id=run_id))
    lit.update({k: str(v) for k, v in (e.get("literals") or {}).items()})
    lit.setdefault("os_size_limit", str(size_limit))
    out = {"source": "rendered"}
    from .model import ch_system
    # the ClickHouse side is the comparison's schema (the ClickStack text in a ClickStack run, D-158)
    for s, sysname, lang in (("os", "os", "ppl"), ("ch", ch_system(), "chsql")):
        try:
            out[s] = render.render(q, sysname, lang, lit)
        except Exception as ex:  # noqa: BLE001  a text that cannot be rebuilt is shown as missing, with the reason
            out[s] = None
            out[s + "_error"] = str(ex)
    return out


def _raw_of(raw: dict, k: tuple, rel: str, variant: str | None = None, schema: str = "ch") -> dict | None:
    """{side: record with its preview and its archive file} of one literal set (D-130); None when no body was kept. A
    body that is not UTF-8 keeps no preview: base64 would carry any host name or account id in it past the redaction
    of the report and of Mission Control, so its page shows its size, SHA-256 and archive file only."""
    out = {}
    for s in RAW_SIDES:
        r = (raw.get(s) or {}).get(k)
        if r is not None:
            out[s] = {x: r.get(x) for x in ("status", "http_status", "bytes", "sha256", "kept", "truncated",
                                            "encoding", "body", "preview_cut")}
            out[s]["file"] = "%s/%s" % (rel, rawresp.file_name(s, variant, schema))
            if r.get("encoding") != "utf-8":
                out[s]["body"], out[s]["preview_cut"] = None, False
    return out or None


def timed_rows(run: str, rnd: int) -> dict:
    """{qid: {system: {n, ok, errors, min, median, max, zero}}} over the hot executions of TC-SER-01 (D-94: other
    windows than the validated ones)."""
    out = {}
    try:
        import pyarrow.parquet as pq
    except ImportError:          # pragma: no cover  pyarrow is a harness dependency
        return out
    for s in SYS:
        ad = _cur_dir(run, "r%d-TC-SER-01-%s" % (rnd, s))
        p = os.path.join(ad, "requests.parquet") if ad else None
        if not p or not os.path.exists(p):
            continue
        t = pq.read_table(p, columns=["qid", "purpose", "status", "n_rows"]).to_pydict()
        acc = {}
        for qid, pu, st, n in zip(t["qid"], t["purpose"], t["status"], t["n_rows"]):
            if pu != "hot":
                continue
            a = acc.setdefault(qid, {"n": 0, "errors": 0, "rows": []})
            a["n"] += 1
            if st == "ok":
                a["rows"].append(int(n or 0))
            else:
                a["errors"] += 1
        for qid, a in acc.items():
            r = a["rows"]
            out.setdefault(qid, {})[s] = {"n": a["n"], "ok": len(r), "errors": a["errors"],
                                          "min": min(r) if r else None, "max": max(r) if r else None,
                                          "median": statistics.median(r) if r else None,
                                          "zero": sum(1 for x in r if x == 0)}
    return out


def load_run(run: str, cat, keep: int = 20) -> list:
    """[{round, run, sets: [set], summary: {test: {qid: summary}}, invariants, timed}] for one run folder (in the
    run's primary comparison outside a comparison context, model.run_context)."""
    from .model import run_context
    with run_context(run):
        return _load_run(run, cat, keep)


def _load_run(run: str, cat, keep: int = 20) -> list:
    run = run.rstrip("/")
    rid = os.path.basename(run)
    env = read_json(os.path.join(run, "env.redacted.json"), {}) or {}
    size_limit = int(env.get("os_size_limit", answers_mod.OS_ROW_CAP_DEFAULT))
    rounds = {}
    for u in sorted(os.listdir(run)) if os.path.isdir(run) else []:
        if not (u.startswith("r") and u.endswith("-both") and any("-%s-" % t in u for t in UNITS)):
            continue
        rnd, test = int(u.split("-", 1)[0][1:]), u.split("-", 1)[1].rsplit("-", 1)[0]
        ad = _cur_dir(run, u)
        from .model import val_view
        val = val_view(read_json(os.path.join(ad, "validation.json"), None) if ad else None)
        if not val:
            continue
        rr = rounds.setdefault(rnd, {"round": rnd, "run": rid, "sets": [], "summary": {}, "invariants": None,
                                     "variant_sets": []})
        rr["summary"][test] = val.get("summary") or {}
        if test == "TC-VAL-01":
            rr["invariants"] = (val.get("invariants") or {}).get("status")
        ans = {s: _answers(ad, s) for s in ("os", "ch", "ref", "pred")}
        from .model import ch_system
        sch = ch_system()           # the ClickHouse bodies of this comparison's schema (raw-ch-cs.jsonl.gz for cs)
        raw = {s: rawresp.load(ad, s, preview=RAW_PREVIEW, schema=sch) for s in RAW_SIDES}  # D-130: {} before
        rel = os.path.relpath(ad, run)
        for e in val.get("entries") or []:
            try:
                q = cat.get(e["qid"])
            except KeyError:
                continue
            k = (e["qid"], e.get("literal_key"))
            eq = answers_mod.resolved_eq(q.equivalence, e.get("literals") or {})
            have = k in ans["os"] or k in ans["ch"]
            pred = ans["pred"].get(k)
            rec = evidence.record(eq, ans["os"].get(k), ans["ch"].get(k), ans["ref"].get(k), pred=pred,
                                  outcome=e.get("outcome"), keep=keep) if have else dict(e.get("check") or {})
            rr["sets"].append({"test": test, "round": rnd, "run": rid, "qid": e["qid"],
                               "literal_set": e.get("literal_set"), "literal_key": e.get("literal_key"),
                               "signature": evidence.literal_signature(e.get("literals") or {}),
                               "literals": e.get("literals") or {}, "rule": e.get("rule"),
                               "outcome": e.get("outcome"), "reason": e.get("reason") or "",
                               "details": e.get("details") or {}, "g13": e.get("g13") or {},
                               "os": e.get("os") or {}, "ch": e.get("ch") or {},
                               "sql_variant": e.get("sql_variant"),
                               "texts": _texts(q, e, env, rnd, rid, size_limit), "record": rec,
                               "answers_saved": have, "raw": _raw_of(raw, k, rel, schema=sch)})
        del ans, raw
        for v, d in sorted((val.get("variants") or {}).items()):   # D-100 os_variants (unscored): verdict and bodies
            vraw = {s: rawresp.load(ad, s, preview=RAW_PREVIEW, variant=v) for s in rawresp.SIDES}
            for e in d.get("entries") or []:
                vr = _raw_of(vraw, (e["qid"], e.get("literal_key")), rel, variant=v)
                if vr:
                    rr["variant_sets"].append({"test": test, "variant": v, "round": rnd, "run": rid, "qid": e["qid"],
                                               "literal_set": e.get("literal_set"),
                                               "literal_key": e.get("literal_key"),
                                               "literals": e.get("literals") or {}, "outcome": e.get("outcome"),
                                               "reason": e.get("reason") or "", "raw": vr})
            del vraw
    for rnd, rr in rounds.items():
        rr["timed"] = timed_rows(run, rnd)
    # D-177: what the catalog explanations name: the OpenSearch system (an external target's label) and the version
    # this run observed (G-01)
    from . import envinfo, extos
    os_name = extos.label(env) or NAME["os"]
    os_version = (envinfo.versions(run) or {}).get("os_version_number")
    for rr in rounds.values():
        rr["os_name"], rr["os_version"] = os_name, os_version
    return [rounds[r] for r in sorted(rounds)]


# ------------------------------------------------------------------------------------------------ summaries
def per_query(rounds: list) -> dict:
    """Item 3: {qid: row} over every round given: rule, sets per unit, outcome counts, worst error per engine,
    empty sets, G-13, scored per round and why not."""
    out = {}
    for rr in rounds:
        for s in rr["sets"]:
            p = out.setdefault(s["qid"], {"qid": s["qid"], "rule": s["rule"], "sets": {}, "outcomes": {},
                                          "worst": {"os": 0.0, "ch": 0.0}, "empty": 0, "g13_fail": 0,
                                          "scored": [], "why": [], "free_sets": 0})
            p["sets"][s["test"]] = p["sets"].get(s["test"], 0) + 1
            p["outcomes"][s["outcome"]] = p["outcomes"].get(s["outcome"], 0) + 1
            if answers_mod.empty_answer(s):
                p["empty"] += 1
            if s["g13"].get("status") == "fail":
                p["g13_fail"] += 1
            if (s["record"] or {}).get("free_rows"):
                p["free_sets"] += 1
            d = s["details"]
            for side in SYS:
                w = (d.get("worst_rel_err") or {}).get(side) or 0.0
                p["worst"][side] = max(p["worst"][side], w)
            te = (d.get("topn_error") or {}).get("max_rel_err")
            if te:
                p["worst"]["os"] = max(p["worst"]["os"], te)
        for test, summ in rr["summary"].items():
            for q, sm in summ.items():
                p = out.get(q)
                if not p:
                    continue
                tag = "%s r%d %s" % (rr["run"], rr["round"], test[3:])
                p["scored"].append((tag, bool(sm.get("scored"))))
                if not sm.get("scored"):
                    why = [x for x in sm.get("reasons") or [] if x][:1] or [
                        "G-13 failed" if sm.get("g13") == "fail" else sm.get("outcome") or "not scored"]
                    p["why"].append("%s: %s" % (tag, why[0]))
    return out


def agreement(rounds: list) -> dict:
    """Item 4: {qid: {asked, repeated, same: {os, ch}, differ: [..], free: n}}: literal value sets asked in more
    than one round (same signature) and whether each engine gave the same answer every time."""
    by = {}
    for rr in rounds:
        for s in rr["sets"]:
            h = (s["record"] or {}).get("hash")
            if not h:
                continue
            by.setdefault((s["qid"], s["signature"]), []).append(
                ("%s r%d %s" % (rr["run"], rr["round"], s["test"][3:]), h, bool((s["record"] or {}).get("free_rows")),
                 s["rule"]))
    out = {}
    for (q, sig), xs in by.items():
        p = out.setdefault(q, {"asked": 0, "repeated": 0, "same": {"os": 0, "ch": 0}, "differ": [], "free": 0})
        p["asked"] += 1
        if len({x[0].split(" ")[0] + x[0].split(" ")[1] for x in xs}) < 2:
            continue
        p["repeated"] += 1
        free = any(x[2] for x in xs) or xs[0][3] in ("any_n", "topn_ties", "sorted_prefix")
        counted = False
        for side in SYS:
            hs = {x[1].get(side) for x in xs}
            if len(hs) == 1:
                p["same"][side] += 1
            elif free:
                p["free"] += 0 if counted else 1           # once per literal value set
                counted = True
            elif len(p["differ"]) < 5:
                p["differ"].append("%s: %s answers differ between %s" % (sig, NAME[side], ", ".join(
                    x[0] for x in xs)))
    return out


# ------------------------------------------------------------------------------------------------ explanations
# Catalog field `explain` (queries/catalog/queries.yaml): per outcome other than match (mismatch, approx, error), one
# or two plain sentences on why a query gets that verdict. A report shows a text only for an outcome that occurred in
# a validation unit (TC-VAL-01, TC-VAL-02). Placeholders take the run's own numbers:
#   {sets} {of}          literal sets with that outcome, literal sets checked
#   {worst_os} {worst_ch} the largest relative error against the exact reference, as a percentage
#   {groups}             the groups the rule compared in the first such set (details.groups)
#   {os:COL} {ch:COL}    column COL of the first differing row of the first such set, on each engine
#   {os_name}            the OpenSearch system's name in the report: OS-OPT, or the label of an external target (D-177)
#   {os_version}         the OpenSearch version the runs of those sets observed (G-01 `GET /` version.number)
#   {dc_os} {dc_ch}      D-250: over every validation set of the query that compared an approximate metric, whether
#                        the engine's values equalled the exact reference in all of them ("equalled the exact count in
#                        all 15 literal sets") or the largest difference ("differed from the exact count by up to 0.91%
#                        in 9 of 15 literal sets"): what the run's own records show, whatever function the text used
# A part in [[ ]] is left out when a placeholder inside it has no value.
EXPLAIN_ORDER = ("mismatch", "error", "approx")
_PH = re.compile(r"\{(sets|of|worst_os|worst_ch|dc_os|dc_ch|groups|os_name|os_version|(?:os|ch):[^{}]+)\}")


def exactness(sets: list, side: str) -> str | None:
    """D-250: what the sets' records show of one engine's approximate metrics against the exact reference (see
    {dc_os}); None when no set recorded a comparison for it."""
    errs = [((x.get("details") or {}).get("worst_rel_err") or {}).get(side) for x in sets]
    errs = [e for e in errs if isinstance(e, (int, float))]
    if not errs:
        return None
    n = len(errs)
    off = [e for e in errs if e]
    if not off:
        return "equalled the exact count in %s" % ("the one literal set" if n == 1 else "all %d literal sets" % n)
    fin = [e for e in off if e != float("inf")]
    size = ("by up to %s" % _pct(max(fin))) if fin else "(an exact count of 0 against a non-zero value)"
    return "differed from the exact count %s in %d of %d literal sets" % (size, len(off), n)


def _pct(x):
    if x is None:
        return None
    return "0%" if not x else ("%.2f%%" % (100.0 * x) if x >= 0.0001 else "%.4f%%" % (100.0 * x))


def _first_diff(sets, side, col):
    for x in sets:
        rec = x.get("record") or {}
        cols = list(rec.get("columns") or [])
        for d in rec.get("differing") or []:
            row = d.get(side)
            if col in cols and isinstance(row, list) and len(row) > cols.index(col) and row[cols.index(col)] is not None:
                return row[cols.index(col)]
    return None


def fill_explain(text: str, sets: list, n_of: int, os_name: str = NAME["os"], os_version: str | None = None,
                 all_sets: list | None = None) -> str:
    """One catalog explanation with the run's own numbers and the OpenSearch system's name and observed version
    (see above). `all_sets`: every validation set of the query ({dc_os}, {dc_ch}; default `sets`)."""
    # an infinite relative error (an exact value of 0) carries no size: the largest finite one is shown
    w = {k: max([v for v in (((x.get("details") or {}).get("worst_rel_err") or {}).get(k) or 0.0 for x in sets)
                 if v != float("inf")] + [0.0]) for k in SYS}
    g = next(((x.get("details") or {}).get("groups") for x in sets if (x.get("details") or {}).get("groups")), None)
    val = {"sets": str(len(sets)), "of": str(n_of), "worst_os": _pct(w["os"]), "worst_ch": _pct(w["ch"]),
           "groups": "{:,}".format(g) if isinstance(g, int) else None, "os_name": os_name or NAME["os"],
           "os_version": os_version or None,
           "dc_os": exactness(sets if all_sets is None else all_sets, "os"),
           "dc_ch": exactness(sets if all_sets is None else all_sets, "ch")}

    def one(m):
        k = m.group(1)
        if ":" in k:
            v = _first_diff(sets, *k.split(":", 1))
            v = None if v is None else ("{:,}".format(v) if isinstance(v, int) else str(v))
        else:
            v = val.get(k)
        if v is None:
            raise KeyError(k)
        return v

    def opt(m):
        try:
            return _PH.sub(one, m.group(1))
        except KeyError:
            return ""
    out = re.sub(r"\[\[(.*?)\]\]", opt, text, flags=re.S)
    try:
        return _PH.sub(one, out)
    except KeyError:
        return _PH.sub(lambda m: m.group(0).strip("{}"), out)


def sent_earlier(qid: str, x: dict) -> bool:
    """D-292: a validation set that sent the earlier form of a query-scoped revision (textcheck.REVISIONS), or whose
    texts the unit did not store (a run before D-121 rendered them again from the current catalog)."""
    from . import textcheck
    t = x.get("texts") or {}
    if t.get("source") != "stored":
        return True
    return bool(textcheck.earlier(qid, t.get("os"), "os"))


def explanations(rounds: list, cat) -> dict:
    """{qid: [(outcome, text)]}: the catalog explanation of every outcome other than match that occurred in a
    validation unit, in the order mismatch, error, approx, with the run's own numbers."""
    by = {}
    for rr in rounds:
        for x in rr["sets"]:
            if str(x.get("test", "")).startswith("TC-VAL-0"):
                by.setdefault(x["qid"], []).append(x)
    # D-177: the OpenSearch system's name and observed version, from the rounds the sets belong to
    names = sorted({rr.get("os_name") for rr in rounds if rr.get("os_name")})
    vers = {}
    for rr in rounds:
        for x in rr["sets"]:
            if rr.get("os_version"):
                vers.setdefault(x["qid"], set()).add(rr["os_version"])
    os_name = names[0] if len(names) == 1 else NAME["os"]
    out = {}
    for q, xs in sorted(by.items()):
        try:
            ex = (cat.get(q).meta or {}).get("explain") or {}
        except KeyError:
            continue
        rows = []
        ver = ", ".join(sorted(vers.get(q) or ())) or None
        early = set((cat.get(q).meta or {}).get("explain_earlier") or ())
        for o in EXPLAIN_ORDER:
            hit = [x for x in xs if x.get("outcome") == o]
            if o in early:              # D-292: the text explains the earlier form of the query, only its sets
                hit = [x for x in hit if sent_earlier(q, x)]
            if hit and ex.get(o):
                rows.append((o, fill_explain(str(ex[o]).strip(), hit, len(xs), os_name, ver, all_sets=xs)))
        if rows:
            out[q] = rows
    return out


def explain_html(rows) -> str:
    return "".join('<div class="xpl"><b>%s:</b> %s</div>' % (escape(o), escape(t)) for o, t in rows or [])


# ------------------------------------------------------------------------------------------------ HTML
def timed_text(side: str, t: dict) -> str:
    """One system's timed executions of a query: runs, row counts, empty answers and errors. D-260: with no row count
    recorded (every execution failed) it says so, not "min None"."""
    if t.get("min") is None:
        return "%s %d runs, no row count recorded (no execution succeeded), %d empty, %d errors" % (
            NAME[side], t["n"], t["zero"], t["errors"])
    return "%s %d runs, rows min %s, median %s, max %s, %d empty, %d errors" % (
        NAME[side], t["n"], t["min"], _f(t["median"]), t["max"], t["zero"], t["errors"])


def _f(x, nd=4):
    if x is None:
        return "-"
    if isinstance(x, float):
        return ("%." + str(nd) + "g") % x
    return escape(str(x))


def _v(x):
    """A cell value; in <code>, so the report's id links never touch answer data."""
    if x is None:
        return '<span class="note">NULL</span>'
    return "<code>%s</code>" % escape(str(evidence.short(x, CELL_SHOWN)))


def _answer_table(rec: dict, rows: int) -> str:
    sm = rec.get("sample") or []
    cols = rec.get("columns") or []
    if not cols:
        return '<p class="note">No rows on either system.</p>' if not rec.get("error") else ""
    head = "<tr><th>row</th><th>system</th>%s</tr>" % "".join(
        "<th>%s%s</th>" % (escape(c), " (key)" if c in (rec.get("keys") or []) else (
            " (%s)" % escape(rec["metrics"][c]) if c in (rec.get("metrics") or {}) else "")) for c in cols)
    body = []
    for x in sm[:rows]:
        sides = [s for s in ("os", "ch", "ref") if x.get(s) is not None or s != "ref"]
        for j, s in enumerate(sides):
            r = x.get(s)
            cells = []
            for i in range(len(cols)):
                k = x["cls"][i] if s != "ref" else ""
                css = CLS_CSS.get(k, "")
                cells.append('<td%s%s>%s</td>' % (' class="%s"' % css if css else "",
                                                   ' title="%s"' % CLS_TEXT[k] if css else "",
                                                   _v(r[i]) if r is not None else '<span class="note">-</span>'))
            body.append('<tr class="r%d"><td class="e">%s</td><td class="e">%s</td>%s</tr>' % (
                j, escape(x["at"]) if j == 0 else "", NAME[s], "".join(cells)))
    more = max(rec["rows"]["os"], rec["rows"]["ch"]) - min(len(sm), rows)
    return ('<div style="overflow-x:auto"><table class="ev-t">%s%s</table></div>%s' % (
        head, "".join(body), '<p class="note">%d more row(s) not shown (evidence.json and the archived '
                             'answers-*.jsonl hold them).</p>' % more if more > 0 else ""))


def _columns_text(rec: dict) -> str:
    out = []
    for c, p in (rec.get("per_column") or {}).items():
        bits = ["%d identical" % p["same"]]
        if p.get("within"):
            bits.append("%d within tolerance" % p["within"])
        if p.get("free"):
            bits.append("%d allowed to differ" % p["free"])
        if p.get("differ"):
            bits.append('<span class="fail">%d different</span>' % p["differ"])
        if p.get("max_abs") not in (None, 0):
            bits.append("largest difference %s" % _f(p["max_abs"]))
        if p.get("max_rel_os") is not None:
            bits.append("vs exact: OS-OPT %s, CH %s" % (_f(p["max_rel_os"]), _f(p["max_rel_ch"])))
        lim = ((rec.get("tolerances") or {}).get(c) or {}).get("limit")
        if lim is not None:
            bits.append("limit %s" % _f(lim))
        out.append("<code>%s</code>: %s" % (escape(c), ", ".join(bits)))
    return "<br>".join(out)


def pairing_text(rec: dict) -> str:
    how = rec.get("pairing") or ""
    if how == "keys":
        return "by the key columns %s" % ", ".join(rec.get("keys") or [])
    if how == "position":
        return "by position (the rule compares the order)"
    if how == "sorted":
        return "after sorting both answers (the rule ignores the order)"
    if how.startswith("groups of equal "):
        return "by groups of equal %s (rows inside a group may come in any order)" % how[len("groups of equal "):]
    return how


def _gate_lines(s: dict) -> str:
    g, o, c = s["g13"], s["os"], s["ch"]
    rec = s["record"] or {}
    lines = []
    v = s["outcome"]
    why = s["reason"] or ("every compared cell is identical" if v == "match" else
                          "every exact part is identical and every approximate value is within its tolerance"
                          if v == "approx" else "")
    if rec.get("free_rows") and v in ("match", "approx"):
        why += "; %d row(s) differ where the rule allows it" % rec["free_rows"]
    lines.append("G-02 %s: %s" % (_status(v), escape(why)))
    if g:
        lim = g.get("size_limit")
        if g.get("cap_query"):
            txt = "cap query: both must return exactly %s rows; OS-OPT %s, CH %s" % (lim, g.get("os_rows"),
                                                                                    g.get("ch_rows"))
        else:
            txt = "OS-OPT %s rows, CH %s rows; both must stay under the OS-OPT size limit of %s rows, because " \
                  "OS-OPT cuts an answer at that limit without an error%s" % (
                      g.get("os_rows"), g.get("ch_rows"), lim, (" (this query returns at most %s rows by design)"
                                                                % g["max_rows"]) if g.get("max_rows") else "")
        jr = g.get("join_right")
        if jr:
            txt += "; join right side %s rows, limit %s" % (jr.get("rows"), jr.get("maxout"))
            if jr.get("in_plan") is False:
                txt += " (not applied: the OS-OPT plan has no join limit, D-182)"
        lines.append("G-13 %s: %s%s" % (_status(g.get("status")), escape(txt),
                                         (": " + escape(g["reason"])) if g.get("reason") else ""))
    if answers_mod.empty_answer(s):
        lines.append("G-20: this set is empty on both systems (counts toward the query's empty share)")
    if rec.get("predicate_rows") is not None:
        f = rec.get("rows_fetched") or {}
        lines.append("Rows matching the filter (ClickHouse count): %s; rows fetched again by key: OS-OPT %s, CH %s"
                     % (rec["predicate_rows"], f.get("os", "-"), f.get("ch", "-")))
    elif s["rule"] in ("any_n", "sorted_prefix") and s["outcome"] in ("match", "approx"):
        lines.append("Rows matching the filter and the row-by-row check against the data were checked at run time "
                     "(runs before D-121 did not save the fetched rows)")
    sv = s.get("sql_variant")
    if sv:
        lines.append("OpenSearch SQL variant (reported, not scored): %s %s" % (_status(sv.get("outcome")),
                                                                              escape(sv.get("reason") or "")))
    return "".join("<li>%s</li>" % x for x in lines)


def _status(v):
    cls = "pass" if v in ("match", "approx", "pass", "ok") else "fail" if v in ("mismatch", "error", "fail") else ""
    return '<span class="%s">%s</span>' % (cls, escape(str(v)))


def _side_line(s: dict) -> str:
    out = []
    for side in SYS:
        x = s[side]
        out.append("%s: %s, HTTP %s, %s rows, %s bytes, %s ms" % (
            NAME[side], escape(str(x.get("status"))), escape(str(x.get("http_status"))), x.get("n_rows"),
            x.get("n_bytes"), _f(x.get("latency_ms"), 5)))
    return "<br>".join(out)


def set_html(s: dict, rows: int, open_: bool = False, texts: bool = True) -> str:
    """One literal set in full: literals, texts sent, execution, rows matched, columns, gates, both answers."""
    rec = s["record"] or {}
    bad = s["outcome"] not in ("match", "approx")
    lit = ", ".join("<code>%s=%s</code>" % (escape(k), escape(str(v))) for k, v in s["literals"].items()
                    if k not in ("clickhouse_database", "clickstack_database", "load"))
    summ = "%s set %s: %s, OS-OPT %s rows, CH %s rows%s" % (
        s["test"], (s["literal_set"] or 0) + 1, _status(s["outcome"]), rec.get("rows", {}).get("os", s["os"].get(
            "n_rows")), rec.get("rows", {}).get("ch", s["ch"].get("n_rows")),
        (", reference %s rows" % rec["rows"]["ref"]) if (rec.get("rows") or {}).get("ref") is not None else "")
    body = ["<dl><dt>Literals</dt><dd>%s</dd>" % (lit or "-")]
    t = s.get("texts") or {}
    if texts:
        for side, lab in (("os", "PPL sent to OS-OPT"), ("ch", "SQL sent to CH")):
            if t.get(side):
                body.append("<dt>%s</dt><dd><pre>%s</pre></dd>" % (lab, escape(t[side])))
            elif t.get(side + "_error"):
                body.append("<dt>%s</dt><dd class=\"note\">not rebuilt: %s</dd>" % (lab, escape(t[side + "_error"])))
    body.append("<dt>Execution</dt><dd>%s</dd>" % _side_line(s))
    if s.get("raw"):
        body.append("<dt>Raw responses</dt><dd>%s</dd>" % raw_link(s))
    elif s.get("answers_saved"):
        body.append('<dt>Raw responses</dt><dd class="note">not kept (runs before D-130 saved only the parsed rows)'
                    '</dd>')
    for side in SYS:
        if s[side].get("error"):
            body.append("<dt>%s error</dt><dd><pre>%s</pre></dd>" % (NAME[side], escape(str(s[side]["error"]))))
    if rec.get("error"):
        body.append("<dt>Columns</dt><dd class=\"fail\">%s</dd>" % escape(rec["error"]))
    elif rec.get("pairing"):
        body.append("<dt>Rows matched</dt><dd>%s; %d paired, %d only on OS-OPT, %d only on CH; %d row(s) differ%s"
                    "</dd>" % (escape(pairing_text(rec)), rec.get("paired", 0), rec.get("only_os", 0),
                               rec.get("only_ch", 0), rec.get("differing_rows", 0),
                               ", %d allowed to differ by the rule" % rec["free_rows"] if rec.get("free_rows") else ""))
        body.append("<dt>Columns</dt><dd>%s</dd>" % _columns_text(rec))
    body.append("<dt>Gates</dt><dd><ul>%s</ul></dd></dl>" % _gate_lines(s))
    if not s.get("answers_saved"):
        body.append('<p class="note">The answers of this set were not saved.</p>')
    elif rec.get("sample") is not None:
        body.append(_answer_table(rec, rows) if rows else '<p class="note">Answer rows omitted for size; see '
                    'evidence.json.</p>')
        if rec.get("differing") and bad:
            body.append('<p class="note">First differing rows: %s.</p>' % escape(", ".join(
                "%s (%s)" % (d["at"], ", ".join(d["columns"])) for d in rec["differing"])))
    return '<details class="ev%s"%s><summary>%s</summary>%s</details>' % (
        " bad" if bad else "", " open" if open_ else "", summ, "".join(body))


LEGEND = ('<p class="note">Cells: <span class="ev-k">identical</span><span class="ev-k c-w">within tolerance</span>'
          '<span class="ev-k c-d">different</span><span class="ev-k c-f">allowed to differ (ties at a cut-off or '
          'any matching rows)</span>. Values are shown as each engine returned them; they are compared after '
          'normalisation (timestamps to milliseconds, numeric strings to numbers).</p>')


# (rows per full TC-VAL-01 set, TC-VAL-01 sets shown in full, rows per failing set), largest first; the reports
# take the first level whose evidence fits EV_BUDGET: Mission Control returns a report through a Lambda response
# (6 MB, base64), so the whole page must stay under about 4 MB
LEVELS = ((10, 3, 20), (5, 3, 10), (3, 1, 5), (0, 0, 5))
EV_BUDGET = 2_200_000


def _compact(sets: list) -> str:
    from .html import table
    rows, link = [], any(s.get("raw") for s in sets)
    for s in sets:
        rec = s["record"] or {}
        lit = s["literals"]
        win = "%s to %s" % (lit.get("t0"), lit.get("t1")) if lit.get("t0") else "-"
        other = ", ".join("%s=%s" % (k, v) for k, v in lit.items()
                          if k not in ("clickhouse_database", "clickstack_database", "load", "t0", "t1", "t0_m5",
                                       "window"))
        rows.append(["%s %d" % (s["test"][3:], (s["literal_set"] or 0) + 1), escape(win) + (
            "<br><code>%s</code>" % escape(evidence.short(other, 120)) if other else ""), _status(s["outcome"]),
            "%s / %s" % ((rec.get("rows") or {}).get("os", "-"), (rec.get("rows") or {}).get("ch", "-")),
            rec.get("free_rows") or "-", escape(" / ".join((rec.get("hash") or {}).get(x, "-")[:8] for x in SYS))]
            + ([raw_link(s) if s.get("raw") else "-"] if link else []))
    return table(["set", "window, other literals", "G-02", "rows OS-OPT / CH", "rows allowed to differ",
                  "answer digests OS-OPT / CH"] + (["raw responses"] if link else []), rows)


def query_html(q, qq, rounds: list, agree: dict | None, full_rounds: int | None = None, level: int = 0) -> str:
    """The evidence of one query over the given rounds. Full detail (texts, both answers) for the first TC-VAL-01
    sets of the first full_rounds rounds and for every set that failed; every other set is one row of a table
    (window, verdict, row counts, answer digests)."""
    n_full, n_sets, n_bad = LEVELS[level]
    eq = (qq.equivalence or {}) if qq else {}
    out = ['<p><b>Rule.</b> %s</p>' % escape(evidence.rule_text(eq))]
    if eq.get("note"):
        out.append('<p class="note">Why this rule: %s</p>' % escape(eq["note"]))
    out.append(LEGEND)
    vs = [s for rr in rounds for s in rr.get("variant_sets") or [] if s["qid"] == q]
    if vs or any(s.get("raw") for rr in rounds for s in rr["sets"] if s["qid"] == q):
        out.append('<p class="note">Raw responses (D-130): <a href="%s" target="_blank" rel="noopener">every literal '
                   'set of this query, each body as the engine sent it</a> (the first %s characters of each body; '
                   'the run archive keeps up to 1 MiB).</p>' % (raw_name(q), "{:,}".format(RAW_PREVIEW)))
    for v in sorted({s["variant"] for s in vs}):
        out.append('<p class="note">On the %s index (D-100, recorded apart from the scored summary), G-02 and the raw '
                   'responses of each set: %s.</p>' % (escape(v), "; ".join(
                       "%s round %s %s set %s %s (%s)" % (escape(str(s["run"])), s["round"], escape(s["test"]),
                                                         (s["literal_set"] or 0) + 1, _status(s["outcome"]),
                                                         raw_link(s)) for s in vs if s["variant"] == v)))
    for n, rr in enumerate(rounds):
        sets = [s for s in rr["sets"] if s["qid"] == q]
        if not sets:
            continue
        full = full_rounds is None or n < full_rounds
        out.append("<h4>%s, round %d</h4>" % (escape(rr["run"]), rr["round"]))
        tm = (rr.get("timed") or {}).get(q)
        val_rows = {side: sorted({s[side].get("n_rows") for s in sets if s[side].get("status") == "ok"})
                    for side in SYS}
        if tm:
            out.append('<p class="note">Timed executions (TC-SER-01, hot, on their own windows): %s. The validated '
                       'sets returned %s.</p>' % ("; ".join(
                           timed_text(side, tm[side]) for side in SYS if side in tm), "; ".join(
                           "%s %s rows" % (NAME[side], _range(v)) for side, v in val_rows.items())))
        if rr.get("invariants"):
            out.append('<p class="note">G-17 (invariants I-1 to I-6 of the loaded data, this round): %s.</p>'
                       % _status(rr["invariants"]))
        rest, shown, first_bad = [], 0, True
        for s in sets:
            bad = s["outcome"] not in ("match", "approx")
            if bad:
                out.append(set_html(s, n_bad, open_=first_bad))
                first_bad = False
            elif full and s["test"] == "TC-VAL-01" and shown < n_sets:
                out.append(set_html(s, n_full))
                shown += 1
            else:
                rest.append(s)
        if rest:
            out.append('<details class="ev"><summary>%d more passing set(s), one row each</summary>%s</details>'
                       % (len(rest), _compact(rest)))
    a = (agree or {}).get(q)
    if a and a["repeated"]:
        out.append('<p class="note">Across rounds: %d literal value set(s) asked in more than one round; identical '
                   'answers every time: OS-OPT %d, CH %d%s.%s</p>' % (
                       a["repeated"], a["same"]["os"], a["same"]["ch"],
                       (", %d differ where the rule lets the rows differ" % a["free"]) if a["free"] else "",
                       (" " + escape("; ".join(a["differ"]))) if a["differ"] else ""))
    return "".join(out)


def query_htmls(qids, cat, rounds: list, agree: dict, full_rounds: int | None = None,
                budget: int = EV_BUDGET) -> tuple:
    """{qid: html} at the largest level that fits the budget, and the level used."""
    for level in range(len(LEVELS)):
        out = {q: query_html(q, cat.queries.get(q), rounds, agree, full_rounds, level) for q in qids}
        if sum(len(x) for x in out.values()) <= budget or level == len(LEVELS) - 1:
            if level:
                note = ('<p class="note">Answer tables are shortened so the report stays within its size limit: '
                        '%d rows per shown set, %d rows per failing set. evidence.json beside the report holds up to '
                        '%d rows per answer, and the run archive holds every row (answers-*.jsonl).</p>'
                        % (LEVELS[level][0], LEVELS[level][2], JSON_ROWS))
                out = {q: note + h for q, h in out.items()}
            return out, level
    return {}, None


def _range(v):
    v = [x for x in v if x is not None]
    if not v:
        return "-"
    return str(v[0]) if v[0] == v[-1] else "%s to %s" % (v[0], v[-1])


def table_html(pq: dict, agree: dict, link, notes: dict | None = None) -> str:
    """Item 3: the answer validation table, one row per query; link(q) gives the query's link HTML. notes:
    explanations() of the same rounds, shown under the outcomes they explain."""
    from .html import table
    rows = []
    for q in sorted(pq, key=lambda x: (x[0], len(x), x)):
        p = pq[q]
        oc = p["outcomes"]
        scored = [t for t, ok in p["scored"] if ok]
        a = agree.get(q) or {}
        rows.append([link(q), escape(str(p["rule"])), ", ".join("%s %d" % (t[3:], n) for t, n in sorted(
            p["sets"].items())), " ".join(_status(k) + " %d" % v for k, v in sorted(oc.items())) + explain_html(
                (notes or {}).get(q)),
            ("%s / %s" % (_f(p["worst"]["os"]), _f(p["worst"]["ch"]))) if any(p["worst"].values()) else "-",
            p["empty"] or "-", p["g13_fail"] or "-",
            ("%d of %d repeated sets" % (min(a["same"]["os"], a["same"]["ch"]), a["repeated"]) + (
                ", %d free" % a["free"] if a.get("free") else "")) if a.get("repeated") else "-",
            ("yes" if len(scored) == len(p["scored"]) else "%d of %d" % (len(scored), len(p["scored"]))) + (
                ": " + escape("; ".join(p["why"][:2])) if p["why"] else "")])
    return ('<p class="note">One row per query, over every validation unit shown. Worst error: the largest relative '
            'error of an approximate value against the exact reference (or of an OS-OPT top-N ranking value). '
            'Identical across rounds: literal value sets asked in more than one round whose answers were identical '
            'on both systems each time. Each query opens its evidence: the texts sent, both answers and the '
            'reason each gate passed or failed.</p><div class="sortable">' + table(
                ["query", "rule", "sets checked", "outcomes (sets)", "worst error OS-OPT / CH", "empty on both",
                 "G-13 failed", "identical across rounds", "scored"], rows) + "</div>")


# ------------------------------------------------------------------------------------------------ JSON
def json_doc(rr: dict, n_rows: int = JSON_ROWS) -> dict:
    """One round's evidence: every set with its texts, gate values, the check record and up to n_rows rows per
    answer."""
    sets = []
    for s in rr["sets"]:
        rec = dict(s["record"] or {})
        sm = rec.pop("sample", None) or []
        rec["rows_shown"] = [{"at": x["at"], "cls": "".join(c or "." for c in x["cls"]),
                              **{side: [evidence.short(v, JSON_CELL) for v in x[side]] if x[side] is not None
                                 else None for side in ("os", "ch", "ref")}} for x in sm[:n_rows]]
        sets.append(dict({k: v for k, v in s.items() if k not in ("record", "raw")}, record=rec,
                         raw=raw_meta(s.get("raw"))))
    vsets = [dict({k: v for k, v in s.items() if k != "raw"}, raw=raw_meta(s.get("raw")))
             for s in rr.get("variant_sets") or []]
    return {"about": ABOUT % n_rows, "run": rr["run"], "round": rr["round"], "rows_per_answer": n_rows,
            "invariants": rr.get("invariants"), "timed": rr.get("timed"), "sets": sets, "variant_sets": vsets}


ABOUT = ("Answer evidence (D-121): every literal set of the answer units, the texts sent, the gate values and the "
         "comparison of both answers, with the first %d rows of each answer (the run archive holds every row in "
         "answers-*.jsonl). cls: one character per column, '=' identical, '~' within tolerance, '!' different, '*' "
         "allowed to differ, '.' no counterpart.")


def part_name(rr: dict) -> str:
    return "evidence-%s-r%d.json" % (rr["run"], rr["round"])


# ------------------------------------------------------------------------------------------------ raw responses
def raw_meta(raw: dict | None) -> dict | None:
    """The raw-response record of a set without its body (the evidence JSON stays within its budget)."""
    if not raw:
        return None
    return {s: {k: v for k, v in r.items() if k in ("http_status", "bytes", "sha256", "truncated", "file")}
            for s, r in raw.items()}


def _safe(qid) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(qid))


def raw_name(qid: str) -> str:
    return "raw-%s.html" % _safe(qid)


def raw_part_name(qid: str, k: int) -> str:
    """Page k (from 1) of a query's raw responses split over several pages; the first keeps the query's page name."""
    return raw_name(qid) if k == 1 else "raw-%s-part%d.html" % (_safe(qid), k)


def raw_anchor(s: dict) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", "%s-r%s-%s%s-s%s" % (s["run"], s["round"], s["test"],
                                                              "-" + s["variant"] if s.get("variant") else "",
                                                              (s["literal_set"] or 0) + 1))


def raw_link(s: dict) -> str:
    """The set's link to its section of the query's raw-response page (raw_page, set by raw_plan), with the size of
    each body."""
    raw = s.get("raw") or {}
    sizes = ", ".join("%s %s bytes%s" % (RAW_SHORT[x], "{:,}".format(raw[x].get("bytes") or 0),
                                         " (HTTP %s)" % raw[x]["http_status"] if raw[x].get("http_status") not in
                                         (None, 200) else "") for x in RAW_SIDES if x in raw)
    return '<a href="%s#%s" target="_blank" rel="noopener">%s</a>' % (s.get("raw_page") or raw_name(s["qid"]),
                                                                     raw_anchor(s), sizes)


RAW_CSS = """
:root{--bg:#fff;--fg:#0f141a;--muted:#5f6b7a;--border:#d1d5db;--code:#f4f4f4;--os:#0072B2;--ch:#D55E00}
@media (prefers-color-scheme: dark){:root{--bg:#0f1b2a;--fg:#e9ebed;--muted:#9ba7b6;--border:#414d5c;--code:#232f3e;
--os:#56B4E9;--ch:#E69F00}}
body{margin:0;padding:16px 32px 64px;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,"Segoe UI",
Roboto,Arial,sans-serif;max-width:1200px}h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:28px 0 6px;
padding-top:10px;border-top:1px solid var(--border)}.note{color:var(--muted)}h3{font-size:13px;margin:12px 0 4px}
h3.os{border-left:3px solid var(--os);padding-left:6px}h3.ch{border-left:3px solid var(--ch);padding-left:6px}
code,pre{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;background:var(--code);border-radius:4px}
pre{padding:8px;white-space:pre-wrap;overflow-wrap:anywhere;max-height:480px;overflow:auto;margin:4px 0}
:target{outline:2px solid var(--os);outline-offset:6px}
"""


def _raw_label(x: str) -> str:
    """D-438: a side's name on the raw-response page, after the engine mode of the run being rendered: an OPTIMIZED
    run's names are RAW_NAME's, unchanged; a general-engine run's OpenSearch sides are OS-GEN's."""
    from ..systems import is_general, os_names
    return RAW_NAME[x].replace("OS-OPT", os_names()[0]) if is_general() else RAW_NAME[x]


def _raw_side(x: str, r: dict, chars: int) -> str:
    binary = r.get("encoding") != "utf-8"
    b = "" if binary else (r.get("body") or "")
    cut = not binary and (r.get("preview_cut") or len(b) > chars)
    shown = b[:chars]
    head = "%s: %s, HTTP %s, %s bytes, SHA-256 <code>%s</code>" % (
        _raw_label(x), escape(str(r.get("status"))), escape(str(r.get("http_status"))),
        "{:,}".format(r.get("bytes") or 0), escape(str(r.get("sha256"))))
    notes = []
    if binary:
        notes.append("the body is not UTF-8 text, so it is not shown: encoded, it would carry any host name or account "
                     "id in it past the redaction of this page")
    if cut:
        notes.append("the first %s characters are shown" % "{:,}".format(len(shown)))
    if r.get("truncated"):
        notes.append("the archive kept the first %s bytes" % "{:,}".format(r.get("kept") or 0))
    notes.append("the stored body: <code>%s</code> in the run archive" % escape(str(r.get("file"))))
    note = "; ".join(notes)
    return '<h3 class="%s">%s</h3><p class="note">%s.</p>%s' % (
        "os" if x.startswith("os") else "ch", head, note[:1].upper() + note[1:],
        "" if binary else "<pre>%s</pre>" % escape(shown, quote=False) if shown else '<p class="note">Empty body.</p>')


def _raw_section(s: dict, chars: int) -> str:
    lit = ", ".join("%s=%s" % (k, v) for k, v in (s.get("literals") or {}).items()
                    if k not in ("clickhouse_database", "load"))
    what = "%s on %s (not scored), set %s" % (s["test"], s["variant"], (s["literal_set"] or 0) + 1) \
        if s.get("variant") else "%s set %s" % (s["test"], (s["literal_set"] or 0) + 1)
    return '<section id="%s"><h2>%s, round %s, %s: %s</h2><p class="note">Literals: <code>%s</code></p>%s</section>' % (
        raw_anchor(s), escape(str(s["run"])), s["round"], escape(what), escape(str(s.get("outcome"))),
        escape(lit or "-"), "".join(_raw_side(x, s["raw"][x], chars) for x in RAW_SIDES if x in s["raw"]))


def _raw_doc(qid: str, secs: list, chars: int, nav: str = "") -> str:
    from ..systems import os_names
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"><title>%s raw responses</title><style>%s</style>'
            '</head><body><h1>%s: raw responses</h1><p class="note">The response body of each answer of the answer '
            'checks (TC-VAL-01, TC-VAL-02), exactly as %s and ClickHouse sent it, before any parsing: the PPL '
            '<code>schema</code>, <code>datarows</code>, <code>total</code> and <code>size</code>, the ClickHouse '
            '<code>meta</code>, <code>data</code> and <code>statistics</code>, with every value as each engine wrote '
            'it; also the OpenSearch SQL variant and the sets on an os_variants index, each with its own verdict. Up '
            'to %s characters of each body are shown here; the SHA-256 is of the whole body, and the run archive '
            'keeps the body in full up to 1 MiB. A body that is not UTF-8 text is not shown, only its size, SHA-256 '
            'and archive file.</p>%s%s</body></html>' % (
                escape(qid), RAW_CSS, escape(qid), os_names()[0], "{:,}".format(chars), nav, "".join(secs)))


def raw_page(qid: str, sets: list, chars: int = RAW_PREVIEW) -> str:
    """One query's raw responses (D-130) on one page: every literal set kept, the OS-OPT and CH body of each as the
    engine sent it, at most `chars` characters each."""
    return _raw_doc(qid, [_raw_section(s, chars) for s in sets], chars)


def _nbytes(txt: str) -> int:
    return len(txt.encode("utf-8"))


def _raw_by_query(rounds: list) -> dict:
    by = {}
    for rr in rounds:
        for s in list(rr["sets"]) + list(rr.get("variant_sets") or []):
            if s.get("raw"):
                by.setdefault(s["qid"], []).append(s)
    return by


def _raw_split(q: str, sets: list, chars: int, known, budget: int):
    """Even the shortest previews pass the budget: the sets go, in order, onto as many pages as needed, each within
    the budget (at least one set per page), each linking the others."""
    from ..redact import scrub_str
    room = budget - RAW_NAV_RESERVE - _nbytes(scrub_str(_raw_doc(q, [], chars), known))
    parts, cur, used = [], [], 0
    for s in sets:
        sec = _raw_section(s, chars)
        n = _nbytes(scrub_str(sec, known))
        if cur and used + n > room:
            parts.append(cur)
            cur, used = [], 0
        cur.append((s, sec))
        used += n
    parts.append(cur)
    names = [raw_part_name(q, k + 1) for k in range(len(parts))]
    for k, part in enumerate(parts):
        nav = ('<p class="note">The raw responses of this query are split over %d pages to stay within the size '
               'limit: %s.</p>' % (len(parts), ", ".join("<b>%d</b>" % (j + 1) if j == k else
                                                          '<a href="%s">%d</a>' % (nm, j + 1)
                                                          for j, nm in enumerate(names)))) if len(parts) > 1 else ""
        for s, _ in part:
            s["raw_page"] = names[k]
        yield names[k], scrub_str(_raw_doc(q, [sec for _, sec in part], chars, nav), known)


def _raw_pages(rounds: list, known=(), budget: int = RAW_PAGE_BUDGET):
    """(page name, html) of every raw-response page: per query the largest of RAW_LEVELS characters per body whose
    page fits the budget in UTF-8 bytes, else the smallest split over pages. Sets each set's raw_page."""
    from ..redact import scrub_str
    for q, sets in sorted(_raw_by_query(rounds).items()):
        for n in RAW_LEVELS:
            txt = scrub_str(raw_page(q, sets, n), known)
            if _nbytes(txt) <= budget:
                for s in sets:
                    s["raw_page"] = raw_name(q)
                yield raw_name(q), txt
                break
        else:
            yield from _raw_split(q, sets, RAW_LEVELS[-1], known, budget)


def raw_plan(rounds: list, known=(), budget: int = RAW_PAGE_BUDGET) -> dict:
    """Before a report is rendered: each set with kept bodies gets the page its section will be on (raw_page, which
    raw_link points at). -> {anchor: page}. write_raw writes the pages, planned the same way."""
    for _ in _raw_pages(rounds, known, budget):
        pass
    return {raw_anchor(s): s["raw_page"] for ss in _raw_by_query(rounds).values() for s in ss}


def clear_raw(out_dir: str, keep=()) -> list:
    """The raw-response pages in out_dir that are not in keep removed (pages of an earlier build). -> their names."""
    gone = []
    if not os.path.isdir(out_dir):
        return gone
    for f in sorted(os.listdir(out_dir)):
        if RAW_FILE.match(f) and f not in keep and os.path.isfile(os.path.join(out_dir, f)):
            os.remove(os.path.join(out_dir, f))
            gone.append(f)
    return gone


def write_raw(out_dir: str, rounds: list, known=(), budget: int = RAW_PAGE_BUDGET) -> list:
    """raw-<qid>.html (and its parts) beside the report for every query with kept bodies. The raw pages of an earlier
    build that this one does not have are removed, so neither the folder nor a publisher copying it serves the bodies
    of an earlier attempt. -> the file names."""
    names = []
    for name, txt in _raw_pages(rounds, known, budget):
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, name)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(txt)
        os.replace(p + ".tmp", p)
        names.append(name)
    clear_raw(out_dir, names)
    return names


def relink_raw(txt: str, where: dict) -> str:
    """Links to raw-response sections pointed at the page that holds each anchor in `where` (raw_plan): a round
    report copied beside a campaign report links the pages planned over its own rounds."""
    return RAW_LINK.sub(lambda m: 'href="%s#%s"' % (where.get(m.group(2), m.group(1)), m.group(2)), txt)


def relink_raw_files(out_dir: str, where: dict, prefix: str = "round-") -> None:
    """relink_raw over the <prefix>*.html pages in out_dir."""
    for f in sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []:
        if f.startswith(prefix) and f.endswith(".html"):
            p = os.path.join(out_dir, f)
            with open(p, encoding="utf-8") as fh:
                txt = fh.read()
            new = relink_raw(txt, where)
            if new != txt:
                with open(p + ".tmp", "w", encoding="utf-8") as fh:
                    fh.write(new)
                os.replace(p + ".tmp", p)


def write_json(out_dir: str, rounds: list, known=(), budget: int = JSON_BUDGET) -> str:
    """evidence.json (an index) and one evidence-<run>-r<round>.json per round, each with the largest of 20, 10, 5,
    0 rows per answer that fits the budget. -> the index path."""
    from ..redact import scrub
    files = []
    for rr in rounds:
        for n in (JSON_ROWS, 10, 5, 0):
            txt = json.dumps(scrub(json_doc(rr, n), known), default=str, separators=(",", ":"))
            if len(txt) <= budget or n == 0:
                break
        with open(os.path.join(out_dir, part_name(rr)), "w", encoding="utf-8") as f:
            f.write(txt)
        files.append({"run": rr["run"], "round": rr["round"], "file": part_name(rr), "rows_per_answer": n,
                      "sets": len(rr["sets"]), "bytes": len(txt)})
    p = os.path.join(out_dir, "evidence.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(scrub({"about": "Answer evidence (D-121), one file per round.", "files": files}, known), f,
                  indent=1)
    return p
