# SPDX-License-Identifier: Apache-2.0
"""The ClickStack text sets (D-124): queries/catalog/clickstack.yaml holds, for every catalog query with a ClickHouse
text, two texts on the ClickStack tables, each change with its reason:

  cs_mat  what ClickStack's own UI sends: HyperDX replaces a map lookup by the MATERIALIZED column whose expression it
          is (common-utils renderChartConfig.ts `fastifySQL`, applied to select, group-by and where expressions, with
          the lookup table of metadata.ts `getMaterializedColumnsLookupTable`), so the pod and namespace of a log row
          are read from `__hdx_materialized_k8s.pod.name` / `__hdx_materialized_k8s.namespace.name`; every other
          attribute is a map lookup (the traces table has no k8s materialized column);
  cs_map  map lookups only (ResourceAttributes['k8s.pod.name'], ...): no value extracted at load time is read.

Both: otel_spans / otel_spans_local -> otel_traces / otel_traces_local; ServiceName stays a column (it is one in the
OTel exporter schema too); full-text predicates on lower(Body) are unchanged (ClickStack has the same idx_lower_body);
row_id and observed_timestamp outputs are dropped (ClickStack has neither column).

The file is generated from the catalog by `python tools/clickstack_overlay.py` (`--check` in the tests), so a catalog
text change shows up as a stale overlay instead of a silently different query. This module reads it into Query
objects per layout: `layouts(cat)` -> {"obench": {qid: Query}, "cs_mat": {...}, "cs_map": {...}}.
"""
from __future__ import annotations

import copy
import os
import re

import yaml

from ..catalog import DEFAULT_DIR

PATH = os.path.join(DEFAULT_DIR, "clickstack.yaml")
SCHEMA = "obench-catalog-overlay/1"
LAYOUTS = ("cs_mat", "cs_map")
ALL_LAYOUTS = ("obench",) + LAYOUTS
DROPPED_OUTPUTS = ("row_id", "observed_timestamp")
MAT = {"K8sPodName": "`__hdx_materialized_k8s.pod.name`",
       "K8sNamespaceName": "`__hdx_materialized_k8s.namespace.name`"}
# obench column -> (ClickStack map lookup, reason); `{attrs}` = LogAttributes on logs, SpanAttributes on spans
MAP = {
    "K8sPodName": ("ResourceAttributes['k8s.pod.name']", "ClickStack has no pod column; the value is the resource "
                   "attribute k8s.pod.name (equal to the obench column on every row)"),
    "K8sNamespaceName": ("ResourceAttributes['k8s.namespace.name']", "ClickStack has no namespace column; the value is "
                         "the resource attribute k8s.namespace.name (equal on every row)"),
    "ServiceVersion": ("ResourceAttributes['service.version']", "ClickStack has no service version column; the value "
                       "is the resource attribute service.version (equal on every row)"),
    "HostName": ("ResourceAttributes['host.name']", "ClickStack has no host column; the value is the resource "
                 "attribute host.name (equal on every row)"),
    "ClusterRegion": ("ResourceAttributes['cloud.region']", "ClickStack has no region column; the value is the resource "
                      "attribute cloud.region (equal on every row)"),
    "SessionId": ("{attrs}['obench.session_id']", "the generator's session id, placed in the attribute map under its "
                  "own key (the captured span maps hold other session.id values)"),
    "UserId": ("{attrs}['obench.user_id']", "the generator's user id, placed under its own key"),
    "LogType": ("LogAttributes['logtype']", "suite Q's log attribute, placed under the name the suite Q mapping uses"),
    "HttpStatus": ("LogAttributes['http_status']", "suite Q's log attribute, placed under the name the suite Q mapping "
                   "uses ('' where the row has none, as the obench column)"),
    "HttpRoute": ("SpanAttributes['http.route']", "ClickStack has no route column; the copy put HttpRoute into the "
                  "span attribute http.route where the map lacked it ('' where neither has one, as no route matches)"),
}
TABLES = [(r"\botel_spans_local\b", "otel_traces_local"), (r"\botel_spans\b", "otel_traces")]
TABLE_REASON = "the ClickStack traces table is otel_traces (otel_traces_local on each node)"
ROW_ID_REASON = ("row_id and observed_timestamp are not returned: ClickStack has neither column; the OS-OPT and "
                 "obench answers are compared without them")


