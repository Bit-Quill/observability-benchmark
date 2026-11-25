# SPDX-License-Identifier: Apache-2.0
"""D-299: the OS-OPT logs layout of a run in both report views: which layout the logs had (single index or one index
per day behind an alias), the objects of the daily layout (pipeline, template, alias, write index), each day index
with its documents, store and sort, the shard pre-filter as the run left it (os-query-settings.json: set by the
benchmark, refused by the domain, or at its default), and the fairness statement of the daily layout.

A run from before D-299 (no `os_logs_layout` in its env and no os-query-settings.json) has no record and no section,
so its reports do not change."""
from __future__ import annotations

import json
import os
from html import escape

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
    enter = ((qs or {}).get("enter") or [None])[-1]
    out = {"layout": lay, "name": (conf or {}).get("name"), "pre_filter": enter,
           "pre_filter_exit": ((qs or {}).get("exit") or [None])[-1],
           "pre_filter_text": oslayout.prefilter_text(enter)}
    if lay == "daily" and out["name"]:
        out["objects"] = oslayout.object_names(out["name"])
        out["fairness"] = oslayout.FAIRNESS + " " + oslayout.NEWEST_TEXT + " " + oslayout.SEARCH_TEXT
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
        out["day_indices"], out["write_index"] = days, write
        out["loaded_here"] = bool(live)
    return out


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
                       escape(n["write"]), escape(r.get("fairness") or ""), escape(r.get("pre_filter_text") or "")))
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
    return "".join(out)
