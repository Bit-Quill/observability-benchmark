# SPDX-License-Identifier: Apache-2.0
"""Pre-load check of the OS-OPT index layout (attribute maps as objects with keyword dynamic templates): the
attribute keys of a dataset that the layout cannot hold, found in the Parquet files before any document is sent.

  spans  every `.` of a key becomes `@` (obench.loaders.osdocs): two keys of one map (resource attributes, span
         attributes, one event's attributes) that become the same key would lose a value
  logs   the keys stay dotted and map to object paths: a key that is a value and also the dotted prefix of another
         key of the same map (`a` and `a.b`) cannot be held, since `a` would be a leaf and an object at once

Per signal: the distinct keys of each map over the dataset give the conflicting pairs. A pair conflicts whenever both
keys occur anywhere in the dataset, not only in one row: every document goes into one shared index, which maps `a`
from the first document that has it and then rejects `a.b` in another (D-162). The rows holding both keys of a pair
are counted as well, one file at a time with vectorized Arrow and numpy operations, for information only. The
result is kept beside the dataset (layoutcheck-v2.json, keyed by the manifest's file list), so a dataset is scanned
once. Any pair fails the check; the load does not start.
"""
from __future__ import annotations

import json
import os
from collections import Counter

from .placement import DROP_LOG_KEYS, LOG_PLACED

VERSION = 2          # 2: a pair conflicts when both keys occur in the dataset (rows holding both: information)
MAPS = {"logs": ("resource_attributes", "log_attributes"), "spans": ("resource_attributes", "span_attributes")}


def keys_and_rows(col):
    """(keys, rows): every key of a map column with the index of the row it belongs to."""
    import numpy as np
    import pyarrow as pa
    arr = col.combine_chunks() if isinstance(col, pa.ChunkedArray) else col
    if len(arr) == 0:
        return np.array([], dtype=object), np.array([], dtype=np.int64)
    offs = arr.offsets.to_numpy(zero_copy_only=False).astype(np.int64)
    rows = np.repeat(np.arange(len(arr), dtype=np.int64), np.diff(offs))
    keys = arr.keys.slice(int(offs[0]), int(offs[-1] - offs[0])) if len(arr.keys) != offs[-1] - offs[0] else arr.keys
    return np.asarray(keys.to_numpy(zero_copy_only=False), dtype=object), rows


def candidates(keys, layout_signal: str) -> list:
    """[(a, b)] key pairs of one map that conflict when both occur: logs, a value key that is the dotted prefix of
    another; spans, two keys that are equal after `.` -> `@`."""
    ks = sorted(set(keys))
    if layout_signal == "spans":
        by = {}
        for k in ks:
            by.setdefault(k.replace(".", "@"), []).append(k)
        return [(v[0], o) for v in by.values() if len(v) > 1 for o in v[1:]]
    return [(a, b) for a in ks for b in ks if b.startswith(a + ".")]


def _both(keys, rows, a, b) -> int:
    import numpy as np
    ra, rb = np.unique(rows[keys == a]), np.unique(rows[keys == b])
    return int(np.intersect1d(ra, rb, assume_unique=True).size)


def _log_keys(t, n):
    """(keys, rows) of the log attribute map as placed (DROP_LOG_KEYS dropped, the generator's columns added under
    their keys where not empty)."""
    import numpy as np
    import pyarrow.compute as pc
    k, r = keys_and_rows(t["log_attributes"])
    keep = ~np.isin(k, np.array(DROP_LOG_KEYS, dtype=object))
    ks, rs = [k[keep]], [r[keep]]
    for col, key in LOG_PLACED:
        if col in t.column_names:
            v = t[col].combine_chunks()
            m = pc.and_kleene(pc.is_valid(v), pc.not_equal(v, "")).to_numpy(zero_copy_only=False)
            idx = np.nonzero(m)[0].astype(np.int64)
            ks.append(np.full(idx.size, key, dtype=object))
            rs.append(idx)
    return np.concatenate(ks), np.concatenate(rs)


def _span_keys(t):
    """(keys, rows) of the span attribute map as loaded (as captured)."""
    return keys_and_rows(t["span_attributes"])


def _event_keys(t):
    """(keys, event index) of every span event's attribute map."""
    import numpy as np
    import pyarrow as pa
    if "events" not in t.column_names:
        return np.array([], dtype=object), np.array([], dtype=np.int64)
    ev = t["events"].combine_chunks()
    if len(ev) == 0:
        return np.array([], dtype=object), np.array([], dtype=np.int64)
    flat = ev.flatten()
    return keys_and_rows(flat.field("attributes") if pa.types.is_struct(flat.type) else flat)


