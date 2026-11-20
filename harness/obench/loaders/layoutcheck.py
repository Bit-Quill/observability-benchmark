# SPDX-License-Identifier: Apache-2.0
"""Pre-load check of the OS-OPT index layout: the attribute keys of a dataset that the index bodies cannot hold, found
in the Parquet files before any document is sent.

The keys are loaded as captured (obench.loaders.osdocs). A key that is also the dotted prefix of another key of the
same map (`upstream_cluster` and `upstream_cluster.name`, logs `context` and `context.total`) can be held only when
the map's object in the index body sets `disable_objects: true`, which keeps every dotted key one flat field
(D-163); under plain object mapping `a` would be a leaf and an object at once. Every document goes into one shared
index, so a pair conflicts whenever both keys occur anywhere in the dataset, not only in one row: the index maps `a`
from the first document that has it and rejects `a.b` in a later one (D-162).

The scan (the distinct keys of each map, the prefix pairs among them and the rows holding both keys of a pair) reads
each file once, in batches of at most 1M rows, PROCS files at a time, on dictionary-encoded keys (D-172); it is
information, kept beside the dataset (layoutcheck-v3.json, keyed by the manifest's file list), so a dataset is
scanned once. The verdict is taken against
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


# D-172: rows read per batch. A tier M file holds 10M rows; one of its map columns joined into one array passes Arrow's
# 32-bit offset limit (2 GiB of keys), so no step joins the chunks of a whole file. 1M rows is the largest file of XS
# and S, whose scans read each file in one batch as before.
BATCH_ROWS = 1_000_000
PROCS = 8            # files scanned at once (D-172); about 3 GiB per process on a tier M file


def _keys_and_rows_array(arr):
    import numpy as np
    if len(arr) == 0:
        return np.array([], dtype=object), np.array([], dtype=np.int64)
    offs = arr.offsets.to_numpy(zero_copy_only=False).astype(np.int64)
    rows = np.repeat(np.arange(len(arr), dtype=np.int64), np.diff(offs))
    keys = arr.keys.slice(int(offs[0]), int(offs[-1] - offs[0])) if len(arr.keys) != offs[-1] - offs[0] else arr.keys
    return np.asarray(keys.to_numpy(zero_copy_only=False), dtype=object), rows


def _per_chunk(col, fn):
    """fn(array) -> (keys, rows) over each chunk of a column, the rows offset by the chunks before (D-172: the chunks
    are never joined into one array)."""
    import numpy as np
    import pyarrow as pa
    chunks = col.chunks if isinstance(col, pa.ChunkedArray) else [col]
    ks, rs, base = [], [], 0
    for ch in chunks:
        k, r, n = fn(ch)
        ks.append(k)
        rs.append(r + base)
        base += n
    if not ks:
        return np.array([], dtype=object), np.array([], dtype=np.int64)
    return np.concatenate(ks), np.concatenate(rs)


def keys_and_rows(col):
    """(keys, rows): every key of a map column with the index of the row it belongs to."""
    return _per_chunk(col, lambda a: _keys_and_rows_array(a) + (len(a),))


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
            def placed(v, key=key):
                m = pc.and_kleene(pc.is_valid(v), pc.not_equal(v, "")).to_numpy(zero_copy_only=False)
                idx = np.nonzero(m)[0].astype(np.int64)
                return np.full(idx.size, key, dtype=object), idx, len(v)
            k2, r2 = _per_chunk(t[col], placed)
            ks.append(k2)
            rs.append(r2)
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

    def one(ev):
        if len(ev) == 0:
            return np.array([], dtype=object), np.array([], dtype=np.int64), 0
        flat = ev.flatten()
        a = flat.field("attributes") if pa.types.is_struct(flat.type) else flat
        return _keys_and_rows_array(a) + (len(a),)
    return _per_chunk(t["events"], one)


def _map_arrays(t, m):
    """The map arrays of map `m` in one table, one per chunk (events: each chunk's flattened event attribute maps)."""
    import pyarrow as pa
    for ch in t[m].chunks:
        if m != "events":
            yield ch
        elif len(ch):
            flat = ch.flatten()
            yield flat.field("attributes") if pa.types.is_struct(flat.type) else flat


def _codes(arr):
    """(keys, codes, rows) of one map array: its distinct keys, each entry's key as an index into them and the row of
    each entry (D-172: dictionary-encoded in Arrow, so no Python string is made per entry)."""
    import numpy as np
    import pyarrow.compute as pc
    if len(arr) == 0:
        return [], np.array([], dtype=np.int64), np.array([], dtype=np.int64)
    offs = arr.offsets.to_numpy(zero_copy_only=False).astype(np.int64)
    rows = np.repeat(np.arange(len(arr), dtype=np.int64), np.diff(offs))
    keys = arr.keys.slice(int(offs[0]), int(offs[-1] - offs[0])) if len(arr.keys) != offs[-1] - offs[0] else arr.keys
    enc = pc.dictionary_encode(keys)
    return enc.dictionary.to_pylist(), enc.indices.to_numpy(zero_copy_only=False).astype(np.int64), rows


def _fast(m) -> bool:
    """Every map but a log attribute map with dropped or placed keys is scanned on its key codes."""
    return m != "log_attributes" or not (DROP_LOG_KEYS or LOG_PLACED)


def _scan_table(t, m):
    """(distinct keys, {"a | b": rows holding both keys}) of map `m` in one table. A row lies in one chunk, so a pair
    counts only where both its keys are in the chunk: the pairs of each chunk's own keys add up to the dataset's."""
    import numpy as np
    out, seen = Counter(), set()
    if not _fast(m):
        k, r = _log_keys(t, t.num_rows)
        ks = set(k.tolist())
        for a, b in candidates(ks):
            out["%s | %s" % (a, b)] += _both(k, r, a, b)
        return ks, out
    for arr in _map_arrays(t, m):
        keys, codes, rows = _codes(arr)
        seen.update(keys)
        pairs = candidates(keys)
        if pairs:
            pos = {k: i for i, k in enumerate(keys)}
            for a, b in pairs:
                ra, rb = np.unique(rows[codes == pos[a]]), np.unique(rows[codes == pos[b]])
                out["%s | %s" % (a, b)] += int(np.intersect1d(ra, rb, assume_unique=True).size)
    return seen, out


def _scan_file(job):
    """One file of a scan (a worker process): {rows, keys: {map: [keys]}, pairs: {map: {pair: rows}}}."""
    f, names, batch_rows = job
    import pyarrow as pa
    import pyarrow.parquet as pq
    cols = [c for c in names + tuple(c for c, _ in LOG_PLACED) if c in pq.ParquetFile(f).schema_arrow.names]
    rows, keys, pairs = 0, {m: set() for m in names}, {m: Counter() for m in names}
    for b in pq.ParquetFile(f).iter_batches(batch_size=batch_rows, columns=cols):
        t = pa.Table.from_batches([b])
        rows += t.num_rows
        for m in names:
            if m in t.column_names:
                k, c = _scan_table(t, m)
                keys[m] |= k
                pairs[m].update(c)
    return {"rows": rows, "keys": {m: sorted(v) for m, v in keys.items()}, "pairs": {m: dict(v) for m, v in pairs.items()}}


def scan_files(files: list, signal: str) -> dict:
    """{maps: {map: {distinct_keys, prefix_pairs: ["a | b", ...], rows_with_both: {"a | b": rows}}}, rows} of one
    signal's Parquet files (information; check() gives the verdict). One pass per file, PROCS files at a time (D-172:
    a tier M dataset is 201 files of 10M rows)."""
    names = ("resource_attributes", "log_attributes" if signal == "logs" else "span_attributes") + (
        ("events",) if signal == "spans" else ())
    jobs = [(f, names, BATCH_ROWS) for f in files]
    if len(jobs) > 1 and PROCS > 1:
        from concurrent.futures import ProcessPoolExecutor
        from multiprocessing import get_context
        with ProcessPoolExecutor(max_workers=min(PROCS, len(jobs)), mp_context=get_context("spawn")) as ex:
            parts = list(ex.map(_scan_file, jobs))
    else:
        parts = [_scan_file(j) for j in jobs]
    rows = sum(p["rows"] for p in parts)
    seen = {m: set() for m in names}
    counts = {m: Counter() for m in names}
    for p in parts:
        for m in names:
            seen[m].update(p["keys"][m])
            counts[m].update(p["pairs"][m])
    per = {}
    for m in names:
        pairs = sorted("%s | %s" % (a, b) for a, b in candidates(seen[m], signal))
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
