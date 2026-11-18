# SPDX-License-Identifier: Apache-2.0
"""ClickHouse loader: canonical Parquet file -> `INSERT ... SELECT ... FROM input(...) FORMAT Parquet` over HTTPS
into the Distributed table (foreground distributed insert, synchronous insert), files in manifest order, a few files
in parallel spread over the nodes. DDL runs on every node: `<db>.<table>_local` MergeTree tables from
schemas/clickhouse/*.sql plus `<db>.<table>` Distributed over the cluster, sharded by if(TraceId = '', cityHash64(RowId), cityHash64(TraceId)) (D-16).
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..backends.chhttp import ChHttp
from ..env import REPO, names

SCHEMA_DIR = REPO / "schemas" / "clickhouse"
INSERT_SETTINGS = {"async_insert": 0, "distributed_foreground_insert": 1}
TABLES = {"logs": ("otel_logs", "otel_logs.sql"), "spans": ("otel_spans", "otel_spans.sql")}

LOGS_COLS = [("RowId", "row_id", "UInt64"), ("Timestamp", "timestamp", "DateTime64(9, 'UTC')"),
             ("ObservedTimestamp", "observed_timestamp", "DateTime64(9, 'UTC')"), ("TraceId", "trace_id", "String"),
             ("SpanId", "span_id", "String"), ("TraceFlags", "trace_flags", "UInt8"),
             ("SeverityText", "severity_text", "String"), ("SeverityNumber", "severity_number", "UInt8"),
             ("ServiceName", "service_name", "String"), ("ServiceVersion", "service_version", "String"),
             ("HostName", "host_name", "String"), ("K8sNamespaceName", "k8s_namespace_name", "String"),
             ("K8sPodName", "k8s_pod_name", "String"), ("SessionId", "session_id", "String"),
             ("UserId", "user_id", "String"), ("Body", "body", "String"), ("ScopeName", "scope_name", "String"),
             ("ScopeVersion", "scope_version", "String"),
             ("ResourceAttributes", "resource_attributes", "Map(String, String)"),
             ("LogAttributes", "log_attributes", "Map(String, String)")]
LOGS_OPTIONAL = [("ClusterRegion", "cluster_region", "String"), ("LogType", "logtype", "String"),
                 ("HttpStatus", "http_status", "String")]
SPANS_COLS = [("RowId", "row_id", "UInt64"), ("Timestamp", "timestamp", "DateTime64(9, 'UTC')"),
              ("TraceId", "trace_id", "String"), ("SpanId", "span_id", "String"),
              ("ParentSpanId", "parent_span_id", "String"), ("TraceState", "trace_state", "String"),
              ("SpanName", "span_name", "String"), ("SpanKind", "span_kind", "String"),
              ("ServiceName", "service_name", "String"), ("ServiceVersion", "service_version", "String"),
              ("HostName", "host_name", "String"), ("K8sPodName", "k8s_pod_name", "String"),
              ("SessionId", "session_id", "String"), ("UserId", "user_id", "String"),
              ("Duration", "duration_ns", "Int64"), ("StatusCode", "status_code", "String"),
              ("StatusMessage", "status_message", "String"), ("HttpRoute", "http_route", "Nullable(String)"),
              ("HttpStatusCode", "http_status_code", "Nullable(Int32)"), ("ScopeName", "scope_name", "String"),
              ("ScopeVersion", "scope_version", "String"),
              ("ResourceAttributes", "resource_attributes", "Map(String, String)"),
              ("SpanAttributes", "span_attributes", "Map(String, String)"),
              ("Events", "events", "Array(Tuple(time DateTime64(9, 'UTC'), name String, attributes Map(String, String)))")]


def local_ddl(db: str, target: str, env: dict | None = None) -> str:
    table, f = TABLES[target]
    sql = (SCHEMA_DIR / f).read_text()
    sql = re.sub(rf"\bobench\.{table}\b", f"{db}.{table}_local", sql)
    if env and (env.get("tuning") or {}).get("ch"):
        from ..tuning import ch_apply_ddl
        sql = ch_apply_ddl(sql, env, target)                       # T1 only: env `tuning`
    return sql.strip().rstrip(";")


class AmbiguousInsertError(RuntimeError):
    """A failed insert whose rows could not be made exactly-once (rows partly present, or no stable reading)."""


def file_row_range(path: str) -> tuple:
    """(first, last) row_id of a canonical Parquet file, from its column statistics (no data read)."""
    import pyarrow.parquet as pq
    md = pq.ParquetFile(path).metadata
    col = md.schema.to_arrow_schema().get_field_index("row_id")
    lo, hi = None, None
    for g in range(md.num_row_groups):
        s = md.row_group(g).column(col).statistics
        if s is None or not s.has_min_max:
            t = pq.read_table(path, columns=["row_id"]).column(0)
            import pyarrow.compute as pc
            mm = pc.min_max(t)
            return int(mm["min"].as_py()), int(mm["max"].as_py())
        lo = s.min if lo is None else min(lo, s.min)
        hi = s.max if hi is None else max(hi, s.max)
    return int(lo), int(hi)


def resolve_insert(h, db: str, target: str, path: str, rows: int, *, settle_s: float = 60.0, poll_s: float = 30.0,
                   max_s: float = 900.0, sleep=time.sleep, clock=time.monotonic) -> dict:
    """After a failed insert of one file: count its rows (by RowId) in the Distributed table until two readings
    `poll_s` apart agree and `settle_s` has passed. 0 rows: not applied (the caller sends it again); all rows once:
    applied; anything else (some shards written, duplicates): AmbiguousInsertError, so the load fails at once (D-69)."""
    lo, hi = file_row_range(path)
    return resolve_range(h, db, target, lo, hi, rows, settle_s=settle_s, poll_s=poll_s, max_s=max_s, sleep=sleep,
                         clock=clock)


def resolve_range(h, db: str, target: str, lo: int, hi: int, rows: int, *, settle_s: float = 60.0,
                  poll_s: float = 30.0, max_s: float = 900.0, sleep=time.sleep, clock=time.monotonic) -> dict:
    """resolve_insert for the rows lo..hi (by RowId) of one failed insert, a file (Parquet) or a body (NDJSON)."""
    t = TABLES[target][0]
    q = f"SELECT count(), uniqExact(RowId) FROM {db}.{t} WHERE RowId >= {lo} AND RowId <= {hi}"
    t0 = clock()
    prev, reads = None, 0
    while True:
        sleep(poll_s)
        r = h.query(q, timeout_s=600)
        got = tuple(int(x) for x in r["rows"][0])
        reads += 1
        if prev is not None and got == prev and clock() - t0 >= settle_s:
            break
        if clock() - t0 > max_s:
            raise AmbiguousInsertError("%s.%s: no stable count of rows %d..%d" % (db, t, lo, hi))
        prev = got
    n, uniq = got
    rec = {"rows": [lo, hi], "expected": rows, "present": n, "distinct": uniq, "reads": reads,
           "waited_s": round(clock() - t0, 1)}
    if n == 0:
        rec["outcome"] = "not applied"
    elif n == uniq == rows:
        rec["outcome"] = "applied"
    else:
        raise AmbiguousInsertError("%s.%s: %d rows (%d distinct) of %d present for rows %d..%d" % (
            db, t, n, uniq, rows, lo, hi))
    return rec


def insert_settings(env: dict) -> dict:
    from ..tuning import ch_insert_settings
    return {**INSERT_SETTINGS, **ch_insert_settings(env)}


# D-16: shard by TraceId (keeps trace-local joins); a row without trace context (standalone logs, TraceId = '')
# shards by RowId, so those rows spread over every shard instead of all hashing to cityHash64('') on one shard
SHARD_KEY = "if(TraceId = '', cityHash64(RowId), cityHash64(TraceId))"


def dist_ddl(db: str, target: str, cluster: str) -> str:
    t = TABLES[target][0]
    return (f"CREATE TABLE IF NOT EXISTS {db}.{t} AS {db}.{t}_local "
            f"ENGINE = Distributed({cluster}, {db}, {t}_local, {SHARD_KEY})")


def insert_sql(db: str, target: str, parquet_columns: list) -> str:
    cols = list(LOGS_COLS if target == "logs" else SPANS_COLS)
    if target == "logs":
        cols += [c for c in LOGS_OPTIONAL if c[1] in parquet_columns]
    struct = ", ".join(f"{src} {typ}" for _, src, typ in cols).replace("'", "''")
    return (f"INSERT INTO {db}.{TABLES[target][0]} ({', '.join(c for c, _, _ in cols)}) "
            f"SELECT {', '.join(src for _, src, _ in cols)} FROM input('{struct}') FORMAT Parquet")


def identity_sql(db: str, target: str) -> str:
    t = TABLES[target][0]
    c = "sum(lengthUTF8(Body))" if target == "logs" else "sum(Duration % 1000003)"
    return (f"SELECT count() AS n, sum(RowId % 1000003) AS s1, sum((RowId * 7919) % 1000003) AS s2, {c} AS s3 "
            f"FROM {db}.{t}")


class ChLoader:
    system = "ch"

    def ensure_schema(self, env: dict, target: str) -> dict:
        h = ChHttp(env)
        db = names(env)["ch_database"]
        for host in h.hosts:
            h.command(f"CREATE DATABASE IF NOT EXISTS {db}", host=host)
            h.command(local_ddl(db, target, env), host=host)
            h.command(dist_ddl(db, target, env["ch"].get("cluster", "obench")), host=host)
        return {"database": db, "target": target, "hosts": h.hosts}

    def load(self, env: dict, dataset_manifest: dict, target: str, files: list, out_dir: str) -> dict:
        import pyarrow.parquet as pq
        self.ensure_schema(env, target)
        h = ChHttp(env)
        db = names(env)["ch_database"]
        procs = int(env.get("loader", {}).get("ch_procs", 3))
        h.size_pool(procs)                  # one pooled connection per insert thread and node

        def one(i_f):
            i, f = i_f
            host = h.hosts[i % len(h.hosts)]
            cols = pq.ParquetFile(f).schema_arrow.names
            sql = insert_sql(db, target, cols)
            t0 = time.monotonic()
            with open(f, "rb") as fh:
                st, c, hdr, _, _, err = h.post(sql, params=insert_settings(env), host=host, data=fh, timeout_s=1800)
            rec = {"file": Path(f).name, "host": host, "status": st, "wall_s": round(time.monotonic() - t0, 3),
                   "summary": (hdr or {}).get("X-ClickHouse-Summary")}
            if err or st != 200:
                rec["error"] = err or c[:1500].decode("utf-8", "replace")
            return rec
        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=procs) as ex:
            res = list(ex.map(one, list(enumerate(files))))
        out = {"system": "ch", "target": target, "database": db, "files": len(files), "procs": procs,
               "errors": sum(1 for r in res if "error" in r), "wall_s": round(time.monotonic() - t0, 3),
               "settings": insert_settings(env), "per_file": res}
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        Path(out_dir, f"load-ch-{target}.json").write_text(json.dumps(out, indent=1))
        return out

    def identity(self, env: dict, target: str) -> dict:
        h = ChHttp(env)
        db = names(env)["ch_database"]
        r = h.query(identity_sql(db, target))
        n, s1, s2, s3 = r["rows"][0]
        k3 = "sum_body_chars" if target == "logs" else "sum_duration_mod_p"
        return {"system": "ch", "target": target, "database": db, "count": int(n), "sum_rid_mod_p": int(s1),
                "sum_rid7919_mod_p": int(s2), k3: int(s3)}

    def drop(self, env: dict, target: str | None = None) -> dict:
        """Drop the run's database (all targets at once; a second call for another target is a no-op)."""
        h = ChHttp(env)
        db = names(env)["ch_database"]
        for host in h.hosts:
            # a tier M table can exceed the server's default drop limit; the limit is a Production-tier query setting
            h.command(f"DROP DATABASE IF EXISTS {db} SYNC", host=host, settings={"max_table_size_to_drop": 0})
        return {"database": db, "dropped": True}
