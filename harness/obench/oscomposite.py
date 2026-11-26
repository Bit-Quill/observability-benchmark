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


# `_mapping` leaves out a parameter at its default, so a schema file that spells the default out (`"index": true`
# on the ch-exact logs index's `severity.text`, D-367) would read as "index is None live".
PARAM_DEFAULTS = {"index": True, "doc_values": True, "store": False}


def with_defaults(b: dict, live: dict) -> dict:
    """The live mappings with each parameter of PARAM_DEFAULTS that a listed field of the file sets, and that the
    live field leaves out, filled in at its default. `live` is not changed."""
    fnodes = osmapping.node_map(b["mappings"]["properties"])
    out = copy.deepcopy(live or {})
    lnodes = osmapping.node_map(out.get("properties") or {})
    for path, node in fnodes.items():
        ln = lnodes.get(path)
        if not isinstance(ln, dict) or node.get("type") in (None, "object", "nested"):
            continue
        for k, v in PARAM_DEFAULTS.items():
            if k in node and k not in ln:
                ln[k] = v
    return out


def check(b: dict, live: dict, limit: int | None = None, composite: bool = False) -> dict:
    """G-22 over one index (obench.osmapping.check), with parameters left out at their default read as the default,
    and the composite format's `store: true` on text fields accepted when `composite`. Adds `composite` and
    `composite_store` (the accepted paths) to the result."""
    live = with_defaults(b, live)
    if not composite:
        return dict(osmapping.check(b, live, limit), composite=False, composite_store=[])
    cmp_live, acc = prepare(b, live)
    return dict(osmapping.check(b, cmp_live, limit), composite=True, composite_store=acc)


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
