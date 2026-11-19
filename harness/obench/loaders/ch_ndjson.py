# SPDX-License-Identifier: Apache-2.0
"""TC-ING-02 (D-119, D-143): ClickHouse bulk load from JSON documents, cut as OS-OPT's `_bulk` bodies.

Each OS-OPT `_bulk` body of a Parquet file (up to `bulk_mb` MB, built exactly as `prebuilt.build_one` cuts them, from
the documents of the run's index layout, D-164)
becomes one insert of the same rows into a ClickHouse schema (`ch` or `cs`): the rows of the body as canonical
JSON documents (the Parquet column names, one object per line), posted as the same `INSERT ... SELECT <placement>
FROM input('<structure>') FORMAT JSONEachRow` statement the Parquet load sends with `FORMAT Parquet`
(loaders.ch_insert.insert_sql), into the Distributed table of a scratch database. OS-OPT documents use the target
mapping's dotted names, which no ClickHouse table has, so the same rows are sent as canonical documents instead: the
same row count per request, a JSON parse on both sides.

The bodies are always built from the Parquet files on the client (tier M's pre-built bodies hold OS-OPT documents).
A failed insert stops the file's load: the tables have no row id to read back which rows a failed insert wrote, and
the row check of the scratch tables (G-03, obench.rowcheck) shows what is missing.

    python -m obench.loaders.multi worker ... (jobs.json `ch_format: ndjson`, `database: <scratch db>`)
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter

from .ch_insert import dist_ddl, insert_settings, insert_sql, local_ddl

ACTION = b'{"index":{}}\n'
JSON_SETTINGS = {"date_time_input_format": "best_effort"}
SCRATCH_SUFFIX = "_ndjson"


def scratch_db(base_db: str) -> str:
    """The scratch database of a schema's load database: never the database the latency tests read."""
    return base_db + SCRATCH_SUFFIX


def json_settings(env: dict) -> dict:
    return {**insert_settings(env), **JSON_SETTINGS}


def canonical_rows(batch) -> list:
    """A Parquet record batch -> one canonical JSON object per row (the input() structure of ch_insert): timestamps
    as 'YYYY-MM-DD hh:mm:ss.nnnnnnnnn' UTC, maps as JSON objects, span events as objects of time, name, attributes."""
    import pyarrow as pa

    from .osdocs import ns_iso, plain
    d = plain(batch)
    n = batch.num_rows
    ts = {}
    for name, col in zip(batch.schema.names, batch.columns):
        if pa.types.is_timestamp(col.type):
            import pyarrow.compute as pc
            ts[name] = [ns_iso(v).replace("T", " ").rstrip("Z") if v is not None else None
                        for v in pc.cast(col, pa.int64()).to_pylist()]
    out = []
    for i in range(n):
        r = {}
        for k, v in d.items():
            x = v[i]
            if k in ("resource_attributes", "log_attributes", "span_attributes"):
                x = dict(x or [])
            elif k == "events":
                x = [{"time": ns_iso(e["time"]).replace("T", " ").rstrip("Z"), "name": e["name"],
                      "attributes": dict(e["attributes"] or [])} for e in (x or [])]
            r[k] = x
        for k, v in ts.items():
            r[k] = v[i]
        out.append(r)
    return out


def iter_bodies(path: str, target: str, limit: int, layout: str):
    """Yield (OS-OPT `_bulk` body bytes, JSONEachRow bytes of the same rows, rows) of one Parquet file, the bodies
    cut as prebuilt.build_one cuts them (the same OS-OPT document bytes, in the run's index layout `layout`, decide
    where a body ends, D-164). An attribute value the layout cannot take raises RuntimeError (D-142), as a bulk load
    and the pre-built bodies do."""
    import pyarrow.parquet as pq

    from .osdocs import docs
    buf, nbytes, rows = [], 0, []
    unmapped = Counter()
    for batch in pq.ParquetFile(path).iter_batches(batch_size=20000):
        canon = canonical_rows(batch)
        bdocs = list(docs(batch, target, unmapped, layout))
        if unmapped:
            raise RuntimeError("%s: unmapped attribute values %s" % (os.path.basename(path), dict(unmapped)))
        for doc, c in zip(bdocs, canon):
            line = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
            if buf and nbytes + len(line) + len(ACTION) > limit:
                yield b"".join(buf), _jsonl(rows), len(rows)
                buf, nbytes, rows = [], 0, []
            buf += [ACTION, line]
            nbytes += len(ACTION) + len(line)
            rows.append(c)
    if buf:
        yield b"".join(buf), _jsonl(rows), len(rows)


