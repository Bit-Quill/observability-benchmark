# SPDX-License-Identifier: Apache-2.0
"""TC-ING-02 (D-119): ClickHouse bulk load from the same NDJSON documents OS-OPT receives.

Each OS-OPT `_bulk` body (an action line + a document line per row, up to `bulk_mb` MB) becomes one insert of the
same documents: the action lines are removed and the rest is posted as
`INSERT INTO <scratch db>.<table> (<columns>) SELECT <fields> FROM input('<document structure>') FORMAT JSONEachRow`
into the Distributed table of a scratch database. The document fields of the `logs` and `spans` layouts are the
canonical Parquet column names (loaders.osdocs), so the structure is the Parquet insert's (loaders.ch_insert) with
JSONEachRow parsing: ISO 8601 timestamps with nanoseconds (`date_time_input_format=best_effort`), maps from JSON
objects, span events as an array of objects (named tuples), the two nullable span fields absent when NULL.

Bodies: tier M streams the pinned pre-built bodies (D-61, loaders.prebuilt.iter_bodies); a tier without them
builds the bodies from the Parquet files on the client exactly as `prebuilt.build_one` does (same documents, same
JSON encoding, same body cut), so OS-OPT and ClickHouse parse the same document bytes in both cases.

    python -m obench.loaders.multi worker ... (jobs.json `ch_format: ndjson`, `database: <scratch db>`)
"""
from __future__ import annotations

import json
import os
import re
import time

from .ch_insert import (LOGS_COLS, LOGS_OPTIONAL, SPANS_COLS, TABLES, AmbiguousInsertError, dist_ddl,
                        identity_sql, insert_settings, local_ddl, resolve_range)

ACTION = b'{"index":{}}\n'
SHAPE = {"logs": "logs", "spans": "spans"}
JSON_SETTINGS = {"date_time_input_format": "best_effort"}
SCRATCH_SUFFIX = "_ndjson"
_ROW_ID = re.compile(rb'(?m)^\{"row_id":(\d+)')


def scratch_db(base_db: str) -> str:
    """The scratch database of a run's load database: never the database the latency tests read."""
    return base_db + SCRATCH_SUFFIX


def strip_actions(raw: bytes) -> bytes:
    """A `_bulk` body -> its document lines only (JSONEachRow). Lines alternate action, document; a document line
    holds no raw newline (JSON escapes it), so every second line is a document whatever the action line says."""
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if len(lines) % 2:
        raise ValueError("bulk body has an odd number of lines (%d)" % len(lines))
    docs = lines[1::2]
    return b"\n".join(docs) + b"\n" if docs else b""


def body_row_range(docs: bytes) -> tuple:
    """(first, last, n) row_id of a JSONEachRow body (every document starts with its row_id, osdocs)."""
    ids = [int(x) for x in _ROW_ID.findall(docs)]
    if not ids:
        raise ValueError("no row_id in body")
    return min(ids), max(ids), len(ids)


def json_insert_sql(db: str, target: str) -> str:
    """The insert of one body: the Parquet insert's columns and structure (every optional logs column: the logs
    documents always carry them), FORMAT JSONEachRow."""
    cols = list(LOGS_COLS) + list(LOGS_OPTIONAL) if target == "logs" else list(SPANS_COLS)
    struct = ", ".join(f"{src} {typ}" for _, src, typ in cols).replace("'", "''")
    return (f"INSERT INTO {db}.{TABLES[target][0]} ({', '.join(c for c, _, _ in cols)}) "
            f"SELECT {', '.join(src for _, src, _ in cols)} FROM input('{struct}') FORMAT JSONEachRow")


def json_settings(env: dict) -> dict:
    return {**insert_settings(env), **JSON_SETTINGS}


def iter_parquet_bodies(path: str, shape: str, limit: int):
    """Yield (raw `_bulk` body, docs) built from one Parquet file the way prebuilt.build_one cuts them."""
    import pyarrow.parquet as pq

    from .osdocs import docs
    buf, nbytes, nb = [], 0, 0
    for batch in pq.ParquetFile(path).iter_batches(batch_size=20000):
        for doc in docs(batch, shape):
            line = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
            if buf and nbytes + len(line) + len(ACTION) > limit:
                yield b"".join(buf), nb
                buf, nbytes, nb = [], 0, 0
            buf += [ACTION, line]
            nbytes += len(ACTION) + len(line)
            nb += 1
    if buf:
        yield b"".join(buf), nb


