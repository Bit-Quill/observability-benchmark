# SPDX-License-Identifier: Apache-2.0
"""ClickHouse loader for both ClickHouse schemas (obench.chschema): canonical Parquet file -> `INSERT ... SELECT ...
FROM input(...) FORMAT Parquet` over HTTPS into the schema's Distributed table (foreground distributed insert,
synchronous insert), files in manifest order, a few files in parallel spread over the nodes. DDL runs on every node:
the schema's `<table>_local` MergeTree tables plus the Distributed tables over the cluster, sharded on
chschema.SHARD_KEY. Every node must run in UTC (the tables' DateTime64(9) columns have no zone).

Field placement (the same for the exporter and the ClickStack tables; PLACEMENT lists it column by column):
  * the OTel fields go to the columns of the same meaning; Duration as UInt64; the span events into
    Events.Timestamp / Events.Name / Events.Attributes;
  * LogAttributes is the captured log attribute map, every key (D-163); no generator field is
    merged into it;
  * not loaded on any system (placement.NOT_LOADED): the generator's session id (logs and spans: a captured
    `session.id` attribute stays as captured), its separate span HTTP route (the captured span attribute
    http.route is the route), its log `logtype` and `http_status` (the access lines hold both in the body) and
    its log user id (D-161);
  * the service version, host, pod, namespace and region the generator also writes as columns are not stored
    again: they are in ResourceAttributes already (the materialized columns of both schemas copy some of them);
  * not stored: observed time (neither schema has a column for it), Links (the data has none).
A failed insert may have written rows on some shards; the tables have no row id to read that back, so the load
stops at once (AmbiguousInsertError) and the row check (G-03) would show the difference.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import chschema
from ..backends.chhttp import ChHttp
from ..env import names

INSERT_SETTINGS = {"async_insert": 0, "distributed_foreground_insert": 1}
UTC_NAMES = ("UTC", "Etc/UTC", "Etc/Universal", "Universal", "Etc/Zulu", "Zulu")
MAP_IN = "Map(String, String)"
EVENTS_IN = "Array(Tuple(time DateTime64(9, 'UTC'), name String, attributes Map(String, String)))"

# canonical Parquet column -> the type input() reads it as; optional columns (older generator versions) read as ''
LOGS_INPUT = [("timestamp", "DateTime64(9, 'UTC')"), ("trace_id", "String"), ("span_id", "String"),
              ("trace_flags", "UInt8"), ("severity_text", "String"), ("severity_number", "UInt8"),
              ("service_name", "String"), ("body", "String"),
              ("scope_name", "String"), ("scope_version", "String"), ("resource_attributes", MAP_IN),
              ("log_attributes", MAP_IN)]
LOGS_OPTIONAL = []          # optional input columns of older generator versions (none read since D-160)
SPANS_INPUT = [("timestamp", "DateTime64(9, 'UTC')"), ("trace_id", "String"), ("span_id", "String"),
               ("parent_span_id", "String"), ("trace_state", "String"), ("span_name", "String"),
               ("span_kind", "String"), ("service_name", "String"), ("duration_ns", "Int64"),
               ("status_code", "String"), ("status_message", "String"),
               ("scope_name", "String"), ("scope_version", "String"),
               ("resource_attributes", MAP_IN), ("span_attributes", MAP_IN), ("events", EVENTS_IN)]

from .placement import DROP_LOG_KEYS                    # noqa: E402  dropped on every system (D-142)
LOG_ATTRS = ("mapFilter((k, v) -> k NOT IN (%s), log_attributes)" % ", ".join("'%s'" % k for k in DROP_LOG_KEYS)
             if DROP_LOG_KEYS else "log_attributes")
SPAN_ATTRS = "span_attributes"
# (table column, expression over the input columns, placement in words)
PLACEMENT = {
    "logs": [("Timestamp", "timestamp", "timestamp"), ("TraceId", "trace_id", "trace_id"),
             ("SpanId", "span_id", "span_id"), ("TraceFlags", "trace_flags", "trace_flags"),
             ("SeverityText", "severity_text", "severity_text"), ("SeverityNumber", "severity_number", "severity_number"),
             ("ServiceName", "service_name", "service_name"), ("Body", "body", "body"),
             ("ResourceAttributes", "resource_attributes", "resource_attributes"),
             ("ScopeName", "scope_name", "scope_name"), ("ScopeVersion", "scope_version", "scope_version"),
             ("LogAttributes", LOG_ATTRS, "log_attributes, every captured key")],
    "spans": [("Timestamp", "timestamp", "timestamp"), ("TraceId", "trace_id", "trace_id"),
              ("SpanId", "span_id", "span_id"), ("ParentSpanId", "parent_span_id", "parent_span_id"),
              ("TraceState", "trace_state", "trace_state"), ("SpanName", "span_name", "span_name"),
              ("SpanKind", "span_kind", "span_kind"), ("ServiceName", "service_name", "service_name"),
              ("ResourceAttributes", "resource_attributes", "resource_attributes"),
              ("ScopeName", "scope_name", "scope_name"), ("ScopeVersion", "scope_version", "scope_version"),
              ("SpanAttributes", SPAN_ATTRS, "span_attributes"),
              ("Duration", "toUInt64(duration_ns)", "duration_ns"), ("StatusCode", "status_code", "status_code"),
              ("StatusMessage", "status_message", "status_message"),
              ("`Events.Timestamp`", "arrayMap(e -> tupleElement(e, 'time'), events)", "events[].time"),
              ("`Events.Name`", "arrayMap(e -> tupleElement(e, 'name'), events)", "events[].name"),
              ("`Events.Attributes`", "arrayMap(e -> tupleElement(e, 'attributes'), events)", "events[].attributes")],
}
NOT_STORED = {"logs": {"row_id": "no row id in the target schemas", "observed_timestamp": "no column in either schema",
                       "service_version": "ResourceAttributes['service.version'] holds it",
                       "host_name": "ResourceAttributes['host.name'] holds it",
                       "k8s_namespace_name": "ResourceAttributes['k8s.namespace.name'] holds it",
                       "k8s_pod_name": "ResourceAttributes['k8s.pod.name'] holds it",
                       "cluster_region": "ResourceAttributes['cloud.region'] holds it",
                       "session_id": "not loaded on any system: a captured LogAttributes['session.id'] stays as is",
                       "logtype": "not loaded on any system (D-160): access lines hold it in the body",
                       "http_status": "not loaded on any system (D-160): access lines hold it in the body",
                       "user_id": "not loaded on any system (D-161): the captured logs use userId and user_id"},
              "spans": {"row_id": "no row id in the target schemas",
                        "service_version": "ResourceAttributes['service.version'] holds it",
                        "host_name": "ResourceAttributes['host.name'] holds it",
                        "k8s_pod_name": "ResourceAttributes['k8s.pod.name'] holds it",
                        "user_id": "not loaded on any system (D-161): a captured user.id stays in SpanAttributes",
                        "http_route": "not loaded on any system: the captured span attribute http.route is the route",
                        "session_id": "not loaded on any system (a generated value, no OpenTelemetry span field)",
                        "http_status_code": "SpanAttributes holds the status code the generator read it from"}}


def loader_columns() -> dict:
    """{signal: [(canonical column, table column it is placed in or None, input type)]}: each canonical column read
    from the Parquet file and the first column of PLACEMENT whose expression uses it."""
    import re
    out = {}
    for sig, inp in (("logs", LOGS_INPUT + LOGS_OPTIONAL), ("spans", SPANS_INPUT)):
        rows = []
        for name, typ in inp:
            col = next((c for c, e, _ in PLACEMENT[sig]
                        if re.search(r"(?<![\w'])%s\b" % name, e.replace("{%s}" % name, name))), None)
            col = col.strip("`") if col else None
            if col and "." in col:          # a Nested group (Events.Timestamp, ...): the group's name
                col = col.split(".", 1)[0]
            rows.append((name, col, typ))
        out[sig] = rows
    return out


def table(system: str, target: str) -> str:
    return chschema.table(system, target)


def database(env: dict, system: str, target: str | None = None) -> str:
    """The database of a schema, or of one target (D-308: `w2` has a database of its own)."""
    if target == chschema.W2:
        return chschema.database_for(names(env), system, target)
    return chschema.database(names(env), system)


# D-308: the W2 Parquet columns (obgen.w2, row_id not read) as input() reads them, and the expression of each column
W2_INPUT = [("timestamp", "DateTime64(9, 'UTC')"), ("level", "String"), ("message", "String"), ("host", "String"),
            ("stream", "String"), ("namespace", "String"), ("pod", "String"), ("container", "String"),
            ("node", "String"), ("app", "String"), ("app_version", "String"), ("pod_ip", "String"),
            ("trace_id", "String"), ("span_id", "String"), ("request_id", "String"), ("http_method", "String"),
            ("http_path", "String"), ("http_status", "UInt16"), ("latency_ms", "Float64"), ("bytes", "UInt64"),
            ("client_ip", "String"), ("tls_fingerprint", "String"), ("user_id", "String"), ("session_id", "String"),
            ("region", "String"), ("zone", "String"), ("cluster", "String")]
W2_EXPR = {"pod_ip": "toIPv4(pod_ip)", "client_ip": "toIPv4(client_ip)"}


def w2_insert_sql(db: str, fmt: str = "Parquet") -> str:
    """The INSERT of one W2 Parquet file into the W2 Distributed table: every column under its own name."""
    from .. import w2schema
    struct = ", ".join("%s %s" % (c, t) for c, t in W2_INPUT).replace("'", "''")
    cols = [c for c, _ in W2_INPUT]
    return ("INSERT INTO %s.%s (%s) SELECT %s FROM input('%s') FORMAT %s"
            % (db, w2schema.TABLE, ", ".join(cols), ", ".join(W2_EXPR.get(c, c) for c in cols), struct, fmt))


def local_ddl(db: str, target: str, env: dict | None = None, system: str = "ch") -> str:
    sql = chschema.local_ddl(system, db, target)
    if system == "ch" and env and (env.get("tuning") or {}).get("ch"):
        from ..tuning import ch_apply_ddl
        sql = ch_apply_ddl(sql, env, target)                       # T1 only: env `tuning`
    return sql


def dist_ddl(db: str, target: str, cluster: str, system: str = "ch") -> str:
    return chschema.dist_ddl(system, db, target, cluster)


class AmbiguousInsertError(RuntimeError):
    """A failed insert: the tables have no row id, so whether some shards took its rows cannot be read back."""


def insert_settings(env: dict) -> dict:
    from ..tuning import ch_insert_settings
    return {**INSERT_SETTINGS, **ch_insert_settings(env)}


def insert_sql(db: str, target: str, parquet_columns: list, system: str = "ch", fmt: str = "Parquet") -> str:
    """The INSERT of one Parquet file into a schema's Distributed table (PLACEMENT). fmt JSONEachRow: the same
    statement over canonical rows sent as JSON (the ingest streams, TC-ING-02)."""
    if target == chschema.W2:
        return w2_insert_sql(db, fmt)
    cols = list(LOGS_INPUT if target == "logs" else SPANS_INPUT)
    fill = {}
    if target == "logs":
        for c, typ in LOGS_OPTIONAL:
            if c in parquet_columns:
                cols.append((c, typ))
                fill[c] = c
            else:
                fill[c] = "''"
    struct = ", ".join(f"{c} {typ}" for c, typ in cols).replace("'", "''")
    place = PLACEMENT[target]
    exprs = [e.format(**fill) if "{" in e else e for _, e, _ in place]
    return (f"INSERT INTO {db}.{table(system, target)} ({', '.join(c for c, _, _ in place)}) "
            f"SELECT {', '.join(exprs)} FROM input('{struct}') FORMAT {fmt}")


def tz_check(h) -> dict:
    """Every node's server and session time zone is UTC."""
    rows = {}
    for host in h.hosts:
        r = h.query("SELECT serverTimezone(), timezone()", host=host)["rows"][0]
        rows[host] = {"server": r[0], "session": r[1]}
    ok = all(v["server"] in UTC_NAMES and v["session"] in UTC_NAMES for v in rows.values())
    return {"ok": ok, "nodes": rows}


