# SPDX-License-Identifier: Apache-2.0
"""G-22 on an index of the composite data format (D-357).

An OpenSearch index with `index.pluggable.dataformat: composite` (Parquet primary, Lucene secondary) sets
`store: true` on every `text` field by itself, also where the schema file does not ask for it: on a top-level text
field (the daily logs index's `body`) and on a text multi-field (the Improved spans index's `span_name.text`). G-22
(obench.osmapping.check) compares a field's own parameters one way (the file's against the live ones), so a top-level
extra `store` passes there; multi-fields are compared whole, so the same `store` on a multi-field fails.

`prepare` gives obench.osmapping.check the live mapping with exactly that one difference taken out of each listed
field's multi-fields: a live `store: true` on a `text` multi-field whose namesake in the file sets no `store`, and
only when the field's multi-fields are then equal to the file's (a field with any other difference keeps its live
multi-fields, so the problem G-22 reports shows them as they are). It returns the paths it accepted, the
top-level text fields with that `store` among them. Everything else is left to osmapping.check, unchanged; this
module is not read by obench.loaders.prebuilt.code_hash(), so the pre-built bodies stay valid.

D-371 (every index, composite or not): `GET /<index>/_mapping` leaves out a field parameter set to its default, so
a schema file that writes `"index": true` (the ch-exact layout's `severity.text`, D-367) reads `index` as absent live.
`with_defaults` gives obench.osmapping.check a live mapping with `index: true` filled in on each such field, and names
the paths; any other value (`index: false` live, or a file's `index: false`) is compared as before.
"""
from __future__ import annotations

import copy
import glob
import json
import os

from . import osmapping

FORMAT_KEY = "index.pluggable.dataformat"


def is_composite(settings: dict) -> bool:
    """True when an index's `_settings?include_defaults=true&flat_settings=true` entry ({settings, defaults}) names
    the composite data format."""
    st = settings or {}
    v = (st.get("settings") or {}).get(FORMAT_KEY) or (st.get("defaults") or {}).get(FORMAT_KEY)
    return str(v or "").lower() == "composite"


def _stored(node) -> bool:
    return isinstance(node, dict) and node.get("type") == "text" and str(node.get("store")).lower() == "true"


def prepare(b: dict, live: dict) -> tuple:
    """-> (the live mappings G-22 compares, [accepted paths]). `b` the schema file's body, `live` the index's live
    `mappings`. A multi-field path is `<field>.<name>`. `live` is not changed."""
    fnodes = osmapping.node_map(b["mappings"]["properties"])
    out = copy.deepcopy(live or {})
    lnodes = osmapping.node_map(out.get("properties") or {})
    acc = []
    for path, node in sorted(fnodes.items()):
        ln = lnodes.get(path)
        if node.get("type") in (None, "object", "nested") or not isinstance(ln, dict):
            continue
        if node.get("type") == "text" and ln.get("type") == "text" and "store" not in node and _stored(ln):
            acc.append(path)
        want, have = node.get("fields") or {}, ln.get("fields") or {}
        took, fields = [], {}
        for name, sub in have.items():
            mine = want.get(name)
            if _stored(sub) and isinstance(mine, dict) and "store" not in mine:
                sub = {k: v for k, v in sub.items() if k != "store"}
                took.append("%s.%s" % (path, name))
            fields[name] = sub
        if took and json.dumps(fields, sort_keys=True).lower() == json.dumps(want, sort_keys=True).lower():
            ln["fields"] = fields
            acc += took
    return out, sorted(acc)


def with_defaults(b: dict, live: dict) -> tuple:
    """D-371: -> (a copy of the live mappings with `index: true` on each field whose schema file rule sets `index` true
    and whose live mapping leaves `index` out, [those paths]). `live` is not changed."""
    fnodes = osmapping.node_map(b["mappings"]["properties"])
    out = copy.deepcopy(live or {})
    lnodes = osmapping.node_map(out.get("properties") or {})
    paths = []
    for path, node in sorted(fnodes.items()):
        ln = lnodes.get(path)
        if isinstance(ln, dict) and str(node.get("index")).lower() == "true" and "index" not in ln:
            ln["index"] = node["index"]
            paths.append(path)
    return out, paths


# D-380: parameters whose default is true on every field type that has them. The live mapping repeats only the
# parameters an index was created with, so a field whose rule leaves one out must not show it live with another value.
# (Kept here, not in obench.osmapping, whose code is in the pre-built bodies' code hash.)
DEFAULT_TRUE = ("index", "doc_values")


def field_default_problems(path: str, rule: dict | None, live_node: dict) -> list:
    """D-380, D-402: the texts for one field whose rule leaves `index` or `doc_values` at its default (true) and whose
    live mapping has another value (shared by G-22 and the environment report)."""
    out = []
    for k in DEFAULT_TRUE:
        if k not in (rule or {}) and k in (live_node or {}) and osmapping._norm(live_node[k]) != "true":
            out.append("%s: %s is %s live, its rule leaves the default (true)" % (path, k, live_node[k]))
    return out


def default_problems(b: dict, live: dict) -> list:
    """D-380: one text per live field with `index` or `doc_values` other than true where its rule (the file's field or
    the dynamic template that maps it) leaves the parameter out."""
    listed = osmapping.leaves(b["mappings"]["properties"])
    fnodes = osmapping.node_map(b["mappings"]["properties"])
    lnodes = osmapping.node_map((live or {}).get("properties") or {})
    out = []
    for path in sorted(osmapping.leaves((live or {}).get("properties") or {})):
        rule = osmapping._params(fnodes[path]) if path in listed else osmapping._template_params(path, b)
        out += field_default_problems(path, rule, lnodes.get(path) or {})
    return out


def check(b: dict, live: dict, limit: int | None = None, composite: bool = False) -> dict:
    """G-22 over one index (obench.osmapping.check), with the composite format's `store: true` on text fields
    accepted when `composite`. Adds `composite` and `composite_store` (the accepted paths) to the result, and
    `defaults` (D-371: the paths whose `index: true` the live mapping leaves out as OpenSearch's default)."""
    live, dflt = with_defaults(b, live)
    changed = default_problems(b, live)                  # D-380
    if not composite:
        r = dict(osmapping.check(b, live, limit), composite=False, composite_store=[], defaults=dflt)
    else:
        cmp_live, acc = prepare(b, live)
        r = dict(osmapping.check(b, cmp_live, limit), composite=True, composite_store=acc, defaults=dflt)
    if changed:
        r["problems"] = r["problems"] + changed
        r["ok"] = False
    return r


def line(idx: str, paths: list) -> str:
    """The plain-words line of the `store: true` that G-22 accepted on one index."""
    return "%s: store: true on %s, set by the composite data format (accepted)" % (idx, ", ".join(paths))


def accepted_of(ad: str) -> list:
    """The differences G-22 accepted in a load unit attempt: the `accepted` lines of its mapping-check.json and of
    its per-system variants (mapping-check-*.json); [] when none or no readable file."""
    out = []
    for p in [os.path.join(ad, "mapping-check.json")] + sorted(glob.glob(os.path.join(ad, "mapping-check-*.json"))):
        try:
            with open(p, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict):
            out += [str(x) for x in (doc.get("accepted") or []) if x]
    return out