# ---------------------------------------------------------------------------------------------- scratch database
def ensure_scratch(env: dict, db: str, targets: list, h=None) -> None:
    from ..backends.chhttp import ChHttp
    h = h or ChHttp(env)
    for host in h.hosts:
        h.command(f"CREATE DATABASE IF NOT EXISTS {db}", host=host)
        for t in targets:
            h.command(local_ddl(db, t, env), host=host)
            h.command(dist_ddl(db, t, env["ch"].get("cluster", "obench")), host=host)


def drop_scratch(env: dict, db: str, h=None) -> None:
    from ..backends.chhttp import ChHttp
    if not db.endswith(SCRATCH_SUFFIX):
        raise ValueError("refusing to drop %s: not a TC-ING-02 scratch database" % db)
    h = h or ChHttp(env)
    for host in h.hosts:
        h.command(f"DROP DATABASE IF EXISTS {db} SYNC", host=host, settings={"max_table_size_to_drop": 0})


def identity(env: dict, db: str, target: str, h=None) -> dict:
    from ..backends.chhttp import ChHttp
    h = h or ChHttp(env)
    n, s1, s2, s3 = h.query(identity_sql(db, target))["rows"][0]
    k3 = "sum_body_chars" if target == "logs" else "sum_duration_mod_p"
    return {"system": "ch", "target": target, "database": db, "count": int(n), "sum_rid_mod_p": int(s1),
            "sum_rid7919_mod_p": int(s2), k3: int(s3)}


# ---------------------------------------------------------------------------------------------- one file
def ndjson_file(job: dict) -> dict:
    """Load one source file's bodies, one insert per body, in body order (a spawned loader process).

    job: env, target, file, database, host_offset, k, bulk_bytes, out, deadline, prebuilt ({entry, bucket,
    prefix} or None). Each insert writes a record to `inserts-<pid>.jsonl` (the ClickHouse record shape that
    multi.summarize reads). A failed insert is resolved by counting its row_id range in the table (D-69): not
    applied -> sent again (up to 3 times), applied -> counted, anything else -> AmbiguousInsertError (the load
    fails; another body of the same file range may already be in the table, so a partial count cannot be told
    apart, and the load stops rather than guess)."""
    from ..backends.chhttp import ChHttp
    env, t, f, db = job["env"], job["target"], job["file"], job["database"]
    h = ChHttp(env)
    h.size_pool(1)
    sql = json_insert_sql(db, t)
    prm = json_settings(env)
    deadline = job.get("deadline")
    os.makedirs(job["out"], exist_ok=True)
    prog = open(os.path.join(job["out"], "inserts-%d.jsonl" % os.getpid()), "a", buffering=1)
    pre = job.get("prebuilt")
    if pre:
        from .prebuilt import iter_bodies
        bodies = iter_bodies(env, pre["entry"], pre["bucket"], pre["prefix"])
    else:
        bodies = iter_parquet_bodies(f, SHAPE[t], int(job["bulk_bytes"]))
    st = {"file": os.path.basename(f), "target": t, "bodies": 0, "rows": 0, "partial": False, "ambiguous": []}
    try:
        for i, (raw, nd) in enumerate(bodies):
            if deadline and time.time() >= deadline:
                st["partial"] = True
                break
            docs = strip_actions(raw)
            host = h.hosts[(job["k"] + i + job.get("host_offset", 0)) % len(h.hosts)]
            for _attempt in range(3):
                t0 = time.time()
                code, c, _, _, _, err = h.post(sql, params=prm, host=host, data=docs, timeout_s=900)
                t1 = time.time()
                if not err and code == 200:
                    break
                lo, hi, n = body_row_range(docs)
                r = resolve_range(h, db, t, lo, hi, n)
                r.update(status=code, error=str(err or (c or b"")[:300].decode("utf-8", "replace"))[:300],
                         latency_s=round(t1 - t0, 3), body=i)
                st["ambiguous"].append(r)
                if r["outcome"] == "applied":
                    code, err = 200, None
                    break
            rec = {"t0": round(t0, 3), "t": round(t1, 3), "lat": round(t1 - t0, 3), "target": t, "host": host,
                   "file": st["file"], "body": i, "bytes": len(docs), "raw_bytes": len(raw), "status": code,
                   "rows": nd if code == 200 and not err else 0}
            if err or code != 200:
                rec["error"] = str(err or (c or b"")[:1500].decode("utf-8", "replace"))[:1500]
                prog.write(json.dumps(rec) + "\n")
                st["error"] = rec["error"]
                return st
            prog.write(json.dumps(rec) + "\n")
            st["bodies"] += 1
            st["rows"] += nd
    except AmbiguousInsertError as e:
        st["error"] = "unresolved: %s" % e
    finally:
        prog.close()
    return st
