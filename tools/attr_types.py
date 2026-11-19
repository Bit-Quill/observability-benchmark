#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Write the typed attribute parts of the OS-OPT index bodies from a seed's type table (D-164).

For every attribute map of schemas/opensearch/obench-logs-index.json (`resource.attributes`, `attributes`) and
obench-spans-index.json (`resource_attributes`, `span_attributes`, `events.attributes`):
  * dynamic templates by `match_mapping_type`: long -> long, double -> double, boolean -> boolean,
    string -> keyword (`ignore_above` 8191); without the double template OpenSearch would map a JSON float as `float`;
  * the listed fields: every key of the map the type table types int (long), double (double) or bool (boolean),
    under the map's object (`disable_objects: true` keeps a dotted key one flat field). String keys are not listed:
    the keyword template maps them.
Everything else in the bodies is kept. `--check` exits 1 when a body differs from what the table gives.

    python tools/attr_types.py [--seed-dir generator/seed/v4/u200] [--check]
"""
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SEED = os.path.join(ROOT, "generator", "seed", "v4", "u200")
SCHEMAS = os.path.join(ROOT, "schemas", "opensearch")
OS_TYPE = {"int": "long", "double": "double", "bool": "boolean"}
# body -> [(template name, object path in the body, path_match, seed type-table map)]
MAPS = {"obench-logs-index.json": [("resource_attributes", ("resource", "attributes"), "resource.attributes.*",
                                    "resource_attributes"),
                                   ("log_attributes", ("attributes",), "attributes.*", "log_attributes")],
        "obench-spans-index.json": [("resource_attributes", ("resource_attributes",), "resource_attributes.*",
                                     "resource_attributes"),
                                    ("span_attributes", ("span_attributes",), "span_attributes.*", "span_attributes"),
                                    ("event_attributes", ("events", "attributes"), "events.attributes.*",
                                     "event_attributes")]}


def templates(name: str, path_match: str) -> list:
    out = [{"%s_%s" % (name, t): {"path_match": path_match, "match_mapping_type": t, "mapping": {"type": t}}}
           for t in ("long", "double", "boolean")]
    out.append({name: {"path_match": path_match, "match_mapping_type": "string",
                       "mapping": {"type": "keyword", "ignore_above": 8191}}})
    return out


def body(f: str, table: dict) -> dict:
    with open(os.path.join(SCHEMAS, f), encoding="utf-8") as fh:
        b = json.load(fh)
    tpl = []
    for name, path, pm, m in MAPS[f]:
        tpl += templates(name, pm)
        node = {"properties": b["mappings"]["properties"]}
        for part in path:
            node = node["properties"][part]
        typed = {k: {"type": OS_TYPE[t]} for k, t in sorted((table["types"].get(m) or {}).items()) if t in OS_TYPE}
        node.pop("properties", None)
        if typed:
            node["properties"] = typed
    b["mappings"]["dynamic_templates"] = tpl
    return b


def main(argv) -> int:
    seed = argv[argv.index("--seed-dir") + 1] if "--seed-dir" in argv else SEED
    with open(os.path.join(seed, "seed_types.json"), encoding="utf-8") as fh:
        table = json.load(fh)
    stale = []
    for f in MAPS:
        txt = json.dumps(body(f, table), indent=2) + "\n"
        p = os.path.join(SCHEMAS, f)
        cur = open(p, encoding="utf-8").read()
        if cur != txt:
            stale.append(f)
            if "--check" not in argv:
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(txt)
    if "--check" in argv and stale:
        print("stale typed attribute fields in %s: run python tools/attr_types.py" % ", ".join(stale))
        return 1
    print("written: %s" % (", ".join(stale) or "nothing (up to date)") if "--check" not in argv else "up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