def scan_files(files: list, signal: str) -> dict:
    """{maps: {map: {distinct_keys, conflicts: ["a | b", ...], rows_with_both: {"a | b": rows}}}, rows, ok} of one
    signal's Parquet files."""
    import pyarrow.parquet as pq
    per = {}
    rows = 0
    names = ("resource_attributes", "log_attributes" if signal == "logs" else "span_attributes") + (
        ("events",) if signal == "spans" else ())
    seen = {m: set() for m in names}
    # pass 1: the distinct keys of each map (cheap: Arrow unique on the flattened keys)
    for f in files:
        cols = [c for c in names + tuple(c for c, _ in LOG_PLACED)
                if c in pq.ParquetFile(f).schema_arrow.names]
        t = pq.read_table(f, columns=cols)
        rows += t.num_rows
        for m in names:
            if m not in t.column_names:
                continue
            k = (_log_keys(t, t.num_rows) if m == "log_attributes" else _span_keys(t) if m == "span_attributes"
                 else _event_keys(t) if m == "events" else keys_and_rows(t[m]))[0]
            seen[m].update(set(k.tolist()))
    cands = {m: candidates(seen[m], signal) for m in names}
    counts = {m: Counter() for m in names}
    # pass 2: only for maps with candidate pairs, the rows that hold both keys of a pair
    if any(cands.values()):
        for f in files:
            cols = [c for c in names + tuple(c for c, _ in LOG_PLACED)
                    if c in pq.ParquetFile(f).schema_arrow.names]
            t = pq.read_table(f, columns=cols)
            for m in names:
                if not cands[m] or m not in t.column_names:
                    continue
                k, r = (_log_keys(t, t.num_rows) if m == "log_attributes" else _span_keys(t)
                        if m == "span_attributes" else _event_keys(t) if m == "events" else keys_and_rows(t[m]))
                for a, b in cands[m]:
                    counts[m]["%s | %s" % (a, b)] += _both(k, r, a, b)
    for m in names:
        pairs = sorted("%s | %s" % (a, b) for a, b in cands[m])
        per[m if m != "events" else "events.attributes"] = {
            "distinct_keys": len(seen[m]), "conflicts": pairs,
            "rows_with_both": {p: int(counts[m][p]) for p in pairs}}
    return {"signal": signal, "rows": rows, "maps": per,
            "rule": "spans: two keys equal after . -> @" if signal == "spans" else
            "logs: a key that is also the dotted prefix of another key",
            "ok": not any(v["conflicts"] for v in per.values())}


def _manifest_id(man: dict) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(man.get("files") or [], sort_keys=True).encode()).hexdigest()


def check(ds: dict, signals=("logs", "spans")) -> dict:
    """{signal: scan} of a dataset (obench.context.dataset), computed once and kept beside it as
    layoutcheck-v1.json. A dataset without Parquet files (fake environments) passes with nothing scanned."""
    from ..context import files_for
    root = ds.get("root") or ""
    man = ds.get("manifest") or {}
    path = os.path.join(root, "layoutcheck-v%d.json" % VERSION) if root else None
    doc = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        if doc.get("manifest_sha") != _manifest_id(man):
            doc = {}
    out = dict(doc.get("signals") or {})
    todo = [s for s in signals if s not in out]
    for s in todo:
        files = files_for(ds, s)
        if not files or not all(os.path.exists(f) for f in files):
            out[s] = {"signal": s, "rows": 0, "maps": {}, "ok": True, "synthetic": True}
            continue
        out[s] = scan_files(files, s)
    if path and todo and not all(out[s].get("synthetic") for s in todo):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": VERSION, "manifest_sha": _manifest_id(man), "signals": out}, f, indent=1)
        os.replace(tmp, path)
    return {s: out[s] for s in signals}


def failures(res: dict) -> list:
    """["<signal> <map>: <a> | <b> (both keys in the dataset; N rows hold both)", ...] of a check result."""
    return ["%s %s: %s (both keys in the dataset; %d rows hold both)" % (s, m, pair, (v.get("rows_with_both") or {})
                                                                        .get(pair, 0))
            for s, r in res.items() for m, v in (r.get("maps") or {}).items() for pair in (v.get("conflicts") or [])]
