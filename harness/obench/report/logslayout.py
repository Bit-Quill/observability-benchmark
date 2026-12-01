# SPDX-License-Identifier: Apache-2.0
"""D-299: the OS-OPT logs layout of a run in both report views: which layout the logs had (single index or one index
per day behind an alias), the objects of the daily layout (pipeline, template, alias, write index), each day index
with its documents, store and sort, the shard pre-filter threshold in effect on the domain (os-query-settings.json,
read and never set, D-345; read again before each timed unit, D-316), and the fairness statement of the daily layout.

A run from before D-299 (no `os_logs_layout` in its env and no os-query-settings.json) has no record and no section,
so its reports do not change."""
from __future__ import annotations

import json
import os
from html import escape

from .. import oslayout
from .html import fmt, table


def _rj(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def run_record(run_path: str) -> dict | None:
    from .. import oslayout
    from .envinfo import _unit
    env = _rj(os.path.join(run_path, "env.redacted.json"), {}) or _rj(os.path.join(run_path, "env.json"), {}) or {}
    if env.get("workload") == "w2":           # D-309: a W2 run reads no W1 logs index, so it has no logs layout
        return None
    conf = env.get("os_logs_layout")
    qs = _rj(os.path.join(run_path, oslayout.RECORD), None)
    if not conf and not qs:
        return None
    lay = (conf or {}).get("layout") or oslayout.DEFAULT
    from .. import osspans
    label = spans_layout = None
    if "os_spans_layout" in env:                # D-320: "logs: ch-exact daily, spans: improved"; runs before it: none
        try:
            label, spans_layout = osspans.label(env), osspans.of(env)
        except ValueError:
            pass
    enter = ((qs or {}).get("enter") or [None])[-1]
    effects = _in_effect(run_path)
    out = {"layout": lay, "name": (conf or {}).get("name"), "pre_filter": enter, "label": label,
           "spans_layout": spans_layout,
           "pre_filter_exit": ((qs or {}).get("exit") or [None])[-1],
           "pre_filter_text": oslayout.prefilter_text(enter, effects[0] if len(effects) == 1 else None)}
    if effects:
        out["pre_filter_in_effect"] = effects
        if len(effects) > 1:
            out["pre_filter_text"] += " The value in effect changed between units: %s." % "; ".join(
                "%s (%s) before %s" % (e.get("value"), e.get("source"), ", ".join(e.get("units") or [])) for e in effects)
    if lay == "daily" and out["name"]:
        out["objects"] = oslayout.object_names(out["name"])
        out["fairness"] = " ".join((oslayout.FAIRNESS, oslayout.PIPELINE_TEXT, oslayout.NEWEST_TEXT,
                                    oslayout.SEARCH_TEXT, oslayout.HELPERS_TEXT))
        a = _unit(run_path, "TC-ING-01-os")
        live = (_rj(os.path.join(a, "os-indices.json"), {}) or {}) if a else {}
        days, write = [], None
        for ix, d in sorted((live.get("indices") or {}).items()):
            srt = ((d.get("settings") or {}).get("sort") or {})
            row = {"index": ix, "docs": d.get("docs"), "store_bytes": d.get("store_bytes"), "primaries": d.get("primaries"),
                   "sort": ", ".join("%s %s" % x for x in zip(srt.get("field") or [], srt.get("order") or []))}
            if ix == out["objects"]["write"]:
                write = row
            elif oslayout.is_day_index(ix, out["name"]):
                days.append(row)
        if (write or {}).get("primaries") == 1:
            # D-319: a run from before D-319 had a 1-shard write index and the D-313 names of its pipeline and template
            out["objects"] = oslayout.object_names(out["name"], legacy=True)
        out["day_indices"], out["write_index"] = days, write
        out["loaded_here"] = bool(live)
    elif lay in oslayout.CHEXACT and out["name"]:     # D-367, D-375: one index with the ch-exact mapping
        np_ = lay in oslayout.NO_PIPELINE
        out["objects"] = {"index": out["name"], "pipeline": None if np_ else oslayout.chexact_pipeline_name(out["name"])}
        # D-375: ch-exact-np states its own storage and load difference instead of the pipeline's cost
        layout_texts = (oslayout.CHX_GEOMETRY_TEXT, oslayout.NP_FAIRNESS) if np_ else \
            (oslayout.CHX_FAIRNESS, oslayout.CHX_PIPELINE_TEXT)
        search = oslayout.CHX_SEARCH_TEXT
        if lay == oslayout.GEN:                         # D-416: the general-engine layout's own texts
            layout_texts, search = (oslayout.GEN_GEOMETRY_TEXT, oslayout.GEN_FAIRNESS), oslayout.GEN_SEARCH_TEXT
        out["fairness"] = " ".join(layout_texts + (search, oslayout.CHX_HELPERS_TEXT))
        a = _unit(run_path, "TC-ING-01-os")
        live = (_rj(os.path.join(a, "os-indices.json"), {}) or {}) if a else {}
        d = (live.get("indices") or {}).get(out["name"])
        if d:
            srt = ((d.get("settings") or {}).get("sort") or {})
            out["index"] = {"index": out["name"], "docs": d.get("docs"), "store_bytes": d.get("store_bytes"),
                            "primaries": d.get("primaries"), "sort": ", ".join(
                                "%s %s" % x for x in zip(srt.get("field") or [], srt.get("order") or []))}
        out["loaded_here"] = bool(live)
    out["ser"], out["catalog_form"] = _ser(run_path)
    return out


def _med(rec):
    m = ((rec or {}).get("summary") or {}).get("median")
    return round(m, 3) if isinstance(m, (int, float)) else None


def _ser(run_path):
    """D-315: {qid: TC-SER-01 OS-OPT hot median ms} of the run's first round, and its unscored catalog-form reading
    {qid: {median, n, errors, refused, error, text}} (a daily run; {} otherwise)."""
    from .envinfo import _unit
    a = _unit(run_path, "TC-SER-01-os")
    res = (_rj(os.path.join(a, "result.json"), {}) or {}) if a else {}
    ser = {q: _med(v) for q, v in (res.get("queries") or {}).items() if isinstance(v, dict)}
    cf = {}
    for q, v in (res.get("catalog_form") or {}).items():
        sg = v.get("single") or {}
        cf[q] = {"median": _med(v), "n": ((v.get("summary") or {}).get("n")), "errors": v.get("errors"),
                 "refused": v.get("refused"), "error": v.get("error"), "text": v.get("text"),
                 "single": {"index": sg.get("index"), "median": _med(sg), "n": (sg.get("summary") or {}).get("n"),
                            "errors": sg.get("errors"), "refused": sg.get("refused"), "error": sg.get("error"),
                            "absent": sg.get("absent")}}
    return ser, cf


def _ratio(a, b):
    return ("%.2f" % (a / b)) if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b > 0 else "n/a"


def _reason(err: str) -> str:
    """The engine's `reason` of a recorded error text (HTTP <code>: <JSON>), else the text, at most 300 characters."""
    import re
    m = re.search(r'"reason":\s*"((?:[^"\\]|\\.)*)"', str(err or ""))
    out = ("HTTP 400: " + m.group(1).replace('\\"', '"')) if m else str(err or "")
    return out[:300]


def _cf_cell(c: dict) -> str:
    if c.get("absent"):
        return escape(c["absent"])
    if c.get("refused"):
        return "catalog text refused: %s" % escape(_reason(c["refused"]))
    return fmt(c.get("median")) + ((" (%s errors: %s)" % (c["errors"], escape(str(c.get("error"))[:200])))
                                   if c.get("errors") else "")


def catalog_form_html(r: dict) -> str:
    """D-315: per query that the daily layout rewrites: its scored (rewritten) median on the daily layout, and the
    unscored catalog-form medians on the daily layout and on the single logs index, read in the same unit after the
    scored pass: the layout's effect (catalog form, daily / single) and the rewrite's effect (rewritten / catalog
    form, both daily)."""
    cf = r.get("catalog_form") or {}
    if not cf:
        return ""
    ser = r.get("ser") or {}
    rows = []
    for q in sorted(cf, key=lambda x: int("".join(c for c in x if c.isdigit()) or 0)):
        c = cf[q]
        sg = c.get("single") or {}
        ok_d = not c.get("refused") and c.get("median") is not None
        ok_s = not sg.get("refused") and not sg.get("absent") and sg.get("median") is not None
        lay = _ratio(c.get("median"), sg.get("median")) if ok_d and ok_s else (
            "n/a (catalog text refused on the daily layout)" if c.get("refused") else "n/a")
        rew = _ratio(ser.get(q), c.get("median")) if ok_d else (
            "n/a (catalog text refused on the daily layout)" if c.get("refused") else "n/a")
        rows.append([escape(q), fmt(ser.get(q)), _cf_cell(c), _cf_cell(sg), lay, rew])
    return ('<p class="note"><b>Catalog form, unscored (D-315).</b> The daily layout rewrites these texts (the newest-N '
            'sort, D-303; the attribute filter, D-314; the helper fields of a whole-row text, D-347). After the scored TC-SER-01 pass the same unit runs each of them '
            'again in its catalog text, with the same procedure (warm-up, then hot executions with literals of their '
            'own), first on the daily alias, then on the single logs index. These readings are never in the headline '
            'or a geomean. Layout effect: catalog form, daily / single. Rewrite effect: rewritten (scored) / catalog '
            'form, both on the daily layout. Hot medians in ms.</p>'
            + '<div style="overflow-x:auto">%s</div>' % table(
                ["query", "daily, rewritten (scored)", "daily, catalog form (unscored)",
                 "single index, catalog form (unscored)", "layout effect daily/single", "rewrite effect "
                 "rewritten/catalog"], rows))


def _in_effect(run_path) -> list:
    """D-316: the distinct pre-filter values in effect the timed OS-OPT units read back before they ran (latest
    attempt of each unit): [{value, source, units}]."""
    import glob
    from .envinfo import _latest_attempt
    seen = {}
    for u in sorted(glob.glob(os.path.join(run_path, "r*-*-os"))):
        a = _latest_attempt(u)
        man = _rj(os.path.join(a, "manifest.json"), {}) if a else {}
        e = (((man or {}).get("os_query_settings") or {}).get("analytics.query.pre_filter_shard_size") or {}).get(
            "in_effect")
        if e and e.get("value") is not None:
            seen.setdefault((e["value"], e.get("source")), []).append(os.path.basename(u))
    return [{"value": v, "source": s, "units": us} for (v, s), us in seen.items()]


def records(run_paths) -> dict:
    out = {}
    for p in run_paths or []:
        r = run_record(p)
        if r:
            out[os.path.basename(p.rstrip("/"))] = r
    return out


def _gb(b):
    """Decimal GB; a store under 10 MB in kB or bytes, so an empty or nearly empty index does not read 0.00 GB."""
    if not isinstance(b, (int, float)):
        return "n/a"
    if b < 10**4:
        return "%d B" % b
    return ("%.1f kB" % (b / 1e3)) if b < 10**7 else "%.2f GB" % (b / 1e9)


def html(recs: dict, concise: bool = False) -> str:
    """The section body for {run id: record}; "" when no run has a record."""
    if not recs:
        return ""
    out = []
    for rid, r in sorted(recs.items()):
        head = "<h4>%s</h4>" % escape(rid) if len(recs) > 1 else ""
        if r.get("label"):
            head += '<p class="note"><b>Layout: %s.</b></p>' % escape(r["label"])
        from .. import osspans
        if r.get("spans_layout") in osspans.IMPROVED:              # D-320, D-377: the spans field table
            from .chexact import spans_html
            head += spans_html(concise, r["spans_layout"])
        from .chexact import html as field_html
        if r["layout"] in oslayout.CHEXACT:                # D-367, D-375
            n = r.get("objects") or {}
            pipe = ('with the ingest pipeline <code>%s</code> as its default pipeline' % escape(str(n.get("pipeline")))
                    if n.get("pipeline") else "with no ingest pipeline (D-375)")
            out.append(head + '<p class="note">Logs layout: <b>one %s index</b> <code>%s</code> (D-367), '
                       'created from schemas/opensearch/%s, %s. %s</p><p class="note"><b>Pre-filter.</b> '
                       '%s</p>' % (escape(r["layout"]), escape(str(n.get("index"))),
                                   escape(oslayout.index_file(r["layout"])), pipe, escape(r.get("fairness") or ""),
                                   escape((r.get("pre_filter_text") or "") + _doc_text())))
            ix = r.get("index")
            if ix:
                if not concise:
                    out.append('<p class="note">Read right after the load (os-indices.json); the settled storage '
                               'is TC-STO-01\'s.</p>')
                out.append('<div style="overflow-x:auto">%s</div>' % table(
                    ["index", "docs", "store at the end of the load", "primary shards", "index sort"],
                    [["<code>%s</code>" % escape(ix["index"]), fmt(ix.get("docs")), _gb(ix.get("store_bytes")),
                      escape(str(ix.get("primaries"))), escape(ix.get("sort") or "none")]]))
            elif not r.get("loaded_here"):
                out.append('<p class="note">No capture of the logs index in this run (os-indices.json is written '
                           'by the run that loads the logs).</p>')
            out.append(field_html(concise, r["layout"]))    # D-313: what each system indexes
            continue
        if r["layout"] != "daily":
            out.append(head + '<p class="note">Logs layout: <b>single index</b> (one logs index, '
                              'schemas/opensearch/obench-logs-index.json). %s</p>' % escape(r.get("pre_filter_text") or ""))
            continue
        n = r["objects"]
        days = r.get("day_indices") or []
        tot_docs = sum(d.get("docs") or 0 for d in days)
        tot_store = sum(d.get("store_bytes") or 0 for d in days) + ((r.get("write_index") or {}).get("store_bytes") or 0)
        shards = sum(int(d.get("primaries") or 0) for d in days) + int((r.get("write_index") or {}).get("primaries") or 0)
        out.append(head + '<p class="note">Logs layout: <b>one index per UTC day</b> behind the alias <code>%s</code> '
                   '(D-299): ingest pipeline <code>%s</code>, index template <code>%s</code> for <code>%s</code>, '
                   'empty write index <code>%s</code>. %s</p><p class="note"><b>Pre-filter.</b> %s</p>' % (
                       escape(n["alias"]), escape(n["pipeline"]), escape(n["template"]), escape(n["pattern"]),
                       escape(n["write"]), escape(r.get("fairness") or ""),
                       escape((r.get("pre_filter_text") or "") + _doc_text())))
        if days:
            rows = [["<code>%s</code>" % escape(d["index"]), fmt(d.get("docs")), _gb(d.get("store_bytes")),
                     escape(str(d.get("primaries"))), escape(d.get("sort") or "none")] for d in days]
            w = r.get("write_index")
            if w:
                rows.append(["<code>%s</code> (write index)" % escape(w["index"]), fmt(w.get("docs")),
                             _gb(w.get("store_bytes")), escape(str(w.get("primaries"))), escape(w.get("sort") or "none")])
            rows.append(["<b>total</b> (%d day indices)" % len(days), fmt(tot_docs), _gb(tot_store), str(shards), ""])
            if not concise:
                out.append('<p class="note">Read right after the load (os-indices.json); the settled storage is '
                           'TC-STO-01\'s.</p>')
            out.append('<div style="overflow-x:auto">%s</div>' % table(
                ["index", "docs", "store at the end of the load", "primary shards", "index sort"], rows))
        elif not r.get("loaded_here"):
            out.append('<p class="note">No capture of the day indices in this run (os-indices.json is written by '
                       'the run that loads the logs).</p>')
        out.append(field_html(concise))                     # D-313: what each system indexes
        out.append(catalog_form_html(r))
    return "".join(out)


def _doc_text() -> str:
    """The note on the Optimized engine's cluster setting analytics.query.pre_filter_shard_size (oslayout.DOC_TEXT,
    after a space); nothing for a general-engine job (D-417), whose pre-filter sentence is what its records hold."""
    from .. import oslayout
    from ..systems import is_general
    return "" if is_general() else " " + oslayout.DOC_TEXT