class ChLoader:
    """system: `ch` (the exporter tables) or `cs` (the ClickStack tables), obench.chschema."""

    def __init__(self, system: str = "cs"):           # D-158: ClickStack is the ClickHouse system of new runs
        self.system = chschema.check_system(system)

    def ensure_schema(self, env: dict, target: str) -> dict:
        h = ChHttp(env)
        db = database(env, self.system, target)
        tz = tz_check(h)
        if not tz["ok"]:
            raise RuntimeError("a ClickHouse node is not in UTC (the DateTime64(9) columns have no zone): %s"
                               % tz["nodes"])
        for host in h.hosts:
            h.command(f"CREATE DATABASE IF NOT EXISTS {db}", host=host)
            h.command(local_ddl(db, target, env, self.system), host=host)
            h.command(dist_ddl(db, target, env["ch"].get("cluster", "obench"), self.system), host=host)
        return {"database": db, "target": target, "hosts": h.hosts, "system": self.system}

    def load(self, env: dict, dataset_manifest: dict, target: str, files: list, out_dir: str) -> dict:
        import pyarrow.parquet as pq
        self.ensure_schema(env, target)
        h = ChHttp(env)
        db = database(env, self.system, target)
        procs = int(env.get("loader", {}).get("ch_procs", 3))
        h.size_pool(procs)                  # one pooled connection per insert thread and node

        def one(i_f):
            i, f = i_f
            host = h.hosts[i % len(h.hosts)]
            cols = pq.ParquetFile(f).schema_arrow.names
            sql = insert_sql(db, target, cols, self.system)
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
        out = {"system": self.system, "target": target, "database": db, "files": len(files), "procs": procs,
               "errors": sum(1 for r in res if "error" in r), "wall_s": round(time.monotonic() - t0, 3),
               "settings": insert_settings(env), "per_file": res}
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        Path(out_dir, f"load-{self.system}-{target}.json").write_text(json.dumps(out, indent=1))
        return out

    def row_check(self, env: dict, target: str, expected: dict | None = None) -> dict:
        """The G-03 reading of one table (obench.rowcheck)."""
        from ..rowcheck import read_ch
        return read_ch(env, self.system, target)

    def drop(self, env: dict, target: str | None = None) -> dict:
        """Drop the schema's database (all targets at once; a second call for another target is a no-op)."""
        h = ChHttp(env)
        db = database(env, self.system, target)
        for host in h.hosts:
            # a tier M table can exceed the server's default drop limit; the limit is a Production-tier query setting
            h.command(f"DROP DATABASE IF EXISTS {db} SYNC", host=host, settings={"max_table_size_to_drop": 0})
        return {"database": db, "dropped": True}