def _jsonl(rows: list) -> bytes:
    return b"".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False).encode() + b"\n" for r in rows)


# ---------------------------------------------------------------------------------------------- scratch database
def ensure_scratch(env: dict, db: str, targets: list, system: str = "ch", h=None) -> None:
    from ..backends.chhttp import ChHttp
    h = h or ChHttp(env)
    for host in h.hosts:
        h.command(f"CREATE DATABASE IF NOT EXISTS {db}", host=host)
        for t in targets:
            h.command(local_ddl(db, t, env, system), host=host)
            h.command(dist_ddl(db, t, env["ch"].get("cluster", "obench"), system), host=host)


def drop_scratch(env: dict, db: str, h=None) -> None:
    from ..backends.chhttp import ChHttp
    if not db.endswith(SCRATCH_SUFFIX):
        raise ValueError("refusing to drop %s: not a TC-ING-02 scratch database" % db)
    h = h or ChHttp(env)
    for host in h.hosts:
        h.command(f"DROP DATABASE IF EXISTS {db} SYNC", host=host, settings={"max_table_size_to_drop": 0})


# ---------------------------------------------------------------------------------------------- one file
def ndjson_file(job: dict) -> dict:
    """Load one source file's bodies, one insert per body, in body order (a spawned loader process).

    job: env, target, file, database, system, host_offset, k, bulk_bytes, out, deadline, layout (the run's index
    layout, which cuts the bodies; osmapping.run_layout of env when absent, which raises when the env names none).
    Each insert writes a record
    to `inserts-<pid>.jsonl` (the ClickHouse record shape that multi.summarize reads). A failed insert ends the
    file's load with its error."""
    from ..backends.chhttp import ChHttp
    import pyarrow.parquet as pq
    env, t, f, db = job["env"], job["target"], job["file"], job["database"]
    from ..osmapping import run_layout
    lay = job.get("layout") or run_layout(env)
    system = job.get("system") or "ch"
    h = ChHttp(env)
    h.size_pool(1)
    sql = insert_sql(db, t, pq.ParquetFile(f).schema_arrow.names, system, fmt="JSONEachRow")
    prm = json_settings(env)
    deadline = job.get("deadline")
    os.makedirs(job["out"], exist_ok=True)
    prog = open(os.path.join(job["out"], "inserts-%d.jsonl" % os.getpid()), "a", buffering=1)
    st = {"file": os.path.basename(f), "target": t, "bodies": 0, "rows": 0, "partial": False}
    try:
        for i, (raw, rows_json, nd) in enumerate(iter_bodies(f, t, int(job["bulk_bytes"]), lay)):
            if deadline and time.time() >= deadline:
                st["partial"] = True
                break
            host = h.hosts[(job["k"] + i + job.get("host_offset", 0)) % len(h.hosts)]
            t0 = time.time()
            code, c, _, _, _, err = h.post(sql, params=prm, host=host, data=rows_json, timeout_s=900)
            t1 = time.time()
            rec = {"t0": round(t0, 3), "t": round(t1, 3), "lat": round(t1 - t0, 3), "target": t, "host": host,
                   "file": st["file"], "body": i, "bytes": len(rows_json), "raw_bytes": len(raw), "status": code,
                   "rows": nd if code == 200 and not err else 0}
            if err or code != 200:
                rec["error"] = str(err or (c or b"")[:1500].decode("utf-8", "replace"))[:1500]
                prog.write(json.dumps(rec) + "\n")
                st["error"] = rec["error"]
                return st
            prog.write(json.dumps(rec) + "\n")
            st["bodies"] += 1
            st["rows"] += nd
    finally:
        prog.close()
    return st
