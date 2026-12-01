# SPDX-License-Identifier: Apache-2.0
"""The OS-GEN index layouts (D-416): the Optimized-engine layouts rewritten for a general-engine domain (obench.osgen).

Each OS-GEN body is derived from the Optimized-engine body that the published runs create (the logs `ch-exact-np`
file, the spans `improved-np` file, the W2 body of obench.w2schema), so the two OpenSearch systems hold the same
fields with the same types, analyzers, index sort, shard and replica counts, codec and cache settings:

- settings: the data format, composite and Parquet settings are dropped (the general engine stores every index in
  Lucene and has none of them); everything else stays.
- mappings: `index: false` is dropped, so every field is indexed as the general engine does by default (a filter on a
  field without an index would read every document's value). Everything else stays: a general-engine OpenSearch 3.9
  domain accepts each body and keeps every mapping parameter it sends (`multi_value`, `disable_objects`, `norms`,
  `index_options`, `ignore_above`, the analyzers), so no other parameter is dropped.

The bodies are committed under schemas/opensearch/gen/ (`python -m obench.genlayout --write`; `--check` fails when a
committed file is not what the derivation gives, so a change to an Optimized-engine file is carried over on purpose).
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

DIR = Path(__file__).resolve().parents[2] / "schemas" / "opensearch" / "gen"
FILES = {"logs": "obench-logs-gen-index.json", "spans": "obench-spans-gen-index.json", "w2": "obench-w2-gen-index.json"}
# settings of the Optimized engine's composite (Parquet) format, which a general-engine index does not have
DROP_SETTING_PREFIXES = ("index.pluggable.", "index.composite.", "index.parquet.")


def source_bodies() -> dict:
    """{target: the Optimized-engine body the OS-GEN body is derived from}, with placeholder names."""
    from . import oslayout, osspans, w2schema
    return {"logs": oslayout.chexact_body("{logs}", "ch-exact-np"), "spans": osspans.body("{spans}", "improved-np"),
            "w2": w2schema.os_body()}


def _mapping(node):
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "index" and v is False:
                continue
            out[k] = _mapping(v)
        return out
    if isinstance(node, list):
        return [_mapping(v) for v in node]
    return node


def derive(body: dict) -> dict:
    st = {k: copy.deepcopy(v) for k, v in (body.get("settings") or {}).items()
          if not k.startswith(DROP_SETTING_PREFIXES)}
    return {"settings": st, "mappings": _mapping(copy.deepcopy(body.get("mappings") or {}))}


def text(target: str) -> str:
    return json.dumps(derive(source_bodies()[target]), indent=2, ensure_ascii=False) + "\n"


def file_body(target: str, name: str | None = None) -> dict:
    """The committed OS-GEN body of a target, with the index name substituted where the file names it."""
    t = (DIR / FILES[target]).read_text()
    if name:
        t = t.replace("{logs}" if target == "logs" else "{spans}", name)
    return json.loads(t)


def check() -> list:
    """Committed files that differ from the derivation (empty: all current)."""
    bad = []
    for target, f in FILES.items():
        p = DIR / f
        if not p.exists() or p.read_text() != text(target):
            bad.append(str(p.relative_to(DIR.parents[2])))
    return bad


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench.genlayout", description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--write", action="store_true")
    g.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    if a.write:
        DIR.mkdir(parents=True, exist_ok=True)
        for target, f in FILES.items():
            (DIR / f).write_text(text(target))
        print("wrote " + ", ".join(FILES.values()))
        return 0
    bad = check()
    print("OS-GEN layouts current" if not bad else "not current: " + ", ".join(bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
