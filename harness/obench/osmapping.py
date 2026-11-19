# SPDX-License-Identifier: Apache-2.0
"""The OS-OPT index bodies and the rules a loaded index's mapping must follow.

schemas/opensearch/obench-logs-index.json and obench-spans-index.json list the record fields (root `dynamic:
strict`); each attribute map is an object node with `dynamic: true`, and the `dynamic_templates` of the body map
every string value under it to keyword (`match_mapping_type: string`, so the objects that dotted keys expand into are
not matched). Only attribute keys of another type are listed (the logs body's 21 typed keys; the spans body lists
none, as OpenSearch's own trace index template does).

G-22 (`check`): after a load, every leaf of the live `_mapping` must have the type its rule gives (a listed field:
its listed type; a field under a template's path: the template's type), no field may exist that neither the file
nor a template gives, and the mapped field count must stay within `index.mapping.total_fields.limit`.
"""
from __future__ import annotations

import fnmatch
import json
from pathlib import Path

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas" / "opensearch"
FILES = {"logs": "obench-logs-index.json", "spans": "obench-spans-index.json"}
TOTAL_FIELDS_DEFAULT = 1000
_BODIES = {}


def body(signal: str) -> dict:
    """The index body of one signal, as written in its schema file (a fresh copy)."""
    if signal not in _BODIES:
        _BODIES[signal] = (SCHEMA_DIR / FILES[signal]).read_text()
    return json.loads(_BODIES[signal])


def leaves(props: dict, pre: str = "") -> dict:
    """{dotted path: type} of every leaf field of a `properties` tree (written with dotted names or as objects:
    both give the same paths). Object and nested nodes are not leaves; their children are. Multi-fields
    (`fields`) are not listed."""
    out = {}
    for k, v in (props or {}).items():
        path = pre + k
        t = v.get("type")
        if t in (None, "object", "nested"):
            out.update(leaves(v.get("properties") or {}, path + "."))
        else:
            out[path] = t
    return out


def nodes(props: dict) -> int:
    """The number of mapped fields as OpenSearch counts them for `index.mapping.total_fields.limit`: every object
    and leaf node and every multi-field."""
    n = 0
    for v in (props or {}).values():
        n += 1 + len(v.get("fields") or {})
        n += nodes(v.get("properties") or {})
    return n


def templates(b: dict) -> list:
    """[(name, path_match, match_mapping_type, mapping type)] of a body's dynamic templates, in order."""
    out = []
    for t in (b.get("mappings") or {}).get("dynamic_templates") or []:
        (name, spec), = t.items()
        out.append((name, spec.get("path_match"), spec.get("match_mapping_type"),
                    (spec.get("mapping") or {}).get("type")))
    return out


def dynamic_paths(b: dict) -> list:
    """The object paths whose children are added at load time (`dynamic: true`) in a body."""
    out = []

    def walk(props, pre):
        for k, v in (props or {}).items():
            if str(v.get("dynamic")).lower() == "true":
                out.append(pre + k)
            walk(v.get("properties") or {}, pre + k + ".")
    walk((b.get("mappings") or {}).get("properties"), "")
    return out


def listed_types(signal: str) -> dict:
    """{dotted path: type} of the fields the schema file lists (the typed attribute keys among them)."""
    return leaves(body(signal)["mappings"]["properties"])


def rule(path: str, b: dict, listed: dict | None = None) -> str | None:
    """The type a field at `path` must have: its listed type, else the first template whose path matches, else None
    (no rule gives the field)."""
    listed = leaves(b["mappings"]["properties"]) if listed is None else listed
    if path in listed:
        return listed[path]
    for _, pm, _mt, typ in templates(b):
        if pm and fnmatch.fnmatchcase(path, pm):
            return typ
    return None


def check(b: dict, live: dict, limit: int | None = None) -> dict:
    """G-22 over one index: `b` the schema file's body, `live` the index's live `mappings` ({dynamic_templates,
    properties}). -> {ok, problems, fields {path: type}, field_count, limit, templated, listed}."""
    listed = leaves(b["mappings"]["properties"])
    got = leaves((live or {}).get("properties") or {})
    problems = []
    if not got:
        problems.append("the live mapping has no fields")
    templated = 0
    for path, typ in sorted(got.items()):
        want = rule(path, b, listed)
        if want is None:
            problems.append("%s (%s): neither the schema file nor a template gives this field" % (path, typ))
        elif want != typ:
            problems.append("%s: %s, its rule gives %s" % (path, typ, want))
        if path not in listed:
            templated += 1
    want_t, live_t = templates(b), templates({"mappings": live or {}})
    if want_t != live_t:
        problems.append("dynamic templates differ from the schema file: %s" % json.dumps(live_t)[:300])
    n = nodes((live or {}).get("properties") or {})
    lim = int(limit or TOTAL_FIELDS_DEFAULT)
    if n > lim:
        problems.append("%d mapped fields, above index.mapping.total_fields.limit %d" % (n, lim))
    return {"ok": not problems, "problems": problems, "fields": got, "field_count": n, "limit": lim,
            "templated": templated, "listed_present": sum(1 for p in got if p in listed),
            "listed_absent": sorted(p for p in listed if p not in got)}
