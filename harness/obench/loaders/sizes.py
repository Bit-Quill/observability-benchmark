# SPDX-License-Identifier: Apache-2.0
"""TC-STO-01: what the stored data of each system occupies, read from the engines' own statistics (read-only).

Every figure is a byte or row count the engine or the file system reports; nothing is estimated. One reading per
storage unit (one system), after the settle wait of obench.drivers.ingest.storage_settle:

OS-OPT, per index (`bytes=b`, so every size is an exact byte count):
  `_cat/indices`   store.size, pri.store.size, docs.count, docs.deleted, pri, rep, health, creation.date.string
  `_stats`         primaries and total store size_in_bytes and docs count, merges.current, segments.count
  `_cat/segments`  the segment count and the summed segment size, per copy kind (p primary, r replica)
  PPL              `source=<index> | stats count()`, the row count the queries see
OS-OPT, once per unit (the domain):
  `_cat/allocation` disk.indices per data node and their sum, against the sum of store.size over every index on the
                    domain (`_cat/indices` with expand_wildcards=all: hidden and system indices included, listed)
  CloudWatch        the latest `RemoteStorageUsedSpace` datapoint of the domain (best effort; recorded as "not
                    readable: <reason>" otherwise; it is domain-level and never enters a ratio)
ClickHouse, per local table, read on every node by host (not through clusterAllReplicas):
  `system.parts`   (active parts) rows, bytes_on_disk, data_compressed_bytes, data_uncompressed_bytes,
                   secondary_indices_compressed_bytes, secondary_indices_uncompressed_bytes, marks_bytes,
                   primary_key_bytes_in_memory, part count
  `system.tables`  total_bytes and total_rows of the same table
  (each node is named by its position in the run env's host list, "node 1".."node N"; no host name is recorded)
  count() through the Distributed table; `system.clusters` gives the shards and replicas, so the report can say
  how many copies the bytes hold.
Dataset: the Parquet bytes and rows per signal from the manifest, and the summed size of the local files the loader
reads (<root>/<path> of each manifest file).

The raw JSON size is not measured: the dataset records no exact figure for it (RAW_JSON).
"""
from __future__ import annotations

import os
import time

