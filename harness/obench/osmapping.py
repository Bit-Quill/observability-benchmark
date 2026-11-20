# SPDX-License-Identifier: Apache-2.0
"""The OS-OPT index bodies and the rules a loaded index's mapping must follow.

schemas/opensearch/obench-logs-index.json and obench-spans-index.json list the record fields (root `dynamic:
strict`); each attribute map is an object node with `dynamic: true` and `disable_objects: true`, so every captured
key, dotted or not, is one flat field under the map (D-163), and the `dynamic_templates` of the body map every string
value under it to keyword (`match_mapping_type: string`). The attribute keys of another type are listed: every int,
double and bool key of the seed's type table, declared before ingest (`typed_summary` gives their counts); every
string key is discovered at load and mapped by the keyword template. A path is
`<map>.<key>` with the key as captured, whether the field is flat (`disable_objects`) or nested objects.

Two layouts of the bodies (D-164), selected per dataset (`layout_of`): `typed`, the bodies above, for a dataset
whose manifest carries the seed's `attribute_types` (every int, double or bool key of the table listed with its type);
`legacy`, schemas/opensearch/legacy/ (the bodies before D-164: string values but the logs body's 21 listed keys), for
a dataset without (seed v3 datasets, whose remapped identifier keys hold hex strings). `types_check` compares a
manifest's table with the typed bodies before ingest.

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
LAYOUTS = {"typed": SCHEMA_DIR, "legacy": SCHEMA_DIR / "legacy"}
TOTAL_FIELDS_DEFAULT = 1000
_BODIES = {}
# the attribute maps of each body and the seed type-table map each holds (D-164)
ATTR_MAPS = {"logs": {"resource.attributes": "resource_attributes", "attributes": "log_attributes"},
             "spans": {"resource_attributes": "resource_attributes", "span_attributes": "span_attributes",
                       "events.attributes": "event_attributes"}}
OS_TYPE = {"int": "long", "double": "double", "bool": "boolean"}


def body(signal: str, layout: str = "typed") -> dict:
    """The index body of one signal in one layout, as written in its schema file (a fresh copy)."""
    if (layout, signal) not in _BODIES:
        _BODIES[(layout, signal)] = (LAYOUTS[layout] / FILES[signal]).read_text()
    return json.loads(_BODIES[(layout, signal)])


def layout_of(manifest: dict | None) -> str:
    """`typed` for a dataset manifest that carries `attribute_types`, else `legacy` (D-164)."""
    return "typed" if (manifest or {}).get("attribute_types") is not None else "legacy"


def _manifest(ds: dict) -> dict | None:
    if ds.get("manifest_doc") is not None:
        return ds["manifest_doc"]
    p = ds.get("manifest")
    if isinstance(p, dict):
        return p
    if p and Path(p).exists():
        return json.loads(Path(p).read_text())
    return None


def env_layout(env: dict) -> str | None:
    """The layout of a run: `os_attr_layout` when the env sets it (obench.prepare does), else the one its datasets'
    manifests give; None when the env names no readable dataset. Raises when the datasets need both layouts (one
    run's indexes have one layout)."""
    if (env or {}).get("os_attr_layout"):
        return env["os_attr_layout"]
    got = {layout_of(m) for m in (_manifest(d or {}) for d in ((env or {}).get("datasets") or {}).values())
           if m is not None}
    if len(got) > 1:
        raise RuntimeError("the run's datasets need both index layouts (typed and legacy, D-164): %s"
                           % sorted(got))
    return got.pop() if got else None


def run_layout(env: dict) -> str:
    """The layout of a run (env_layout) for a path that writes or checks the run's data: raises when the env names
    none or an unknown one, so no document or body is built for a layout the run's indexes do not have."""
    lay = env_layout(env)
    if lay is None:
        raise RuntimeError("the run names no index layout (env os_attr_layout or a readable dataset manifest, D-164)")
    if lay not in LAYOUTS:
        raise RuntimeError("unknown index layout %r (one of %s)" % (lay, sorted(LAYOUTS)))
    return lay


def typed_attr_fields(signal: str, layout: str = "typed") -> dict:
    """{map: {key: type}} of the attribute keys a body lists, per attribute map."""
    nm = node_map(body(signal, layout)["mappings"]["properties"])
    return {m: {k: v.get("type") for k, v in ((nm.get(m) or {}).get("properties") or {}).items()}
            for m in ATTR_MAPS[signal]}


LABELS = {"resource.attributes": "resource", "attributes": "log", "resource_attributes": "resource",
          "span_attributes": "span", "events.attributes": "event"}


def typed_summary(signal: str, layout: str = "typed") -> str:
    """The typed attribute keys a body declares, per map, e.g. `3 resource + 25 log keys` (`no attribute key` when
    it lists none)."""
    parts = ["%d %s" % (len(v), LABELS[m]) for m, v in typed_attr_fields(signal, layout).items() if v]
    return (" + ".join(parts) + " keys") if parts else "no attribute key"


def types_check(manifest: dict, signal: str, layout: str) -> list:
    """Before ingest (D-164): the problems between a dataset's `attribute_types` and the body it loads into. A typed
    body must list exactly the table's int, double and bool keys of each map with their types; a dataset without a
    table must load into the legacy body; a table must not load into the legacy body."""
    t = (manifest or {}).get("attribute_types")
    if t is None:
        return [] if layout == "legacy" else ["%s: the dataset has no attribute_types; the typed body needs them"
                                              % signal]
    if layout != "typed":
        return ["%s: the dataset carries attribute_types; the %s body does not take them" % (signal, layout)]
    out = []
    listed = typed_attr_fields(signal, layout)
    for m, tm in ATTR_MAPS[signal].items():
        want = {k: OS_TYPE[v] for k, v in ((t.get("types") or {}).get(tm) or {}).items() if v in OS_TYPE}
        have = listed.get(m) or {}
        for k in sorted(set(want) | set(have)):
            if want.get(k) != have.get(k):
                out.append("%s.%s: %s in the dataset's attribute_types, %s in the body" % (
                    m, k, want.get(k) or "string", have.get(k) or "not listed"))
    return out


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


def listed_types(signal: str, layout: str = "typed") -> dict:
    """{dotted path: type} of the fields the schema file lists (the typed attribute keys among them)."""
    return leaves(body(signal, layout)["mappings"]["properties"])


def rule(path: str, b: dict, listed: dict | None = None) -> str | None:
    """The type a field at `path` must have: its listed type, else the type of the string template whose path matches
    (keyword), else None (no rule gives the field). D-164: the typed templates of a map (long, double, boolean) are a
    safety net only. The loader writes every key the type table types int, double or bool as a listed field and
    every other key as a string, so an unlisted field of a template's non-string type means a value was written
    with a type the table does not give its key, and G-22 fails it."""
    listed = leaves(b["mappings"]["properties"]) if listed is None else listed
    if path in listed:
        return listed[path]
    cands = [(mt, typ) for _, pm, mt, typ in templates(b) if pm and fnmatch.fnmatchcase(path, pm)]
    if not cands:
        return None
    return next((typ for mt, typ in cands if mt == "string"), cands[0][1])


STRUCTURAL = ("type", "fields", "properties", "dynamic", "disable_objects")


def node_map(props: dict, pre: str = "") -> dict:
    """{dotted path: node} of every node of a `properties` tree, objects included (dotted names and object form give
    the same paths)."""
    out = {}
    for k, v in (props or {}).items():
        path = pre + k
        out[path] = v
        out.update(node_map(v.get("properties") or {}, path + "."))
    return out


def _kind(node: dict) -> str:
    t = node.get("type")
    return "nested" if t == "nested" else ("object" if t in (None, "object") else "leaf")


def _norm(v):
    return json.dumps(v, sort_keys=True).lower() if isinstance(v, (dict, list)) else str(v).lower()


def _params(node: dict) -> dict:
    return {k: v for k, v in (node or {}).items() if k not in STRUCTURAL}


def _template_params(path: str, b: dict) -> dict | None:
    """The mapping parameters of the template that gives a templated field (the string one, D-164)."""
    found = None
    for t in (b.get("mappings") or {}).get("dynamic_templates") or []:
        (_name, spec), = t.items()
        if spec.get("path_match") and fnmatch.fnmatchcase(path, spec["path_match"]):
            p = _params(spec.get("mapping") or {})
            if spec.get("match_mapping_type") == "string":
                return p
            found = p if found is None else found
    return found


def check(b: dict, live: dict, limit: int | None = None) -> dict:
    """G-22 over one index: `b` the schema file's body, `live` the index's live `mappings` ({dynamic_templates,
    properties}). -> {ok, problems, fields {path: type}, field_count, limit, templated, listed}. A problem: a live
    field of a type its rule does not give or that no rule gives; a listed field missing live; an object node of the
    file that is live of another kind (object, nested), another `dynamic` or another `disable_objects` (D-163); a
    listed field whose multi-fields differ; a mapping parameter the file or a template sets (ignore_above, store,
    ...) that differs live; other templates; more fields than `index.mapping.total_fields.limit` (D-162)."""
    listed = leaves(b["mappings"]["properties"])
    got = leaves((live or {}).get("properties") or {})
    fnodes = node_map(b["mappings"]["properties"])
    lnodes = node_map((live or {}).get("properties") or {})
    problems = []
    if not got:
        problems.append("the live mapping has no fields")
    if live and _norm(b["mappings"].get("dynamic", "true")) != _norm((live or {}).get("dynamic", "true")):
        problems.append("root dynamic: %s live, %s in the schema file" % (live.get("dynamic", "true"),
                                                                           b["mappings"].get("dynamic", "true")))
    templated = 0
    for path, typ in sorted(got.items()):
        want = rule(path, b, listed)
        if want is None:
            problems.append("%s (%s): neither the schema file nor a template gives this field" % (path, typ))
        elif want != typ:
            problems.append("%s: %s, its rule gives %s" % (path, typ, want))
        want_p = _params(fnodes[path]) if path in listed else _template_params(path, b)
        for k, v in sorted((want_p or {}).items()):
            if _norm(v) != _norm((lnodes.get(path) or {}).get(k)):
                problems.append("%s: %s is %s live, %s in its rule" % (path, k, (lnodes.get(path) or {}).get(k), v))
        if path not in listed:
            templated += 1
    for path in sorted(p for p in listed if p not in got):
        problems.append("%s: listed in the schema file, missing from the live mapping" % path)
    for path, node in sorted(fnodes.items()):
        if _kind(node) == "leaf":
            if path in lnodes and _norm(node.get("fields") or {}) != _norm(lnodes[path].get("fields") or {}):
                problems.append("%s: multi-fields %s live, %s in the schema file" % (
                    path, json.dumps(lnodes[path].get("fields") or {}), json.dumps(node.get("fields") or {})))
            continue
        ln = lnodes.get(path)
        if ln is None:
            problems.append("%s: object node of the schema file missing from the live mapping" % path)
            continue
        if _kind(ln) != _kind(node):
            problems.append("%s: %s live, %s in the schema file" % (path, _kind(ln), _kind(node)))
        if "dynamic" in node and _norm(node["dynamic"]) != _norm(ln.get("dynamic", "true")):
            problems.append("%s: dynamic %s live, %s in the schema file" % (path, ln.get("dynamic", "true"),
                                                                             node["dynamic"]))
        if _norm(node.get("disable_objects", False)) != _norm(ln.get("disable_objects", False)):
            problems.append("%s: disable_objects %s live, %s in the schema file" % (
                path, ln.get("disable_objects", False), node.get("disable_objects", False)))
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