def _attrs(data: str) -> str:
    return "SpanAttributes" if data == "spans" else "LogAttributes"


def column_expr(col: str, layout: str, data: str) -> str:
    if layout == "cs_mat" and col in MAT and data in ("logs", "qlogs"):
        return MAT[col]
    return MAP[col][0].replace("{attrs}", _attrs(data))


def rewrite(text: str, layout: str, data: str) -> tuple:
    """(text, changes): a catalog CH text on the ClickStack tables. changes: [(from, to, reason)]."""
    changes = []
    for pat, rep in TABLES:
        if re.search(pat, text):
            text = re.sub(pat, rep, text)
            changes.append((pat.strip("\\b"), rep, TABLE_REASON))
    for col in MAP:
        pat = r"(?<![\w.`])%s\b" % col
        if re.search(pat, text):
            e = column_expr(col, layout, data)
            text = re.sub(pat, e.replace("\\", "\\\\"), text)
            why = MAP[col][1]
            if layout == "cs_mat" and col in MAT and data in ("logs", "qlogs"):
                why = ("ClickStack's UI reads its MATERIALIZED column %s (= ResourceAttributes[...], filled at insert) "
                       "in place of the map lookup" % MAT[col])
            changes.append((col, e, why))
    return text, changes


def _macros(cat_macros: dict, layout: str) -> dict:
    out = {}
    for k, v in cat_macros.items():
        v = re.sub(r"\s*RowId AS row_id,?", "", v)
        v = re.sub(r"ObservedTimestamp AS observed_timestamp,\s*", "", v)
        v = v.rstrip().rstrip(",")
        data = "qlogs" if k == "q_all" else "logs"
        out[k] = rewrite(v, layout, data)[0] if layout != "obench" else v
    return out


# Q40: the obench text picks each pod's sample row by argMin(..., RowId); ClickStack has no row id, so the sample is
# the smallest tuple (earliest Timestamp, then the other fields), one deterministic row of the pod in the window
Q40 = """SELECT tupleElement(r, 1) AS `@timestamp`, tupleElement(r, 2) AS severityText, tupleElement(r, 3) AS severityNumber,
       tupleElement(r, 4) AS body, tupleElement(r, 5) AS `resource.attributes.service.name`,
       tupleElement(r, 6) AS `resource.attributes.k8s.namespace.name`, pod AS `resource.attributes.k8s.pod.name`,
       tupleElement(r, 7) AS `attributes.cluster.region`, tupleElement(r, 8) AS `attributes.logtype`,
       tupleElement(r, 9) AS `attributes.http_status`, pod_total
FROM (SELECT {pod} AS pod, count() AS pod_total,
             min((Timestamp, SeverityText, SeverityNumber, Body, ServiceName, {ns}, {region},
                  {logtype}, {http_status})) AS r
      FROM otel_logs WHERE ${{t_ch}} GROUP BY pod HAVING pod_total > 1000)
ORDER BY pod_total DESC LIMIT 10
"""
Q40_REASON = ("the sample row of each pod is the smallest (Timestamp, ...) tuple instead of the row with the smallest "
              "RowId (ClickStack has no row id): still one deterministic row of that pod in the window; the rule "
              "compares (pod, pod_total) and checks that each sample row lies in the window, as for the obench text")


