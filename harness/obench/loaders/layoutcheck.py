# SPDX-License-Identifier: Apache-2.0
"""Pre-load check of the OS-OPT index layout: the attribute keys of a dataset that the index bodies cannot hold, found
in the Parquet files before any document is sent.

The keys are loaded as captured (obench.loaders.osdocs). A key that is also the dotted prefix of another key of the
same map (`upstream_cluster` and `upstream_cluster.name`, logs `context` and `context.total`) can be held only when
the map's object in the index body sets `disable_objects: true`, which keeps every dotted key one flat field
(D-163); under plain object mapping `a` would be a leaf and an object at once. Every document goes into one shared
index, so a pair conflicts whenever both keys occur anywhere in the dataset, not only in one row: the index maps `a`
from the first document that has it and rejects `a.b` in a later one (D-162).

The scan (the distinct keys of each map, the prefix pairs among them and the rows holding both keys of a pair, one
file at a time with vectorized Arrow and numpy operations) is information; it is kept beside the dataset
(layoutcheck-v3.json, keyed by the manifest's file list), so a dataset is scanned once. The verdict is taken against
the index bodies at each check: it fails when a map with a prefix pair has no `disable_objects` in its body.
"""
from __future__ import annotations

import json
import os
from collections import Counter

from .placement import DROP_LOG_KEYS, LOG_PLACED

VERSION = 3          # 3: keys as captured, prefix pairs on every map; the verdict is taken against the index bodies
# scanned map -> (signal of the index body, its object path)
BODY_PATH = {("logs", "resource_attributes"): ("resource", "attributes"), ("logs", "log_attributes"): ("attributes",),
             ("spans", "resource_attributes"): ("resource_attributes",),
             ("spans", "span_attributes"): ("span_attributes",), ("spans", "events"): ("events", "attributes")}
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


def candidates(keys, layout_signal: str = "") -> list:
    """[(a, b)] key pairs of one map where `a` is also the dotted prefix of `b` (both signals)."""
    ks = sorted(set(keys))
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
    keep = ~np.isin(k, np.array(list(DROP_LOG_KEYS) or [""], dtype=object)) if DROP_LOG_KEYS else \
        np.ones(len(k), dtype=bool)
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
    """{maps: {map: {distinct_keys, prefix_pairs: ["a | b", ...], rows_with_both: {"a | b": rows}}}, rows} of one
    signal's Parquet files (information; check() gives the verdict)."""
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
        per[m] = {"distinct_keys": len(seen[m]), "prefix_pairs": pairs,
                  "rows_with_both": {p: int(counts[m][p]) for p in pairs}}
    return {"signal": signal, "rows": rows, "maps": per,
            "rule": "a key that is also the dotted prefix of another key of the map, anywhere in the dataset"}


def verdict(scan: dict, body: dict) -> dict:
    """The scan of one signal judged against its index body: per map, `disable_objects` of its body object and the
    pairs that conflict (the prefix pairs when the object does not set it)."""
    out = dict(scan, maps={})
    for m, v in (scan.get("maps") or {}).items():
        node = {"properties": (body.get("mappings") or {}).get("properties") or {}}
        for part in BODY_PATH.get((scan.get("signal"), m), ()):
            node = (node.get("properties") or {}).get(part) or {}
        dobj = str(node.get("disable_objects")).lower() == "true"
        out["maps"][m] = dict(v, disable_objects=dobj, conflicts=[] if dobj else list(v.get("prefix_pairs") or []))
    out["ok"] = not any(v["conflicts"] for v in out["maps"].values())
    return out


def _manifest_id(man: dict) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(man.get("files") or [], sort_keys=True).encode()).hexdigest()


def check(ds: dict, signals=("logs", "spans"), bodies: dict | None = None) -> dict:
    """{signal: verdict} of a dataset (obench.context.dataset) against the index bodies (default: the schema files,
    obench.osmapping); the scan is computed once and kept beside the dataset. A dataset without Parquet files (fake
    environments) passes with nothing scanned."""
    from .. import osmapping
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
            out[s] = {"signal": s, "rows": 0, "maps": {}, "synthetic": True}
            continue
        out[s] = scan_files(files, s)
    if path and todo and not all(out[s].get("synthetic") for s in todo):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": VERSION, "manifest_sha": _manifest_id(man), "signals": out}, f, indent=1)
        os.replace(tmp, path)
    return {s: verdict(out[s], (bodies or {}).get(s) or osmapping.body(s)) for s in signals}


def failures(res: dict) -> list:
    """["<signal> <map>: <a> | <b> (...)", ...] of a check result."""
    return ["%s %s: %s (both keys in the dataset, %d rows hold both; the map sets no disable_objects)" % (
                s, m, pair, (v.get("rows_with_both") or {}).get(pair, 0))
            for s, r in res.items() for m, v in (r.get("maps") or {}).items() for pair in (v.get("conflicts") or [])]
