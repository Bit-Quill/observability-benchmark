# SPDX-License-Identifier: Apache-2.0
"""The OpenTelemetry type of every attribute key (D-164): the seed's type table (seed_types.json, written by
`obgen seed`) and the rule a stored string value must follow for its key's type.

Maps: resource_attributes, log_attributes, span_attributes, event_attributes. Types: int, double, bool, string. The
generated data keeps every attribute map as string values (the canonical Parquet schema is unchanged); the type
table goes with the seed and the dataset manifest, and the loaders that write typed values (OS-OPT) take the types
from the index bodies, which list every non-string key of the table.
"""
from __future__ import annotations

import json
import os

FILE = "seed_types.json"
MAPS = ("resource_attributes", "log_attributes", "span_attributes", "event_attributes")
# a string value that parses as its key's type (anchored, RE2 syntax for pyarrow.compute)
RX = {"int": r"^-?[0-9]+$",
      "double": r"^-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$|^-?inf$|^nan$",
      "bool": r"^(?:true|false)$"}


def load(seed_dir: str) -> dict | None:
    """The type table of a seed directory, or None for a seed without one (seed v3 and older)."""
    p = os.path.join(seed_dir, FILE)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def of(table: dict | None, m: str) -> dict:
    """{key: type} of one map ({} without a table)."""
    return dict(((table or {}).get("types") or {}).get(m) or {})


def bad_values(keys, values, types: dict) -> dict:
    """{key: count} of the values (aligned pyarrow string arrays of keys and values) that do not parse as their
    key's type; a key typed string, or not in `types`, takes any value."""
    import pyarrow as pa
    import pyarrow.compute as pc
    out = {}
    for t, rx in RX.items():
        ks = sorted(k for k, v in types.items() if v == t)
        if not ks:
            continue
        sel = pc.is_in(keys, value_set=pa.array(ks, pa.string()))
        if not pc.any(sel).as_py():
            continue
        kk, vv = keys.filter(sel), values.filter(sel)
        bad = pc.invert(pc.fill_null(pc.match_substring_regex(vv, rx), False))
        if pc.any(bad).as_py():
            vc = pc.value_counts(kk.filter(bad))
            for k, c in zip(vc.field("values").to_pylist(), vc.field("counts").to_pylist()):
                out[k] = int(c)
    return out
