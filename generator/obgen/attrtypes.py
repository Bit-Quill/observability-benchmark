# SPDX-License-Identifier: Apache-2.0
"""The OpenTelemetry type of every attribute key (D-164): the seed's type table (seed_types.json, written by
`obgen seed`) and the rule a stored string value must follow for its key's type.

Maps: resource_attributes, log_attributes, span_attributes, event_attributes. Types: int, double, bool, string. The
generated data keeps every attribute map as string values (the canonical Parquet schema is unchanged); the type
table goes with the seed and the dataset manifest, and the loaders that write typed values (OS-OPT) take the types
from the index bodies, which list every non-string key of the table.

A value of a typed key must have a JSON value of its type: an int within signed 64 bits, a finite double (no NaN or
infinity), `true` or `false`. A port key (`is_port`) must hold a port, 1..65535. `obgen seed` types a key whose
capture values break this (a NaN double, say) string, so no value is dropped.
"""
from __future__ import annotations

import json
import os

FILE = "seed_types.json"
MAPS = ("resource_attributes", "log_attributes", "span_attributes", "event_attributes")
LONG_MAX = "9223372036854775807"
LONG_MIN_ABS = "9223372036854775808"
# a string value that parses as its key's type (anchored, RE2 syntax for pyarrow.compute); the int range and the
# port range are checked apart (bad_values)
RX = {"int": r"^-?[0-9]+$",
      "double": r"^-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$",
      "bool": r"^(?:true|false)$"}


def is_port(key: str) -> bool:
    """A key that holds a network port (`*.port`, `port`)."""
    return key == "port" or key.endswith(".port")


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


def _int_out_of_range(pc, vv):
    """Mask of int strings (matching RX["int"]) outside signed 64 bits."""
    import pyarrow as pa
    neg = pc.starts_with(vv, "-")
    digits = pc.utf8_ltrim(pc.utf8_ltrim(vv, "-"), "0")
    n = pc.utf8_length(digits)
    lim = pc.if_else(neg, pa.scalar(LONG_MIN_ABS), pa.scalar(LONG_MAX))
    return pc.or_(pc.greater(n, 19), pc.and_(pc.equal(n, 19), pc.greater(digits, lim)))


def _port_bad(pc, vv):
    """Mask of int strings that are no port (outside 1..65535)."""
    short = pc.less_equal(pc.utf8_length(vv), 6)
    x = pc.cast(pc.if_else(short, vv, "0"), "int64")
    return pc.or_(pc.invert(short), pc.or_(pc.less(x, 1), pc.greater(x, 65535)))


def bad_values(keys, values, types: dict) -> dict:
    """{key: count} of the values (aligned pyarrow string arrays of keys and values) that do not parse as their
    key's type or are out of its range; a key typed string, or not in `types`, takes any value."""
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
        ok = pc.fill_null(pc.match_substring_regex(vv, rx), False)
        bad = pc.invert(ok)
        if t == "int":
            safe = pc.if_else(ok, vv, "0")
            bad = pc.or_(bad, _int_out_of_range(pc, safe))
            ports = pc.is_in(kk, value_set=pa.array([k for k in ks if is_port(k)] or [""], pa.string()))
            if pc.any(ports).as_py():
                bad = pc.or_(bad, pc.and_(ports, _port_bad(pc, pc.if_else(ok, safe, "0"))))
        elif t == "double":
            # an overflowing literal (1e999) is not finite as a double
            num = pc.cast(pc.if_else(ok, vv, "0"), pa.float64())
            bad = pc.or_(bad, pc.invert(pc.is_finite(num)))
        if pc.any(bad).as_py():
            vc = pc.value_counts(kk.filter(bad))
            for k, c in zip(vc.field("values").to_pylist(), vc.field("counts").to_pylist()):
                out[k] = int(c)
    return out
