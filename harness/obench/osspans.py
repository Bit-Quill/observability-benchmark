# SPDX-License-Identifier: Apache-2.0
"""The OS-OPT spans layout of a run (D-320): `current` (the default: schemas/opensearch/obench-spans-index.json, every
run before D-320) or `improved` (schemas/opensearch/improved/obench-spans-improved-index.json, the "Improved" spans
index of the next-round document: the index set of ClickStack's `otel_traces` table).

The Improved index, used as its file gives it except for names:
  - the composite Parquet + Lucene format, 6 shards, no replicas, the sort [service_name, span_name, timestamp];
  - Parquet ZSTD level 3 for the whole index and a per-field ZSTD list of 20 fields;
  - `index: false` on every keyword ClickHouse does not index (span_id, parent_span_id, trace_state, span_name,
    span_kind, service_name, status_code, status_message, scope_name, scope_version, events.name, the string
    attributes), `trace_id` and `resource_attributes.rum.sessionId` indexed (ClickHouse's idx_trace_id and
    idx_rum_session_id), `span_name.text` with the `ch_split_non_alpha` analyzer (idx_lower_span_name);
  - four `multi_value` keyword arrays, `resource_attr_keys`, `resource_attr_items`, `span_attr_keys`,
    `span_attr_items` (the values of ClickHouse's mapKeys(...) and *AttributeItems text indexes), written by
  - the ingest pipeline `<spans>-improved` (obench-spans-improved-pipeline.json; the file names it `ch-exact-spans`):
    the logs pipeline's attribute script (obench.oslayout) with the maps resource_attributes and span_attributes;
  - both index caches false in the file.

D-377: `improved-np` is the Improved layout with no ingest pipeline, indexing only the fields the queries filter on:
the index is created from schemas/opensearch/improved/obench-spans-improved-np-index.json (the Improved file without
`index.default_pipeline`, with no `span_name.text` and `resource_attributes.rum.sessionId` not indexed;
D-404: `span_attributes.http.route` is listed with `index: false`, because an indexed filter field makes the scan take
a Lucene path that loses the time-range pruning),
and no pipeline is created. The four attribute key and item arrays stay in the
mapping and stay empty. The query texts are the Improved layout's.

A run selects it with env `os_spans_layout` {layout: improved | improved-np, name: <index> | absent}; the campaign engine writes it
from the job's `params.os_spans_layout`. The spans index name is `name` when given (obench.env.names; a job that loads
the Improved spans beside the current spans index), else the run's; the pipeline is created before the index and
removed after it. obench.loaders.prebuilt.code_hash() reads neither file.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

LAYOUTS = ("current", "improved", "improved-np", "improved-gen")
DEFAULT = "current"
# D-377: the layouts created from an Improved spans index file, and the file of each
IMPROVED = ("improved", "improved-np", "improved-gen")
INDEX_FILES = {"improved": "obench-spans-improved-index.json", "improved-np": "obench-spans-improved-np-index.json"}
# D-416: improved-gen, the improved-np mapping for a general-engine domain (obench.genlayout), in schemas/opensearch/gen/
GEN = "improved-gen"
GEN_INDEX = "gen/obench-spans-gen-index.json"
NO_PIPELINE = ("improved-np", "improved-gen")


def index_file(layout: str) -> str:
    """The schema file an Improved layout creates its spans index from, relative to schemas/opensearch."""
    return GEN_INDEX if layout == GEN else "improved/" + INDEX_FILES[layout]
DIR = Path(__file__).resolve().parents[2] / "schemas" / "opensearch" / "improved"
FILES = {"index": "obench-spans-improved-index.json", "pipeline": "obench-spans-improved-pipeline.json"}
ATTR_MAPS = (("resource_attributes", "resource_attr_keys", "resource_attr_items"),
             ("span_attributes", "span_attr_keys", "span_attr_items"))
LABELS = {"current": "spans: current", "improved": "spans: improved", "improved-np": "spans: improved, no pipeline",
          "improved-gen": "spans: improved, general engine, every field indexed"}
# D-387: what the improved-np spans index does not index that ClickHouse does, and the reverse (the summary page)
NP_FAIRNESS = (
    "The improved-np spans layout runs no ingest pipeline (D-377): the four attribute key and item arrays are in the "
    "mapping but stay empty, while ClickHouse keeps its attribute key and item text indexes; span_name has no text "
    "sub-field and resource_attributes.rum.sessionId is not indexed, while ClickHouse keeps idx_lower_span_name and "
    "idx_rum_session_id; no query reads any of these on either system. span_attributes.http.route is not indexed "
    "(D-404): the OS-OPT texts filter it as a Parquet column, which keeps the scan's time-range pruning, while "
    "ClickHouse filters the route through its SpanAttributeItems text index.")


def of(env: dict) -> str:
    c = (env or {}).get("os_spans_layout") or {}
    if not isinstance(c, dict):
        raise ValueError("os_spans_layout must be a mapping, got %r" % (c,))
    lay = c.get("layout") or DEFAULT
    if lay not in LAYOUTS:
        raise ValueError("unknown spans layout %r (one of %s)" % (lay, ", ".join(LAYOUTS)))
    return lay


def is_improved(env: dict) -> bool:
    """The spans index comes from an Improved index file (`improved` or `improved-np`, D-377)."""
    return of(env) in IMPROVED


def has_pipeline(env: dict) -> bool:
    """D-377: the Improved layout runs the attribute pipeline; improved-np runs none."""
    return of(env) == "improved"


def spans_name(env: dict) -> str | None:
    """The spans index name a run with the Improved layout gives in `os_spans_layout.name` (a job that loads the
    Improved spans beside the current spans index), or None (the run's own spans name)."""
    import re
    if not is_improved(env):
        return None
    n = ((env or {}).get("os_spans_layout") or {}).get("name")
    if n is None:
        return None
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", str(n)):
        raise ValueError("os_spans_layout.name must be a lower-case index name, got %r" % (n,))
    return str(n)


def pipeline_name(spans: str) -> str:
    return spans + "-improved"


def _file(kind: str, spans: str, layout: str = "improved") -> dict:
    if kind == "index" and layout == GEN:             # D-416
        return json.loads((DIR.parent / GEN_INDEX).read_text().replace("{spans}", spans))
    f = INDEX_FILES[layout] if kind == "index" else FILES[kind]
    return json.loads((DIR / f).read_text().replace("{spans}", spans))


def index_file_body(spans: str, layout: str = "improved") -> dict:
    return _file("index", spans, layout)


def pipeline_body(spans: str) -> dict:
    return _file("pipeline", spans)


def label(env: dict) -> str:
    """Both views' layout label, e.g. `logs: ch-exact daily, spans: improved` (D-320)."""
    from . import oslayout
    lg = {"daily": "logs: ch-exact daily", "ch-exact": "logs: ch-exact single",
          "ch-exact-np": "logs: ch-exact single, no pipeline",
          "ch-exact-gen": "logs: ch-exact single, general engine, every field indexed"}.get(oslayout.of(env), "logs: single")
    return "%s, %s" % (lg, LABELS[of(env)])


def attr_lists(doc: dict) -> dict:
    """The pipeline's script on one spans document: the keys and `key=value` items of every non-null leaf of
    resource_attributes and span_attributes (a nested map's keys joined with `.`); nothing for a missing or empty map.
    Compare as multisets (the engine's map order is its own)."""
    from .oslayout import _java_str
    out = {}
    for field, kf, itf in ATTR_MAPS:
        attrs = doc.get(field) if isinstance(doc, dict) else None
        if not isinstance(attrs, dict):
            continue
        keys, items, stack = [], [], [("", attrs)]
        while stack:
            prefix, obj = stack.pop()
            for k, v in obj.items():
                key = k if prefix == "" else prefix + "." + k
                if isinstance(v, dict):
                    stack.append((key, v))
                elif v is not None:
                    keys.append(key)
                    items.append(key + "=" + _java_str(v))
        if keys:
            out[kf], out[itf] = keys, items
    return out


def simulate_check(o, spans: str, docs: list) -> dict:
    """The live `_simulate` test of `<spans>-improved`: each document's four arrays against attr_lists, as multisets.
    -> {ok, http, docs: [{ok, arrays_equal, error}]}."""
    code, j = o.json("POST", "/_ingest/pipeline/%s/_simulate" % pipeline_name(spans),
                     {"docs": [{"_index": spans, "_source": d} for d in docs]}, timeout_s=120)
    out, ok = [], code == 200
    for d, r in zip(docs, ((j or {}).get("docs") or []) if isinstance(j, dict) else []):
        src = ((r or {}).get("doc") or {}).get("_source") or {}
        want = attr_lists(d)
        got = {k: src.get(k) for f in ATTR_MAPS for k in f[1:] if src.get(k) is not None}
        rec = {"arrays_equal": {k: sorted(v) for k, v in got.items()} == {k: sorted(v) for k, v in want.items()},
               "error": json.dumps((r or {}).get("error"))[:300] if (r or {}).get("error") else None}
        rec["ok"] = rec["arrays_equal"] and not rec["error"]
        if not rec["arrays_equal"]:
            rec["arrays"], rec["want_arrays"] = got, want
        ok = ok and rec["ok"]
        out.append(rec)
    return {"ok": ok and len(out) == len(docs), "http": code, "docs": out}


def ensure_pipeline(o, spans: str) -> int:
    code, j = o.json("PUT", "/_ingest/pipeline/%s" % pipeline_name(spans), pipeline_body(spans), timeout_s=120)
    if not (isinstance(code, int) and 200 <= code < 300):
        raise RuntimeError("Improved spans pipeline %s: HTTP %s %s" % (pipeline_name(spans), code, json.dumps(j)[:800]))
    return code


def drop_pipeline(o, spans: str) -> int:
    return o.json("DELETE", "/_ingest/pipeline/%s" % pipeline_name(spans), timeout_s=120)[0]


def pipeline_status(o, spans: str) -> str:
    """D-249 for the pipeline of a reused Improved spans index: same | differs | absent."""
    n = pipeline_name(spans)
    code, j = o.json("GET", "/_ingest/pipeline/%s" % n, timeout_s=120)
    if code == 404:
        return "absent"
    live = (j or {}).get(n) if isinstance(j, dict) else None
    return "same" if code == 200 and (live or {}).get("processors") == pipeline_body(spans)["processors"] else "differs"


def body(spans: str, layout: str = "improved") -> dict:
    return copy.deepcopy(index_file_body(spans, layout))


# D-416: the improved-gen layout's text (the improved-np text states index: false and Parquet columns)
GEN_FAIRNESS = (
    "The improved-gen spans layout is the improved-np mapping on a general-engine domain with every field indexed "
    "(D-416): the same fields, types and index sort, no composite or Parquet settings (Lucene, index.codec "
    "best_compression). The four attribute key and item arrays are mapped and indexed but stay empty, as there is no "
    "ingest pipeline, while ClickHouse keeps its attribute key and item text indexes; span_name has no text "
    "sub-field; resource_attributes.rum.sessionId, span_attributes.http.route and every other attribute key are "
    "indexed.")