def generate(cat) -> dict:
    """The overlay document for a catalog (written by tools/clickstack_overlay.py)."""
    first = next(iter(cat.queries.values()))
    entries = []
    for qid, q in cat.queries.items():
        if q.extra or q.text("ch", "chsql") is None:
            continue
        src = q.text("ch", "chsql")
        ent = {"id": qid, "data": q.data}
        for lay in LAYOUTS:
            if qid == "Q40":
                f = {c: column_expr(c, lay, "qlogs") for c in ("K8sPodName", "K8sNamespaceName", "ClusterRegion",
                                                                 "LogType", "HttpStatus")}
                txt = Q40.format(pod=f["K8sPodName"], ns=f["K8sNamespaceName"], region=f["ClusterRegion"],
                                 logtype=f["LogType"], http_status=f["HttpStatus"])
                ch = [("argMin(..., RowId) AS r", "min((...)) AS r", Q40_REASON), ("RowId AS row_id", "-", ROW_ID_REASON)]
                ch += [(c, f[c], MAP[c][1] if not (lay == "cs_mat" and c in MAT) else
                        "ClickStack's UI reads its MATERIALIZED column %s in place of the map lookup" % MAT[c])
                       for c in f]
            else:
                txt, ch = rewrite(src, lay, q.data)
                if re.search(r"\$\{(l_all|q_all)\}", src):
                    ch.append(("${l_all} / ${q_all}", "the same macro on the ClickStack columns", ROW_ID_REASON))
            ent[lay] = txt
            ent[lay + "_changes"] = [{"from": a, "to": b, "reason": c} for a, b, c in ch]
        eq = equivalence_override(q)
        if eq:
            ent["equivalence"] = eq["equivalence"]
            ent["equivalence_reason"] = eq["reason"]
        if not ent["cs_mat_changes"] and not ent["cs_map_changes"]:
            ent["note"] = "unchanged: the text reads only columns the ClickStack table has under the same name"
        entries.append(ent)
    return {"schema": SCHEMA, "overlay": "clickstack", "decision": "D-124",
            "generated_by": "tools/clickstack_overlay.py from the catalog (do not edit by hand)",
            "layouts": {"cs_mat": "map lookups, with ClickStack's MATERIALIZED column where its UI uses one (pod, "
                                  "namespace of a log row)",
                        "cs_map": "map lookups only: no value extracted at load time is read"},
            "macros": {lay: _macros(first.macros, lay) for lay in LAYOUTS},
            "texts": entries}


def equivalence_override(q) -> dict | None:
    eq = copy.deepcopy(q.equivalence or {})
    why = []
    if eq.get("columns") and "row_id" in eq["columns"]:
        eq["columns"] = [c for c in eq["columns"] if c not in DROPPED_OUTPUTS]
        why.append("`columns` without row_id (ClickStack has no row id)")
    if eq.get("join_right_count"):
        t, _ = rewrite(eq["join_right_count"], "cs_map", "spans")
        if t != eq["join_right_count"]:
            eq["join_right_count"] = t
            why.append("the join's right-side count reads the ClickStack traces table")
    return {"equivalence": eq, "reason": "; ".join(why)} if why else None


# ------------------------------------------------------------------ reading
def load_doc(path: str | None = None) -> dict:
    with open(path or PATH, encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    if (doc or {}).get("schema") != SCHEMA:
        raise ValueError("%s: schema must be %s" % (path or PATH, SCHEMA))
    return doc


def layouts(cat, path: str | None = None) -> dict:
    """{layout: {qid: Query}}: "obench" = the catalog's own queries; cs_mat / cs_map = copies with the overlay's CH
    text, macros and equivalence (OS texts unchanged)."""
    doc = load_doc(path)
    out = {"obench": {q: v for q, v in cat.queries.items() if not v.extra}}
    for lay in LAYOUTS:
        m = {}
        for ent in doc["texts"]:
            base = cat.queries.get(ent["id"])
            if base is None:
                raise KeyError("overlay names %s, which the catalog does not have" % ent["id"])
            q = copy.copy(base)
            q.texts = dict(base.texts)
            q.texts[("ch", "chsql")] = ent[lay]
            q.macros = dict(base.macros, **(doc.get("macros") or {}).get(lay, {}))
            if ent.get("equivalence"):
                q.equivalence = dict(ent["equivalence"])
            q.meta = dict(base.meta, clickstack_layout=lay, clickstack_changes=ent.get(lay + "_changes") or [])
            m[ent["id"]] = q
        out[lay] = m
    return out


class LayoutCatalog:
    """A catalog view whose get() returns one layout's queries (for the serial pass, G-19 and the answer check);
    everything else is the catalog's."""

    def __init__(self, cat, queries: dict):
        self._cat, self._q = cat, queries

    def get(self, qid):
        if qid in self._q:
            return self._q[qid]
        return self._cat.get(qid)

    def __getattr__(self, k):
        return getattr(self._cat, k)