OS_CAT_H = "index,health,status,pri,rep,docs.count,docs.deleted,store.size,pri.store.size,creation.date.string"
RAW_JSON = "raw JSON size: not measured (no exact source)"
# _cat/allocation disk.indices and _cat/indices store.size come from two calls (node stats and index stats) read a
# moment apart; on a settled domain with no write they are equal; the tolerance covers a hidden index the service
# writes to between the two calls (its task results and its own metadata, a few KB to a few MB)
ALLOC_TOL_BYTES = 16 * 1024 * 1024
CH_PART_COLS = ("rows", "bytes_on_disk", "data_compressed_bytes", "data_uncompressed_bytes",
                "secondary_indices_compressed_bytes", "secondary_indices_uncompressed_bytes", "marks_bytes",
                "primary_key_bytes_in_memory")


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _utc(t=None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


# ------------------------------------------------------------------ OS-OPT
# D-460: a report counts an OS-OPT index by its live segments, the bytes `_cat/segments` lists for the segments the
# index is made of now (every copy kind), as it counts ClickHouse by the bytes of its active parts (`system.parts ...
# AND active`, read_ch). The record keeps the store in `bytes` (`store.size`), which also holds the files of segments a
# merge replaced while the shard's last commit still names them: a shard commits about 5 minutes after its last write,
# so a merge that ends later leaves those files on disk until the next write or flush (at tier M, for the life of the
# index). Every report reads an OS-OPT size through os_counted_bytes, never from `bytes`.
def os_live_bytes(rec: dict) -> int | None:
    """The bytes of the live segments of one OS-OPT record (every copy kind), or None when none were read."""
    seg = (rec or {}).get("segments") or {}
    vals = [d.get("bytes") for d in seg.values() if isinstance(d, dict)]
    return sum(vals) if vals and all(isinstance(v, int) for v in vals) else None


def os_counted_bytes(rec: dict) -> int | None:
    """D-460: the size a report counts for one OS-OPT record: its live segments, or the record's own `bytes` (the
    store) when it has no segment sizes (no counted record since D-295)."""
    live = os_live_bytes(rec)
    return live if live is not None else (rec or {}).get("bytes")


def os_counted(rec: dict) -> dict:
    """D-460: an OS-OPT record with `bytes`, `bytes_per_row` and `ratio_vs_parquet` of the counted size (the record
    computed the last two from the store when it was read); the store stays in `store_bytes`."""
    out = dict(rec or {})
    b, read = os_counted_bytes(rec), out.get("bytes")
    if b == read or not read or b is None:
        return out
    # both figures are the size over a fixed quantity (rows, Parquet bytes), so they scale with the size
    for k in ("bytes_per_row", "ratio_vs_parquet"):
        if out.get(k) is not None:
            out[k] = out[k] * b / read
    out["bytes"] = b
    return out


def os_index(idx: str, cat: list, stats: dict, segs: list, rows) -> dict:
    """The record of one index from the raw responses (pure): `cat` the _cat/indices JSON rows, `stats` the
    /<idx>/_stats JSON, `segs` the _cat/segments JSON rows, `rows` the PPL count (None when unreadable)."""
    errors = []
    r = next((x for x in cat or [] if x.get("index") == idx), None)
    if r is None:
        errors.append("_cat/indices has no row for %s" % idx)
        r = {}
    ist = ((stats or {}).get("indices") or {}).get(idx) or {}
    if not ist:
        errors.append("_stats has no entry for %s" % idx)
    pri, tot = ist.get("primaries") or {}, ist.get("total") or {}
    seg = {}
    for s in segs or []:
        if s.get("index") != idx:
            continue
        k = {"p": "primary", "r": "replica"}.get(s.get("prirep"), str(s.get("prirep")))
        d = seg.setdefault(k, {"count": 0, "bytes": 0})
        d["count"] += 1
        d["bytes"] += int(_int(s.get("size")) or 0)
    store = _int(r.get("store.size"))
    if store is None:
        errors.append("store.size of %s not readable" % idx)
    if rows is None:
        errors.append("the PPL row count of %s not readable" % idx)
    out = {"index": idx, "bytes": store, "store_bytes": store, "pri_store_bytes": _int(r.get("pri.store.size")),
           "docs_count": _int(r.get("docs.count")), "docs_deleted": _int(r.get("docs.deleted")),
           "pri": _int(r.get("pri")), "rep": _int(r.get("rep")), "health": r.get("health"),
           "status_index": r.get("status"), "creation_date": r.get("creation.date.string"),
           "stats": {"primaries_store_bytes": _int((pri.get("store") or {}).get("size_in_bytes")),
                     "total_store_bytes": _int((tot.get("store") or {}).get("size_in_bytes")),
                     "primaries_docs": _int((pri.get("docs") or {}).get("count")),
                     "total_docs": _int((tot.get("docs") or {}).get("count")),
                     "merges_current": _int((tot.get("merges") or {}).get("current")),
                     "segments_count": _int((tot.get("segments") or {}).get("count"))},
           "segments": seg, "rows": rows,
           "source": "_cat/indices, _stats, _cat/segments (bytes=b), PPL count()"}
    if errors:
        out["errors"] = errors
    return out


def os_alias(alias: str, members: list, cat: list, stats: dict, segs: list, rows) -> dict:
    """D-299: the record of a daily logs alias (pure): each member index's record (`members`, os_index with no row
    count of its own) and their sums under the record fields of one index, so the storage table reads it as it reads
    a single index; `rows` is the PPL count over the alias."""
    recs = [os_index(m, cat, stats, segs, 0) for m in members]
    for r in recs:
        r.pop("rows", None)
        r["errors"] = [e for e in r.get("errors") or [] if "PPL row count" not in e] or None
        if r["errors"] is None:
            r.pop("errors")

    def tot(get):
        vals = [get(r) for r in recs]
        return sum(vals) if vals and all(v is not None for v in vals) else None
    seg = {}
    for r in recs:
        for k, d in (r.get("segments") or {}).items():
            a = seg.setdefault(k, {"count": 0, "bytes": 0})
            a["count"] += d["count"]
            a["bytes"] += d["bytes"]
    errors = ["%s: %s" % (r["index"], e) for r in recs for e in r.get("errors") or []]
    if not recs:
        errors.append("the alias %s has no index" % alias)
    if rows is None:
        errors.append("the PPL row count of %s not readable" % alias)
    st = {k: tot(lambda r, k=k: (r.get("stats") or {}).get(k)) for k in (
        "primaries_store_bytes", "total_store_bytes", "primaries_docs", "total_docs", "merges_current",
        "segments_count")}
    store = tot(lambda r: r.get("store_bytes"))
    out = {"index": alias, "alias": True, "bytes": store, "store_bytes": store,
           "pri_store_bytes": tot(lambda r: r.get("pri_store_bytes")), "docs_count": tot(lambda r: r.get("docs_count")),
           "docs_deleted": tot(lambda r: r.get("docs_deleted")), "pri": tot(lambda r: r.get("pri")),
           "rep": max([r.get("rep") or 0 for r in recs] or [0]),
           "health": "green" if recs and all(r.get("health") == "green" for r in recs) else (
               (recs and next((r.get("health") for r in recs if r.get("health") != "green"), None)) or None),
           "status_index": "open" if recs and all(r.get("status_index") == "open" for r in recs) else None,
           "creation_date": min([r.get("creation_date") for r in recs if r.get("creation_date")] or [None]),
           "stats": st, "segments": seg, "rows": rows, "members": recs, "indices_count": len(recs),
           "source": "_cat/indices, _stats, _cat/segments (bytes=b) of every index behind the alias, summed; PPL "
                     "count() over the alias"}
    if errors:
        out["errors"] = errors
    return out


def os_domain(alloc: list, cat_all: list, ours: list, cw: dict | None = None) -> dict:
    """The domain-level record (pure): `alloc` the _cat/allocation JSON rows, `cat_all` _cat/indices of every index
    (expand_wildcards=all), `ours` the benchmark's index names, `cw` the CloudWatch reading."""
    nodes = [{"node": a.get("node"), "disk_indices": _int(a.get("disk.indices")), "shards": _int(a.get("shards"))}
             for a in alloc or [] if a.get("node") and a.get("node") != "UNASSIGNED"]
    s_alloc = sum(n["disk_indices"] or 0 for n in nodes) if nodes and all(
        n["disk_indices"] is not None for n in nodes) else None
    idx = {x.get("index"): _int(x.get("store.size")) for x in cat_all or [] if x.get("index")}
    s_all = sum(v or 0 for v in idx.values()) if idx and all(v is not None for v in idx.values()) else None
    others = {k: v for k, v in sorted(idx.items()) if k not in ours}
    return {"allocation": nodes, "allocation_disk_indices_sum": s_alloc, "all_indices_store_sum": s_all,
            "indices_count": len(idx), "other_indices": others,
            "other_indices_store_sum": sum(v or 0 for v in others.values()),
            "remote_storage_used": cw or {"value": None, "note": "not read"},
            "source": "_cat/allocation and _cat/indices?expand_wildcards=all (bytes=b); CloudWatch AWS/ES "
                      "RemoteStorageUsedSpace (domain-level, never in a ratio)"}


def _cw_remote(env: dict, client=None) -> dict:
    """Best effort: the latest RemoteStorageUsedSpace datapoint of the domain over the last hour."""
    try:
        o = env["os"]
        if o.get("external"):
            return {"value": None, "note": "not readable: an external domain's metrics are in its owner's account"}
        import datetime as dt
        if client is None:
            import boto3
            client = boto3.client("cloudwatch", region_name=env["region"])
        now = dt.datetime.now(dt.timezone.utc)
        r = client.get_metric_statistics(
            Namespace="AWS/ES", MetricName="RemoteStorageUsedSpace", StartTime=now - dt.timedelta(hours=1), EndTime=now,
            Period=300, Statistics=["Maximum"],
            Dimensions=[{"Name": "DomainName", "Value": o["domain"]}, {"Name": "ClientId", "Value": str(env["account"])}])
        pts = sorted(r.get("Datapoints") or [], key=lambda p: p["Timestamp"])
        if not pts:
            return {"value": None, "note": "not readable: no datapoint in the last hour"}
        p = pts[-1]
        return {"value": p.get("Maximum"), "unit": p.get("Unit"), "time": p["Timestamp"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "statistic": "Maximum over 300 s"}
    except Exception as e:  # noqa: BLE001  best effort: the reason is the record
        return {"value": None, "note": "not readable: %s" % _reason(e)}


def _reason(e) -> str:
    """The reason of a failed CloudWatch reading without the caller's identity: the service's error code where it
    gives one (an AccessDenied message names the role ARN and the account), else the exception text with any ARN
    and 12-digit number masked."""
    import re
    code = ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code")
    if code:
        return "%s: %s (the client role's permission)" % (type(e).__name__, code) if "Denied" in code or \
            "Unauthorized" in code else "%s: %s" % (type(e).__name__, code)
    t = re.sub(r"\barn:[^\s,;'\"]+", "<arn>", str(e))
    return "%s: %s" % (type(e).__name__, re.sub(r"\b\d{12}\b", "<account>", t)[:200])


OS_COMPRESSION_KEYS = ("index.codec", "index.parquet.compression_type", "index.parquet.compression_level")


def os_compression(answer: dict, ix: str) -> dict:
    """D-383: the compression settings of one index from its `_settings?flat_settings&include_defaults` answer:
    {key: {value, source}} for OS_COMPRESSION_KEYS (source `settings` or `default`; an absent key is left out)."""
    rec = (answer or {}).get(ix) or {}
    out = {}
    for sec, src in (("defaults", "default"), ("settings", "settings")):     # the index's own value wins
        for k, v in ((rec.get(sec) or {}) if isinstance(rec.get(sec), dict) else {}).items():
            if k in OS_COMPRESSION_KEYS:
                out[k] = {"value": v, "source": src}
    return out


def read_os(env: dict, targets: dict, http=None, count=None, cw=None) -> dict:
    """One OS-OPT unit's reading: {"targets": {target: os_index record}, "domain": os_domain record}.
    `targets` is {target: index}; `count(index)` -> rows or None; every call is a GET."""
    from ..backends.ppl import os_http
    h = http or os_http(env)
    if count is None:
        from ..backends.ppl import PplBackend
        be = PplBackend(env)

        def count(ix):
            r = be.execute("source=%s | stats count() as n" % ix, timeout_s=600, query_id="storage-" + ix)
            return int(r.rows[0][0]) if r.ok and r.rows else None

    def get(path):
        code, j = h.json("GET", path, timeout_s=300)
        if code != 200:
            raise RuntimeError("GET %s: HTTP %s %s" % (path.split("?")[0], code, str(j)[:200]))
        return j
    out = {}
    from .. import oslayout
    lg = oslayout.logs_name(env)
    mem = {ix: oslayout.members(h, ix) for ix in targets.values() if lg and ix == lg}   # D-299: daily alias
    conc = [m for ix in targets.values() for m in (mem.get(ix) or [ix])]
    names = ",".join(conc)
    cat = get("/_cat/indices/%s?format=json&bytes=b&expand_wildcards=all&h=%s" % (names, OS_CAT_H))
    stats = get("/%s/_stats/store,docs,merge,segments" % names)
    segs = get("/_cat/segments/%s?format=json&bytes=b&h=index,shard,prirep,segment,size" % names)
    for t, ix in targets.items():
        out[t] = (os_alias(ix, mem[ix], cat, stats, segs, count(ix)) if ix in mem
                  else os_index(ix, cat, stats, segs, count(ix)))
        first = (mem.get(ix) or [ix])[0]
        try:                     # D-383: what the sizes were compressed with; never fails the reading
            out[t]["compression"] = os_compression(
                get("/%s/_settings?flat_settings=true&include_defaults=true" % first), first)
        except Exception as e:  # noqa: BLE001
            out[t]["compression"] = {"error": str(e)[:200]}
    alloc = get("/_cat/allocation?format=json&bytes=b&h=shards,disk.indices,node")
    cat_all = get("/_cat/indices?format=json&bytes=b&expand_wildcards=all&h=index,store.size")
    dom = os_domain(alloc, cat_all, conc, cw if cw is not None else _cw_remote(env))
    return {"targets": out, "domain": dom, "read_at": _utc()}


# ------------------------------------------------------------------ ClickHouse
def ch_table(table: str, per_node: dict, tables: dict, dist_count) -> dict:
    """The record of one local table (pure): `per_node` {node: [part count, rows, bytes_on_disk, ...CH_PART_COLS[1:]]}
    from system.parts, `tables` {node: [total_rows, total_bytes]} from system.tables, `dist_count` count() through
    the Distributed table (None when unreadable)."""
    nodes, errors = [], []
    for n in sorted(per_node):
        v = per_node[n]
        rec = {"node": n, "parts": _int(v[0])}
        rec.update({k: _int(x) for k, x in zip(CH_PART_COLS, v[1:])})
        tr, tb = (tables.get(n) or [None, None])[:2]
        rec.update(tables_total_rows=_int(tr), tables_total_bytes=_int(tb))
        nodes.append(rec)
    if not nodes:
        errors.append("system.parts has no active part of %s" % table)
    tot = {k: sum(n[k] or 0 for n in nodes) for k in ("parts",) + CH_PART_COLS}
    if dist_count is None:
        errors.append("count() through the Distributed table of %s not readable" % table)
    out = {"table": table, "nodes": nodes, "bytes": tot["bytes_on_disk"] if nodes else None, **tot,
           "compressed_bytes": tot["data_compressed_bytes"], "uncompressed_bytes": tot["data_uncompressed_bytes"],
           "tables_total_bytes": sum(n["tables_total_bytes"] or 0 for n in nodes),
           "tables_total_rows": sum(n["tables_total_rows"] or 0 for n in nodes),
           "rows_parts": tot["rows"], "rows": dist_count,
           "source": "system.parts (active), system.tables per node by host; count() through the Distributed table"}
    if errors:
        out["errors"] = errors
    return out


def ch_cluster(rows: list, name: str) -> dict:
    """system.clusters rows [shard_num, replica_num, host_name] -> shards, replicas per shard (the copies)."""
    sh = {}
    for s, r, h in rows or []:
        sh.setdefault(int(s), []).append(h)
    reps = sorted({len(v) for v in sh.values()})
    return {"cluster": name, "shards": len(sh), "replicas_per_shard": reps[0] if len(reps) == 1 else reps,
            "hosts": sum(len(v) for v in sh.values())}


def read_ch(env: dict, system: str, targets: dict, ch=None) -> dict:
    """One ClickHouse unit's reading: {"targets": {target: ch_table record}, "cluster": ch_cluster record}.
    `targets` is {target: (database, distributed table)}; every statement is a SELECT, read on each node by host."""
    from ..backends.chhttp import ChHttp
    h = ch or ChHttp(env)
    cl = (env.get("ch") or {}).get("cluster", "obench")
    out = {}
    for t, (db, dist) in targets.items():
        local = dist + "_local"
        per, tabs = {}, {}
        for i, host in enumerate(h.hosts, 1):
            node = "node %d" % i            # the position in the run env's host list; no host name in a report
            r = h.query("SELECT count(), %s FROM system.parts WHERE database = '%s' AND table = '%s' AND active"
                        % (", ".join("sum(%s)" % c for c in CH_PART_COLS), db, local), host=host, timeout_s=120)
            if r["rows"] and int(r["rows"][0][0] or 0):
                per[node] = r["rows"][0]
            tr = h.query("SELECT total_rows, total_bytes FROM system.tables WHERE database = '%s' AND name = '%s'"
                         % (db, local), host=host, timeout_s=120)
            tabs[node] = tr["rows"][0] if tr["rows"] else [None, None]
        try:
            n = int(h.query("SELECT count() FROM %s.%s" % (db, dist), timeout_s=600)["rows"][0][0])
        except Exception:  # noqa: BLE001  an unreadable count is a failed figure, recorded by ch_table
            n = None
        out[t] = ch_table("%s.%s" % (db, local), per, tabs, n)
        try:                     # D-383: each column's codec (empty: the server's default, LZ4 here)
            cr = h.query("SELECT compression_codec, count() FROM system.columns WHERE database = '%s' AND table = '%s' "
                         "GROUP BY compression_codec ORDER BY compression_codec" % (db, local), timeout_s=120)
            out[t]["compression"] = {"columns": {(c or "default"): int(k) for c, k in cr["rows"]}}
        except Exception as e:  # noqa: BLE001
            out[t]["compression"] = {"error": str(e)[:200]}
    crow = h.query("SELECT shard_num, replica_num, host_name FROM system.clusters WHERE cluster = '%s' "
                   "ORDER BY shard_num, replica_num" % cl, timeout_s=120)["rows"]
    return {"targets": out, "cluster": ch_cluster(crow, cl), "read_at": _utc()}


# ------------------------------------------------------------------ dataset
def dataset_sizes(ds: dict, signals: list, local: bool = True) -> dict:
    """{signal: {manifest_bytes, manifest_rows, files, local_bytes, local_files, local_root}} from the manifest and
    the local Parquet files the loader reads (`local_bytes` None when the root is not a local directory)."""
    man = ds.get("manifest") or {}
    root = str(ds.get("root") or "")
    out = {}
    for sig in signals:
        fs = [f for f in man.get("files") or [] if f.get("signal") == sig]
        rec = {"manifest_bytes": sum(int(f.get("bytes") or 0) for f in fs),
               "manifest_rows": sum(int(f.get("rows") or 0) for f in fs), "files": len(fs),
               "manifest_count": ((man.get("checksums") or {}).get(sig) or {}).get("count"),
               "local_root": root, "local_bytes": None, "local_files": None}
        if local and root and os.path.isdir(root):
            have = [os.path.join(root, f["path"]) for f in fs if os.path.isfile(os.path.join(root, f["path"]))]
            rec.update(local_bytes=sum(os.path.getsize(p) for p in have), local_files=len(have))
        out[sig] = rec
    return out


# ------------------------------------------------------------------ cross-checks
def _chk(name, target, a, b, ok, tol=None, why=None) -> dict:
    d = {"check": name, "target": target, "a": a, "b": b, "pass": bool(ok)}
    if tol is not None:
        d["tolerance"] = tol
    if why:
        d["why"] = why
    return d


def checks(system: str, rec: dict, dsz: dict, signal_of: dict) -> list:
    """The cross-checks of one unit's reading, each with both values and pass or fail."""
    out = []
    for t, v in (rec.get("targets") or {}).items():
        sig = signal_of.get(t, t)
        want = (dsz.get(sig) or {}).get("manifest_count") or (dsz.get(sig) or {}).get("manifest_rows")
        out.append(_chk("rows equal the manifest", t, v.get("rows"), want, v.get("rows") is not None
                        and v.get("rows") == want))
        if system == "os":
            st = v.get("stats") or {}
            out.append(_chk("_cat/indices store.size equals _stats total store", t, v.get("store_bytes"),
                            st.get("total_store_bytes"), v.get("store_bytes") is not None
                            and v.get("store_bytes") == st.get("total_store_bytes")))
        else:
            for n in v.get("nodes") or []:
                out.append(_chk("system.parts bytes_on_disk equals system.tables total_bytes (%s)" % n["node"], t,
                                n.get("bytes_on_disk"), n.get("tables_total_bytes"),
                                n.get("bytes_on_disk") == n.get("tables_total_bytes")))
    if system == "os":
        d = rec.get("domain") or {}
        a, b = d.get("allocation_disk_indices_sum"), d.get("all_indices_store_sum")
        out.append(_chk("_cat/allocation disk.indices sum equals the store of every index", "domain", a, b,
                        a is not None and b is not None and abs(a - b) <= ALLOC_TOL_BYTES, tol=ALLOC_TOL_BYTES,
                        why="two calls (node and index statistics) read a moment apart; the service may write a "
                            "hidden index between them"))
    for sig, v in sorted(dsz.items()):
        if v.get("local_bytes") is not None:
            out.append(_chk("local Parquet files equal the manifest (%s)" % sig, sig,
                            v["local_bytes"], v["manifest_bytes"], v["local_bytes"] == v["manifest_bytes"]
                            and v.get("local_files") == v.get("files")))
    return out


def ratio(a, b):
    return (a / b) if (a is not None and b) else None
